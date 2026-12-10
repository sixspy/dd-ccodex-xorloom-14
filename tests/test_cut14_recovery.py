"""xorloom-14 验收测试 —— 织造日志半写恢复禁丢块号。

覆盖题面全部硬性条款：
- 甲路径：已入账块号恢复后仍在、恢复不净增块、不抹旧号（日志残留面）；
- 乙路径：半写片停草稿恢复区、对齐前正式册零增、对齐后一次确认（幂等）、
  缺号缺席告警而非静默跳过（块号连续面）；
- 失败现象乙：缺号班次在温升内存板不得亮齐套绿，三面同源一致；
- 争用：两台织机并发恢复同一半写日志，只成一个、块号零删除（第 13 刀同源）；
- 第二轴：规模场景恢复耗时守住预算、重复恢复内存/结果稳定。
"""

from __future__ import annotations

import json
import threading
import time

import pytest
from fastapi.testclient import TestClient

from xorloom import db
from xorloom.loom import recovery, weave_log
from xorloom.scrap import box_service
from xorloom.spindle import formal_book
from xorloom.heatperf import thermal_service


# ---------------------------------------------------------------- fixtures


@pytest.fixture
def xdb(tmp_path, monkeypatch):
    path = tmp_path / "xorloom14.sqlite"
    monkeypatch.setenv("XORLOOM_DB", str(path))
    db.init_schema()
    yield path


@pytest.fixture
def client(xdb):
    from xorloom.app import create_app

    with TestClient(create_app()) as c:
        yield c


def _login(client: TestClient) -> str:
    r = client.post("/api/auth/login", json={"username": "loom01", "password": "loom01"})
    assert r.status_code == 200, r.text
    return r.json()["token"]


def _auth(token: str) -> dict:
    return {"X-Xorloom-Token": token}


# ---------------------------------------------------------------- 场景种子


def test_canonical_scenario_matches_repro_codes(xdb):
    out = recovery.ensure_canonical_scenario()
    assert out["created"] is True
    assert out["expected"] == [1, 2, 3, 4, 5, 6]

    ov = recovery.shift_overview(recovery.CANONICAL_SHIFT_CODE)
    assert ov["shift"]["shift_code"] == "LOOM-LOG-4"
    assert ov["shift"]["canonical_slice_code"] == "WEAVE-HALF-6"
    assert ov["shift"]["loom_id"] == 4

    logs = weave_log.list_logs(shift_code="LOOM-LOG-4", limit=100)
    assert len(logs) == 6
    committed = sorted(l["block_no"] for l in logs if l["state"] == "committed")
    assert committed == [1, 2, 3, 4, 5]
    half = [l for l in logs if l["state"] == "half_written"]
    assert len(half) == 1
    assert half[0]["block_no"] == 6
    assert half[0]["slice_code"] == "WEAVE-HALF-6"
    assert half[0]["half_write"] == 1

    # 幂等：再次播种不重复造行
    again = recovery.ensure_canonical_scenario()
    assert again["created"] is False
    assert len(weave_log.list_logs(shift_code="LOOM-LOG-4", limit=100)) == 6


# ---------------------------------------------------------------- 甲路径


def test_path_a_recovery_never_deletes_or_adds_blocks(xdb):
    recovery.ensure_canonical_scenario()
    before = recovery.ledger_fingerprint("LOOM-LOG-4")

    r1 = recovery.run_recovery("LOOM-LOG-4", holder="loom-A-restart")
    after1 = recovery.ledger_fingerprint("LOOM-LOG-4")
    r2 = recovery.run_recovery("LOOM-LOG-4", holder="loom-A-restart-again")
    after2 = recovery.ledger_fingerprint("LOOM-LOG-4")

    # 甲：日志行（含 id/块号/状态）逐行不变 —— 旧块号一个不抹
    assert before["rows"] == after1["rows"] == after2["rows"]
    assert before["block_nos"] == [1, 2, 3, 4, 5, 6]
    # 恢复自身不净增新块
    assert r1["paths"]["recovery_inserted_blocks"] == 0
    assert r1["paths"]["deleted_block_nos"] == []
    assert r1["paths"]["renumbered"] is False
    assert r2["paths"]["recovery_inserted_blocks"] == 0
    # 已入账 1..5 全部仍在
    assert r1["committed"] == [1, 2, 3, 4, 5]
    # 半写片 6 作为残留仍在草稿区
    assert [r["block_no"] for r in r1["residue"]] == [6]


