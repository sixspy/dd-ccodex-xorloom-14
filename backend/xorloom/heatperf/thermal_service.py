"""温升内存板 — XOR lane 摘要、内存阈门与“齐套绿”同源合成。

xorloom-14 修复要点（对应失败现象乙 + 第 15 刀）：
``thermal_samples.kit_green`` 只代表“内存是否越阈”的本地采样门；
班次级“恢复齐套绿”必须 AND 织造日志半写恢复的同源对齐裁定
（``recovery_runs`` 最新裁定，经 :func:`xorloom.loom.recovery.build_consistency`
计算）。缺号班次即使内存 512KB<1024KB 也不得亮齐套绿。
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from xorloom import db
from xorloom.comb.xor_lane import xor_lane_over_buffer


def xor_digest_for_scenario(shift_code: str, slice_code: str) -> str:
    """题面场景的确定性 XOR 摘要占位（32 hex）。"""
    raw = f"xorloom-14|{shift_code}|{slice_code}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:32]


def sample_memory(loom_id: int, mem_kb: int, threshold_kb: int, chunks: list[bytes]) -> dict[str, Any]:
    digest = xor_lane_over_buffer(chunks)
    # 采样行的 kit_green 仅表示内存阈门（第 15 刀：越阈不得绿）；
    # 班次齐套终态由 board_rows / shift_kit_rows 叠加恢复裁定后给出。
    mem_green = 1 if mem_kb <= threshold_kb else 0
    conn = db.connect()
    try:
        cur = conn.execute(
            "INSERT INTO thermal_samples(loom_id, mem_kb, threshold_kb, xor_digest_hex, kit_green) "
            "VALUES (?,?,?,?,?)",
            (loom_id, mem_kb, threshold_kb, digest.hex(), mem_green),
        )
        conn.commit()
        return {
            "id": cur.lastrowid,
            "loom_id": loom_id,
            "mem_kb": mem_kb,
            "threshold_kb": threshold_kb,
            "mem_green": bool(mem_green),
            "kit_green": bool(mem_green),
            "xor_digest_hex": digest.hex(),
        }
    finally:
        conn.close()


def _shift_kit_map(conn: Any) -> dict[int, dict[str, Any]]:
    """loom_id -> 班次齐套合成视图（数据全部来自 recovery 同源裁定）。"""
    from xorloom.loom import recovery  # 懒导入：recovery 顶层依赖本模块

    out: dict[int, dict[str, Any]] = {}
    shifts = conn.execute("SELECT * FROM weave_shifts ORDER BY id").fetchall()
    for s in shifts:
        consistency = recovery.build_consistency(conn, s["shift_code"])
        kit = consistency["surfaces"]["kit_recovery"]
        out[int(s["loom_id"])] = {
            "shift_code": s["shift_code"],
            "shift_name": s["shift_name"],
            "recovery_level": consistency["canonical_level"],
            "recovery_status": kit["recovery_status"],
            "source_run_id": kit["source_run_id"],
            "source_run_code": kit["source_run_code"],
            "missing_blocks": kit["missing_blocks"],
            "mem_gate_ok": kit["mem_gate_ok"],
            "recovery_kit_green": bool(kit["kit_green"]),
            "kit_reasons": kit["reasons"],
            "consistent": bool(consistency["consistent"]),
        }
    return out


def shift_kit_rows(limit: int = 60) -> list[dict[str, Any]]:
    """班次齐套恢复板：每个班次一行，齐套绿与正式册/日志面同源。"""
    conn = db.connect()
    try:
        kit_map = _shift_kit_map(conn)
        rows: list[dict[str, Any]] = []
        for loom_id, kit in kit_map.items():
            sample = conn.execute(
                "SELECT mem_kb, threshold_kb, sampled_at, xor_digest_hex "
                "FROM thermal_samples WHERE loom_id=? ORDER BY id DESC LIMIT 1",
                (loom_id,),
            ).fetchone()
            rows.append(
                {
                    "loom_id": loom_id,
                    "mem_kb": sample["mem_kb"] if sample else None,
                    "threshold_kb": sample["threshold_kb"] if sample else 1024,
                    "sampled_at": sample["sampled_at"] if sample else None,
                    "xor_digest_hex": sample["xor_digest_hex"] if sample else "",
                    **kit,
                    # 权威齐套绿：内存阈门 AND 恢复裁定 confirmed
                    "kit_green": bool(kit["recovery_kit_green"]),
                }
            )
        rows.sort(key=lambda r: (r["shift_code"]))
        return rows[:limit]
    finally:
        conn.close()


def board_rows(limit: int = 60) -> list[dict[str, Any]]:
    """温升内存板原始采样行，并叠加所属班次的同源齐套裁定。

    对挂了班次的织机，返回的 ``kit_green`` 是“内存门 AND 恢复对齐”的终态，
    避免缺号班次在温升板上假绿；原始内存门保留在 ``mem_kit_green``。
    """
    conn = db.connect()
    try:
        kit_map = _shift_kit_map(conn)
        rows = conn.execute(
            "SELECT id, loom_id, mem_kb, threshold_kb, xor_digest_hex, kit_green, sampled_at "
            "FROM thermal_samples ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            item["mem_kit_green"] = bool(item.get("kit_green"))
            kit = kit_map.get(int(r["loom_id"]))
            if kit is not None:
                item["shift_code"] = kit["shift_code"]
                item["recovery_level"] = kit["recovery_level"]
                item["recovery_status"] = kit["recovery_status"]
                item["source_run_code"] = kit["source_run_code"]
                item["missing_blocks"] = kit["missing_blocks"]
                item["recovery_kit_green"] = kit["recovery_kit_green"]
                item["kit_reasons"] = kit["kit_reasons"]
                # 板上权威“齐套绿”采用同源合成终态
                item["kit_green"] = bool(kit["recovery_kit_green"])
            else:
                item["shift_code"] = None
                item["recovery_level"] = None
                item["recovery_status"] = None
                item["recovery_kit_green"] = None
                item["missing_blocks"] = []
                item["kit_reasons"] = []
            out.append(item)
        return out
    finally:
        conn.close()


def latest_kit_status(loom_id: int) -> dict[str, Any] | None:
    conn = db.connect()
    try:
        row = conn.execute(
            "SELECT mem_kb, threshold_kb, kit_green, sampled_at FROM thermal_samples "
            "WHERE loom_id=? ORDER BY id DESC LIMIT 1",
            (loom_id,),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()
