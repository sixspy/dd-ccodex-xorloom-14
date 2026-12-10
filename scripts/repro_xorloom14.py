#!/usr/bin/env python3
"""xorloom-14 一键复现与自检：织造日志半写恢复禁丢块号。

用法（免容器）：

    PYTHONPATH=backend python scripts/repro_xorloom14.py

可通过环境变量 XORLOOM_DB 指定数据库；默认使用临时库，不污染仓库。
脚本按题面条件构造 班次 LOOM-LOG-4 / 日志片 WEAVE-HALF-6（恢复前序列 [1..6]），
依次验证：
  甲路径：恢复前后日志块号指纹不变、恢复不净增块、不抹旧号；
  乙路径：缺号 [6] 缺席告警、对齐前正式册零增、三面同源红；
          显式补录原号 → 重新对齐 → 一次确认 → 重复确认幂等 → 三面同源绿；
  争用：两台织机并发恢复同一半写日志，只成一个、块号零删除。
任一条 invariant 失败则以非零码退出。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

os.environ.setdefault("XORLOOM_DB", str(Path(tempfile.gettempdir()) / "xorloom14_repro.sqlite"))

from xorloom import db  # noqa: E402
from xorloom.loom import recovery  # noqa: E402
from xorloom.spindle import formal_book  # noqa: E402

failures: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    if not cond:
        failures.append(name)


def main() -> int:
    db.init_schema()
    print(f"XORLOOM_DB = {os.environ['XORLOOM_DB']}")
    print("=" * 72)

    # ---- 场景：LOOM-LOG-4 / WEAVE-HALF-6，半写中断后拉起 ----
    recovery.ensure_canonical_scenario()
    before = recovery.ledger_fingerprint(recovery.CANONICAL_SHIFT_CODE)
    check("场景播种：已知序列 [1..6]，已入账 1..5 + 半写片 6",
          before["block_nos"] == [1, 2, 3, 4, 5, 6],
          f"block_nos={before['block_nos']}")

    v1 = recovery.run_recovery(recovery.CANONICAL_SHIFT_CODE, holder="repro-restart")
    after1 = recovery.ledger_fingerprint(recovery.CANONICAL_SHIFT_CODE)

    # ---- 甲路径：入账块号保全 ----
    check("甲-日志指纹逐行不变（不删/不改块号）", before["rows"] == after1["rows"])
    check("甲-恢复不净增新块", v1["paths"]["recovery_inserted_blocks"] == 0)
    check("甲-无删除块号", v1["paths"]["deleted_block_nos"] == [])
    check("甲-已入账 1..5 仍在", v1["committed"] == [1, 2, 3, 4, 5])
    check("甲-半写片 WEAVE-HALF-6 留草稿恢复区",
          [r["slice_code"] for r in v1["residue"]] == ["WEAVE-HALF-6"])

    # ---- 乙路径：缺号告警 + 正式册零增 + 三面同源红 ----
    check("乙-裁定 gap_alarm，缺号 [6]", v1["status"] == "gap_alarm" and v1["missing"] == [6])
    check("乙-缺号有缺席告警（非静默跳过）",
          any(a["block_no"] == 6 for a in v1["alarms"]))
    check("乙-对齐前正式册对本班零增",
          not [b for b in formal_book.list_formal_books(limit=100)
               if b.get("shift_code") == "LOOM-LOG-4"])
    c1 = v1["consistency"]
    check("乙-三面同源一致且全红",
          c1["consistent"] and c1["canonical_level"] == "red",
          f"run={c1['source_run_code']}")
    check("乙-温升板缺号班次齐套终态为红（失败现象乙已修）",
          c1["surfaces"]["kit_recovery"]["kit_green"] is False)
    check("第二轴-对齐耗时守住 2000ms 预算",
          v1["budget_ok"] and v1["elapsed_ms"] <= v1["budget_ms"],
          f"{v1['elapsed_ms']}ms / {v1['budget_ms']}ms, rss={v1['rss_kb']}KB")

    # ----  remediation：按原号补录 → 重对齐 → 一次确认 → 幂等 ----
    rep = recovery.replenish_missing(v1["run_id"], actor="repro-operator")
    check("补录-仅补原块号 6（不重编号）",
          rep["added_count"] == 1 and rep["added"][0]["block_no"] == 6)
    v2 = recovery.run_recovery(recovery.CANONICAL_SHIFT_CODE, holder="repro-rerun")
    check("重对齐-aligned，序列 [1..6] 连续",
          v2["status"] == "aligned" and v2["committed"] == [1, 2, 3, 4, 5, 6])

    c_ok = recovery.confirm_recovery(v2["run_id"], actor="repro-operator")
    check("确认-一次确认入册", c_ok.get("confirmed_once") is True and c_ok["formal_id"] == 1)
    c_again = recovery.confirm_recovery(v2["run_id"], actor="repro-operator")
    check("确认-重复请求幂等返回同一册",
          c_again.get("already_confirmed") is True and c_again["formal_id"] == c_ok["formal_id"])
    books = [b for b in formal_book.list_formal_books(limit=100)
             if b.get("shift_code") == "LOOM-LOG-4" and b["status"] == "confirmed"]
    check("终态-正式册仅一本且块序列 [1..6]",
          len(books) == 1 and books[0]["block_nos"] == [1, 2, 3, 4, 5, 6])
    c2 = recovery.shift_overview("LOOM-LOG-4")["consistency"]
    check("终态-三面同源一致且全绿",
          c2["consistent"] and c2["canonical_level"] == "green"
          and c2["surfaces"]["kit_recovery"]["kit_green"] is True)
    after_green = recovery.ledger_fingerprint(recovery.CANONICAL_SHIFT_CODE)
    check("终态-原始 6 行（含 WEAVE-HALF-6 半写行）逐行不变，另增 1 条补录行",
          after_green["count"] == 7 and after_green["rows"][:6] == before["rows"]
          and after_green["rows"][6][2] == "replenished",
          f"rows={after_green['rows']}")
    check("终态-去重块号覆盖 1..6，无丢失",
          sorted(set(after_green["block_nos"])) == [1, 2, 3, 4, 5, 6])

    # ---- 争用：两台织机同时恢复同一半写日志（独立班次） ----
    recovery.ensure_shift_scenario(
        "LOOM-LOG-CONT", loom_id=24, expected_blocks=[1, 2, 3],
        committed_blocks=(1, 2), half_block=3, slice_code="WEAVE-HALF-C6",
    )
    probe = recovery.run_contention_probe("LOOM-LOG-CONT")
    check("争用-仅一个恢复生效、一个被拒",
          probe["winner_count"] == 1 and probe["rejected_count"] == 1,
          f"reasons={probe['reject_reasons']}")
    check("争用-块号零删除、日志指纹不变",
          probe["contention_safe"] and probe["deleted_block_nos"] == []
          and probe["ledger_unchanged"])

    print("=" * 72)
    if failures:
        print(f"RESULT: FAIL ({len(failures)} 项): {failures}")
        return 1
    print("RESULT: ALL CHECKS PASSED —— 日志写一半拉起来，块号一个都不能丢。")
    print("裁定样例：", json.dumps(
        {"red_run": v1["run_code"], "confirmed_run": v2["run_code"],
         "formal": "FC-LOOM-LOG-4"}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
