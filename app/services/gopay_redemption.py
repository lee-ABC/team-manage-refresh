"""Redemption for bound standard-seat codes, preserving uncertain writes."""
import json
from uuid import uuid4
from sqlalchemy import select, and_, or_
from app.models import Team, RedemptionCode, RedemptionRecord, TeamEmailMapping, GoPayRedemptionAttempt
from app.services.encryption import encryption_service
from app.services.gopay import gopay_service, IntegrationError, address, begin_write, utc_iso
from app.utils.time_utils import get_now


def allows_managed_standard_code(code):
    """Normal one-use non-warranty codes may consume actual standard capacity."""
    value = code.get if isinstance(code, dict) else lambda key, default=None: getattr(code, key, default)
    return ((value("pool_type", "normal") or "normal") == "normal" and not value("has_warranty", False)
            and not value("reusable_by_seat", False) and not value("virtual_welfare_code", False))


def redemption_team_mode_condition(pool_type, warranty_required, include_managed=False):
    legacy = Team.managed_seat_type.is_(None)
    if not include_managed or pool_type != "normal" or warranty_required is not False:
        return legacy
    return or_(legacy, and_(Team.managed_seat_type == "default", Team.expires_at > get_now()))


def can_bind_manual_code(code):
    return bool(code and allows_managed_standard_code(code) and code.issued_by_request_id is None
        and code.bound_team_id is None and code.bound_workspace_id is None and code.status == "unused"
        and code.used_at is None and code.used_by_email is None and code.used_team_id is None
        and (code.expires_at is None or code.expires_at > get_now()))


def manual_team_available(team):
    return bool(team and team.managed_seat_type == "default" and team.pool_type == "normal"
        and not team.warranty_seat_enabled and team.status in ("active", "full")
        and team.expires_at and team.expires_at > get_now())


async def get_bound_code(code, db):
    return (await db.execute(select(RedemptionCode).where(
        RedemptionCode.code == code, RedemptionCode.bound_team_id.is_not(None)
    ))).scalar_one_or_none()


async def verify_bound_code(code, db):
    team = await db.get(Team, code.bound_team_id)
    reason = None
    if code.status != "unused":
        reason = "邀请结果待核对，请联系管理员核对原邮箱" if code.status == "redeeming" else "兑换码已使用或停用"
    elif (code.expires_at is not None and code.expires_at <= get_now()) or (code.issued_by_request_id is not None and code.expires_at is None):
        reason = "兑换码已过期"
    elif not team or team.account_id != code.bound_workspace_id or team.managed_seat_type != "default" or team.pool_type != "normal":
        reason = "兑换码绑定的母号不可用"
    elif not team.expires_at or team.expires_at <= get_now() or team.status not in ("active", "full"):
        reason = "兑换码绑定的母号已到期或暂不可用"
    elif team.current_members >= team.max_members:
        reason = "绑定母号当前没有可用标准席位"
    teams = [] if reason else [{"id": team.id, "team_name": team.team_name or "Team",
        "current_members": team.current_members, "max_members": team.max_members,
        "expires_at": utc_iso(team.expires_at), "subscription_plan": team.subscription_plan}]
    return {"success": True, "valid": reason is None, "reason": reason or "兑换码有效，仅可加入绑定母号的标准席位", "teams": teams, "error": None}


def success(team):
    return {"success": True, "message": "兑换成功，标准席位邀请已发送，请查收邮箱并接受邀请。",
            "team_info": {"id": team.id, "team_name": team.team_name, "email": team.email,
                          "expires_at": utc_iso(team.expires_at)}}


async def finish_visible(team, attempt, snapshot, db):
    if attempt.email not in snapshot["visible_emails"]:
        return False
    joined = any(address(row.get("email")) == attempt.email for row in snapshot["members"])
    return await finish_invitation(team, attempt, db, observed=True, joined=joined)


async def finish_invitation(team, attempt, db, *, observed=False, joined=False):
    """Finalize the original receipt atomically; callers own the write transaction.

    An HTTP 200 is the configured success contract. Until a later GET observes
    the email, the accepted receipt still reserves its standard seat.
    """
    code = (await db.execute(select(RedemptionCode).where(RedemptionCode.code == attempt.code))).scalar_one_or_none()
    if not code or code.bound_team_id != team.id or code.bound_workspace_id != team.account_id or attempt.team_id != team.id or attempt.workspace_id != team.account_id or attempt.state not in ("submitted", "unknown", "accepted"):
        return False
    if attempt.state == "accepted":
        if not observed or code.status != "used" or code.used_by_email != attempt.email or code.used_team_id != team.id:
            return False
    elif code.status != "redeeming":
        return False
    else:
        code.status, code.used_by_email, code.used_team_id, code.used_at = "used", attempt.email, team.id, get_now()
    attempt.state, attempt.updated_at = "invited" if observed else "accepted", get_now()
    previous = (await db.execute(select(RedemptionRecord.id).where(RedemptionRecord.code == code.code,
        RedemptionRecord.email == attempt.email, RedemptionRecord.team_id == team.id))).first()
    if not previous:
        db.add(RedemptionRecord(email=attempt.email, code=code.code, team_id=team.id,
            account_id=team.account_id, is_warranty_redemption=False))
    mapping = (await db.execute(select(TeamEmailMapping).where(TeamEmailMapping.team_id == team.id,
        TeamEmailMapping.email == attempt.email))).scalar_one_or_none()
    if not mapping:
        mapping = TeamEmailMapping(team_id=team.id, email=attempt.email, source="redeem", is_admin_invited=False)
        db.add(mapping)
    mapping.status, mapping.last_seen_at, mapping.missing_sync_count = "joined" if joined else "invited", get_now(), 0
    return True


