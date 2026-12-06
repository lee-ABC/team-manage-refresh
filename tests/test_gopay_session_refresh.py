import asyncio
import copy
import time
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import jwt
from sqlalchemy import select, func
from app.models import Team, RedemptionCode, GoPayImportReceipt, GoPayRedemptionAttempt
from app.services.chatgpt import ChatGPTService
from app.services.encryption import encryption_service
from app.services.gopay import IntegrationError
from app.services.gopay_tokens import refresh_managed_session
from app.services.session_tokens import session_cookie_header, rotated_session_token
from app.services.team import TeamService
from app.utils.time_utils import get_now
import test_gopay_integration as integration_tests
EMAIL, WORKSPACE = integration_tests.EMAIL, integration_tests.WORKSPACE

SESSION = 'private-session-token-fixture'
RENEWED = 'renewed-private-session-token-fixture'


class Headers:
    def __init__(self, values):
        self.values = values

    def get_list(self, name):
        return self.values if name == 'set-cookie' else []


class SessionCookieTests(unittest.TestCase):
    def test_long_sessions_use_browser_style_chunks(self):
        token = 'a' * 7601
        pieces = session_cookie_header(token).split('; ')
        self.assertEqual(len(pieces), 3)
        self.assertTrue(pieces[0].startswith('__Secure-next-auth.session-token.0='))
        self.assertEqual(''.join(piece.split('=', 1)[1] for piece in pieces), token)
        self.assertEqual(session_cookie_header(SESSION), '__Secure-next-auth.session-token=' + SESSION)

    def test_cookie_header_rejects_injection_and_unbounded_input(self):
        for token in [None, '', 'short', SESSION + '; other=1', SESSION + '\r\nX-Test: yes', 'x' * 32769]:
            with self.subTest(token_type=type(token).__name__), self.assertRaises(ValueError):
                session_cookie_header(token)

    def test_rotated_chunks_are_saved_without_deleted_old_cookies(self):
        headers = Headers([
            '__Secure-next-auth.session-token=; Max-Age=0; Path=/',
            '__Secure-next-auth.session-token.1=token-fixture; Domain=.chatgpt.com; Path=/',
            '__Secure-next-auth.session-token.0=renewed-private-session-; Domain=.chatgpt.com; Path=/'
        ])
        self.assertEqual(rotated_session_token({}, headers), RENEWED)
        self.assertEqual(rotated_session_token({'sessionToken': SESSION}, {}), SESSION)

    def test_partial_conflicting_or_foreign_rotations_do_not_replace_saved_session(self):
        for headers in [
            Headers(['__Secure-next-auth.session-token.1=private-session-part']),
            Headers(['__Secure-next-auth.session-token.0=first-private-part', '__Secure-next-auth.session-token.0=other-private-part']),
            Headers(['__Secure-next-auth.session-token=' + SESSION + '; Domain=attacker.test']),
            Headers(['__Secure-next-auth.session-token=' + SESSION + '; Max-Age=0']),
        ]:
            self.assertIsNone(rotated_session_token({}, headers))


class SessionTransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_json_request_sends_all_chunks_to_fixed_workspace_without_redirects(self):
        service = ChatGPTService()
        response = SimpleNamespace(status_code=200, headers=Headers([
            '__Secure-next-auth.session-token=' + RENEWED + '; Path=/']),
            json=lambda: {'accessToken': 'fresh-private-access-token'})
        remote = SimpleNamespace(get=AsyncMock(return_value=response))
        service._get_session = AsyncMock(return_value=remote)
        result = await service.refresh_access_token_with_session_token('a' * 5000, None, account_id=WORKSPACE, identifier=EMAIL)
        self.assertTrue(result['success'])
        self.assertEqual(result['session_token'], RENEWED)
        args, kwargs = remote.get.call_args
        self.assertEqual(args[0], 'https://chatgpt.com/api/auth/session?exchange_workspace_token=true&workspace_id=' + WORKSPACE + '&reason=setCurrentAccount')
        self.assertEqual(kwargs['headers']['Accept'], 'application/json')
        self.assertIn('session-token.1=', kwargs['headers']['Cookie'])
        self.assertFalse(kwargs['allow_redirects'])


class ManagedSessionRefreshTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fixture = integration_tests.IntegrationTests()
        await self.fixture.asyncSetUp()
        self.sessions = self.fixture.sessions
        self.service = self.fixture.service
        self.new_at = jwt.encode({'email': EMAIL, 'exp': int(time.time()) + 86400 * 20}, 'fixture-session-signing-key-at-least-32-bytes', algorithm='HS256')
        self.refresh = AsyncMock(return_value={'success': True, 'access_token': self.new_at, 'session_token': RENEWED})
        self.service.chatgpt.refresh_access_token_with_session_token = self.refresh

    async def asyncTearDown(self):
        await self.fixture.asyncTearDown()

    async def imported(self, **changes):
        return await self.fixture.imported(self.fixture.payload(session_token=SESSION, **changes))

    async def test_import_verifies_session_and_stores_encrypted_refresh_credential(self):
        payload = self.fixture.payload(session_token=SESSION)
        first = await self.fixture.imported(payload)
        second = await self.fixture.imported(payload)
        self.assertEqual(first['codes'], second['codes'])
        self.assertTrue(first['sessionRefreshConfigured'])
        self.assertNotIn(SESSION, str(first))
        self.assertEqual(self.refresh.await_count, 1)
        async with self.sessions() as db:
            team = await db.get(Team, first['teamId'])
            self.assertEqual(encryption_service.decrypt_token(team.access_token_encrypted), self.new_at)
            self.assertEqual(encryption_service.decrypt_token(team.session_token_encrypted), RENEWED)
            self.assertNotIn(RENEWED, team.session_token_encrypted)
        with self.assertRaises(IntegrationError) as raised:
            await self.fixture.imported({**payload, 'session_token': 'different-private-session-fixture'})
        self.assertEqual(raised.exception.code, 'REQUEST_CONFLICT')

    async def test_session_import_can_replace_an_expired_source_at(self):
        original_reader = self.service.reader
        async def only_fresh_token(token, *args):
            self.assertEqual(token, self.new_at)
            return await original_reader(token, *args)
        self.service.reader = only_fresh_token
        result = await self.imported(access_token='expired-private-access-token')
        self.assertTrue(result['sessionRefreshConfigured'])

    async def test_at_only_legacy_import_keeps_existing_session(self):
        first = await self.imported()
        second = await self.fixture.imported()
        self.assertEqual(first['teamId'], second['teamId'])
        async with self.sessions() as db:
            team = await db.get(Team, first['teamId'])
            self.assertEqual(encryption_service.decrypt_token(team.session_token_encrypted), RENEWED)

    async def test_refresh_only_updates_credentials_without_issuing_codes_or_invitations(self):
        imported = await self.fixture.imported()
        async with self.sessions() as db:
            team = await db.get(Team, imported['teamId'])
            original = (team.current_members, team.max_members, team.last_sync, team.expires_at)
            counts = [await db.scalar(select(func.count(model.__table__.c[0]))) for model in (RedemptionCode, GoPayImportReceipt, GoPayRedemptionAttempt)]
            result = await refresh_managed_session(team.id, db, self.service, session_token=SESSION,
                expected_email=EMAIL, expected_workspace=WORKSPACE, source_group_id=1046)
            self.assertTrue(result['sessionRefreshConfigured'])
            self.assertNotIn(SESSION, str(result))
            await db.refresh(team)
            self.assertEqual((team.current_members, team.max_members, team.last_sync, team.expires_at), original)
            self.assertEqual(counts, [await db.scalar(select(func.count(model.__table__.c[0]))) for model in (RedemptionCode, GoPayImportReceipt, GoPayRedemptionAttempt)])
        self.assertEqual(self.fixture.posts, [])

    async def test_wrong_source_cannot_store_a_refresh_credential(self):
        imported = await self.fixture.imported()
        for overrides in ({'expected_email': 'other@example.test'}, {'source_group_id': 9999}, {'expected_workspace': str(uuid4())}):
            async with self.sessions() as db:
                args = {'expected_email': EMAIL, 'expected_workspace': WORKSPACE, 'source_group_id': 1046, **overrides}
                with self.assertRaises(IntegrationError):
                    await refresh_managed_session(imported['teamId'], db, self.service, session_token=SESSION, **args)
        self.refresh.assert_not_awaited()

    async def test_refresh_failure_preserves_saved_tokens_and_business_state(self):
        imported = await self.imported()
        self.refresh.return_value = {'success': False, 'error': 'must-not-leak-private-session', 'status_code': 401}
        async with self.sessions() as db:
            team = await db.get(Team, imported['teamId'])
            before = (team.access_token_encrypted, team.session_token_encrypted, team.status, team.error_count, team.last_token_refresh_at)
            with self.assertRaises(IntegrationError) as raised:
                await refresh_managed_session(team.id, db, self.service)
            self.assertNotIn('must-not-leak', str(raised.exception))
            await db.refresh(team)
            self.assertEqual((team.access_token_encrypted, team.session_token_encrypted, team.status, team.error_count, team.last_token_refresh_at), before)

    async def test_source_change_during_verification_prevents_overwriting_new_token(self):
        imported = await self.imported()
        async def changed_reader(*_args):
            async with self.sessions() as other:
                team = await other.get(Team, imported['teamId'])
                team.access_token_encrypted = encryption_service.encrypt_token('concurrent-private-access-token')
                await other.commit()
            return copy.deepcopy(self.fixture.snapshot)
        self.service.reader = changed_reader
        async with self.sessions() as db:
            with self.assertRaises(IntegrationError) as raised:
                await refresh_managed_session(imported['teamId'], db, self.service)
            self.assertEqual(raised.exception.code, 'SOURCE_CHANGED')
        async with self.sessions() as db:
            team = await db.get(Team, imported['teamId'])
            self.assertEqual(encryption_service.decrypt_token(team.access_token_encrypted), 'concurrent-private-access-token')

    async def test_timer_refreshes_each_managed_session_even_with_a_far_future_at(self):
        await self.imported()
        await self.imported(account_id=str(uuid4()), source_group_id=1047)
        self.refresh.reset_mock()
        with patch('app.services.gopay.gopay_service', self.service):
            async with self.sessions() as db:
                stats = await TeamService().proactive_refresh_tokens(db, refresh_window_hours=1)
        self.assertEqual(stats, {'total': 2, 'refreshed': 2, 'skipped': 0, 'failed': 0})
        self.assertEqual(self.refresh.await_count, 2)

    async def test_timer_continues_after_one_mother_fails(self):
        await self.imported()
        await self.imported(account_id=str(uuid4()), source_group_id=1047)
        self.refresh.side_effect = [{'success': False, 'status_code': 403},
            {'success': True, 'access_token': self.new_at, 'session_token': RENEWED}]
        with patch('app.services.gopay.gopay_service', self.service):
            async with self.sessions() as db:
                stats = await TeamService().proactive_refresh_tokens(db)
        self.assertEqual(stats, {'total': 2, 'refreshed': 1, 'skipped': 0, 'failed': 1})

    async def test_expired_mother_is_not_refreshed(self):
        imported = await self.imported()
        self.refresh.reset_mock()
        async with self.sessions() as db:
            team = await db.get(Team, imported['teamId'])
            team.expires_at = get_now() - timedelta(minutes=1)
            await db.commit()
            with patch('app.services.gopay.gopay_service', self.service):
                stats = await TeamService().proactive_refresh_tokens(db)
        self.assertEqual(stats['skipped'], 1)
        self.refresh.assert_not_awaited()


    async def test_refresh_timestamp_persists_only_after_success_and_is_exposed_in_admin_dtos(self):
        imported = await self.fixture.imported()
        stamp = datetime(2026, 12, 6, 12, 34, 56)
        async with self.sessions() as db:
            team = await db.get(Team, imported['teamId'])
            self.assertIsNone(team.last_token_refresh_at)
            with patch('app.services.gopay_tokens.get_now', return_value=stamp):
                await refresh_managed_session(team.id, db, self.service, session_token=SESSION)
        async with self.sessions() as db:
            team = await db.get(Team, imported['teamId'])
            self.assertEqual(team.last_token_refresh_at, stamp)
            detail = await TeamService().get_team_by_id(team.id, db)
            listing = await TeamService().get_all_teams(db)
            self.assertTrue(detail['success'])
            self.assertEqual(detail['team']['last_token_refresh_at'], stamp.isoformat())
            self.assertEqual(listing['teams'][0]['last_token_refresh_at'], stamp.isoformat())

    async def test_session_import_sets_time_but_at_only_reimport_and_snapshot_do_not(self):
        stamp = datetime(2026, 12, 6, 12, 34, 56)
        with patch('app.services.gopay.get_now', return_value=stamp):
            first = await self.imported()
        await self.fixture.imported()
        async with self.sessions() as db:
            team = await db.get(Team, first['teamId'])
            await self.service.apply_snapshot(team, self.fixture.snapshot, db)
            await db.commit()
            self.assertEqual(team.last_token_refresh_at, stamp)

    async def test_failed_commit_does_not_persist_refresh_time_or_credentials(self):
        imported = await self.fixture.imported()
        async with self.sessions() as db:
            team = await db.get(Team, imported['teamId'])
            original = team.access_token_encrypted
            with patch.object(db, 'commit', side_effect=RuntimeError('database unavailable')):
                with self.assertRaises(RuntimeError):
                    await refresh_managed_session(team.id, db, self.service, session_token=SESSION)
        async with self.sessions() as db:
            team = await db.get(Team, imported['teamId'])
            self.assertIsNone(team.last_token_refresh_at)
            self.assertEqual(team.access_token_encrypted, original)

    async def test_legacy_rt_and_session_success_persist_refresh_time_but_failed_fallback_does_not(self):
        imported = await self.imported()
        stamp = datetime(2026, 12, 6, 12, 34, 56)
        service = TeamService()
        service.chatgpt_service = SimpleNamespace(
            refresh_access_token_with_refresh_token=AsyncMock(return_value={'success': True, 'access_token': self.new_at}),
            refresh_access_token_with_session_token=self.refresh)
        async with self.sessions() as db:
            team = await db.get(Team, imported['teamId'])
            for method in ('rt', 'st'):
                team.last_token_refresh_at = None
                team.refresh_token_encrypted = encryption_service.encrypt_token(SESSION) if method == 'rt' else None
                team.client_id = 'fixture-client'
                await db.commit()
                with patch('app.services.team.get_now', return_value=stamp):
                    result = await service.ensure_access_token(team, db, force_refresh=True)
                self.assertEqual(result, self.new_at)
                await db.refresh(team)
                self.assertEqual(team.last_token_refresh_at, stamp)
            self.refresh.return_value = {'success': False, 'error_code': 'session_expired', 'error': 'session_invalidated'}
            self.assertEqual(await service.ensure_access_token(team, db, force_refresh=True), self.new_at)
            await db.refresh(team)
            self.assertEqual(team.last_token_refresh_at, stamp)
            self.assertEqual(await service.ensure_access_token(team, db), self.new_at)
            self.assertEqual(team.last_token_refresh_at, stamp)


if __name__ == '__main__':
    unittest.main()
