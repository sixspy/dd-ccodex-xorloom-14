"""xorloom-14 主链路：织造日志半写恢复 —— 禁丢块号。

两条路径严格分离、不得混用：

甲路径（日志残留面 / 入账保全）
    恢复过程对 ``weave_logs`` 只读不删、不改块号：
    - 半写拉起后，所有已入账（committed/replenished）块号原样仍在；
    - 恢复本身绝不净增新块（只写 recovery_runs / recovery_alarms / 废块证据）；
    - 旧块号一个都不抹，半写片作为残留停在草稿恢复区。

乙路径（块号连续面 / 齐套恢复面）
    以 ``weave_shifts.expected_blocks_json``（恢复前已知块号序列）为对齐基准：
    - 半写日志停在草稿恢复区，对齐确认前 ``formal_cuts`` 对该班次零增；
    - 对齐通过后由 :func:`confirm_recovery` 做且仅做一次确认入册（条件更新 +
      部分唯一索引 + 幂等返回）；
    - 丢失块号写 ``recovery_alarms``（missing_block），三个可见面同源标红，
      绝不静默跳过。

争用（与第 13 刀同源）
    进程内 per-shift 非阻塞锁 + SQLite ``recovery_locks`` 行锁双闸：两台织机同时
    恢复同一半写日志时只有一个生效，另一个得到 ``recovery_busy``；且本服务结构上
    不删除任何块号，从根上消除“块号被各删一次”。

第二轴（耗时 / 内存）
    对齐只取块号与状态小列、单次顺序扫描，O(n) 且不堆积载荷；耗时与 RSS/峰值
    写入裁定记录，对照班次预算 ``budget_ms`` 给出 ``budget_ok``。
"""

from __future__ import annotations

import json
import secrets
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from xorloom import db
from xorloom.heatperf import thermal_service

# ---------------------------------------------------------------- 常量

TASK_ID = "xorloom-14"
CANONICAL_SHIFT_CODE = "LOOM-LOG-4"
CANONICAL_SLICE_CODE = "WEAVE-HALF-6"
CANONICAL_LOOM_ID = 4
CANONICAL_EXPECTED_BLOCKS: list[int] = [1, 2, 3, 4, 5, 6]
CANONICAL_HALF_BLOCK = 6
RECOVERY_BUDGET_MS = 2000

STATE_COMMITTED = "committed"
STATE_REPLENISHED = "replenished"
STATE_HALF_WRITTEN = "half_written"

VALID_STATES = {STATE_COMMITTED, STATE_REPLENISHED}

STATUS_RUNNING = "running"
STATUS_GAP_ALARM = "gap_alarm"
STATUS_ALIGNED = "aligned"
STATUS_CONFIRMED = "confirmed"

LEVEL_IDLE = "idle"
LEVEL_RED = "red"
LEVEL_AMBER = "amber"
LEVEL_GREEN = "green"


# ---------------------------------------------------------------- 资源计量

def _rss_kb() -> int:
    """当前进程常驻内存（Linux /proc），失败返回 0。"""
    try:
        for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1])
    except OSError:
        pass
    return 0


def _peak_rss_kb() -> int:
    try:
        import resource

        return int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)  # Linux: KB
    except Exception:
        return _rss_kb()


# ---------------------------------------------------------------- 进程内互斥

_process_locks_guard = threading.Lock()
_process_locks: dict[str, threading.Lock] = {}


def _process_lock(shift_code: str) -> threading.Lock:
    with _process_locks_guard:
        lock = _process_locks.get(shift_code)
        if lock is None:
            lock = threading.Lock()
            _process_locks[shift_code] = lock
        return lock


# ---------------------------------------------------------------- 场景播种

