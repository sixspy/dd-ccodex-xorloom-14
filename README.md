# Xorloom（45）— 数控主轴黑匣

**所属领域**：系统与存储  
**子方向**：畸形字节流对抗编解码（定长梳状块 COMB + 异或校验带）

## 启动

```bash
docker compose up -d --build
```

浏览器访问 [http://127.0.0.1:14924](http://127.0.0.1:14924)  
默认账号：`loom01` / `loom01`

本地开发（免容器）：

```bash
pip install -r requirements.txt
export XORLOOM_DB=data/xorloom.sqlite
uvicorn xorloom.app:app --app-dir backend --reload --port 14911
```

## 页面

登录、日志恢复（xorloom-14 主控台）、梳状块投喂、切削迹预览、正式切削册、废块匣、温升内存板

## 测试

```bash
pytest -q                       # 40 项（含 tests/test_cut14_recovery.py 14 项验收）
PYTHONPATH=backend python scripts/repro_xorloom14.py   # xorloom-14 一键复现自检（22 项）
```

## 帧机理

固定宽度 COMB 头（32 字节）+ 定宽 TOTH 齿记录；末字节为异或校验带。  
非 TLV、非 SLIP/COBS、非分片位图。十五刀见 `CUTS.md`。

---

## xorloom-14：织造日志半写恢复禁丢块号（主链路）

**复现条件**：班次 `LOOM-LOG-4`、日志片 `WEAVE-HALF-6`；日志写到半截被掐断，
半写中断后再拉起；恢复前块号序列已知为 `[1,2,3,4,5,6]`。
应用启动（或 `POST /api/cuts/14/run`）会幂等播种该场景并完成首次拉起恢复。

两条路径严格分离、不得混用：

- **甲路径 · 日志残留面（入账保全）**：恢复对 `weave_logs` 只读不删、不改块号。
  已入账块号 `1..5` 恢复后原样仍在；半写片 `WEAVE-HALF-6`（块号 6）作为
  `half_written` 残留停在草稿恢复区；恢复本身只写裁定/告警/废块证据，
  **不净增新块、不抹旧号、不重编号**。
- **乙路径 · 块号连续面 / 齐套恢复面（对齐确认）**：以 `weave_shifts.expected_blocks_json`
  为对齐基准。块号 6 仅有半写残留、无完整入账 → 裁定 `gap_alarm`、缺号 `[6]`，
  写 `recovery_alarms` 缺席告警；对齐确认前 `formal_cuts` 对该班次**零增**。
  显式补录（按原块号）并重新对齐为 `aligned` 后，`POST /api/loom/recovery/{run_id}/confirm`
  做**且仅做一次**确认入册（条件更新 + 班次 confirmed 部分唯一索引 + 幂等返回）。

**三面同源一致**：日志残留面、块号连续面、温升内存板齐套恢复面的级别全部取自同一条
`recovery_runs` 裁定（`GET /api/loom/recovery/overview` 的 `consistency`）。
温升板的权威 `kit_green = 内存阈门通过 AND 同源恢复裁定已确认`——
因此缺号班次即使内存 `512KB ≤ 1024KB` 也亮红（修复失败现象乙的假绿）；
内存越阈（第 15 刀）同样压绿。

**争用（第 13 刀同源）**：进程内 per-shift 非阻塞锁 + SQLite `recovery_locks` 行锁双闸。
`POST /api/loom/recovery/contend` 以屏障让两台织机并发恢复同一半写日志：
恰一个生效、另一个 `recovery_in_progress/recovery_locked`（HTTP 409），
且结构上无任何删除路径，块号不会“被各删一次”。

**第二轴（耗时/内存）**：对齐只取块号/状态小列、单次顺序扫描 O(n)，不堆积载荷；
耗时与 RSS/峰值写入裁定并对照班次预算（默认 2000ms，`budget_ok`）。
`tests/test_cut14_recovery.py` 含 2 万块规模的预算与稳定性用例。

### 主要 API（均需 `X-Xorloom-Token`，`/api/cuts/14/run` 除外）

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| POST | `/api/auth/login` | loom01 / loom01 登录取 token |
| POST | `/api/cuts/14/run` | 一键复现：播种 LOOM-LOG-4/WEAVE-HALF-6 并拉起恢复，返回三面裁定 |
| GET | `/api/loom/recovery/overview?shift_code=LOOM-LOG-4` | 班次总览：最新裁定、草稿恢复区、三面同源一致性 |
| GET | `/api/loom/recovery/shifts` | 全部班次恢复总览 |
| POST | `/api/loom/recovery/run` | 拉起恢复（只读对齐 + 缺席告警，不确认入册）；锁冲突 409 |
| POST | `/api/loom/recovery/{run_id}/replenish` | 显式按原块号补录缺号（独立审计动作） |
| POST | `/api/loom/recovery/{run_id}/confirm` | 对齐后一次确认入册；重复请求幂等 |
| POST | `/api/loom/recovery/contend` | 双织机并发争用探针 |
| GET | `/api/heat/shift-kit` | 班次齐套恢复板（同源合成绿/红） |
| GET | `/api/heat/board` | 内存采样流（叠加班次同源齐套终态） |
| GET | `/api/spindle/formal` | 正式切削册（含班次块序列） |
| GET | `/api/scrap/box` | 废块匣（`log_half_write` / `block_missing` 证据） |
| GET | `/api/spindle/traces` | 切削迹预览 |

页面：登录 →「日志恢复」主控台可点完 ①拉起 → ②补录重对齐 → ③一次确认全流程；
「正式切削册」红/绿横幅与块序列、「温升内存板」班次齐套表、「废块匣」半写与缺号证据、
「切削迹预览」均为真实数据驱动。已用 Playwright + Chromium 对五个收工页面与红→绿
全流程做过真实浏览器核验（13 项断言全过、零控制台错误）。

### 失败现象与修复对照

| 题面现象 | 修复前（母仓桩） | 修复后 |
| --- | --- | --- |
| 甲：半写恢复后正式册丢块号还显示连续 | cut14 仅 `pending` 空桩，无恢复/对齐 | 日志只读保全 + 序列对齐，缺号 `[6]` 告警且正式册零增；补录后原号 `[1..6]` 一次入册 |
| 乙：温升板把缺号班次标成恢复齐套绿 | `kit_green` 只看内存阈 | 齐套绿 AND 同源恢复 confirmed，缺号即红，三面同裁定 |
| 争用：两织机同恢复，块号各删一次 | 无恢复链路、无锁 | 双闸互斥只成一个；恢复路径无删除/重编号，指纹不变 |
| 只过功能不算完 | — | 14 项 pytest（含并发/幂等/2 万块预算内存）+ 22 项复现脚本 + 真实浏览器五页面核验 |
