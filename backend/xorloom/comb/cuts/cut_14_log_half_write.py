"""第 14 刀：织造日志半写恢复 —— 禁丢块号（xorloom-14 主链路）。

``POST /api/cuts/14/run`` 是题面一键复现入口：
幂等播种题面场景（班次 LOOM-LOG-4 / 日志片 WEAVE-HALF-6）→ 拉起恢复 →
返回甲路径保全自检与乙路径对齐裁定 / 三面同源一致性。

注意：本端点只做“拉起 + 对齐裁定 + 缺席告警”，**不**确认入册；
对齐后的一次性确认在 ``POST /api/loom/recovery/{run_id}/confirm``。
``diagnose_buffer`` 钩子保留母仓契约（供参数化测试与离线沙箱）。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel, Field

from xorloom import db
from xorloom.cut_registry import cut_meta, record_pending
from xorloom.loom import recovery

router = APIRouter(tags=["cuts"])


class CutPayload(BaseModel):
    sample_hex: str | None = Field(default=None, description="可选样例十六进制流")
    note: str | None = None
    loom_id: int | None = None
    buffer_cap: int | None = None
    shift_code: str | None = Field(
        default=None, description="班次号，默认题面 LOOM-LOG-4"
    )
    slice_code: str | None = Field(
        default=None, description="半写日志片号，默认题面 WEAVE-HALF-6"
    )
    holder: str | None = Field(default="cut14-run", description="恢复发起方标识")


@router.get("/api/cuts/14/info")
def cut_info() -> dict[str, Any]:
    meta = cut_meta(14)
    return {
        "cut": meta,
        "task_id": recovery.TASK_ID,
        "status": "implemented",
        "writes_formal": False,
        "entry": {
            "canonical_shift": recovery.CANONICAL_SHIFT_CODE,
            "canonical_slice": recovery.CANONICAL_SLICE_CODE,
            "expected_blocks": recovery.CANONICAL_EXPECTED_BLOCKS,
            "recovery_endpoint": "/api/loom/recovery/run",
            "confirm_endpoint": "/api/loom/recovery/{run_id}/confirm",
            "contend_endpoint": "/api/loom/recovery/contend",
        },
        "paths": {
            "A_ledger": "已入账块号不丢、不净增、不抹旧号；半写片留草稿恢复区",
            "B_formal": "对齐确认前正式册零增；对齐后一次确认；缺号缺席告警",
        },
    }


@router.post("/api/cuts/14/run")
def cut_run(body: CutPayload) -> dict[str, Any]:
    run_id = record_pending(14, body.model_dump())
    meta = cut_meta(14) or {}
    shift_code = body.shift_code or recovery.CANONICAL_SHIFT_CODE

    if shift_code == recovery.CANONICAL_SHIFT_CODE:
        recovery.ensure_canonical_scenario()
    elif body.slice_code:
        recovery.ensure_shift_scenario(
            shift_code, slice_code=body.slice_code, expected_blocks=None
        )

    verdict = recovery.run_recovery(
        shift_code,
        holder=body.holder or f"cut14-run#{run_id}",
        seed_if_missing=True,
    )

    conn = db.connect()
    try:
        conn.execute("UPDATE cut_runs SET status='completed' WHERE id=?", (run_id,))
        conn.commit()
    finally:
        conn.close()

    return {
        "status": "completed",
        "run_id": run_id,
        "cut_no": 14,
        "code": meta.get("code"),
        "title": meta.get("title"),
        "task_id": recovery.TASK_ID,
        "formal_mutated": False,
        "hint": "织造日志半写恢复禁丢块号",
        "recovery": verdict,
        "next": {
            "replenish": f"/api/loom/recovery/{verdict.get('run_id', 0)}/replenish",
            "confirm": f"/api/loom/recovery/{verdict.get('run_id', 0)}/confirm",
            "overview": f"/api/loom/recovery/overview?shift_code={shift_code}",
        },
    }


def diagnose_buffer(buf: bytes) -> dict[str, Any]:
    """供单元测试与沙箱调用的离线诊断钩（母仓契约保持 pending_only 形状）。"""
    return {
        "cut_no": 14,
        "code": "log_half_write",
        "byte_len": len(buf),
        "pending_only": True,
    }