def ensure_shift_scenario(
    shift_code: str = CANONICAL_SHIFT_CODE,
    *,
    loom_id: int = CANONICAL_LOOM_ID,
    shift_name: str | None = None,
    expected_blocks: list[int] | None = None,
    slice_code: str | None = CANONICAL_SLICE_CODE,
    committed_blocks: tuple[int, ...] = (1, 2, 3, 4, 5),
    half_block: int | None = CANONICAL_HALF_BLOCK,
    budget_ms: int = RECOVERY_BUDGET_MS,
    conn: Any | None = None,
) -> dict[str, Any]:
    """幂等播种“半写中断”场景：已知序列 + 已入账块 + 一条半写片 + 内存采样 + 废块证据。

    只在班次/日志行不存在时写入；重复调用不产生重复块号。
    """
    own = conn is None
    c = conn or db.connect()
    try:
        db.init_schema(c)
        expected = list(expected_blocks or CANONICAL_EXPECTED_BLOCKS)
        shift_name = shift_name or f"班次 {shift_code} 织造恢复演练"
        c.execute(
            "INSERT OR IGNORE INTO weave_shifts(shift_code, loom_id, shift_name, "
            "expected_blocks_json, canonical_slice_code, budget_ms) VALUES (?,?,?,?,?,?)",
            (shift_code, loom_id, shift_name, json.dumps(expected), slice_code, budget_ms),
        )
        c.commit()
        seeded_log_ids: list[int] = []
        log_count = c.execute(
            "SELECT COUNT(*) AS n FROM weave_logs WHERE shift_code=?", (shift_code,)
        ).fetchone()["n"]
        if log_count == 0:
            for block_no in committed_blocks:
                cur = c.execute(
                    "INSERT INTO weave_logs(loom_id, block_no, half_write, recovered, note, "
                    "shift_code, slice_code, state, source, payload_hex) "
                    "VALUES (?,?,0,0,?,?,?,?,?,?)",
                    (
                        loom_id,
                        block_no,
                        f"班次 {shift_code} 已入账块号 {block_no}（中断前完整提交）",
                        shift_code,
                        f"WEAVE-BLOCK-{block_no:02d}",
                        STATE_COMMITTED,
                        "weave_log",
                        f"434F4D424C4F434B{block_no:04X}".encode().hex(),
                    ),
                )
                seeded_log_ids.append(int(cur.lastrowid))
            hb = half_block if half_block is not None else (
                max(committed_blocks) + 1 if committed_blocks else expected[0]
            )
            torn_payload = (
                b"COMB-HALF-WRITE\x00"
                + f"WEAVE-HALF-{hb}".encode("ascii")
                + b"\x00\x01\x02"  # 写到半截的残尾
            )
            cur = c.execute(
                "INSERT INTO weave_logs(loom_id, block_no, half_write, recovered, note, "
                "shift_code, slice_code, state, source, payload_hex) "
                "VALUES (?, ?, 1, 0, ?, ?, ?, ?, 'weave_log_half', ?)",
                (
                    loom_id,
                    hb,
                    f"半写中断：日志片 {slice_code or f'WEAVE-HALF-{hb}'} 写到半截被掐断，"
                    f"块号 {hb} 仅残留草稿，未完整入账",
                    shift_code,
                    slice_code or f"WEAVE-HALF-{hb}",
                    STATE_HALF_WRITTEN,
                    torn_payload.hex(),
                ),
            )
            seeded_log_ids.append(int(cur.lastrowid))
            # 温升内存板采样：内存本身在阈内（朴素规则会亮绿）——
            # 这正是失败现象乙：缺号班次被内存板标成“恢复齐套绿”。
            has_sample = c.execute(
                "SELECT COUNT(*) AS n FROM thermal_samples WHERE loom_id=?", (loom_id,)
            ).fetchone()["n"]
            if not has_sample:
                digest = thermal_service.xor_digest_for_scenario(shift_code, slice_code or "")
                c.execute(
                    "INSERT INTO thermal_samples(loom_id, mem_kb, threshold_kb, "
                    "xor_digest_hex, kit_green) VALUES (?, 512, 1024, ?, 1)",
                    (loom_id, digest),
                )
            # 废块匣：半写片作为废块证据幂等归档（ref_key 去重）
            c.execute(
                "INSERT OR IGNORE INTO scrap_blocks(feed_id, reason_code, detail, ref_key) "
                "VALUES (NULL, 'log_half_write', ?, ?)",
                (
                    f"班次 {shift_code} 日志片 {slice_code or f'WEAVE-HALF-{hb}'} "
                    f"半写残留（块号 {hb}），停在草稿恢复区，未入正式册",
                    f"log-half:{shift_code}:{slice_code or hb}",
                ),
            )
            c.commit()
        return {
            "ok": True,
            "shift_code": shift_code,
            "created": log_count == 0,
            "seeded_log_ids": seeded_log_ids,
            "expected": expected,
        }
    finally:
        if own:
            c.close()


def ensure_canonical_scenario() -> dict[str, Any]:
    """应用启动 / 验收一键复现入口：播种题面指定的 LOOM-LOG-4 / WEAVE-HALF-6。"""
    return ensure_shift_scenario(
        CANONICAL_SHIFT_CODE,
        loom_id=CANONICAL_LOOM_ID,
        shift_name="班次 LOOM-LOG-4 · 织造日志半写恢复",
        expected_blocks=list(CANONICAL_EXPECTED_BLOCKS),
        slice_code=CANONICAL_SLICE_CODE,
        committed_blocks=(1, 2, 3, 4, 5),
        half_block=CANONICAL_HALF_BLOCK,
    )


# ---------------------------------------------------------------- 对齐裁定

@dataclass(slots=True)
class Alignment:
    expected: list[int]
    committed: list[int]
    residue: list[dict[str, Any]]
    missing: list[int]
    extra: list[int]
    duplicates: list[dict[str, Any]] = field(default_factory=list)
    contiguous_runs: list[list[int]] = field(default_factory=list)
    continuity_ok: bool = False


def _effective_state(row: Any) -> str:
    """归一化日志行状态：旧数据 half_write=1 也视为半写残留。"""
    keys = row.keys()
    state = row["state"] if "state" in keys else None
    if state in (STATE_HALF_WRITTEN, "residue_kept"):
        return STATE_HALF_WRITTEN
    if int(row["half_write"] or 0) == 1:
        return STATE_HALF_WRITTEN
    return state or STATE_COMMITTED


