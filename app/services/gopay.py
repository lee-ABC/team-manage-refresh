"""Strict standard-seat inventory and idempotent GoPay imports.

Import performs upstream GETs only. AT, Team identity, issued codes and the
request receipt are committed in one local transaction; no real invitation is
sent by the import endpoint.
"""
import hashlib
import json
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from sqlalchemy import select, func, or_, text
from app.config import settings
from app.models import Team, TeamAccount, RedemptionCode, GoPayImportReceipt, GoPayRedemptionAttempt
from app.services.chatgpt import ChatGPTService
from app.services.encryption import encryption_service
from app.services.redemption import RedemptionService
from app.utils.time_utils import get_now


class IntegrationError(Exception):
    def __init__(self, code, message, status=409):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


def address(value):
    return str(value or "").strip().lower()


def utc_iso(value):
    if value.tzinfo is None:
        value = value.replace(tzinfo=ZoneInfo(settings.timezone))
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def local_expiry(value):
    try:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            result = datetime.fromtimestamp(value / 1000 if value > 1e12 else value, timezone.utc)
        else:
            result = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            if result.tzinfo is None:
                raise ValueError()
        return result.astimezone(ZoneInfo(settings.timezone)).replace(tzinfo=None)
    except (ValueError, TypeError, OverflowError, OSError):
        raise IntegrationError("EXPIRY_UNCONFIRMED", "无法核验母号真实到期时间") from None


def active_codes(team_id, workspace_id, now=None):
    return select(RedemptionCode).where(
        RedemptionCode.bound_team_id == team_id,
        RedemptionCode.bound_workspace_id == workspace_id,
        RedemptionCode.status == "unused",
        RedemptionCode.expires_at > (now or get_now()),
    )


def standard_snapshot(subscription, members, invites, email):
    if subscription.get("is_active") is not True or subscription.get("plan_type") not in ("team", "business"):
        raise IntegrationError("SUBSCRIPTION_UNAVAILABLE", "母号没有已核验的有效Team订阅")
    expiry = local_expiry(subscription.get("active_until"))
    if expiry <= get_now():
        raise IntegrationError("SUBSCRIPTION_EXPIRED", "母号已到期，不生成兑换码")
    seats = [row for row in subscription.get("seat_capacity", []) if row.get("type") == "default"]
    if len(seats) != 1 or any(type(seats[0].get(key)) is not int or seats[0][key] < 0 for key in ("paid", "available", "held")):
        raise IntegrationError("CAPACITY_UNCONFIRMED", "标准席位数量未确认")
    seat = seats[0]
    if seat["paid"] < 1 or seat["available"] + seat["held"] > seat["paid"]:
        raise IntegrationError("CAPACITY_UNCONFIRMED", "标准席位数据不一致")
    owners = [row for row in members if address(row.get("email")) == email and row.get("role") == "account-owner" and not row.get("deactivated_time")]
    if len(owners) != 1:
        raise IntegrationError("OWNER_UNCONFIRMED", "AT对应邮箱不是目标空间的唯一已核验所有者")
    joined = {address(row.get("email")) for row in members if not row.get("deactivated_time")}
    standard_members = []
    for row in members:
        if row.get("deactivated_time"):
            continue
        if row.get("seat_type") not in ("default", "prolite") or not address(row.get("email")):
            raise IntegrationError("MEMBERS_UNCONFIRMED", "成员席位类型或身份不完整")
        if row["seat_type"] == "default":
            standard_members.append(row)
    pending = []
    all_invited = set()
    seen = set()
    for row in invites:
        mail = address(row.get("email_address") or row.get("email"))
        state = str(row.get("status") or "").strip().lower()
        if state and state not in ("2", "pending", "invited", "sent", "open", "active"):
            continue
        if not mail or mail in joined:
            continue
        all_invited.add(mail)
        if row.get("seat_type") not in ("default", "prolite"):
            raise IntegrationError("INVITES_UNCONFIRMED", "待邀请记录缺少明确席位类型")
        if row["seat_type"] == "default" and mail not in seen:
            seen.add(mail)
            pending.append(row)
    visible = len(standard_members) + len(pending)
    if len(standard_members) + seat["held"] > seat["paid"]:
        raise IntegrationError("CAPACITY_UNCONFIRMED", "实时标准成员和席位占用不一致")
    occupied = min(seat["paid"], max(seat["paid"] - seat["available"], visible + seat["held"]))
    return {"paid": seat["paid"], "available": seat["paid"] - occupied, "occupied": occupied,
            "plan_type": subscription["plan_type"],
            "held": seat["held"], "expires_at": expiry, "members": standard_members, "invites": pending,
            "all_member_emails": joined,
            "all_invite_emails": all_invited,
            "visible_emails": {address(row.get("email")) for row in standard_members} | seen}