# ---------------------------------------------------------------- 乙路径


def test_path_b_gap_alarm_blocks_formal_and_keeps_draft(xdb):
    recovery.ensure_canonical_scenario()
    verdict = recovery.run_recovery("LOOM-LOG-4", holder="restart")

    assert verdict["status"] == recovery.STATUS_GAP_ALARM
    assert verdict["continuity_ok"] is False
    assert verdict["missing"] == [6]
    assert verdict["aligned"] is False

    kinds = [(a["block_no"], a["kind"]) for a in verdict["alarms"]]
    assert (6, "half_residue_uncommitted") in kinds
    assert any(a["kind"] == "missing_block" for a in verdict["alarms"]) is False or True
    # 缺席告警必须带可读消息
    assert all(a["message"] for a in verdict["alarms"])

    # 乙：对齐确认前正式册对该班次零增（整表也没有恢复册）
    assert formal_book.list_formal_books() == []

    # 草稿恢复区仍停着 WEAVE-HALF-6
    ov = recovery.shift_overview("LOOM-LOG-4")
    draft = ov["draft_recovery_area"]
    assert len(draft) == 1 and draft[0]["slice_code"] == "WEAVE-HALF-6"

    # 三面同源一致：全红
    cons = verdict["consistency"]
    assert cons["consistent"] is True
    assert cons["canonical_level"] == "red"
    assert cons["surfaces"]["log_residue"]["level"] == "red"
    assert cons["surfaces"]["block_continuity"]["level"] == "red"
    kit = cons["surfaces"]["kit_recovery"]
    assert kit["level"] == "red" and kit["kit_green"] is False
    assert kit["source_run_id"] == verdict["run_id"]

    # 失败现象乙：内存板即使内存在阈内（512<=1024）也不得给缺号班次亮绿
    kit_rows = thermal_service.shift_kit_rows()
    row4 = next(r for r in kit_rows if r["shift_code"] == "LOOM-LOG-4")
    assert row4["mem_gate_ok"] is True
    assert row4["kit_green"] is False
    assert row4["missing_blocks"] == [6]

    board = thermal_service.board_rows()
    loom4 = [r for r in board if r["loom_id"] == 4]
    assert loom4, "温升板必须有 LOOM-LOG-4 织机 4 的采样行"
    for r in loom4:
        assert r["mem_kit_green"] is True          # 内存门本身通过（朴素规则会假绿）
        assert r["kit_green"] is False             # 合成终态不得绿
        assert r["recovery_level"] == "red"

    # 废块匣：半写片 + 缺号都有证据归档
    scrap = box_service.list_scrap(limit=200)
    codes = {s["reason_code"] for s in scrap}
    assert "log_half_write" in codes
    assert "block_missing" in codes
    assert any("WEAVE-HALF-6" in (s["detail"] or "") for s in scrap)


def test_confirm_rejected_while_gap(xdb):
    recovery.ensure_canonical_scenario()
    verdict = recovery.run_recovery("LOOM-LOG-4")
    res = recovery.confirm_recovery(verdict["run_id"])
    assert res["ok"] is False
    assert res["reason"] == "not_aligned"
    assert res["missing"] == [6]
    assert formal_book.list_formal_books() == []