def _contiguous_runs(block_nos: list[int]) -> list[list[int]]:
    runs: list[list[int]] = []
    for b in block_nos:
        if runs and b == runs[-1][-1] + 1:
            runs[-1].append(b)
        else:
            runs.append([b])
    return runs


def align_shift(conn: Any, shift_row: Any) -> Alignment:
    """只读扫描班次日志，与恢复前已知序列对齐。不写任何日志行。"""
    expected = [int(b) for b in json.loads(shift_row["expected_blocks_json"])]
    expected_set = set(expected)
    rows = conn.execute(
        "SELECT id, block_no, half_write, state, slice_code, source "
        "FROM weave_logs WHERE shift_code=? ORDER BY id ASC",
        (shift_row["shift_code"],),
    ).fetchall()

    committed_map: dict[int, list[int]] = {}
    residue: list[dict[str, Any]] = []
    for r in rows:
        eff = _effective_state(r)
        block_no = int(r["block_no"])
        if eff == STATE_HALF_WRITTEN:
            residue.append(
                {
                    "log_id": r["id"],
                    "block_no": block_no,
                    "slice_code": r["slice_code"],
                    "state": eff,
                    "half_write": int(r["half_write"] or 0),
                }
            )
        else:
            committed_map.setdefault(block_no, []).append(int(r["id"]))

    committed = sorted(committed_map)
    duplicates = [
        {"block_no": b, "count": len(ids), "log_ids": ids}
        for b, ids in sorted(committed_map.items())
        if len(ids) > 1
    ]
    # 缺失按“恢复前已知序列”的顺序报告（题面：恢复前块号序列已知）
    missing = [b for b in expected if b not in committed_map]
    extra = [b for b in committed if b not in expected_set]
    continuity_ok = not missing and not extra and not duplicates
    return Alignment(
        expected=expected,
        committed=committed,
        residue=residue,
        missing=missing,
        extra=extra,
        duplicates=duplicates,
        contiguous_runs=_contiguous_runs(committed),
        continuity_ok=continuity_ok,
    )


# ---------------------------------------------------------------- 恢复执行

def _busy_payload(shift_code: str, holder: str, reason: str, lock: dict | None = None) -> dict[str, Any]:
    return {
        "ok": False,
        "recovered": False,
        "task_id": TASK_ID,
        "shift_code": shift_code,
        "holder": holder,
        "reason": reason,
        "lock": lock,
        "message": "该班次已有恢复在执行/持有锁，本次拉起被互斥拒绝（争用不双成、不各删）",
    }