async def begin_write(db):
    if db.in_transaction():
        await db.rollback()
    if db.bind.dialect.name == "sqlite":
        await db.execute(text("BEGIN IMMEDIATE"))
    else:
        await db.begin()


class GoPayIntegrationService:
    def __init__(self, chatgpt=None, reader=None):
        self.chatgpt = chatgpt or ChatGPTService()
        self.reader = reader or self.read_snapshot

    async def _get(self, token, workspace, path, db, email):
        result = await self.chatgpt._make_request("GET", self.chatgpt.BASE_URL + path,
            {"Authorization": "Bearer " + token, "chatgpt-account-id": workspace}, db_session=db, identifier=email, max_attempts=1)
        if result.get("success") is not True or not isinstance(result.get("data"), dict):
            raise IntegrationError("UPSTREAM_UNCONFIRMED", "上游读取未确认，请核对母号AT后重试", 502)
        return result["data"]

    async def _collection(self, token, workspace, name, db, email):
        items, ids, total = [], set(), None
        extra = "&include_pending=true&include_requests=false&query=" if name == "invites" else ""
        for offset in range(0, 10000, 100):
            data = await self._get(token, workspace, f"/accounts/{workspace}/{name}?offset={offset}&limit=100{extra}", db, email)
            reported, rows = data.get("total"), data.get("items")
            if type(reported) is not int or reported < 0 or not isinstance(rows, list) or total is not None and total != reported:
                raise IntegrationError("LIST_INCOMPLETE", "成员或待邀请列表不完整，不生成兑换码")
            total = reported
            for row in rows:
                identity = row.get("id") if isinstance(row, dict) else None
                if not isinstance(identity, str) or not identity or identity in ids:
                    raise IntegrationError("LIST_INCOMPLETE", "成员或邀请身份缺失/重复")
                ids.add(identity)
                items.append(row)
            if len(items) == total:
                return items
            if not rows or len(items) > total:
                break
        raise IntegrationError("LIST_INCOMPLETE", "成员或待邀请列表未完整读回")

    async def read_snapshot(self, token, email, workspace, db):
        me = await self._get(token, workspace, "/me", db, email)
        if address(me.get("email")) != email or not me.get("id"):
            raise IntegrationError("IDENTITY_MISMATCH", "母号AT与所选邮箱不一致")
        members = await self._collection(token, workspace, "users", db, email)
        invites = await self._collection(token, workspace, "invites", db, email)
        subscription = await self._get(token, workspace, f"/subscriptions?account_id={workspace}", db, email)
        for key in ("account_id", "workspace_id"):
            if subscription.get(key) and subscription[key] != workspace:
                raise IntegrationError("WORKSPACE_MISMATCH", "订阅返回了其他工作空间")
        return standard_snapshot(subscription, members, invites, email)

    async def unresolved_count(self, team_id, workspace_id, snapshot, db):
        emails = (await db.execute(select(GoPayRedemptionAttempt.email).where(
            GoPayRedemptionAttempt.team_id == team_id, GoPayRedemptionAttempt.workspace_id == workspace_id,
            GoPayRedemptionAttempt.state.in_(("submitted", "unknown", "accepted"))
        ))).scalars().all()
        return len({address(value) for value in emails} - snapshot["visible_emails"])

    async def apply_snapshot(self, team, snapshot, db):
        # Production sessions disable autoflush. A rejected/confirmed attempt
        # must reach this transaction before its remaining reservations are read.
        await db.flush()
        unresolved = await self.unresolved_count(team.id, team.account_id, snapshot, db) if team.id else 0
        team.max_members = snapshot["paid"]
        team.current_members = min(snapshot["paid"], snapshot["occupied"] + unresolved)
        team.expires_at = snapshot["expires_at"]
        team.status = "full" if team.current_members >= team.max_members else "active"
        team.last_sync = get_now()
        team.error_count = 0

    async def receipt_result(self, receipt, db):
        team = await db.get(Team, receipt.team_id)
        if not team or team.account_id != receipt.workspace_id or address(team.email) != receipt.email or team.managed_seat_type != "default" or team.pool_type != "normal":
            raise IntegrationError("TEAM_CHANGED", "原母号空间已变化，不能返回其他母号的兑换码")
        codes = []
        if team.expires_at and team.expires_at > get_now() and team.status in ("active", "full"):
            codes = list((await db.execute(active_codes(team.id, team.account_id).order_by(RedemptionCode.id))).scalars())
        return {"requestId": receipt.request_id, "sourceGroupId": receipt.source_group_id,
                "teamId": team.id, "email": receipt.email, "workspaceId": receipt.workspace_id,
                "standardPaid": receipt.standard_paid, "standardAvailable": receipt.standard_available,
                "generatedCount": receipt.generated_count, "unusedCount": len(codes),
                "codes": [row.code for row in codes], "expiresAt": utc_iso(receipt.expires_at),
                "sessionRefreshConfigured": bool(team.session_token_encrypted)}

    async def lookup(self, request_id, db):
        receipt = await db.get(GoPayImportReceipt, request_id)
        return await self.receipt_result(receipt, db) if receipt else None

    async def import_mother(self, payload, db):
        email, workspace, request_id = address(payload["email"]), str(payload["account_id"]), str(payload["request_id"])
        identity = {key: str(payload[key]) for key in ("source_instance", "source_group_id", "account_id")}
        identity.update(email=email, token_digest=hashlib.sha256(payload["access_token"].encode()).hexdigest())
        if payload.get("session_token"):
            identity["session_digest"] = hashlib.sha256(payload["session_token"].encode()).hexdigest()
        digest = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
        existing = await db.get(GoPayImportReceipt, request_id)
        if existing:
            if existing.identity_digest != digest:
                raise IntegrationError("REQUEST_CONFLICT", "原请求标识已经用于不同母号或AT")
            return await self.receipt_result(existing, db)
        initial = (await db.execute(select(Team).where(Team.account_id == workspace, Team.pool_type == "normal"))).scalars().all()
        if len(initial) > 1:
            raise IntegrationError("DUPLICATE_WORKSPACE", "Manager存在重复工作空间，请先核对")
        before = None if not initial else (initial[0].id, initial[0].email, initial[0].access_token_encrypted,
            initial[0].current_members, initial[0].max_members, initial[0].status, initial[0].last_sync, initial[0].session_token_encrypted)
        await db.rollback()
        access_token, session_token = payload["access_token"], None
        if payload.get("session_token"):
            from app.services.gopay_tokens import verified_session
            access_token, session_token, snapshot = await verified_session(self, payload["session_token"], email, workspace, db)
        else:
            snapshot = await self.reader(access_token, email, workspace, db)
        await begin_write(db)
        try:
            previous = await db.get(GoPayImportReceipt, request_id, populate_existing=True)
            if previous:
                if previous.identity_digest != digest:
                    raise IntegrationError("REQUEST_CONFLICT", "原请求标识已被其他输入使用")
                result = await self.receipt_result(previous, db)
                await db.rollback()
                return result
            rows = (await db.execute(select(Team).where(Team.account_id == workspace, Team.pool_type == "normal").execution_options(populate_existing=True))).scalars().all()
            if len(rows) > 1:
                raise IntegrationError("DUPLICATE_WORKSPACE", "Manager存在重复工作空间")
            team = rows[0] if rows else None
            if before and (not team or (team.id, team.email, team.access_token_encrypted, team.current_members,
                    team.max_members, team.status, team.last_sync, team.session_token_encrypted) != before):
                raise IntegrationError("TEAM_CHANGED", "核验期间母号记录发生变化，请重新执行")
            if team is None:
                team = Team(email=email, account_id=workspace, team_name=email,
                    plan_type=snapshot["plan_type"], subscription_plan=snapshot["plan_type"], pool_type="normal",
                    access_token_encrypted=encryption_service.encrypt_token(payload["access_token"]))
                db.add(team)
                await db.flush()
                db.add(TeamAccount(team_id=team.id, account_id=workspace, account_name=team.team_name, is_primary=True))
            elif address(team.email) != email:
                # Never let an old mother's refresh/session token replace the new owner's AT.
                team.refresh_token_encrypted = team.session_token_encrypted = team.id_token_encrypted = team.client_id = None
                team.last_token_refresh_at = None
            team.email = email
            team.access_token_encrypted = encryption_service.encrypt_token(access_token)
            if session_token:
                team.session_token_encrypted = encryption_service.encrypt_token(session_token)
                team.last_token_refresh_at = get_now()
            team.account_role = "account-owner"
            team.managed_seat_type = "default"
            team.encryption_key_id = "default"
            await self.apply_snapshot(team, snapshot, db)
            unused = list((await db.execute(active_codes(team.id, team.account_id))).scalars())
            for code in unused:
                if code.expires_at > team.expires_at:
                    code.expires_at = team.expires_at
            available = max(0, team.max_members - team.current_members)
            count = max(0, available - len(unused))
            if count > 1000 or len(unused) + count > 1000:
                raise IntegrationError("CAPACITY_LIMIT", "单母号未使用兑换码最多1000个")
            receipt = GoPayImportReceipt(request_id=request_id, identity_digest=digest,
                source_instance=payload["source_instance"], source_group_id=payload["source_group_id"], email=email,
                workspace_id=workspace, team_id=team.id, standard_paid=team.max_members,
                standard_available=available, generated_count=count, expires_at=team.expires_at)
            db.add(receipt)
            await db.flush()
            generator = RedemptionService()
            for _ in range(count):
                for attempt in range(10):
                    code = generator._generate_random_code()
                    if not (await db.execute(select(RedemptionCode.id).where(RedemptionCode.code == code))).first():
                        break
                else:
                    raise IntegrationError("CODE_COLLISION", "兑换码唯一性未确认，本次未发码")
                db.add(RedemptionCode(code=code, status="unused", expires_at=team.expires_at,
                    bound_team_id=team.id, bound_workspace_id=workspace, issued_by_request_id=request_id, pool_type="normal", has_warranty=False))
                await db.flush()
            await db.commit()
            return await self.receipt_result(receipt, db)
        except Exception:
            await db.rollback()
            raise

    async def _refresh_managed_snapshot(self, team, db):
        from app.services.redeem_flow import _team_lock_manager
        from app.services.gopay_redemption import reconcile_visible
        team_id = team.id
        # Share the redemption lock: a refresh must not settle a still-running
        # POST before its actual rejection/unknown result has been recorded.
        async with _team_lock_manager.acquire(team_id):
            try:
                current = await db.get(Team, team_id, populate_existing=True)
                if not current or current.managed_seat_type != "default" or current.pool_type != "normal":
                    raise IntegrationError("SOURCE_CHANGED", "母号已变化，未写回旧空间状态")
                original = (current.email, current.account_id, current.access_token_encrypted)
                token = encryption_service.decrypt_token(current.access_token_encrypted)
                await db.rollback()
                snapshot = await self.reader(token, address(original[0]), original[1], db)
                await begin_write(db)
                current = await db.get(Team, team_id, populate_existing=True)
                if not current or (current.email, current.account_id, current.access_token_encrypted) != original or current.managed_seat_type != "default" or current.pool_type != "normal":
                    raise IntegrationError("SOURCE_CHANGED", "核验期间母号发生变化，未写回旧空间状态")
                await reconcile_visible(current, snapshot, db)
                await self.apply_snapshot(current, snapshot, db)
                await db.commit()
                return snapshot
            except BaseException:
                await db.rollback()
                raise

    async def sync_managed_team(self, team, db):
        snapshot = await self._refresh_managed_snapshot(team, db)
        return {"success": True, "message": "标准席位已核验", "member_emails": sorted(snapshot["all_member_emails"] | snapshot["all_invite_emails"]),
                "error": None}

    async def managed_members(self, team, db):
        snapshot = await self._refresh_managed_snapshot(team, db)
        rows = [{"user_id": item.get("id"), "email": address(item.get("email")), "name": item.get("name"),
            "role": item.get("role"), "added_at": item.get("created_time"), "status": "joined"} for item in snapshot["members"]]
        rows.extend({"user_id": None, "email": address(item.get("email_address") or item.get("email")), "name": None,
            "role": item.get("role"), "added_at": item.get("created_time"), "status": "invited"} for item in snapshot["invites"])
        return {"success": True, "members": rows, "total": len(rows), "error": None}


gopay_service = GoPayIntegrationService()
