"""Refresh managed mothers with their existing browser session, without login."""
from sqlalchemy import select
from app.models import Team, GoPayImportReceipt
from app.services.encryption import encryption_service
from app.services.gopay import IntegrationError, address, begin_write, utc_iso
from app.services.session_tokens import normalize_session_token
from app.utils.jwt_parser import JWTParser
from app.utils.time_utils import get_now


async def verified_session(service, token, email, workspace, db):
    try:
        token = normalize_session_token(token)
    except ValueError:
        raise IntegrationError("INVALID_SESSION", "母号会话刷新凭据格式无效", 400) from None
    result = await service.chatgpt.refresh_access_token_with_session_token(
        token, db, account_id=workspace, identifier=email)
    access_token = result.get("access_token")
    if not result.get("success") or not isinstance(access_token, str) or not 16 <= len(access_token) <= 65536 or "\r" in access_token or "\n" in access_token:
        raise IntegrationError("SESSION_REFRESH_FAILED", "会话未能更新AT，请更新母号登录状态后重新同步会话凭据", 502)
    # This verifies the returned token's /me identity, exact workspace owner,
    # subscription, and full standard-seat view; it does not mutate membership.
    snapshot = await service.reader(access_token, email, workspace, db)
    try:
        session_token = normalize_session_token(result.get("session_token") or token)
    except ValueError:
        raise IntegrationError("SESSION_REFRESH_FAILED", "更新后的会话凭据未确认，保留原登录态", 502) from None
    return access_token, session_token, snapshot


async def refresh_managed_session(team_id, db, service, *, session_token=None,
                                  expected_email=None, expected_workspace=None, source_group_id=None):
    from app.services.redeem_flow import _team_lock_manager
    async with _team_lock_manager.acquire(team_id):
        try:
            team = await db.get(Team, team_id, populate_existing=True)
            if not team or team.managed_seat_type != "default" or team.pool_type != "normal" or team.status == "banned" or not team.expires_at or team.expires_at <= get_now():
                raise IntegrationError("TEAM_UNAVAILABLE", "母号已到期或当前不可更新会话")
            email, workspace = address(team.email), team.account_id
            if expected_email is not None and expected_email != email or expected_workspace is not None and expected_workspace != workspace:
                raise IntegrationError("SOURCE_CHANGED", "母号邮箱或工作空间已变化")
            if source_group_id is not None:
                receipt = await db.scalar(select(GoPayImportReceipt.request_id).where(
                    GoPayImportReceipt.source_instance == "gopay-40", GoPayImportReceipt.source_group_id == source_group_id,
                    GoPayImportReceipt.team_id == team_id, GoPayImportReceipt.workspace_id == workspace,
                    GoPayImportReceipt.email == email).limit(1))
                if not receipt:
                    raise IntegrationError("SOURCE_CHANGED", "未找到此GoPay母号的原导入关联")
            original = (team.email, team.account_id, team.access_token_encrypted, team.session_token_encrypted)
            token = session_token if session_token is not None else (
                encryption_service.decrypt_token(team.session_token_encrypted) if team.session_token_encrypted else None)
            access_token, renewed_session, _snapshot = await verified_session(service, token, email, workspace, db)
            await begin_write(db)
            team = await db.get(Team, team_id, populate_existing=True)
            if not team or (team.email, team.account_id, team.access_token_encrypted, team.session_token_encrypted) != original or team.managed_seat_type != "default" or team.pool_type != "normal" or team.status == "banned" or not team.expires_at or team.expires_at <= get_now():
                raise IntegrationError("SOURCE_CHANGED", "刷新期间母号或登录态已变化，未覆盖新来源")
            if source_group_id is not None and not await db.scalar(select(GoPayImportReceipt.request_id).where(
                    GoPayImportReceipt.source_instance == "gopay-40", GoPayImportReceipt.source_group_id == source_group_id,
                    GoPayImportReceipt.team_id == team_id, GoPayImportReceipt.workspace_id == workspace,
                    GoPayImportReceipt.email == email).limit(1)):
                raise IntegrationError("SOURCE_CHANGED", "刷新期间GoPay导入关联已变化")
            team.access_token_encrypted = encryption_service.encrypt_token(access_token)
            team.session_token_encrypted = encryption_service.encrypt_token(renewed_session)
            team.last_token_refresh_at = get_now()
            team.error_count = 0
            team.status = "full" if team.current_members >= team.max_members else "active"
            await db.commit()
            try:
                expires_at = JWTParser().get_expiration_time(access_token)
            except Exception:
                expires_at = None
            return {"teamId": team_id, "email": email, "workspaceId": workspace,
                    "sessionRefreshConfigured": True,
                    "accessTokenExpiresAt": utc_iso(expires_at) if expires_at else None}
        except BaseException:
            await db.rollback()
            raise