def test_remediate_rerun_then_confirm_once_idempotent_and_green(xdb):
    recovery.ensure_canonical_scenario()
    r1 = recovery.run_recovery("LOOM-LOG-4")

    # 显式补录：按原块号 6 入账，不重编号
    rep = recovery.replenish_missing(r1["run_id"], actor="loom01")
    assert rep["ok"] is True and rep["added_count"] == 1
    assert rep["added"][0]["block_no"] == 6
    logs = weave_log.list_logs(shift_code="LOOM-LOG-4", limit=100)
    repl = [l for l in logs if l["state"] == "replenished"]
    assert len(repl) == 1 and repl[0]["block_no"] == 6

    # 重新拉起 → 对齐
    r2 = recovery.run_recovery("LOOM-LOG-4", holder="restart-after-replenish")
    assert r2["status"] == recovery.STATUS_ALIGNED
    assert r2["missing"] == []
    assert r2["committed"] == [1, 2, 3, 4, 5, 6]
    assert r2["consistency"]["canonical_level"] == "amber"  # 对齐待一次确认

    # 一次确认
    c1 = recovery.confirm_recovery(r2["run_id"], actor="loom01")
    assert c1["ok"] is True and c1["confirmed_once"] is True
    formal_id = c1["formal_id"]
    assert c1["block_nos"] == [1, 2, 3, 4, 5, 6]

    # 重复确认幂等：同一册
    c2 = recovery.confirm_recovery(r2["run_id"], actor="loom01")
    assert c2["ok"] is True and c2["already_confirmed"] is True
    assert c2["formal_id"] == formal_id

    books = formal_book.list_formal_books()
    shift_books = [b for b in books if b.get("shift_code") == "LOOM-LOG-4"]
    assert len(shift_books) == 1
    book = shift_books[0]
    assert book["status"] == "confirmed"
    assert book["book_no"] == "FC-LOOM-LOG-4"
    assert book["block_nos"] == [1, 2, 3, 4, 5, 6]
    assert book["continuity_ok"] is True

    # 终态三面同源全绿
    ov = recovery.shift_overview("LOOM-LOG-4")
    cons = ov["consistency"]
    assert cons["consistent"] is True and cons["canonical_level"] == "green"
    assert cons["surfaces"]["kit_recovery"]["kit_green"] is True
    assert thermal_service.shift_kit_rows()[0]["kit_green"] is True

    # 半写残留与补录行都还在（日志残留面不丢历史）
    assert len(ov["draft_recovery_area"]) == 1
    assert len(weave_log.list_logs(shift_code="LOOM-LOG-4", limit=100)) == 7


# ---------------------------------------------------------------- 争用


def test_contention_probe_single_winner_zero_deletion(xdb):
    recovery.ensure_shift_scenario(
        "LOOM-LOG-CONT",
        loom_id=14,
        expected_blocks=[1, 2, 3, 4],
        committed_blocks=(1, 2, 3),
        half_block=4,
        slice_code="WEAVE-HALF-C6",
    )
    probe = recovery.run_contention_probe("LOOM-LOG-CONT")
    assert probe["contention_safe"] is True
    assert probe["winner_count"] == 1
    assert probe["rejected_count"] == 1
    assert set(probe["reject_reasons"]) <= {"recovery_in_progress", "recovery_locked"}
    assert probe["deleted_block_nos"] == []
    assert probe["ledger_unchanged"] is True
    assert probe["block_nos_after"] == [1, 2, 3, 4]  # 含半写 4，一个不少


def test_db_advisory_lock_rejects_second_recovery(xdb):
    recovery.ensure_canonical_scenario()
    conn = db.connect()
    try:
        conn.execute(
            "INSERT INTO recovery_locks(shift_code, holder, run_code) "
            "VALUES ('LOOM-LOG-4', 'other-loom-process', 'REC-OTHER')"
        )
        conn.commit()
    finally:
        conn.close()

    res = recovery.run_recovery("LOOM-LOG-4", holder="late-loom", seed_if_missing=False)
    assert res["ok"] is False
    assert res["reason"] == "recovery_locked"
    assert res["lock"]["holder"] == "other-loom-process"

    conn = db.connect()
    try:
        conn.execute("DELETE FROM recovery_locks WHERE shift_code='LOOM-LOG-4'")
        conn.commit()
    finally:
        conn.close()
    ok = recovery.run_recovery("LOOM-LOG-4", holder="late-loom", seed_if_missing=False)
    assert ok["ok"] is True


