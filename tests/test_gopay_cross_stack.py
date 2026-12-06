"""Opt-in real Node client -> HTTPS -> FastAPI -> SQLite contract test.

Run with GOPAY_REPO pointing at the sibling GoPay checkout. Only the upstream
ChatGPT GET transport is replaced; no production credentials/data are used.
"""
import asyncio
import json
import os
import socket
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import uvicorn
from fastapi import FastAPI
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from starlette.middleware.sessions import SessionMiddleware

from app import database
from app.database import Base, get_db
from app.models import Setting, Team, RedemptionCode, GoPayImportReceipt
from app.routes import gopay as routes
from app.services.gopay import GoPayIntegrationService
from app.services.settings import SettingsService
from test_gopay_integration import WORKSPACE, EMAIL


@unittest.skipUnless(os.environ.get('GOPAY_REPO'), 'set GOPAY_REPO for cross-repository HTTPS verification')
class GoPayCrossStackTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_client_import_idempotency_auth_and_fresh_unused_codes(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            engine = create_async_engine('sqlite+aiosqlite:///' + str(root / 'integration.db'))
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            sessions = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
            async with sessions() as db:
                db.add(Setting(key='api_key', value='fixture-only-manager-key'))
                await db.commit()

            calls = []

            class UpstreamGetFixture:
                BASE_URL = 'https://upstream.invalid/backend-api'

                async def refresh_access_token_with_session_token(inner, session_token, db, account_id=None, identifier='default'):
                    self.assertEqual(session_token, 'fixture-private-session-token')
                    self.assertEqual(account_id, WORKSPACE)
                    self.assertEqual(identifier, EMAIL)
                    return {'success': True, 'access_token': 'fixture-access-token-session-refreshed',
                            'session_token': 'fixture-rotated-session-token'}

                async def _make_request(inner, method, url, headers, **options):
                    self.assertEqual(method, 'GET')
                    self.assertEqual(options['max_attempts'], 1)
                    self.assertEqual(headers['chatgpt-account-id'], WORKSPACE)
                    self.assertTrue(headers['Authorization'].startswith('Bearer fixture-access-token-'))
                    path = url.removeprefix(inner.BASE_URL)
                    calls.append(path)
                    if path == '/me':
                        data = {'id': 'fixture-owner', 'email': EMAIL}
                    elif path.startswith(f'/accounts/{WORKSPACE}/users?'):
                        data = {'total': 2, 'items': [
                            {'id': 'fixture-owner', 'email': EMAIL, 'role': 'account-owner', 'seat_type': 'default'},
                            {'id': 'fixture-advanced', 'email': 'advanced@example.com', 'role': 'standard-user', 'seat_type': 'prolite'}]}
                    elif path.startswith(f'/accounts/{WORKSPACE}/invites?'):
                        data = {'total': 0, 'items': []}
                    elif path == f'/subscriptions?account_id={WORKSPACE}':
                        data = {'is_active': True, 'plan_type': 'team', 'account_id': WORKSPACE,
                            'active_until': (datetime.now(timezone.utc) + timedelta(days=2)).isoformat(),
                            'seat_capacity': [{'type': 'default', 'paid': 2, 'available': 1, 'held': 0},
                                              {'type': 'prolite', 'paid': 9, 'available': 8, 'held': 0}]}
                    else:
                        self.fail('unexpected upstream request')
                    return {'success': True, 'data': data}

            async def test_db():
                async with sessions() as db:
                    yield db

            app = FastAPI()
            app.add_middleware(SessionMiddleware, secret_key='fixture-only-session-secret')
            app.include_router(routes.router)
            app.dependency_overrides[get_db] = test_db
            cert, key = root / 'cert.pem', root / 'key.pem'
            openssl = await asyncio.create_subprocess_exec('openssl', 'req', '-x509', '-newkey', 'rsa:2048',
                '-nodes', '-keyout', str(key), '-out', str(cert), '-days', '1', '-subj', '/CN=localhost',
                '-addext', 'subjectAltName=IP:127.0.0.1,DNS:localhost',
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            self.assertEqual(await openssl.wait(), 0)
            sock = socket.socket()
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port,
                ssl_certfile=str(cert), ssl_keyfile=str(key), log_level='error', access_log=False))
            service = GoPayIntegrationService(chatgpt=UpstreamGetFixture())
            with patch.object(routes, 'gopay_service', service), \
                    patch.object(database, 'AsyncSessionLocal', sessions), \
                    patch('app.services.settings.settings_service', SettingsService()):
                task = asyncio.create_task(server.serve(sockets=[sock]))
                try:
                    for _ in range(200):
                        if server.started:
                            break
                        if task.done():
                            await task
                        await asyncio.sleep(0.01)
                    self.assertTrue(server.started)
                    env = dict(os.environ, NODE_EXTRA_CA_CERTS=str(cert),
                        TM_FIXTURE_URL=f'https://127.0.0.1:{port}', TM_FIXTURE_EMAIL=EMAIL, TM_FIXTURE_WORKSPACE=WORKSPACE)

                    async def node(script, **extra):
                        process = await asyncio.create_subprocess_exec('node', '-e', script,
                            env={**env, **extra}, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                        try:
                            stdout, stderr = await asyncio.wait_for(process.communicate(), 30)
                        except BaseException:
                            process.kill()
                            await process.wait()
                            raise
                        self.assertEqual(process.returncode, 0, stderr.decode())
                        return json.loads(stdout)

                    prelude = """
const assert = require('node:assert/strict');
const { randomUUID } = require('node:crypto');
const { createTeamManagerClient } = require(process.env.GOPAY_REPO + '/quota-team-manager-client');
const client = createTeamManagerClient();
const connection = {baseUrl: process.env.TM_FIXTURE_URL, apiKey: 'fixture-only-manager-key'};
"""
                    data = await node(prelude + """
(async () => {
  await assert.rejects(client.status({...connection, apiKey: 'wrong-fixture-key'}), e => e.code === 'MANAGER_HTTP_401');
  assert.deepEqual(await client.status(connection), {version: 1});
  const input = {requestId: randomUUID(), groupId: 1046, email: process.env.TM_FIXTURE_EMAIL,
    workspaceId: process.env.TM_FIXTURE_WORKSPACE, accessToken: 'fixture-access-token-original'};
  const first = await client.importMother(connection, input);
  assert.equal(first.generatedCount, 1); assert.equal(first.standardPaid, 2);
  const duplicate = await client.importMother(connection, input);
  assert.deepEqual(duplicate.codes, first.codes);
  const updated = await client.importMother(connection, {...input, requestId: randomUUID(), accessToken: 'fixture-access-token-updated',
    sessionToken: 'fixture-private-session-token'});
  assert.equal(updated.teamId, first.teamId); assert.equal(updated.generatedCount, 0);
  assert.equal(updated.sessionRefreshConfigured, true);
  assert.deepEqual(updated.codes, first.codes);
  const refreshed = await client.refreshCredentials(connection, {...input, sessionToken: 'fixture-private-session-token'});
  assert.equal(refreshed.teamId, first.teamId); assert.equal(refreshed.sessionRefreshConfigured, true);
  assert.equal(JSON.stringify(refreshed).includes('private-session'), false);
  const receipt = await client.lookup(connection, input.requestId);
  assert.deepEqual(receipt.codes, first.codes);
  console.log(JSON.stringify({requestId: input.requestId, teamId: first.teamId}));
})().catch(error => {console.error(error); process.exitCode = 1;});
""")
                    async with sessions() as db:
                        self.assertEqual(await db.scalar(select(func.count(Team.id))), 1)
                        self.assertEqual(await db.scalar(select(func.count(RedemptionCode.id))), 1)
                        self.assertEqual(await db.scalar(select(func.count(GoPayImportReceipt.request_id))), 2)
                        code = (await db.execute(select(RedemptionCode))).scalar_one()
                        code.status = 'used'
                        await db.commit()
                    result = await node(prelude + """
(async () => {
  const value = await client.lookup(connection, process.env.TM_FIXTURE_REQUEST);
  assert.deepEqual(value.codes, []); assert.equal(value.unusedCount, 0); assert.equal(value.generatedCount, 1);
  console.log(JSON.stringify({freshUnusedCount: value.unusedCount}));
})().catch(error => {console.error(error); process.exitCode = 1;});
""", TM_FIXTURE_REQUEST=data['requestId'])
                    self.assertEqual(result['freshUnusedCount'], 0)
                    self.assertEqual(len(calls), 12)  # import + session import + refresh-only; duplicate does no GET
                finally:
                    server.should_exit = True
                    await asyncio.wait_for(task, 15)
                    sock.close()
                    await engine.dispose()