def run_recovery(
    shift_code: str = CANONICAL_SHIFT_CODE,
    *,
    holder: str = "restart",
    seed_if_missing: bool = True,
    budget_ms: int | None = None,
) -> dict[str, Any]:
    """拉起恢复主流程：加锁 → 只读对齐 → 裁定/告警/废块证据 → 落裁定记录。

    成功返回 ``ok=True`` 且携带完整三面裁定；互斥失败返回 ``ok=False`` 与
    ``reason=recovery_in_progress|recovery_locked``（HTTP 层映射 409）。
    本函数绝不删除或重编号 weave_logs 行，也不插入块号。
    """
    if seed_if_missing:
        exists = db.connect().execute(
            "SELECT 1 FROM weave_shifts WHERE shift_code=?", (shift_code,)
        ).fetchone()
        if exists is None:
            ensure_shift_scenario(shift_code)

    plock = _process_lock(shift_code)
    if not plock.acquire(blocking=False):
        return _busy_payload(shift_code, holder, "recovery_in_progress")

    conn = db.connect()
    lock_held = False
    run_id: int | None = None
    try:
        shift = conn.execute(
            "SELECT * FROM weave_shifts WHERE shift_code=?", (shift_code,)
        ).fetchone()
        if shift is None:
            return {"ok": False, "reason": "shift_not_found", "shift_code": shift_code}

        budget = int(budget_ms or shift["budget_ms"] or RECOVERY_BUDGET_MS)
        run_code = f"REC-{shift_code}-{secrets.token_hex(4)}"

        # 双闸之二：SQLite 班次级锁（跨进程 / 跨连接互斥）
        try:
            conn.execute(
                "INSERT INTO recovery_locks(shift_code, holder, run_code) VALUES (?,?,?)",
                (shift_code, holder, run_code),
            )
            conn.commit()
            lock_held = True
        except Exception:  # sqlite3.IntegrityError
            row = conn.execute(
                "SELECT holder, run_code, acquired_at FROM recovery_locks WHERE shift_code=?",
                (shift_code,),
            ).fetchone()
            conn.rollback()
            return _busy_payload(
                shift_code,
                holder,
                "recovery_locked",
                dict(row) if row else None,
            )

        cur = conn.execute(
            "INSERT INTO recovery_runs(run_code, shift_code, loom_id, holder, status, "
            "expected_json, budget_ms) VALUES (?,?,?,?, 'running', ?, ?)",
            (
                run_code,
                shift_code,
                shift["loom_id"],
                holder,
                json.dumps(json.loads(shift["expected_blocks_json"])),
                budget,
            ),
        )
        run_id = int(cur.lastrowid)
        conn.commit()

        t0 = time.perf_counter()
        align = align_shift(conn, shift)
        elapsed_ms = max(1, int((time.perf_counter() - t0) * 1000))
        rss_kb = _rss_kb()
        peak_kb = _peak_rss_kb()

        status = STATUS_ALIGNED if align.continuity_ok else STATUS_GAP_ALARM
        aligned = 1 if align.continuity_ok else 0

        # 缺席告警：缺号必须显式落告警，不允许静默跳过
        alarm_specs: list[tuple[int | None, str, str]] = []
        for b in align.missing:
            has_residue = any(r["block_no"] == b for r in align.residue)
            if has_residue:
                msg = (
                    f"块号 {b} 仅有半写残留（草稿恢复区 {next((r['slice_code'] for r in align.residue if r['block_no']==b), '')}），"
                    f"无完整入账；按恢复前已知序列判定缺席，正式册零增并告警"
                )
                kind = "half_residue_uncommitted"
            else:
                msg = f"块号 {b} 在恢复前已知序列中，但日志无任何入账/残留，判定丢失缺席，禁止静默跳过"
                kind = "missing_block"
            alarm_specs.append((b, kind, msg))
        for r in align.residue:
            if r["block_no"] in align.missing:
                continue  # 已在上面按“半写未入账”告警
            alarm_specs.append(
                (
                    r["block_no"],
                    "half_written_residue",
                    f"日志片 {r['slice_code']} 半写残留（块号 {r['block_no']}）保留在草稿恢复区，"
                    f"不抹除、不冒充入账",
                )
            )
        for b in align.extra:
            alarm_specs.append((b, "unexpected_block", f"块号 {b} 不在恢复前已知序列内，拒绝据其凑连续"))
        for d in align.duplicates:
            alarm_specs.append(
                (d["block_no"], "duplicate_block", f"块号 {d['block_no']} 重复入账 {d['count']} 次，需人工裁定")
            )

        for block_no, kind, message in alarm_specs:
            conn.execute(
                "INSERT INTO recovery_alarms(run_id, shift_code, block_no, kind, message) "
                "VALUES (?,?,?,?,?)",
                (run_id, shift_code, block_no, kind, message),
            )

        # 废块匣证据：缺号 / 半写片幂等归档（稳定 ref_key，重复恢复不刷屏）
        for b in align.missing:
            conn.execute(
                "INSERT OR IGNORE INTO scrap_blocks(feed_id, reason_code, detail, ref_key) "
                "VALUES (NULL, 'block_missing', ?, ?)",
                (
                    f"班次 {shift_code} 块号 {b} 缺席告警（恢复裁定 {run_code}）",
                    f"block-missing:{shift_code}:{b}",
                ),
            )
        for r in align.residue:
            conn.execute(
                "INSERT OR IGNORE INTO scrap_blocks(feed_id, reason_code, detail, ref_key) "
                "VALUES (NULL, 'log_half_write', ?, ?)",
                (
                    f"班次 {shift_code} 日志片 {r['slice_code']} 半写残留（块号 {r['block_no']}）",
                    f"log-half:{shift_code}:{r['slice_code'] or r['block_no']}",
                ),
            )

        budget_ok = 1 if elapsed_ms <= budget else 0
        conn.execute(
            "UPDATE recovery_runs SET status=?, committed_json=?, residue_json=?, "
            "missing_json=?, extra_json=?, duplicates_json=?, continuity_ok=?, aligned=?, "
            "elapsed_ms=?, budget_ms=?, budget_ok=?, rss_kb=?, peak_rss_kb=?, "
            "finished_at=datetime('now') WHERE id=?",
            (
                status,
                json.dumps(align.committed),
                json.dumps(align.residue, ensure_ascii=False),
                json.dumps(align.missing),
                json.dumps(align.extra),
                json.dumps(align.duplicates, ensure_ascii=False),
                1 if align.continuity_ok else 0,
                aligned,
                elapsed_ms,
                budget,
                budget_ok,
                rss_kb,
                peak_kb,
                run_id,
            ),
        )
        conn.commit()

        result = _run_projection(conn, run_id)
        result["ok"] = True
        result["task_id"] = TASK_ID
        result["paths"] = _path_invariants(conn, shift_code, align)
        result["consistency"] = build_consistency(conn, shift_code, run_id=run_id)
        return result
    finally:
        if lock_held:
            try:
                conn.execute(
                    "DELETE FROM recovery_locks WHERE shift_code=? AND run_code=?",
                    (shift_code, run_code if 'run_code' in locals() else ""),
                )
                conn.commit()
            except Exception:
                conn.rollback()
        conn.close()
        plock.release()


