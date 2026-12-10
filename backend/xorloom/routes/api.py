"""REST 聚合路由。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from xorloom import auth
from xorloom.cut_registry import list_cuts
from xorloom.heatperf import thermal_service
from xorloom.loom import buffer_lock, feed_service, weave_log
from xorloom.loom import recovery
from xorloom.scrap import box_service, reason_catalog
from xorloom.spindle import formal_book, trace_service, version_gate

router = APIRouter()


def require_user(x_xorloom_token: str | None = Header(default=None, alias=auth.TOKEN_HEADER)):
    user = auth.user_from_token(x_xorloom_token)
    if not user:
        raise HTTPException(status_code=401, detail="未登录")
    return user


class LoginBody(BaseModel):
    username: str
    password: str


@router.post("/api/auth/login")
def login(body: LoginBody) -> dict[str, Any]:
    user = auth.authenticate(body.username, body.password)
    if not user:
        raise HTTPException(status_code=403, detail="账号或口令错误")
    token = auth.issue_token(user.username)
    return {"token": token, "display_name": user.display_name}


@router.get("/api/auth/me")
def me(user=Depends(require_user)) -> dict[str, Any]:
    return {"username": user.username, "display_name": user.display_name}


class FeedBody(BaseModel):
    label: str = Field(min_length=1)
    raw_hex: str = Field(min_length=2)


@router.post("/api/loom/feed")
def loom_feed(body: FeedBody, user=Depends(require_user)) -> dict[str, Any]:
    return feed_service.ingest_hex_label(body.label, body.raw_hex)


@router.get("/api/loom/feeds")
def loom_feeds(user=Depends(require_user)) -> list[dict[str, Any]]:
    return feed_service.list_feeds()


@router.get("/api/spindle/traces")
def traces(user=Depends(require_user)) -> list[dict[str, Any]]:
    return trace_service.list_traces()


@router.get("/api/spindle/traces/{trace_id}")
def trace_one(trace_id: int, user=Depends(require_user)) -> dict[str, Any]:
    row = trace_service.trace_detail(trace_id)
    if not row:
        raise HTTPException(status_code=404, detail="迹不存在")
    return row


class FormalBody(BaseModel):
    trace_id: int
    book_no: str
    version: int = 2


@router.post("/api/spindle/formal/propose")
def formal_propose(body: FormalBody, user=Depends(require_user)) -> dict[str, Any]:
    return formal_book.propose_book(body.trace_id, body.book_no, body.version)


@router.get("/api/spindle/formal")
def formal_list(user=Depends(require_user)) -> list[dict[str, Any]]:
    return formal_book.list_formal_books()


@router.get("/api/scrap/box")
def scrap_list(user=Depends(require_user)) -> list[dict[str, Any]]:
    return box_service.list_scrap()


@router.get("/api/scrap/reasons")
def scrap_reasons(user=Depends(require_user)) -> list[dict[str, Any]]:
    return reason_catalog.merged_reason_table()


@router.get("/api/heat/board")
def heat_board(user=Depends(require_user)) -> list[dict[str, Any]]:
    return thermal_service.board_rows()


@router.get("/api/heat/shift-kit")
def heat_shift_kit(user=Depends(require_user)) -> list[dict[str, Any]]:
    """班次齐套恢复板：齐套绿与日志恢复裁定同源（xorloom-14 乙路径面三）。"""
    return thermal_service.shift_kit_rows()


class HeatSampleBody(BaseModel):
    loom_id: int
    mem_kb: int
    threshold_kb: int = 1024
    chunk_hex: list[str] = Field(default_factory=list)


@router.post("/api/heat/sample")
def heat_sample(body: HeatSampleBody, user=Depends(require_user)) -> dict[str, Any]:
    chunks = [bytes.fromhex(h) for h in body.chunk_hex if h]
    return thermal_service.sample_memory(body.loom_id, body.mem_kb, body.threshold_kb, chunks)


@router.get("/api/versions")
def versions(user=Depends(require_user)) -> list[dict[str, Any]]:
    return version_gate.registered_versions()


@router.get("/api/cuts")
def cuts_catalog(user=Depends(require_user)) -> list[dict[str, Any]]:
    return list_cuts()


class LeaseBody(BaseModel):
    token: str
    loom_id: int
    holder: str


@router.post("/api/loom/buffer/acquire")
def buffer_acquire(body: LeaseBody, user=Depends(require_user)) -> dict[str, Any]:
    ok, reason = buffer_lock.registry.try_acquire(body.token, body.loom_id, body.holder)
    return {"ok": ok, "reason": reason, "leases": buffer_lock.registry.snapshot()}


@router.get("/api/loom/sessions")
def loom_sessions(user=Depends(require_user)) -> list[dict[str, Any]]:
    return buffer_lock.active_loom_sessions()


@router.get("/api/loom/weave-logs")
def weave_logs(
    user=Depends(require_user),
    loom_id: int | None = None,
    shift_code: str | None = None,
) -> list[dict[str, Any]]:
    return weave_log.list_logs(loom_id=loom_id, shift_code=shift_code)


# ============================================================ xorloom-14 主链路

class RecoveryRunBody(BaseModel):
    shift_code: str = recovery.CANONICAL_SHIFT_CODE
    holder: str = "web-console"
    seed_if_missing: bool = True


class RecoveryReplenishBody(BaseModel):
    actor: str = "web-operator"


class RecoveryContendBody(BaseModel):
    shift_code: str = recovery.CANONICAL_SHIFT_CODE
    holder_a: str = "织机甲-恢复"
    holder_b: str = "织机乙-恢复"


@router.get("/api/loom/recovery/shifts")
def recovery_shifts(user=Depends(require_user)) -> list[dict[str, Any]]:
    """全部班次的恢复总览（含最新裁定与三面同源一致性）。"""
    return recovery.list_shift_overviews()


@router.get("/api/loom/recovery/overview")
def recovery_overview(
    shift_code: str = recovery.CANONICAL_SHIFT_CODE,
    user=Depends(require_user),
) -> dict[str, Any]:
    ov = recovery.shift_overview(shift_code)
    if ov is None:
        raise HTTPException(status_code=404, detail=f"班次 {shift_code} 不存在")
    return ov


@router.post("/api/loom/recovery/run")
def recovery_run(body: RecoveryRunBody, user=Depends(require_user)) -> Any:
    """拉起恢复：甲路径保全日志 + 乙路径对齐裁定/告警（不确认入册）。"""
    result = recovery.run_recovery(
        body.shift_code, holder=body.holder, seed_if_missing=body.seed_if_missing
    )
    if not result.get("ok"):
        return JSONResponse(status_code=409, content=result)
    return result


@router.post("/api/loom/recovery/{run_id}/replenish")
def recovery_replenish(
    run_id: int, body: RecoveryReplenishBody, user=Depends(require_user)
) -> dict[str, Any]:
    result = recovery.replenish_missing(run_id, actor=body.actor)
    if not result.get("ok"):
        code = 409 if result.get("reason") == "already_confirmed" else 400
        raise HTTPException(status_code=code, detail=result)
    return result


@router.post("/api/loom/recovery/{run_id}/confirm")
def recovery_confirm(run_id: int, user=Depends(require_user)) -> dict[str, Any]:
    """对齐后一次确认入册；幂等，并发双确认只成一册。"""
    result = recovery.confirm_recovery(run_id, actor=user.username)
    if not result.get("ok"):
        raise HTTPException(status_code=409, detail=result)
    return result


@router.post("/api/loom/recovery/contend")
def recovery_contend(body: RecoveryContendBody, user=Depends(require_user)) -> dict[str, Any]:
    """双织机同恢复争用探针：屏障齐发，验证互斥与块号零删除（第 13 刀同源）。"""
    return recovery.run_contention_probe(
        body.shift_code, holders=(body.holder_a, body.holder_b)
    )
