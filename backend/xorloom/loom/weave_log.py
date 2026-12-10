"""织造日志 — 追加写入、恢复标记与查询。

xorloom-14 起日志行携带 ``shift_code / slice_code / state``：
恢复链路对本表只读不删（见 ``xorloom.loom.recovery``），半写行作为
``half_written`` 残留留在草稿恢复区，旧块号不抹、不重编号。
"""

from __future__ import annotations

from typing import Any

from xorloom import db


def append_log(
    loom_id: int,
    block_no: int,
    half_write: bool = False,
    note: str | None = None,
    *,
    shift_code: str | None = None,
    slice_code: str | None = None,
    state: str | None = None,
    source: str = "weave_log",
    payload_hex: str | None = None,
) -> int:
    effective_state = state or ("half_written" if half_write else "committed")
    conn = db.connect()
    try:
        cur = conn.execute(
            "INSERT INTO weave_logs(loom_id, block_no, half_write, note, shift_code, "
            "slice_code, state, source, payload_hex) VALUES (?,?,?,?,?,?,?,?,?)",
            (
                loom_id,
                block_no,
                1 if half_write else 0,
                note,
                shift_code,
                slice_code,
                effective_state,
                source,
                payload_hex,
            ),
        )
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


def mark_recovered(log_id: int) -> bool:
    conn = db.connect()
    try:
        cur = conn.execute(
            "UPDATE weave_logs SET recovered=1 WHERE id=? AND half_write=1",
            (log_id,),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


_SELECT_COLUMNS = (
    "id, loom_id, block_no, half_write, recovered, note, logged_at, "
    "shift_code, slice_code, state, source, payload_hex, recovery_run_id"
)


def list_logs(
    loom_id: int | None = None,
    limit: int = 50,
    *,
    shift_code: str | None = None,
) -> list[dict[str, Any]]:
    conn = db.connect()
    try:
        clauses: list[str] = []
        params: list[Any] = []
        if loom_id is not None:
            clauses.append("loom_id=?")
            params.append(loom_id)
        if shift_code is not None:
            clauses.append("shift_code=?")
            params.append(shift_code)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(limit)
        rows = conn.execute(
            f"SELECT {_SELECT_COLUMNS} FROM weave_logs{where} ORDER BY id DESC LIMIT ?",
            params,
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()