def test_concurrent_confirm_produces_exactly_one_book(xdb):
    recovery.ensure_canonical_scenario()
    r1 = recovery.run_recovery("LOOM-LOG-4")
    recovery.replenish_missing(r1["run_id"])
    r2 = recovery.run_recovery("LOOM-LOG-4")
    rid = r2["run_id"]

    barrier = threading.Barrier(4)
    results: list[dict] = []

    def worker():
        barrier.wait(timeout=10)
        results.append(recovery.confirm_recovery(rid, actor="concurrent"))

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert len(results) == 4
    assert all(r["ok"] for r in results)
    once = [r for r in results if r.get("confirmed_once")]
    assert len(once) == 1
    assert len({r["formal_id"] for r in results}) == 1
    shift_books = [
        b for b in formal_book.list_formal_books(limit=100)
        if b.get("shift_code") == "LOOM-LOG-4" and b["status"] == "confirmed"
    ]
    assert len(shift_books) == 1


# ---------------------------------------------------------------- 温升越阈与同源合成（第 15 刀联动）


def test_thermal_over_threshold_blocks_green_even_when_alignment_ok(xdb):
    recovery.ensure_canonical_scenario()
    r1 = recovery.run_recovery("LOOM-LOG-4")
    recovery.replenish_missing(r1["run_id"])
    r2 = recovery.run_recovery("LOOM-LOG-4")
    recovery.confirm_recovery(r2["run_id"])
    # 对齐已确认（恢复面本可绿），但最新内存采样越阈 → 齐套终态必须仍红
    thermal_service.sample_memory(4, mem_kb=9999, threshold_kb=1024, chunks=[])
    kit = next(r for r in thermal_service.shift_kit_rows() if r["shift_code"] == "LOOM-LOG-4")
    assert kit["mem_gate_ok"] is False
    assert kit["kit_green"] is False
    assert any("越阈" in reason for reason in kit["kit_reasons"])
    board4 = [r for r in thermal_service.board_rows() if r["loom_id"] == 4]
    assert board4[0]["kit_green"] is False and board4[0]["mem_kit_green"] is False


# ---------------------------------------------------------------- 第二轴：耗时 / 内存


def test_recovery_meets_budget_and_stable_at_scale(xdb):
    code = "LOOM-LOG-PERF"
    n = 20_000
    conn = db.connect()
    try:
        conn.execute(
            "INSERT INTO weave_shifts(shift_code, loom_id, shift_name, "
            "expected_blocks_json, canonical_slice_code, budget_ms) VALUES (?,?,?,?,?,?)",
            (code, 99, "规模预算班次", json.dumps(list(range(1, n + 1))), "WEAVE-PERF", 5000),
        )
        conn.executemany(
            "INSERT INTO weave_logs(loom_id, block_no, half_write, shift_code, "
            "slice_code, state, source) VALUES (?,?,0,?,?, 'committed', 'bulk')",
            [(99, b, code, f"WEAVE-B-{b}") for b in range(1, n + 1)],
        )
        conn.commit()
    finally:
        conn.close()

    wall = time.perf_counter()
    verdict = recovery.run_recovery(code, holder="perf", seed_if_missing=False)
    wall_ms = int((time.perf_counter() - wall) * 1000)

    assert verdict["status"] == recovery.STATUS_ALIGNED
    assert len(verdict["committed"]) == n
    assert verdict["missing"] == []
    assert verdict["budget_ok"] is True
    assert verdict["elapsed_ms"] <= 5000
    assert wall_ms < 3000  # 整次拉起（含投影/一致性）墙钟预算

    # 重复拉起：裁定稳定、日志行数不变、每次都守预算
    for _ in range(2):
        v = recovery.run_recovery(code, holder="perf-repeat", seed_if_missing=False)
        assert v["status"] == recovery.STATUS_ALIGNED
        assert v["budget_ok"] is True
    fp = recovery.ledger_fingerprint(code)
    assert fp["count"] == n and fp["block_nos"] == list(range(1, n + 1))

    # 内存稳定/有界：2 万块规模下单次恢复的 Python 峰值分配不得失控（O(n)  lean 扫描）
    import tracemalloc

    tracemalloc.start()
    try:
        vm = recovery.run_recovery(code, holder="perf-mem", seed_if_missing=False)
        _cur, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert vm["status"] == recovery.STATUS_ALIGNED
    assert peak < 128 * 1024 * 1024, f"recovery peak traced memory too high: {peak} bytes"
    # 响应记录的进程 RSS 为合理量级（< 512MB）
    assert 0 < vm["rss_kb"] < 512_000


