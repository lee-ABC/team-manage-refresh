import asyncio
import copy
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from app.database import Base
from app.models import Team, RedemptionCode, GoPayImportReceipt, GoPayRedemptionAttempt, RedemptionRecord, TeamEmailMapping
from app.services.encryption import encryption_service
from app.services.gopay import GoPayIntegrationService, IntegrationError, standard_snapshot, utc_iso
from app.services.gopay_redemption import redeem_bound_code, verify_bound_code
from app.utils.time_utils import get_now

WORKSPACE = '10000000-0000-4000-8000-000000000001'
EMAIL = 'mother@example.com'


def live_snapshot(*, held=0, available=1, extra_invites=None, owner=EMAIL, expires=None):
    subscription = {'is_active': True, 'plan_type': 'team', 'active_until': expires or
        (datetime.now(timezone.utc) + timedelta(days=2)).isoformat(),
        'seat_capacity': [{'type': 'default', 'paid': 2, 'available': available, 'held': held},
                          {'type': 'prolite', 'paid': 9, 'available': 1, 'held': 0}]}
    members = [{'id': 'user-owner', 'email': owner, 'role': 'account-owner', 'seat_type': 'default'}]
    members.extend({'id': f'user-{i}', 'email': f'advanced{i}@example.test', 'role': 'standard-user', 'seat_type': 'prolite'} for i in range(8))
    return standard_snapshot(subscription, members, extra_invites or [], EMAIL)


class StandardCapacityTests(unittest.TestCase):
    def test_advanced_members_do_not_consume_standard_capacity(self):
        value = live_snapshot()
        self.assertEqual((value['paid'], value['occupied'], value['available']), (2, 1, 1))
        self.assertEqual(len(value['members']), 1)

    def test_held_standard_slot_cannot_issue_a_code(self):
        self.assertEqual(live_snapshot(held=1, available=0)['available'], 0)

    def test_pending_standard_invite_counts_but_advanced_invite_does_not(self):
        invite = {'id': 'invite1', 'email_address': 'pending@example.test', 'status': 2, 'seat_type': 'default'}
        self.assertEqual(live_snapshot(extra_invites=[invite])['available'], 0)
        invite['seat_type'] = 'prolite'
        self.assertEqual(live_snapshot(extra_invites=[invite])['available'], 1)

    def test_expired_or_wrong_owner_fails_closed(self):
        with self.assertRaises(IntegrationError):
            live_snapshot(owner='other@example.test')
        with self.assertRaises(IntegrationError):
            live_snapshot(expires='2020-01-01T00:00:00Z')

    def test_missing_pending_seat_type_is_not_assumed_standard(self):
        with self.assertRaises(IntegrationError):
            live_snapshot(extra_invites=[{'id': 'invite1', 'email_address': 'pending@example.test', 'status': 2}])


class IntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.engine = create_async_engine('sqlite+aiosqlite:///' + str(Path(self.temp.name) / 'test.db'))
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        # Match production: state transitions must be flushed explicitly before
        # inventory reads, rather than relying on the test session's autoflush.
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False, autoflush=False)
        self.reads, self.posts = [], []
        self.snapshot = live_snapshot()

        async def reader(token, email, workspace, db):
            self.reads.append((token, email, workspace))
            return copy.deepcopy(self.snapshot)

        class ChatGPT:
            async def send_invite(inner, token, workspace, email, db, **options):
                self.posts.append((workspace, email, options))
                if self.post_mode == 'success_unseen':
                    return {'success': True, 'status_code': 200, 'data': {'account_invites': []}}
                if self.post_mode == 'success':
                    self.snapshot = live_snapshot(available=0, extra_invites=[{
                        'id': 'invite-standard', 'email_address': email, 'status': 2, 'seat_type': 'default'}])
                    return {'success': True, 'status_code': 200}
                return {'success': False, 'status_code': 403 if self.post_mode == 'rejected' else 0}

        self.post_mode = 'success'
        self.service = GoPayIntegrationService(chatgpt=ChatGPT(), reader=reader)

    async def asyncTearDown(self):
        await self.engine.dispose()
        self.temp.cleanup()

    def payload(self, **changes):
        return {'request_id': str(uuid4()), 'source_instance': 'gopay-40', 'source_group_id': 1046,
                'email': EMAIL, 'account_id': WORKSPACE, 'access_token': 'private-test-access-token-A', **changes}

    async def imported(self, payload=None):
        async with self.sessions() as db:
            return await self.service.import_mother(payload or self.payload(), db)

    async def test_import_generates_one_bound_unused_standard_code(self):
        payload = self.payload()
        data = await self.imported(payload)
        self.assertEqual((data['standardPaid'], data['standardAvailable'], data['generatedCount'], data['unusedCount']), (2, 1, 1, 1))
        self.assertTrue(data['expiresAt'].endswith('Z'))
        self.assertNotIn(payload['access_token'], repr(data))
        async with self.sessions() as db:
            team = await db.get(Team, data['teamId'])
            code = (await db.execute(select(RedemptionCode))).scalar_one()
            self.assertEqual(team.managed_seat_type, 'default')
            self.assertEqual(team.current_members, 1)
            self.assertEqual(encryption_service.decrypt_token(team.access_token_encrypted), payload['access_token'])
            self.assertEqual((code.bound_team_id, code.bound_workspace_id, code.status), (team.id, WORKSPACE, 'unused'))
            self.assertLessEqual(code.expires_at, team.expires_at)

    async def test_same_request_is_idempotent_without_another_upstream_read(self):
        payload = self.payload()
        first, second = await self.imported(payload), await self.imported(payload)
        self.assertEqual(first['codes'], second['codes'])
        self.assertEqual(len(self.reads), 1)

    async def test_new_request_updates_at_without_issuing_over_reserved_code(self):
        first = await self.imported()
        second = await self.imported(self.payload(access_token='private-test-access-token-B'))
        self.assertEqual(first['teamId'], second['teamId'])
        self.assertEqual(first['codes'], second['codes'])
        self.assertEqual(second['generatedCount'], 0)
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count(Team.id))), 1)
            team = await db.get(Team, first['teamId'])
            self.assertEqual(encryption_service.decrypt_token(team.access_token_encrypted), 'private-test-access-token-B')

    async def test_same_request_different_token_is_rejected_without_secret_echo(self):
        payload = self.payload()
        await self.imported(payload)
        with self.assertRaises(IntegrationError) as error:
            await self.imported({**payload, 'access_token': 'different-private-test-token'})
        self.assertEqual(error.exception.code, 'REQUEST_CONFLICT')
        self.assertNotIn('private', str(error.exception))

    async def test_zero_standard_slots_imports_without_codes(self):
        self.snapshot = live_snapshot(held=1, available=0)
        data = await self.imported()
        self.assertEqual(data['generatedCount'], 0)
        self.assertEqual(data['codes'], [])

    async def test_existing_workspace_is_updated_and_old_owner_tokens_are_removed(self):
        async with self.sessions() as db:
            team = Team(email='old@example.test', account_id=WORKSPACE, team_name='Existing name',
                access_token_encrypted=encryption_service.encrypt_token('old-token'), refresh_token_encrypted='old-rt',
                session_token_encrypted='old-st', pool_type='normal', current_members=2, max_members=2, status='expired')
            db.add(team)
            await db.commit()
            identifier = team.id
        data = await self.imported()
        self.assertEqual(data['teamId'], identifier)
        async with self.sessions() as db:
            team = await db.get(Team, identifier)
            self.assertEqual(team.team_name, 'Existing name')
            self.assertIsNone(team.refresh_token_encrypted)
            self.assertIsNone(team.session_token_encrypted)
            self.assertEqual(team.status, 'active')

    async def test_concurrent_empty_workspace_imports_do_not_duplicate_team_or_codes(self):
        first, second = await asyncio.gather(self.imported(), self.imported())
        self.assertEqual(first['teamId'], second['teamId'])
        self.assertEqual(sorted([first['generatedCount'], second['generatedCount']]), [0, 1])
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count(RedemptionCode.id))), 1)

    async def test_receipt_lookup_excludes_used_codes(self):
        payload = self.payload()
        data = await self.imported(payload)
        async with self.sessions() as db:
            code = (await db.execute(select(RedemptionCode))).scalar_one()
            code.status = 'used'
            await db.commit()
            reread = await self.service.lookup(payload['request_id'], db)
            self.assertEqual(reread['codes'], [])
            self.assertEqual(reread['generatedCount'], 1)

    async def test_wrong_target_team_never_invites(self):
        data = await self.imported()
        async with self.sessions() as db:
            result = await redeem_bound_code('child@example.test', data['codes'][0], data['teamId'] + 1, db, self.service)
            self.assertFalse(result['success'])
        self.assertEqual(self.posts, [])

    async def test_redemption_invites_default_once_and_records_http_success(self):
        data = await self.imported()
        async with self.sessions() as db:
            result = await redeem_bound_code('child@example.test', data['codes'][0], None, db, self.service)
            self.assertTrue(result['success'], result)
            code = (await db.execute(select(RedemptionCode))).scalar_one()
            self.assertEqual(code.status, 'used')
            self.assertEqual(await db.scalar(select(func.count(RedemptionRecord.id))), 1)
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(self.posts[0][2]['seat_type'], 'default')
        self.assertTrue(self.posts[0][2]['single_attempt'])

    async def test_http_200_completes_without_waiting_for_visibility_and_replays_locally(self):
        self.post_mode = 'success_unseen'
        data = await self.imported()
        self.reads.clear()
        async with self.sessions() as db:
            result = await redeem_bound_code('child@example.test', data['codes'][0], None, db, self.service)
            self.assertTrue(result['success'], result)
            code = (await db.execute(select(RedemptionCode))).scalar_one()
            attempt = (await db.execute(select(GoPayRedemptionAttempt))).scalar_one()
            mapping = (await db.execute(select(TeamEmailMapping))).scalar_one()
            self.assertEqual((code.status, code.used_by_email, code.used_team_id), ('used', 'child@example.test', data['teamId']))
            self.assertEqual((attempt.state, attempt.http_status, mapping.status), ('accepted', 200, 'invited'))
            self.assertEqual(await db.scalar(select(func.count(RedemptionRecord.id))), 1)
            self.assertEqual((await db.get(Team, data['teamId'])).current_members, 2)
        self.assertEqual(len(self.reads), 1, 'No post-invite GET may delay HTTP 200 success')

        async def unavailable_reader(*_args):
            raise AssertionError('Completed receipt must not require another upstream GET')
        self.service.reader = unavailable_reader
        async with self.sessions() as db:
            again = await redeem_bound_code('child@example.test', data['codes'][0], None, db, self.service)
            other = await redeem_bound_code('other@example.test', data['codes'][0], None, db, self.service)
            self.assertTrue(again['success'], again)
            self.assertFalse(other['success'])
            self.assertEqual(await db.scalar(select(func.count(RedemptionRecord.id))), 1)
        self.assertEqual(len(self.posts), 1)

    async def test_http_200_is_the_explicit_contract_even_with_an_empty_or_error_body(self):
        data = await self.imported()
        async def raw_success(*_args, **_kwargs):
            return {'success': False, 'status_code': 200, 'data': {'error': 'fixture-business-error'}}
        self.service.chatgpt.send_invite = raw_success
        async with self.sessions() as db:
            result = await redeem_bound_code('child@example.test', data['codes'][0], None, db, self.service)
            self.assertTrue(result['success'], result)
            self.assertEqual((await db.execute(select(RedemptionCode))).scalar_one().status, 'used')

    async def test_accepted_seat_survives_stale_refresh_and_reimport_until_observed(self):
        self.post_mode = 'success_unseen'
        data = await self.imported()
        async with self.sessions() as db:
            self.assertTrue((await redeem_bound_code('child@example.test', data['codes'][0], None, db, self.service))['success'])
        for method in (self.service.sync_managed_team, self.service.managed_members):
            async with self.sessions() as db:
                team = await db.get(Team, data['teamId'])
                await method(team, db)
                self.assertEqual((team.current_members, team.status), (2, 'full'))
        self.assertEqual((await self.imported())['generatedCount'], 0)
        self.snapshot = live_snapshot(available=0, extra_invites=[{
            'id': 'now-visible', 'email_address': 'child@example.test', 'status': 2, 'seat_type': 'default'}])
        async with self.sessions() as db:
            await self.service.sync_managed_team(await db.get(Team, data['teamId']), db)
            self.assertEqual((await db.execute(select(GoPayRedemptionAttempt))).scalar_one().state, 'invited')
            self.assertEqual((await db.get(Team, data['teamId'])).current_members, 2)
        # Once independently observed, a later real removal must free capacity.
        self.snapshot = live_snapshot()
        async with self.sessions() as db:
            await self.service.sync_managed_team(await db.get(Team, data['teamId']), db)
            self.assertEqual((await db.get(Team, data['teamId'])).current_members, 1)
            self.assertEqual((await db.execute(select(RedemptionCode))).scalar_one().status, 'used')

    async def test_second_code_cannot_reinvite_an_accepted_but_not_yet_visible_email(self):
        self.snapshot.update(paid=3, available=2)
        self.post_mode = 'success_unseen'
        data = await self.imported()
        for index, code in enumerate(data['codes']):
            async with self.sessions() as db:
                result = await redeem_bound_code('child@example.test', code, None, db, self.service)
                self.assertEqual(result['success'], index == 0, result)
        self.assertEqual(len(self.posts), 1)

    async def test_admin_status_sync_cannot_reset_an_inflight_bound_redemption(self):
        from app.services.redemption import RedemptionService
        data = await self.imported()
        async def accept_while_admin_lists(*_args, **_kwargs):
            async with self.sessions() as other:
                await RedemptionService()._sync_pool_code_statuses(other)
            return {'success': True, 'status_code': 200}
        self.service.chatgpt.send_invite = accept_while_admin_lists
        async with self.sessions() as db:
            result = await redeem_bound_code('child@example.test', data['codes'][0], None, db, self.service)
            self.assertTrue(result['success'], result)

    async def test_pending_bound_code_survives_status_sync_even_after_expiry(self):
        from app.services.redemption import RedemptionService
        self.post_mode = 'unknown'
        data = await self.imported()
        async with self.sessions() as db:
            await redeem_bound_code('child@example.test', data['codes'][0], None, db, self.service)
            code = (await db.execute(select(RedemptionCode))).scalar_one()
            for expiry in (get_now() + timedelta(days=1), get_now() - timedelta(days=1)):
                code.expires_at = expiry
                await db.commit()
                await RedemptionService()._sync_pool_code_statuses(db)
                self.assertEqual(code.status, 'redeeming')

    async def test_failed_success_commit_does_not_report_success_or_duplicate_invitation(self):
        self.post_mode = 'success_unseen'
        data = await self.imported()
        async with self.sessions() as db:
            real_commit = db.commit
            commits = 0
            async def fail_final_commit():
                nonlocal commits
                commits += 1
                if commits == 2:
                    raise RuntimeError('fixture final transaction failure')
                await real_commit()
            db.commit = fail_final_commit
            result = await redeem_bound_code('child@example.test', data['codes'][0], None, db, self.service)
            self.assertFalse(result['success'])
        async with self.sessions() as db:
            self.assertEqual((await db.execute(select(RedemptionCode))).scalar_one().status, 'redeeming')
            self.assertEqual(await db.scalar(select(func.count(RedemptionRecord.id))), 0)
            self.assertFalse((await redeem_bound_code('child@example.test', data['codes'][0], None, db, self.service))['success'])
        self.assertEqual(len(self.posts), 1)

    async def test_unknown_invite_is_reserved_and_never_reposted(self):
        self.post_mode = 'unknown'
        data = await self.imported()
        for _ in range(2):
            async with self.sessions() as db:
                result = await redeem_bound_code('child@example.test', data['codes'][0], None, db, self.service)
                self.assertFalse(result['success'])
        self.assertEqual(len(self.posts), 1)
        async with self.sessions() as db:
            self.assertEqual((await db.execute(select(RedemptionCode))).scalar_one().status, 'redeeming')
            self.assertEqual((await db.execute(select(GoPayRedemptionAttempt))).scalar_one().state, 'unknown')
            self.assertEqual((await db.get(Team, data['teamId'])).current_members, 2)

    async def test_definite_rejection_preserves_unused_code_and_releases_reserved_slot(self):
        self.post_mode = 'rejected'
        data = await self.imported()
        async with self.sessions() as db:
            result = await redeem_bound_code('child@example.test', data['codes'][0], None, db, self.service)
            self.assertFalse(result['success'])
            self.assertEqual((await db.execute(select(RedemptionCode))).scalar_one().status, 'unused')
            self.assertEqual((await db.get(Team, data['teamId'])).current_members, 1)

    async def test_rejection_does_not_consume_code_when_another_actor_invited_email(self):
        data = await self.imported()

        async def rejected(*_args, **_kwargs):
            self.snapshot = live_snapshot(available=0, extra_invites=[{
                'id': 'outside-invite', 'email_address': 'child@example.test',
                'status': 2, 'seat_type': 'default'}])
            return {'success': False, 'status_code': 403}

        self.service.chatgpt.send_invite = rejected
        async with self.sessions() as db:
            result = await redeem_bound_code('child@example.test', data['codes'][0], None, db, self.service)
            self.assertFalse(result['success'])
            self.assertEqual((await db.execute(select(RedemptionCode))).scalar_one().status, 'unused')
            self.assertEqual((await db.execute(select(GoPayRedemptionAttempt))).scalar_one().state, 'rejected')
            self.assertEqual(await db.scalar(select(func.count(RedemptionRecord.id))), 0)

    async def test_refresh_preserves_unknown_reservation(self):
        self.post_mode = 'unknown'
        data = await self.imported()
        async with self.sessions() as db:
            await redeem_bound_code('child@example.test', data['codes'][0], None, db, self.service)
        for method in (self.service.sync_managed_team, self.service.managed_members):
            async with self.sessions() as db:
                team = await db.get(Team, data['teamId'])
                await method(team, db)
                self.assertEqual(team.current_members, 2)
                self.assertEqual(team.status, 'full')
        self.assertEqual(len(self.posts), 1)

    async def test_refresh_cannot_apply_old_snapshot_after_workspace_changes(self):
        data = await self.imported()
        replacement = str(uuid4())

        async def changed_reader(*_args):
            async with self.sessions() as other:
                team = await other.get(Team, data['teamId'])
                team.account_id = replacement
                team.max_members, team.current_members = 5, 4
                await other.commit()
            return copy.deepcopy(self.snapshot)

        self.service.reader = changed_reader
        async with self.sessions() as db:
            team = await db.get(Team, data['teamId'])
            with self.assertRaises(IntegrationError) as error:
                await self.service.sync_managed_team(team, db)
            self.assertEqual(error.exception.code, 'SOURCE_CHANGED')
        async with self.sessions() as db:
            team = await db.get(Team, data['teamId'])
            self.assertEqual((team.account_id, team.max_members, team.current_members), (replacement, 5, 4))

    async def test_second_code_cannot_reinvite_same_unconfirmed_email(self):
        self.snapshot.update(paid=3, available=2)
        self.post_mode = 'unknown'
        data = await self.imported()
        self.assertEqual(len(data['codes']), 2)
        for code in data['codes']:
            async with self.sessions() as db:
                result = await redeem_bound_code('child@example.test', code, None, db, self.service)
                self.assertFalse(result['success'])
        self.assertEqual(len(self.posts), 1)
        async with self.sessions() as db:
            codes = (await db.execute(select(RedemptionCode))).scalars().all()
            self.assertEqual(sorted(code.status for code in codes), ['redeeming', 'unused'])

    async def test_member_refresh_waits_for_inflight_post_before_settling_attempt(self):
        data = await self.imported()
        entered, release = asyncio.Event(), asyncio.Event()

        async def delayed_rejection(*_args, **_kwargs):
            entered.set()
            await release.wait()
            self.snapshot = live_snapshot(available=0, extra_invites=[{
                'id': 'outside-invite', 'email_address': 'child@example.test', 'status': 2, 'seat_type': 'default'}])
            return {'success': False, 'status_code': 403}

        self.service.chatgpt.send_invite = delayed_rejection

        async def redeem():
            async with self.sessions() as db:
                return await redeem_bound_code('child@example.test', data['codes'][0], None, db, self.service)

        async def refresh():
            async with self.sessions() as db:
                return await self.service.managed_members(await db.get(Team, data['teamId']), db)

        redemption = asyncio.create_task(redeem())
        await asyncio.wait_for(entered.wait(), 3)
        refreshing = asyncio.create_task(refresh())
        try:
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(asyncio.shield(refreshing), 0.05)
        finally:
            release.set()
            results = await asyncio.wait_for(asyncio.gather(redemption, refreshing), 5)
        self.assertFalse(results[0]['success'])
        self.assertTrue(results[1]['success'])
        async with self.sessions() as db:
            self.assertEqual((await db.execute(select(RedemptionCode))).scalar_one().status, 'unused')
            self.assertEqual((await db.execute(select(GoPayRedemptionAttempt))).scalar_one().state, 'rejected')

    async def test_post_result_cannot_update_a_replaced_workspace(self):
        data = await self.imported()
        replacement = str(uuid4())

        async def swapped_source(*_args, **_kwargs):
            async with self.sessions() as other:
                team = await other.get(Team, data['teamId'])
                team.account_id, team.max_members, team.current_members = replacement, 5, 4
                await other.commit()
            self.snapshot = live_snapshot(available=0, extra_invites=[{
                'id': 'old-space-invite', 'email_address': 'child@example.test', 'status': 2, 'seat_type': 'default'}])
            return {'success': True, 'status_code': 200}

        self.service.chatgpt.send_invite = swapped_source
        async with self.sessions() as db:
            result = await redeem_bound_code('child@example.test', data['codes'][0], None, db, self.service)
            self.assertFalse(result['success'])
        async with self.sessions() as db:
            team = await db.get(Team, data['teamId'])
            self.assertEqual((team.account_id, team.max_members, team.current_members), (replacement, 5, 4))
            self.assertEqual((await db.execute(select(RedemptionCode))).scalar_one().status, 'redeeming')
            self.assertEqual((await db.execute(select(GoPayRedemptionAttempt))).scalar_one().state, 'submitted')

    async def test_changed_workspace_cannot_retarget_bound_code(self):
        data = await self.imported()
        async with self.sessions() as db:
            team = await db.get(Team, data['teamId'])
            team.account_id = str(uuid4())
            await db.commit()
            code = (await db.execute(select(RedemptionCode))).scalar_one()
            self.assertFalse((await verify_bound_code(code, db))['valid'])

    async def test_normal_unbound_code_cannot_claim_integrated_standard_seat(self):
        data = await self.imported()
        from app.services.team import TeamService
        async with self.sessions() as db:
            response = await TeamService().reserve_seat_if_available(data['teamId'], db)
            self.assertFalse(response['success'])
            self.assertEqual((await db.get(Team, data['teamId'])).current_members, 1)


if __name__ == '__main__':
    unittest.main()