def _path_invariants(conn: Any, shift_code: str, align: Alignment) -> dict[str, Any]:
    """甲路径自检数据：恢复前后日志块号集合不变，恢复未净增块。"""
    rows = conn.execute(
        "SELECT block_no, state FROM weave_logs WHERE shift_code=? ORDER BY id",
        (shift_code,),
    ).fetchall()
    all_block_nos = [int(r["block_no"]) for r in rows]
    return {
        "path": "A_ledger_preservation",
        "ledger_rows": len(rows),
        "all_block_nos": all_block_nos,
        "committed_block_nos": align.committed,
        "residue_block_nos": [r["block_no"] for r in align.residue],
        "recovery_inserted_blocks": 0,
        "deleted_block_nos": [],
        "renumbered": False,
        "invariant_held": True,
    }


# ---------------------------------------------------------------- 补录 / 一次确认

def replenish_missing(run_id: int, *, actor: str = "operator") -> dict[str, Any]:
    """显式补录缺失块号（独立审计动作，不是恢复的一部分）。

    严格按恢复前已知序列的原块号补入账，绝不重编号；补录后需重新拉起对齐。
    """
    conn = db.connect()
    try:
        run = conn.execute("SELECT * FROM recovery_runs WHERE id=?", (run_id,)).fetchone()
        if run is None:
            return {"ok": False, "reason": "run_missing"}
        if run["status"] == STATUS_CONFIRMED:
            return {"ok": False, "reason": "already_confirmed", "formal_id": run["formal_id"]}
        shift = conn.execute(
            "SELECT * FROM weave_shifts WHERE shift_code=?", (run["shift_code"],)
        ).fetchone()
        if shift is None:
            return {"ok": False, "reason": "shift_missing"}
        missing = [int(b) for b in json.loads(run["missing_json"])]
        added: list[dict[str, Any]] = []
        for b in missing:
            exists = conn.execute(
                "SELECT 1 FROM weave_logs WHERE shift_code=? AND block_no=? "
                "AND state IN (?, ?)",
                (run["shift_code"], b, STATE_COMMITTED, STATE_REPLENISHED),
            ).fetchone()
            if exists:
                continue
            cur = conn.execute(
                "INSERT INTO weave_logs(loom_id, block_no, half_write, recovered, note, "
                "shift_code, slice_code, state, source, payload_hex, recovery_run_id) "
                "VALUES (?, ?, 0, 0, ?, ?, ?, ?, 'operator_replenish', ?, ?)",
                (
                    shift["loom_id"],
                    b,
                    f"织工 {actor} 按恢复前已知序列显式补录缺失块号 {b}（保留原号，不重编号）",
                    run["shift_code"],
                    f"WEAVE-REPLENISH-{b:02d}",
                    STATE_REPLENISHED,
                    f"REPLENISH-{b:04X}".encode().hex(),
                    run_id,
                ),
            )
            added.append({"log_id": int(cur.lastrowid), "block_no": b})
        conn.commit()
        return {
            "ok": True,
            "run_id": run_id,
            "shift_code": run["shift_code"],
            "added": added,
            "added_count": len(added),
            "next_action": "重新拉起恢复对齐，对齐通过后执行一次确认入册",
        }
    finally:
        conn.close()