async def reconcile_visible(team, snapshot, db):
    rows = (await db.execute(select(GoPayRedemptionAttempt).where(GoPayRedemptionAttempt.team_id == team.id,
        GoPayRedemptionAttempt.workspace_id == team.account_id,
        GoPayRedemptionAttempt.state.in_(("submitted", "unknown", "accepted"))))).scalars().all()
    for row in rows:
        await finish_visible(team, row, snapshot, db)


async def redeem_bound_code(email, code_text, requested_team_id, db, service=None, *, bind_unbound=False):
    service = service or gopay_service
    from app.services.redeem_flow import _team_lock_manager
    row = await db.scalar(select(RedemptionCode).where(RedemptionCode.code == code_text)) if bind_unbound else await get_bound_code(code_text, db)
    if not row:
        return {"success": False, "error": "兑换码绑定信息不存在"}
    if row.bound_team_id is None and (not bind_unbound or not requested_team_id or not can_bind_manual_code(row)):
        return {"success": False, "error": "当前兑换码不可用于母号标准席位"}
    team_id, code_id = row.bound_team_id or requested_team_id, row.id
    if requested_team_id is not None and requested_team_id != team_id:
        return {"success": False, "error": "此兑换码只能加入其绑定的母号"}
    email = address(email)
    if not email or "@" not in email:
        return {"success": False, "error": "邮箱无效"}
    async with _team_lock_manager.acquire(team_id):
        try:
            team = await db.get(Team, team_id, populate_existing=True)
            if not team or team.managed_seat_type != "default" or team.pool_type != "normal":
                raise IntegrationError("TEAM_UNAVAILABLE", "绑定母号已变化或不可用")
            code = await db.get(RedemptionCode, code_id, populate_existing=True)
            unbound = bool(bind_unbound and can_bind_manual_code(code))
            if unbound and not manual_team_available(team):
                raise IntegrationError("TEAM_UNAVAILABLE", "当前母号不接受普通非质保码或已到期")
            attempt = await db.get(GoPayRedemptionAttempt, code_text, populate_existing=True)
            if attempt and attempt.state in ("accepted", "invited"):
                if not code or code.bound_team_id != team_id or code.bound_workspace_id != team.account_id or attempt.team_id != team_id or attempt.workspace_id != team.account_id or attempt.email != email or code.status != "used" or code.used_by_email != email or code.used_team_id != team_id:
                    raise IntegrationError("CODE_CHANGED", "原兑换码使用记录已变化，请核对后继续")
                result = success(team)
                await db.rollback()
                return result
            original = (team.email, team.account_id, team.access_token_encrypted)
            token = encryption_service.decrypt_token(team.access_token_encrypted)
            snapshot = await service.reader(token, address(team.email), team.account_id, db)
            await begin_write(db)
            team = await db.get(Team, team_id, populate_existing=True)
            code = await db.get(RedemptionCode, code_id, populate_existing=True)
            unbound = bool(bind_unbound and can_bind_manual_code(code))
            binding_matches = bool(code and team and (unbound or (code.bound_team_id == team_id and code.bound_workspace_id == team.account_id)))
            if not team or (team.email, team.account_id, team.access_token_encrypted) != original or team.managed_seat_type != "default" or team.pool_type != "normal" or not binding_matches or (unbound and not manual_team_available(team)):
                raise IntegrationError("SOURCE_CHANGED", "核验期间母号或兑换码发生变化")
            attempt = await db.get(GoPayRedemptionAttempt, code_text, populate_existing=True)
            # Only a definite rejection releases a manual code for another Team.
            # Submitted/unknown receipts always keep their original target.
            may_retarget = unbound and attempt and attempt.state == "rejected"
            if attempt and not may_retarget and (attempt.team_id != team_id or attempt.workspace_id != team.account_id):
                raise IntegrationError("SOURCE_CHANGED", "原邀请断点属于其他空间，未重复发送")
            if attempt and attempt.state in ("submitted", "unknown", "accepted", "invited"):
                if attempt.email != email:
                    raise IntegrationError("CODE_IN_USE", "此兑换码已有其他邮箱的邀请记录")
                if attempt.state in ("accepted", "invited"):
                    if code.status != "used" or code.used_by_email != email or code.used_team_id != team_id:
                        raise IntegrationError("CODE_CHANGED", "原兑换码使用记录已变化，请核对后继续")
                    result = success(team)
                    await db.rollback()
                    return result
                confirmed = await finish_visible(team, attempt, snapshot, db)
                await service.apply_snapshot(team, snapshot, db)
                await db.commit()
                return success(team) if confirmed else {"success": False, "error": "原邀请结果仍待核对，未重复发送邀请"}
            if code.status != "unused" or (code.expires_at is not None and code.expires_at <= get_now()) or (code.issued_by_request_id is not None and code.expires_at is None):
                raise IntegrationError("CODE_UNAVAILABLE", "兑换码已使用、停用或过期")
            if email in snapshot["all_member_emails"] or email in snapshot["all_invite_emails"]:
                raise IntegrationError("ALREADY_MEMBER", "该邮箱已在空间或已有待邀请，本次不消耗兑换码")
            unresolved_email = (await db.execute(select(GoPayRedemptionAttempt.code).where(
                GoPayRedemptionAttempt.team_id == team_id,
                GoPayRedemptionAttempt.workspace_id == team.account_id,
                GoPayRedemptionAttempt.email == email,
                GoPayRedemptionAttempt.state.in_(("submitted", "unknown", "accepted")),
                GoPayRedemptionAttempt.code != code_text,
            ))).first()
            if unresolved_email:
                raise IntegrationError("EMAIL_PENDING", "该邮箱已有结果待核对的邀请，请核对原兑换码，不重复发送")
            await service.apply_snapshot(team, snapshot, db)
            if team.current_members >= team.max_members:
                raise IntegrationError("NO_STANDARD_SEAT", "母号当前没有可用标准席位")
            if unbound:
                code.bound_team_id, code.bound_workspace_id = team_id, team.account_id
            history = []
            if attempt:
                history = json.loads(attempt.previous_attempts or "[]")
                history.append({"attemptId": attempt.attempt_id, "email": attempt.email, "state": attempt.state,
                    "httpStatus": attempt.http_status, "teamId": attempt.team_id, "workspaceId": attempt.workspace_id})
                if may_retarget:
                    attempt.team_id, attempt.workspace_id = team_id, team.account_id
            else:
                attempt = GoPayRedemptionAttempt(code=code_text, team_id=team_id, workspace_id=team.account_id)
                db.add(attempt)
            attempt_id = str(uuid4())
            attempt.email, attempt.state, attempt.attempt_id = email, "submitted", attempt_id
            attempt.http_status, attempt.previous_attempts, attempt.updated_at = None, json.dumps(history), get_now()
            code.status = "redeeming"
            team.current_members += 1
            team.status = "full" if team.current_members >= team.max_members else "active"
            workspace, mother_email = team.account_id, team.email
            await db.commit()
            # A single POST only. A lost response is reconciled using GETs on
            # this durable attempt; never re-enter the legacy retry loop.
            try:
                result = await service.chatgpt.send_invite(token, workspace, email, db,
                    identifier=mother_email, seat_type="default", single_attempt=True)
            except Exception:
                result = {"success": False, "status_code": 0}
            http_status = int(result.get("status_code") or 0)
            after = None
            if http_status != 200:
                try:
                    after = await service.reader(token, address(mother_email), workspace, db)
                except Exception:
                    pass
            await begin_write(db)
            team = await db.get(Team, team_id, populate_existing=True)
            attempt = await db.get(GoPayRedemptionAttempt, code_text, populate_existing=True)
            code = await db.get(RedemptionCode, code_id, populate_existing=True)
            if not team or (team.email, team.account_id, team.access_token_encrypted) != original or team.managed_seat_type != "default" or team.pool_type != "normal" or not attempt or attempt.team_id != team_id or attempt.workspace_id != workspace or attempt.attempt_id != attempt_id or attempt.state != "submitted" or not code or code.status != "redeeming" or code.bound_team_id != team_id or code.bound_workspace_id != workspace:
                raise IntegrationError("ATTEMPT_CHANGED", "原邀请断点已变化，未重复发送")
            attempt.http_status = http_status
            confirmed = await finish_invitation(team, attempt, db) if http_status == 200 else bool(
                not 400 <= http_status < 500 and after and await finish_visible(team, attempt, after, db))
            if not confirmed:
                if 400 <= http_status < 500:
                    attempt.state, code.status = "rejected", "unused"
                    if code.issued_by_request_id is None:
                        code.bound_team_id, code.bound_workspace_id = None, None
                else:
                    attempt.state = "unknown"
            if http_status != 200:
                await service.apply_snapshot(team, after or snapshot, db)
            await db.commit()
            if confirmed:
                return success(team)
            if 400 <= http_status < 500:
                return {"success": False, "error": f"上游拒绝标准席位邀请（HTTP {http_status}），兑换码未消耗"}
            return {"success": False, "error": "邀请结果待核对，已保留席位和原请求，不重复邀请"}
        except IntegrationError as error:
            await db.rollback()
            return {"success": False, "error": error.message, "error_code": error.code}
        except Exception:
            await db.rollback()
            return {"success": False, "error": "标准席位兑换结果待核对，请勿重复提交其他邮箱"}
