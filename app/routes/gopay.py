"""Authenticated, machine-to-machine GoPay integration."""
import logging
import asyncio
from typing import Literal, Optional
from uuid import UUID
from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ConfigDict, EmailStr, Field
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from app.models import Team, RedemptionCode, GoPayImportReceipt, GoPayRedemptionAttempt
from app.database import get_db
from app.dependencies.auth import require_admin
from app.services.gopay import gopay_service, IntegrationError

logger = logging.getLogger(__name__)


class PrivateValidationRoute(APIRoute):
    def get_route_handler(self):
        original = super().get_route_handler()

        async def safe(request):
            try:
                return await original(request)
            except RequestValidationError:
                return response({"success": False, "code": "INVALID_INPUT", "error": "母号导入字段无效"}, 422)
        return safe


router = APIRouter(prefix="/admin/integrations/gopay", tags=["gopay"], dependencies=[Depends(require_admin)], route_class=PrivateValidationRoute)


class MotherImport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: UUID
    source_instance: Literal["gopay-40"]
    source_group_id: int = Field(gt=0, strict=True)
    email: EmailStr
    account_id: UUID
    access_token: str = Field(min_length=16, max_length=65536, repr=False)
    session_token: Optional[str] = Field(default=None, min_length=16, max_length=32768, repr=False)


class RefreshCredentials(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_instance: Literal["gopay-40"]
    source_group_id: int = Field(gt=0, strict=True)
    email: EmailStr
    account_id: UUID
    session_token: str = Field(min_length=16, max_length=32768, repr=False)


def response(data, status=200):
    return JSONResponse(status_code=status, content=data, headers={"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer"})


@router.get("/status")
async def integration_status(db: AsyncSession = Depends(get_db)):
    try:
        await db.execute(select(Team.managed_seat_type).limit(1))
        await db.execute(select(RedemptionCode.bound_team_id, RedemptionCode.bound_workspace_id, RedemptionCode.issued_by_request_id).limit(1))
        await db.execute(select(GoPayImportReceipt.request_id).limit(1))
        await db.execute(select(GoPayRedemptionAttempt.code, GoPayRedemptionAttempt.workspace_id).limit(1))
        return response({"success": True, "data": {"version": 1}})
    except Exception:
        return response({"success": False, "code": "SCHEMA_UNREADY", "error": "Manager对接数据结构尚未就绪"}, 503)


@router.post("/import")
async def import_mother(payload: MotherImport, db: AsyncSession = Depends(get_db)):
    try:
        values = payload.model_dump(mode="json")
        if "\r" in values["access_token"] or "\n" in values["access_token"]:
            raise IntegrationError("INVALID_TOKEN", "AT格式无效", 400)
        data = await asyncio.wait_for(gopay_service.import_mother(values, db), timeout=75)
        return response({"success": True, "data": data})
    except IntegrationError as error:
        return response({"success": False, "code": error.code, "error": error.message}, error.status)
    except Exception:
        # Do not serialize upstream exceptions or SQL parameters containing AT.
        logger.error("GoPay import could not be confirmed; reconcile by request ID")
        return response({"success": False, "code": "IMPORT_UNCONFIRMED", "error": "导入结果待核对，请查询原请求回执"}, 503)


@router.get("/requests/{request_id}")
async def import_receipt(request_id: UUID, db: AsyncSession = Depends(get_db)):
    try:
        data = await gopay_service.lookup(str(request_id), db)
        if data is None:
            return response({"success": False, "code": "NOT_FOUND", "error": "原请求尚无已提交回执"}, 404)
        return response({"success": True, "data": data})
    except IntegrationError as error:
        return response({"success": False, "code": error.code, "error": error.message}, error.status)
    except Exception:
        logger.error("GoPay receipt read failed")
        return response({"success": False, "code": "READ_FAILED", "error": "原请求回执暂不可读"}, 503)


@router.post("/refresh-credentials")
async def refresh_credentials(payload: RefreshCredentials, db: AsyncSession = Depends(get_db)):
    from app.services.gopay_tokens import refresh_managed_session
    try:
        email, workspace = str(payload.email).strip().lower(), str(payload.account_id)
        teams = (await db.execute(select(Team.id).where(Team.account_id == workspace,
            Team.pool_type == "normal", Team.managed_seat_type == "default"))).scalars().all()
        if len(teams) != 1:
            raise IntegrationError("TEAM_UNAVAILABLE", "尚未唯一关联此母号，请先导入Manager")
        data = await asyncio.wait_for(refresh_managed_session(teams[0], db, gopay_service,
            session_token=payload.session_token, expected_email=email, expected_workspace=workspace,
            source_group_id=payload.source_group_id), timeout=75)
        return response({"success": True, "data": data})
    except IntegrationError as error:
        return response({"success": False, "code": error.code, "error": error.message}, error.status)
    except Exception:
        return response({"success": False, "code": "SESSION_UNCONFIRMED", "error": "会话更新尚未确认，保留原母号和兑换记录"}, 503)