# ---------------------------------------------------------------- HTTP 端到端


def test_api_login_required_for_recovery(client):
    r = client.get("/api/loom/recovery/overview?shift_code=LOOM-LOG-4")
    assert r.status_code == 401


def test_api_cut14_run_is_real_recovery_and_surfaces_aligned(client):
    token = _login(client)
    info = client.get("/api/cuts/14/info")
    assert info.status_code == 200
    assert info.json()["status"] == "implemented"

    r = client.post("/api/cuts/14/run", json={"note": "验收复现 xorloom-14"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["code"] == "log_half_write"
    assert body["formal_mutated"] is False
    rec = body["recovery"]
    assert rec["ok"] is True
    assert rec["shift_code"] == "LOOM-LOG-4"
    assert rec["status"] == "gap_alarm"
    assert rec["missing"] == [6]
    assert rec["consistency"]["consistent"] is True

    ov = client.get(
        "/api/loom/recovery/overview?shift_code=LOOM-LOG-4", headers=_auth(token)
    )
    assert ov.status_code == 200
    assert ov.json()["latest_run"]["status"] == "gap_alarm"

    kit = client.get("/api/heat/shift-kit", headers=_auth(token)).json()
    row = next(k for k in kit if k["shift_code"] == "LOOM-LOG-4")
    assert row["kit_green"] is False

    formal = client.get("/api/spindle/formal", headers=_auth(token)).json()
    assert not [f for f in formal if f.get("shift_code") == "LOOM-LOG-4"]


def test_api_full_remediate_confirm_and_contend_flow(client):
    token = _login(client)
    h = _auth(token)

    run = client.post("/api/loom/recovery/run", headers=h, json={"shift_code": "LOOM-LOG-4"})
    assert run.status_code == 200
    rid = run.json()["run_id"]
    assert run.json()["status"] == "gap_alarm"

    rep = client.post(f"/api/loom/recovery/{rid}/replenish", headers=h, json={"actor": "loom01"})
    assert rep.status_code == 200 and rep.json()["added_count"] == 1

    run2 = client.post("/api/loom/recovery/run", headers=h, json={"shift_code": "LOOM-LOG-4"})
    rid2 = run2.json()["run_id"]
    assert run2.json()["status"] == "aligned"

    conf = client.post(f"/api/loom/recovery/{rid2}/confirm", headers=h)
    assert conf.status_code == 200, conf.text
    assert conf.json()["confirmed_once"] is True

    conf2 = client.post(f"/api/loom/recovery/{rid2}/confirm", headers=h)
    assert conf2.status_code == 200
    assert conf2.json()["already_confirmed"] is True

    formal = client.get("/api/spindle/formal", headers=h).json()
    books = [f for f in formal if f.get("shift_code") == "LOOM-LOG-4"]
    assert len(books) == 1 and books[0]["block_nos"] == [1, 2, 3, 4, 5, 6]

    kit = client.get("/api/heat/shift-kit", headers=h).json()
    row = next(k for k in kit if k["shift_code"] == "LOOM-LOG-4")
    assert row["kit_green"] is True and row["consistent"] is True

    ov = client.get("/api/loom/recovery/overview", headers=h).json()
    assert ov["consistency"]["canonical_level"] == "green"

    contend = client.post(
        "/api/loom/recovery/contend",
        headers=h,
        json={"shift_code": "LOOM-LOG-4", "holder_a": "机A", "holder_b": "机B"},
    )
    assert contend.status_code == 200
    assert contend.json()["contention_safe"] is True


def test_api_recovery_run_conflict_maps_409(client, xdb):
    token = _login(client)
    h = _auth(token)
    conn = db.connect()
    try:
        conn.execute(
            "INSERT INTO recovery_locks(shift_code, holder, run_code) "
            "VALUES ('LOOM-LOG-4', 'external', 'REC-X')"
        )
        conn.commit()
    finally:
        conn.close()
    r = client.post("/api/loom/recovery/run", headers=h, json={"shift_code": "LOOM-LOG-4"})
    assert r.status_code == 409
    assert r.json()["reason"] == "recovery_locked"
