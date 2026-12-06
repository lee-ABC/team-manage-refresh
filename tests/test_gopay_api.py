import tempfile
import unittest
import asyncio
from pathlib import Path
from unittest.mock import patch, AsyncMock
from uuid import uuid4
import httpx
from fastapi import FastAPI, Request, HTTPException
from starlette.middleware.sessions import SessionMiddleware
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from app.database import Base, get_db
from app.dependencies.auth import require_admin
from app.routes import gopay as routes
from app.services.gopay import GoPayIntegrationService
from test_gopay_integration import live_snapshot, WORKSPACE, EMAIL


class GoPayApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.engine = create_async_engine('sqlite+aiosqlite:///' + str(Path(self.temp.name) / 'api.db'))
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        app = FastAPI()
        app.add_middleware(SessionMiddleware, secret_key='test-session-only')
        app.include_router(routes.router)

        async def database():
            async with sessions() as db:
                yield db

        async def authenticate(request: Request):
            if request.headers.get('X-API-Key') != 'fixture-api-key':
                raise HTTPException(401, 'unauthorized')
            return {'is_admin': True}

        async def reader(*_args):
            return live_snapshot()

        app.dependency_overrides[get_db] = database
        app.dependency_overrides[require_admin] = authenticate
        self.service = GoPayIntegrationService(reader=reader)
        self.service.chatgpt.refresh_access_token_with_session_token = AsyncMock(return_value={
            'success': True, 'access_token': 'new-private-access-token-fixture', 'session_token': 'new-private-session-token-fixture'})
        self.service_patch = patch.object(routes, 'gopay_service', self.service)
        self.service_patch.start()
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://fixture')

    async def asyncTearDown(self):
        await self.client.aclose()
        self.service_patch.stop()
        await self.engine.dispose()
        self.temp.cleanup()

    def payload(self):
        return {'request_id': str(uuid4()), 'source_instance': 'gopay-40', 'source_group_id': 1046,
                'email': EMAIL, 'account_id': WORKSPACE, 'access_token': 'private-test-token-not-in-errors'}

    async def test_auth_is_required_for_status_import_and_lookup(self):
        root = '/admin/integrations/gopay'
        self.assertEqual((await self.client.get(root + '/status')).status_code, 401)
        self.assertEqual((await self.client.post(root + '/import', json=self.payload())).status_code, 401)
        self.assertEqual((await self.client.get(root + '/requests/' + str(uuid4()))).status_code, 401)

    async def test_http_import_and_receipt_share_contract_and_never_return_token(self):
        payload = self.payload()
        headers = {'X-API-Key': 'fixture-api-key'}
        response = await self.client.post('/admin/integrations/gopay/import', headers=headers, json=payload)
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()['data']
        self.assertEqual(data['requestId'], payload['request_id'])
        self.assertEqual(data['sourceGroupId'], 1046)
        self.assertEqual(data['generatedCount'], 1)
        self.assertNotIn(payload['access_token'], response.text)
        self.assertEqual(response.headers['cache-control'], 'private, no-store')
        lookup = await self.client.get('/admin/integrations/gopay/requests/' + payload['request_id'], headers=headers)
        self.assertEqual(lookup.json()['data']['codes'], data['codes'])

    async def test_validation_errors_do_not_echo_even_invalid_secret_inputs(self):
        for changes in ({'access_token': 'secret-short'}, {'source_group_id': True}, {'account_id': 'invalid'}, {'unexpected': 'private-secret'}):
            payload = {**self.payload(), **changes}
            response = await self.client.post('/admin/integrations/gopay/import', headers={'X-API-Key': 'fixture-api-key'}, json=payload)
            self.assertEqual(response.status_code, 422)
            self.assertEqual(response.json()['code'], 'INVALID_INPUT')
            self.assertNotIn('private', response.text)
            self.assertNotIn('secret-short', response.text)

    async def test_missing_receipt_is_explicit_404(self):
        response = await self.client.get('/admin/integrations/gopay/requests/' + str(uuid4()), headers={'X-API-Key': 'fixture-api-key'})
        self.assertEqual(response.status_code, 404)

    async def test_import_supports_deployed_python_310_asyncio_surface(self):
        # The deployed Docker image is Python 3.10: asyncio.timeout is 3.11+.
        with patch.object(asyncio, 'timeout', None, create=True):
            response = await self.client.post('/admin/integrations/gopay/import',
                headers={'X-API-Key': 'fixture-api-key'}, json=self.payload())
        self.assertEqual(response.status_code, 200, response.text)

    async def test_session_import_and_refresh_only_endpoint_are_authenticated_and_private(self):
        payload = {**self.payload(), 'session_token': 'private-session-token-fixture'}
        headers = {'X-API-Key': 'fixture-api-key'}
        imported = await self.client.post('/admin/integrations/gopay/import', headers=headers, json=payload)
        self.assertEqual(imported.status_code, 200, imported.text)
        self.assertTrue(imported.json()['data']['sessionRefreshConfigured'])
        update = {key: value for key, value in payload.items() if key not in ('request_id', 'access_token')}
        route = '/admin/integrations/gopay/refresh-credentials'
        self.assertEqual((await self.client.post(route, json=update)).status_code, 401)
        response = await self.client.post(route, headers=headers, json=update)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers['cache-control'], 'private, no-store')
        self.assertTrue(response.json()['data']['sessionRefreshConfigured'])
        self.assertNotIn('private', response.text)
        self.assertNotIn('access_token', response.text)

    async def test_refresh_only_rejects_foreign_source_and_never_echoes_malformed_session(self):
        payload = self.payload()
        headers = {'X-API-Key': 'fixture-api-key'}
        self.assertEqual((await self.client.post('/admin/integrations/gopay/import', headers=headers, json=payload)).status_code, 200)
        update = {key: value for key, value in payload.items() if key not in ('request_id', 'access_token')}
        update['session_token'] = 'private-session-token-fixture'
        route = '/admin/integrations/gopay/refresh-credentials'
        wrong = await self.client.post(route, headers=headers, json={**update, 'source_group_id': 99999})
        self.assertEqual(wrong.status_code, 409)
        self.service.chatgpt.refresh_access_token_with_session_token.assert_not_awaited()
        invalid = await self.client.post(route, headers=headers, json={**update, 'session_token': 'private-session\r\nInjected: yes'})
        self.assertEqual(invalid.status_code, 400)
        self.assertNotIn('private-session', invalid.text)
        self.service.chatgpt.refresh_access_token_with_session_token.assert_not_awaited()


if __name__ == '__main__':
    unittest.main()
