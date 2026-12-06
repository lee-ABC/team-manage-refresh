import asyncio
import copy
import unittest
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from sqlalchemy import select, func
from app.models import Team, RedemptionCode, RedemptionRecord, GoPayRedemptionAttempt
from app.services.redeem_flow import RedeemFlowService
from app.services.redemption import RedemptionService
from app.services.gopay_redemption import redeem_bound_code
from app.utils.time_utils import get_now
import test_gopay_integration as fixtures


class ManualStandardCodeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fixture = fixtures.IntegrationTests()
        await self.fixture.asyncSetUp()
        self.sessions = self.fixture.sessions
        self.imported = await self.fixture.imported()
        self.flow = RedeemFlowService()
        self.service_patch = patch('app.services.gopay_redemption.gopay_service', self.fixture.service)
        self.service_patch.start()

    async def asyncTearDown(self):
        self.service_patch.stop()
        await self.fixture.asyncTearDown()

    async def manual(self, **values):
        async with self.sessions() as db:
            result = await RedemptionService().generate_code_single(db, has_warranty=values.pop('has_warranty', False))
            self.assertTrue(result['success'], result)
            code = await db.scalar(select(RedemptionCode).where(RedemptionCode.code == result['code']))
            for key, value in values.items():
                setattr(code, key, value)
            await db.commit()
            return code.code

    async def redeem(self, code, email='customer@example.test', team_id=None):
        async with self.sessions() as db:
            return await self.flow.redeem_and_join_team(email, code, team_id, db)

    async def test_admin_generated_manual_code_lists_managed_team_without_binding_or_writes(self):
        code = await self.manual()
        async with self.sessions() as db:
            result = await self.flow.verify_code_and_get_teams(code, db)
            self.assertTrue(result['valid'], result)
            self.assertIn(self.imported['teamId'], [row['id'] for row in result['teams']])
            saved = await db.scalar(select(RedemptionCode).where(RedemptionCode.code == code))
            self.assertIsNone(saved.bound_team_id)
            self.assertIsNone(saved.expires_at)
        self.assertEqual(self.fixture.posts, [])
        self.assertEqual(len(self.fixture.reads), 1, 'Listing uses cache, final redemption verifies live capacity')

    async def test_auto_selected_manual_code_uses_default_seat_and_keeps_existing_codes(self):
        code = await self.manual()
        self.fixture.post_mode = 'success_unseen'
        result = await self.redeem(code)
        self.assertTrue(result['success'], result)
        async with self.sessions() as db:
            saved = await db.scalar(select(RedemptionCode).where(RedemptionCode.code == code))
            self.assertEqual((saved.status, saved.bound_team_id, saved.bound_workspace_id), ('used', self.imported['teamId'], fixtures.WORKSPACE))
            self.assertIsNone(saved.expires_at, 'Do not shorten an administrator-created deadline')
            self.assertIsNone(saved.issued_by_request_id)
            self.assertEqual(await db.scalar(select(func.count(RedemptionCode.id))), 2)
            original = await db.scalar(select(RedemptionCode).where(RedemptionCode.code == self.imported['codes'][0]))
            self.assertEqual(original.status, 'unused')
            self.assertEqual(await db.scalar(select(func.count(RedemptionRecord.id))), 1)
        self.assertEqual(len(self.fixture.posts), 1)
        self.assertEqual(self.fixture.posts[0][2]['seat_type'], 'default')
        self.assertTrue(self.fixture.posts[0][2]['single_attempt'])
        self.assertTrue((await self.redeem(code))['success'])
        self.assertEqual(len(self.fixture.posts), 1)

    async def test_explicit_selection_works_and_keeps_manual_expiry(self):
        deadline = get_now() + timedelta(days=30)
        code = await self.manual(expires_at=deadline)
        result = await self.redeem(code, team_id=self.imported['teamId'])
        self.assertTrue(result['success'], result)
        async with self.sessions() as db:
            saved = await db.scalar(select(RedemptionCode).where(RedemptionCode.code == code))
            self.assertEqual(saved.expires_at, deadline)

    async def test_two_manual_codes_cannot_oversubscribe_one_last_seat(self):
        first, second = await self.manual(), await self.manual()
        self.fixture.post_mode = 'success_unseen'
        results = await asyncio.gather(self.redeem(first, 'first@example.test', self.imported['teamId']), self.redeem(second, 'second@example.test', self.imported['teamId']))
        self.assertEqual(sum(r['success'] for r in results), 1, results)
        self.assertEqual(len(self.fixture.posts), 1)

    async def test_same_manual_code_concurrently_targets_two_mothers_only_invites_once(self):
        other = await self.fixture.imported(self.fixture.payload(account_id=str(uuid4()), source_group_id=1047))
        code = await self.manual()
        self.fixture.post_mode = 'success_unseen'
        results = await asyncio.gather(self.redeem(code, 'first@example.test', self.imported['teamId']), self.redeem(code, 'second@example.test', other['teamId']))
        self.assertEqual(sum(r['success'] for r in results), 1, results)
        self.assertEqual(len(self.fixture.posts), 1)

    async def test_unknown_manual_invite_stays_bound_and_cannot_switch_or_repost(self):
        other = await self.fixture.imported(self.fixture.payload(account_id=str(uuid4()), source_group_id=1047))
        code = await self.manual()
        self.fixture.post_mode = 'unknown'
        first = await self.redeem(code, team_id=self.imported['teamId'])
        self.assertFalse(first['success'])
        self.assertEqual(len(self.fixture.posts), 1)
        again = await self.redeem(code, team_id=self.imported['teamId'])
        changed = await self.redeem(code, team_id=other['teamId'])
        self.assertFalse(again['success']); self.assertFalse(changed['success'])
        self.assertEqual(len(self.fixture.posts), 1)
        async with self.sessions() as db:
            saved = await db.scalar(select(RedemptionCode).where(RedemptionCode.code == code))
            self.assertEqual((saved.status, saved.bound_team_id), ('redeeming', self.imported['teamId']))

    async def test_definite_rejection_releases_manual_binding_and_keeps_attempt_history(self):
        other = await self.fixture.imported(self.fixture.payload(account_id=str(uuid4()), source_group_id=1047))
        code = await self.manual()
        self.fixture.post_mode = 'rejected'
        result = await self.redeem(code, team_id=self.imported['teamId'])
        self.assertFalse(result['success'])
        async with self.sessions() as db:
            saved = await db.scalar(select(RedemptionCode).where(RedemptionCode.code == code))
            attempt = await db.get(GoPayRedemptionAttempt, code)
            self.assertEqual((saved.status, saved.bound_team_id, saved.bound_workspace_id), ('unused', None, None))
            self.assertIsNone(saved.expires_at)
            self.assertEqual(attempt.state, 'rejected')
        self.fixture.post_mode = 'success_unseen'
        result = await self.redeem(code, team_id=other['teamId'])
        self.assertTrue(result['success'], result)
        async with self.sessions() as db:
            attempt = await db.get(GoPayRedemptionAttempt, code)
            self.assertEqual(attempt.team_id, other['teamId'])
            self.assertIn(fixtures.WORKSPACE, attempt.previous_attempts)
        self.assertEqual(len(self.fixture.posts), 2)

    async def test_real_full_or_already_joined_preflight_does_not_bind_manual_code(self):
        for snapshot, email in [(fixtures.live_snapshot(held=1, available=0), 'new@example.test'), (fixtures.live_snapshot(), fixtures.EMAIL)]:
            code = await self.manual()
            self.fixture.snapshot = snapshot
            result = await self.redeem(code, email, self.imported['teamId'])
            self.assertFalse(result['success'], result)
            async with self.sessions() as db:
                saved = await db.scalar(select(RedemptionCode).where(RedemptionCode.code == code))
                self.assertEqual(saved.status, 'unused'); self.assertIsNone(saved.bound_team_id)
        self.assertEqual(self.fixture.posts, [])

    async def test_warranty_welfare_and_reusable_codes_do_not_enter_standard_flow(self):
        for values in ({'has_warranty': True}, {'pool_type': 'welfare'}, {'reusable_by_seat': True}):
            code = await self.manual(**values)
            async with self.sessions() as db:
                listed = await self.flow.verify_code_and_get_teams(code, db)
                self.assertNotIn(self.imported['teamId'], [row['id'] for row in listed['teams']])
            result = await self.redeem(code, team_id=self.imported['teamId'])
            self.assertFalse(result['success'])
        self.assertEqual(self.fixture.posts, [])

    async def test_expired_and_used_manual_codes_never_invite(self):
        for values in ({'expires_at': get_now() - timedelta(days=1)}, {'status': 'used', 'used_at': get_now()}):
            code = await self.manual(**values)
            self.assertFalse((await self.redeem(code, team_id=self.imported['teamId']))['success'])
        self.assertEqual(self.fixture.posts, [])

    async def test_team_warranty_change_during_read_prevents_manual_invite(self):
        code = await self.manual()
        async def reader(*_args):
            async with self.sessions() as other:
                team = await other.get(Team, self.imported['teamId']); team.warranty_seat_enabled = True; await other.commit()
            return copy.deepcopy(self.fixture.snapshot)
        self.fixture.service.reader = reader
        self.assertFalse((await self.redeem(code, team_id=self.imported['teamId']))['success'])
        self.assertEqual(self.fixture.posts, [])

    async def test_manual_and_import_generated_code_share_one_real_seat(self):
        code = await self.manual()
        self.fixture.post_mode = 'success_unseen'
        results = await asyncio.gather(self.redeem(code, 'first@example.test', self.imported['teamId']), self.redeem(self.imported['codes'][0], 'second@example.test', self.imported['teamId']))
        self.assertEqual(sum(r['success'] for r in results), 1, results)
        self.assertEqual(len(self.fixture.posts), 1)

    async def test_database_claim_prevents_same_code_cross_team_without_shared_code_lock(self):
        other = await self.fixture.imported(self.fixture.payload(account_id=str(uuid4()), source_group_id=1047))
        code = await self.manual()
        self.fixture.post_mode = 'success_unseen'
        async def direct(team_id, email):
            async with self.sessions() as db:
                return await redeem_bound_code(email, code, team_id, db, self.fixture.service, bind_unbound=True)
        results = await asyncio.gather(direct(self.imported['teamId'], 'first@example.test'), direct(other['teamId'], 'second@example.test'))
        self.assertEqual(sum(r['success'] for r in results), 1, results)
        self.assertEqual(len(self.fixture.posts), 1)

    async def test_code_changed_to_warranty_during_read_is_not_bound_or_invited(self):
        code = await self.manual()
        async def reader(*_args):
            async with self.sessions() as other:
                row = await other.scalar(select(RedemptionCode).where(RedemptionCode.code == code))
                row.has_warranty = True
                await other.commit()
            return copy.deepcopy(self.fixture.snapshot)
        self.fixture.service.reader = reader
        self.assertFalse((await self.redeem(code, team_id=self.imported['teamId']))['success'])
        self.assertEqual(self.fixture.posts, [])
        async with self.sessions() as db:
            row = await db.scalar(select(RedemptionCode).where(RedemptionCode.code == code))
            self.assertTrue(row.has_warranty); self.assertIsNone(row.bound_team_id)

    async def test_expired_managed_team_is_not_listed_or_selected(self):
        code = await self.manual()
        async with self.sessions() as db:
            team = await db.get(Team, self.imported['teamId'])
            team.expires_at = get_now() - timedelta(minutes=1)
            await db.commit()
            result = await self.flow.verify_code_and_get_teams(code, db)
            self.assertEqual(result['teams'], [])
        self.assertFalse((await self.redeem(code))['success'])
        self.assertEqual(self.fixture.posts, [])

    async def test_auto_selection_moves_past_live_full_team_without_a_post(self):
        other = await self.fixture.imported(self.fixture.payload(account_id=str(uuid4()), source_group_id=1047))
        code = await self.manual()
        self.fixture.post_mode = 'success_unseen'
        async def reader(token, email, workspace, db):
            if workspace == fixtures.WORKSPACE:
                return fixtures.live_snapshot(held=1, available=0)
            return fixtures.live_snapshot()
        self.fixture.service.reader = reader
        result = await self.redeem(code)
        self.assertTrue(result['success'], result)
        self.assertEqual(result['team_info']['id'], other['teamId'])
        self.assertEqual(len(self.fixture.posts), 1)

    async def test_public_verify_and_confirm_accept_manually_generated_code(self):
        import httpx
        from fastapi import FastAPI
        from app.database import get_db
        from app.routes import redeem as routes
        code = await self.manual()
        self.fixture.post_mode = 'success_unseen'
        app = FastAPI()
        app.include_router(routes.router)
        async def database():
            async with self.sessions() as db:
                yield db
        app.dependency_overrides[get_db] = database
        with patch.object(routes, 'redeem_flow_service', self.flow):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://fixture') as client:
                checked = await client.post('/redeem/verify', json={'code': code})
                self.assertEqual(checked.status_code, 200, checked.text)
                self.assertEqual(checked.json()['teams'][0]['id'], self.imported['teamId'])
                confirmed = await client.post('/redeem/confirm', json={'code': code, 'email': 'customer@example.com', 'team_id': self.imported['teamId']})
                self.assertEqual(confirmed.status_code, 200, confirmed.text)
                self.assertTrue(confirmed.json()['success'])
        self.assertEqual(len(self.fixture.posts), 1)

    async def test_legacy_null_pool_code_matches_normal_pool_validation(self):
        code = await self.manual(pool_type=None)
        result = await self.redeem(code, team_id=self.imported['teamId'])
        self.assertTrue(result['success'], result)
        self.assertEqual(len(self.fixture.posts), 1)