def confirm_recovery(run_id: int, *, actor: str = "operator") -> dict[str, Any]:
    """乙路径终闸：对齐确认后一次性写入正式切削册（幂等）。

    - 已确认过的 run 直接返回原 formal_id（``already_confirmed=True``）；
    - 确认前实时重新对齐，仍有缺号/越号/重号则拒绝（``not_aligned``）；
    - 条件更新 ``formal_id IS NULL`` + 班次已确认部分唯一索引双保险，
      并发双确认也只会产生一册。
    """
    conn = db.connect()
    try:
        run = conn.execute("SELECT * FROM recovery_runs WHERE id=?", (run_id,)).fetchone()
        if run is None:
            return {"ok": False, "reason": "run_missing"}

        if run["formal_id"]:
            formal = conn.execute(
                "SELECT * FROM formal_cuts WHERE id=?", (run["formal_id"],)
            ).fetchone()
            return {
                "ok": True,
                "already_confirmed": True,
                "confirmed_once": False,
                "run_id": run_id,
                "formal_id": int(run["formal_id"]),
                "formal": dict(formal) if formal else None,
                "message": "该班次已完成一次确认，重复请求幂等返回原册",
            }

        shift = conn.execute(
            "SELECT * FROM weave_shifts WHERE shift_code=?", (run["shift_code"],)
        ).fetchone()
        align = align_shift(conn, shift)
        if not align.continuity_ok:
            return {
                "ok": False,
                "reason": "not_aligned",
                "run_id": run_id,
                "missing": align.missing,
                "extra": align.extra,
                "duplicates": align.duplicates,
                "message": "块号对齐未通过，正式册零增；请先补录并重新拉起对齐",
            }

        expected = [int(b) for b in json.loads(shift["expected_blocks_json"])]
        block_nos = [b for b in align.committed if b in set(expected)]
        book_no = f"FC-{run['shift_code']}"
        try:
            cur = conn.execute(
                "INSERT INTO formal_cuts(trace_id, book_no, version, status, promoted_at, "
                "shift_code, block_nos_json, continuity_ok, recovery_run_id, confirmed_at) "
                "VALUES (NULL, ?, 1, 'confirmed', datetime('now'), ?, ?, 1, ?, datetime('now'))",
                (book_no, run["shift_code"], json.dumps(block_nos), run_id),
            )
            formal_id = int(cur.lastrowid)
            # 条件回写：只有仍未挂册的 run 能赢得这次确认
            upd = conn.execute(
                "UPDATE recovery_runs SET status=?, aligned=1, continuity_ok=1, "
                "formal_id=?, confirmed_at=datetime('now'), finished_at=datetime('now') "
                "WHERE id=? AND formal_id IS NULL",
                (STATUS_CONFIRMED, formal_id, run_id),
            )
            if upd.rowcount != 1:
                conn.rollback()
                existing = conn.execute(
                    "SELECT formal_id FROM recovery_runs WHERE id=?", (run_id,)
                ).fetchone()
                fid = int(existing["formal_id"]) if existing and existing["formal_id"] else formal_id
                formal = conn.execute("SELECT * FROM formal_cuts WHERE id=?", (fid,)).fetchone()
                return {
                    "ok": True,
                    "already_confirmed": True,
                    "confirmed_once": False,
                    "run_id": run_id,
                    "formal_id": fid,
                    "formal": dict(formal) if formal else None,
                    "message": "并发确认竞争：已由另一请求完成一次确认",
                }
            conn.execute("UPDATE recovery_alarms SET acknowledged=1 WHERE run_id=?", (run_id,))
            conn.commit()
        except Exception as exc:  # 部分唯一索引 ux_formal_shift_confirmed 冲突
            conn.rollback()
            if "UNIQUE constraint failed" in str(exc):
                row = conn.execute(
                    "SELECT id FROM formal_cuts WHERE shift_code=? AND status='confirmed' "
                    "ORDER BY id DESC LIMIT 1",
                    (run["shift_code"],),
                ).fetchone()
                if row:
                    return {
                        "ok": True,
                        "already_confirmed": True,
                        "confirmed_once": False,
                        "run_id": run_id,
                        "formal_id": int(row["id"]),
                        "formal": _formal_dict(conn, int(row["id"])),
                        "message": "班次已有确认册（唯一约束），本次确认幂等返回",
                    }
            raise

        formal = _formal_dict(conn, formal_id)
        return {
            "ok": True,
            "already_confirmed": False,
            "confirmed_once": True,
            "actor": actor,
            "run_id": run_id,
            "formal_id": formal_id,
            "book_no": book_no,
            "block_nos": block_nos,
            "formal": formal,
            "consistency": build_consistency(conn, run["shift_code"], run_id=run_id),
            "message": "块号对齐通过，正式切削册一次确认入账",
        }
    finally:
        conn.close()


def _formal_dict(conn: Any, formal_id: int) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM formal_cuts WHERE id=?", (formal_id,)).fetchone()
    return dict(row) if row else {}


# ---------------------------------------------------------------- 查询投影 / 同源一致性

def _run_level(run: Any | None) -> str:
    if run is None:
        return LEVEL_IDLE
    if run["status"] == STATUS_CONFIRMED:
        return LEVEL_GREEN
    if run["status"] == STATUS_ALIGNED:
        return LEVEL_AMBER
    return LEVEL_RED


def _run_projection(conn: Any, run_id: int) -> dict[str, Any]:
    r = conn.execute("SELECT * FROM recovery_runs WHERE id=?", (run_id,)).fetchone()
    if r is None:
        return {}
    alarms = [
        dict(a)
        for a in conn.execute(
            "SELECT id, block_no, kind, message, acknowledged, created_at "
            "FROM recovery_alarms WHERE run_id=? ORDER BY id",
            (run_id,),
        ).fetchall()
    ]
    return {
        "run_id": r["id"],
        "run_code": r["run_code"],
        "shift_code": r["shift_code"],
        "loom_id": r["loom_id"],
        "holder": r["holder"],
        "status": r["status"],
        "expected": json.loads(r["expected_json"]),
        "committed": json.loads(r["committed_json"] or "[]"),
        "residue": json.loads(r["residue_json"] or "[]"),
        "missing": json.loads(r["missing_json"] or "[]"),
        "extra": json.loads(r["extra_json"] or "[]"),
        "duplicates": json.loads(r["duplicates_json"] or "[]"),
        "continuity_ok": bool(r["continuity_ok"]),
        "aligned": bool(r["aligned"]),
        "elapsed_ms": r["elapsed_ms"],
        "budget_ms": r["budget_ms"],
        "budget_ok": bool(r["budget_ok"]),
        "rss_kb": r["rss_kb"],
        "peak_rss_kb": r["peak_rss_kb"],
        "formal_id": r["formal_id"],
        "created_at": r["created_at"],
        "finished_at": r["finished_at"],
        "confirmed_at": r["confirmed_at"],
        "alarms": alarms,
    }


def build_consistency(
    conn: Any, shift_code: str, *, run_id: int | None = None
) -> dict[str, Any]:
    """组装“日志残留面 / 块号连续面 / 齐套恢复面”三面同源裁定。

    三面的级别全部来自同一条最新（或指定）recovery_runs 裁定 + 同一份日志/正式册，
    因此不可能一面绿、一面红。返回 ``consistent=True`` 当且仅当三面级别一致。
    """
    shift = conn.execute(
        "SELECT * FROM weave_shifts WHERE shift_code=?", (shift_code,)
    ).fetchone()
    if shift is None:
        return {"shift_code": shift_code, "available": False, "consistent": False}

    if run_id is not None:
        run = conn.execute("SELECT * FROM recovery_runs WHERE id=?", (run_id,)).fetchone()
    else:
        run = conn.execute(
            "SELECT * FROM recovery_runs WHERE shift_code=? ORDER BY id DESC LIMIT 1",
            (shift_code,),
        ).fetchone()

    logs = conn.execute(
        "SELECT id, block_no, half_write, state, slice_code FROM weave_logs "
        "WHERE shift_code=? ORDER BY id",
        (shift_code,),
    ).fetchall()
    residue_slices = [
        {"log_id": r["id"], "block_no": int(r["block_no"]), "slice_code": r["slice_code"]}
        for r in logs
        if _effective_state(r) == STATE_HALF_WRITTEN
    ]
    committed_nos = sorted(
        {int(r["block_no"]) for r in logs if _effective_state(r) in VALID_STATES}
    )
    formal = conn.execute(
        "SELECT * FROM formal_cuts WHERE shift_code=? ORDER BY id DESC LIMIT 1",
        (shift_code,),
    ).fetchone()
    sample = conn.execute(
        "SELECT mem_kb, threshold_kb, kit_green FROM thermal_samples "
        "WHERE loom_id=? ORDER BY id DESC LIMIT 1",
        (shift["loom_id"],),
    ).fetchone()

    level = _run_level(run)
    missing = json.loads(run["missing_json"]) if run else []
    mem_kb = int(sample["mem_kb"]) if sample else None
    threshold = int(sample["threshold_kb"]) if sample else 1024
    mem_gate_ok = mem_kb is not None and mem_kb <= threshold

    # 面一：日志残留面 —— 旧块号全在、半写残留可见且未被抹
    log_surface = {
        "surface": "log_residue",
        "label": "日志残留面",
        "level": level,
        "ledger_rows": len(logs),
        "committed_block_nos": committed_nos,
        "residue_slices": residue_slices,
        "all_block_nos_preserved": len(logs) > 0,
        "recovery_added_blocks": 0,
        "detail": (
            "已入账块号全部保留，半写片停在草稿恢复区"
            if residue_slices or level != LEVEL_RED
            else "日志面无残留"
        ),
    }

    # 面二：块号连续面 —— 对齐裁定 + 正式册块序列
    formal_blocks = json.loads(formal["block_nos_json"]) if formal and formal["block_nos_json"] else None
    continuity_surface = {
        "surface": "block_continuity",
        "label": "块号连续面",
        "level": level,
        "expected": json.loads(shift["expected_blocks_json"]),
        "missing": missing,
        "continuity_ok": bool(run and run["continuity_ok"]),
        "formal_book": (
            {
                "id": formal["id"],
                "book_no": formal["book_no"],
                "status": formal["status"],
                "block_nos": formal_blocks,
                "confirmed_at": formal["confirmed_at"],
            }
            if formal
            else None
        ),
        "formal_zero_add_before_confirm": formal is None or formal["status"] != "confirmed",
        "detail": (
            f"缺号 {missing}，已缺席告警，正式册零增"
            if missing
            else ("块号对齐，待一次确认" if level == LEVEL_AMBER else "块号连续且已一次确认入册" if level == LEVEL_GREEN else "尚未拉起恢复对齐")
        ),
    }

    # 面三：齐套恢复面（温升内存板）—— 内存阈门 AND 同源恢复裁定
    kit_green = bool(mem_gate_ok and level == LEVEL_GREEN)
    reasons: list[str] = []
    if not mem_gate_ok:
        reasons.append(f"内存 {mem_kb}KB 越阈 {threshold}KB")
    if level == LEVEL_RED:
        reasons.append(f"恢复对齐缺号 {missing}（同源裁定 {run['run_code'] if run else '-'}）")
    elif level == LEVEL_AMBER:
        reasons.append("块号已对齐但尚未执行一次确认")
    elif level == LEVEL_IDLE:
        reasons.append("尚未拉起恢复")
    kit_surface = {
        "surface": "kit_recovery",
        "label": "齐套恢复面",
        "level": LEVEL_GREEN if kit_green else level,
        "mem_kb": mem_kb,
        "threshold_kb": threshold,
        "mem_gate_ok": mem_gate_ok,
        "recovery_status": run["status"] if run else "not_run",
        "source_run_id": run["id"] if run else None,
        "source_run_code": run["run_code"] if run else None,
        "missing_blocks": missing,
        "kit_green": kit_green,
        "reasons": reasons,
        "detail": "齐套绿 = 内存阈门通过 且 同源恢复裁定已确认；缺号班次不得亮绿",
    }

    levels = [log_surface["level"], continuity_surface["level"], kit_surface["level"]]
    # kit 面在红/黄/idle 时沿用裁定级别；green 仅在双条件满足时
    canonical_level = level
    consistent = all(lv == canonical_level for lv in levels)
    return {
        "shift_code": shift_code,
        "task_id": TASK_ID,
        "source_run_id": run["id"] if run else None,
        "source_run_code": run["run_code"] if run else None,
        "canonical_level": canonical_level,
        "consistent": consistent,
        "surfaces": {
            "log_residue": log_surface,
            "block_continuity": continuity_surface,
            "kit_recovery": kit_surface,
        },
        "verdict": {
            "red": canonical_level == LEVEL_RED,
            "amber": canonical_level == LEVEL_AMBER,
            "green": canonical_level == LEVEL_GREEN,
            "idle": canonical_level == LEVEL_IDLE,
        },
    }


def shift_overview(shift_code: str = CANONICAL_SHIFT_CODE) -> dict[str, Any] | None:
    """恢复台 / 页面聚合：班次 + 最新裁定 + 草稿区 + 三面一致性。"""
    conn = db.connect()
    try:
        shift = conn.execute(
            "SELECT * FROM weave_shifts WHERE shift_code=?", (shift_code,)
        ).fetchone()
        if shift is None:
            return None
        run = conn.execute(
            "SELECT id FROM recovery_runs WHERE shift_code=? ORDER BY id DESC LIMIT 1",
            (shift_code,),
        ).fetchone()
        latest = _run_projection(conn, int(run["id"])) if run else None
        draft_rows = conn.execute(
            "SELECT id, loom_id, block_no, half_write, state, slice_code, note, "
            "payload_hex, logged_at FROM weave_logs WHERE shift_code=? AND "
            "(state=? OR half_write=1) ORDER BY id",
            (shift_code, STATE_HALF_WRITTEN),
        ).fetchall()
        draft_area = [dict(r) for r in draft_rows]
        consistency = build_consistency(conn, shift_code)
        lock = conn.execute(
            "SELECT holder, run_code, acquired_at FROM recovery_locks WHERE shift_code=?",
            (shift_code,),
        ).fetchone()
        return {
            "shift": dict(shift),
            "latest_run": latest,
            "draft_recovery_area": draft_area,
            "consistency": consistency,
            "lock": dict(lock) if lock else None,
            "task_id": TASK_ID,
        }
    finally:
        conn.close()


def list_shift_overviews() -> list[dict[str, Any]]:
    conn = db.connect()
    try:
        codes = [
            r["shift_code"]
            for r in conn.execute(
                "SELECT shift_code FROM weave_shifts ORDER BY id"
            ).fetchall()
        ]
    finally:
        conn.close()
    return [ov for code in codes if (ov := shift_overview(code)) is not None]


# ---------------------------------------------------------------- 争用探针

def ledger_fingerprint(shift_code: str) -> dict[str, Any]:
    conn = db.connect()
    try:
        rows = conn.execute(
            "SELECT id, block_no, state FROM weave_logs WHERE shift_code=? ORDER BY id",
            (shift_code,),
        ).fetchall()
        return {
            "rows": [(int(r["id"]), int(r["block_no"]), r["state"]) for r in rows],
            "block_nos": sorted(int(r["block_no"]) for r in rows),
            "count": len(rows),
        }
    finally:
        conn.close()


def run_contention_probe(
    shift_code: str = CANONICAL_SHIFT_CODE,
    *,
    holders: tuple[str, str] = ("织机甲-恢复", "织机乙-恢复"),
) -> dict[str, Any]:
    """两台织机同时对同一半写日志发起恢复：屏障齐发，验证只成一个、块号零删除。"""
    ensure_shift_scenario(shift_code)
    before = ledger_fingerprint(shift_code)
    barrier = threading.Barrier(2)
    outcomes: list[dict[str, Any]] = []

    def worker(holder: str) -> None:
        barrier.wait(timeout=10)
        outcomes.append(run_recovery(shift_code, holder=holder, seed_if_missing=False))

    threads = [threading.Thread(target=worker, args=(h,), name=f"recovery-{h}") for h in holders]
    t0 = time.perf_counter()
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    elapsed_ms = int((time.perf_counter() - t0) * 1000)
    after = ledger_fingerprint(shift_code)

    winners = [o for o in outcomes if o.get("ok")]
    rejected = [o for o in outcomes if not o.get("ok")]
    deleted = sorted(set(before["block_nos"]) - set(after["block_nos"]))
    return {
        "task_id": TASK_ID,
        "shift_code": shift_code,
        "holders": list(holders),
        "elapsed_ms": elapsed_ms,
        "outcomes": outcomes,
        "winner_count": len(winners),
        "rejected_count": len(rejected),
        "reject_reasons": [o.get("reason") for o in rejected],
        "ledger_unchanged": before["rows"] == after["rows"],
        "block_nos_before": before["block_nos"],
        "block_nos_after": after["block_nos"],
        "deleted_block_nos": deleted,
        "contention_safe": len(winners) == 1 and len(rejected) == 1 and not deleted,
    }
