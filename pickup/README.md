# 拼接工位 · 两单并发领样配片与验算回读

本目录是对主仓库 `xianyue-paperfold-S12` 纸样批次（180 条确定性合成观测，
由 `backend/src/domain/fixture.py:sample_rows()` 生成，即 `SEED_DEMO` 首装的同一批数据）
执行班次领样规则的完整、可复算交付物。计算复用已获批运行的同一套 OPTICS 管线与参数
（`xi=0.07`、`seed=21663`、`min_samples=7`、`max_eps=0.85`、xi 提取、
支持半径 `max(0.075, 核心距离 0.9 分位 × 1.45)`、比例 `≤1` 归族），
放行门槛沿用 `backend/src/domain/decision.py` 的 `holdout_supported_share >= 0.70`。

## 本轮结论（按领样单回读）

| 领样单 | 登记序/时刻 | 申报系列 | 槽位 | 性质 | 发片纸样号 | 重分群家族 | 支持比 | 对族 |
|---|---:|---|---|---|---|---|---:|---|
| `LY-20261202-01` | 1 / 08:40:05 | `XY-1` + `XY-2` | XY-1 | 已领锁定 | `xy-fold-001` | F3 | 0.3086 | **F3=F3 ✅** |
| `LY-20261202-01` |  |  | XY-2 | 拟领重配 | `xy-fold-104` | F3 | 0.1963 |  |
| `LY-20261202-02` | 2 / 08:40:07 | `XY-2` + `XY-3` | XY-2 | 拟领重配 | `xy-fold-008` | F1 | 0.1183 | **F1=F1 ✅** |
| `LY-20261202-02` |  |  | XY-3 | 已领锁定 | `xy-fold-009` | F1 | 0.5152 |  |

- 批次 SHA-256：`a0971042fafb5e7385edcec5fdb0ca126a41b9b0cbb641b7a0bedfe18fed8cee`。
- 获批基线（未移出任何样片）：`holdout_supported_share = 1.0000`（门槛 0.70），3 个家族：
  F1 密排平折（代表 `xy-fold-032`，跨度中位 ~209.9 mm）、F2 中间型（`xy-fold-157`，~281.4 mm）、
  F3 松散大弧（`xy-fold-067`，~397.1 mm）；另有 5 张边缘偏差大的游离样（`xy-fold-029/062/095/128/161`）不归族。
- **原配法联合校验不合格**：原配法中两单的 XY-2 槽都指向 `xy-fold-008`
  （同一张纸样被两单重复申领）；且 LY-01 已领的 `xy-fold-001` 重分群后属 F3，
  原配 XY-2 片 `xy-fold-008` 属 F1，该对不同族。原口径下归族率仍为 1.0000，门槛本身未破。
- **重配**：已领 `xy-fold-001`、`xy-fold-009` 锁定不换；两个未领 XY-2 槽在
  “原参考拟合组内同系列样片”候选域（各 24 张）中做确定性枚举，共 576 个组合、
  46 个可行；按“四片唯一 + 两单各自同族 + 归族率达标”筛选，以
  “四片重分群支持比之和最小、再按纸样号字典序”选优，得
  LY-01/XY-2=`xy-fold-104`（F3）、LY-02/XY-2=`xy-fold-008`（F1）。
- **最终验算口径**：4 张片全部属于原 144 行参考拟合组，一并移出后拟合组为 140 行；
  原 36 行留出留样零移出，重拟合模型 `holdout_supported_share = 1.0000 ≥ 0.70`；
  新家族 F1（55 成员，半径 0.116547，代表 `xy-fold-032`）、
  F2（36 成员，半径 0.307260，代表 `xy-fold-157`）、
  F3（44 成员，半径 0.596055，代表 `xy-fold-067`）。
- **并发扣片台账**：4 张纸样各扣片一次（2 笔前期已领 + 2 笔重配新发）；
  4 个请求键各重试 2 次共 8 次重放，全部回读同一配片、零新增扣片；
  模拟陈旧并发申领 `xy-fold-008`（新请求键）被台账以 `PieceAlreadyIssued` 拒绝。
  台账 13 个事件与 13 项自检全部通过。
- 两单均可发，未触发“无法两单都发 → 按登记先后只发合格单”的兜底；
  该兜底分支（含联合无解时 rank-1 先发、rank-2 暂缓）由
  `backend/tests/test_pickup.py::test_priority_fallback_issues_only_qualified_earlier_order` 固化验证。

## 文件清单

| 路径 | 作用 |
|---|---|
| `scenario_orders.json` | 两单领样登记（申报系列、原配法、已领锁定、登记序/时刻、台账演练键） |
| `xianyue-paperfold-S12.csv` | 与种子同源的 180 行批次 CSV（脚本每次按 `fixture.sample_rows()` 重写） |
| `reports/pickup-readback.md` | 按领样单回读的中文报告（配片表 + 全部验算依据 + 台账审计） |
| `reports/pickup-readback.json` | 机器可读完整回读包（基线复算、原配校验、搜索统计、最终重分群、台账、自检） |
| `reports/pickup-pieces.csv` | 4 个槽位的配片与验算字段（家族/支持比/半径/代表样/几何） |
| `reports/pickup-ledger.csv` | 扣片台账事件流水（含重试重放与重复申领拒绝） |
| `../backend/src/domain/pickup.py` | 纯领域引擎：移除感知重分群、登记校验、联合校验、确定性重配、登记优先兜底、幂等台账 |
| `../backend/scripts/pickup_readback.py` | 回读生成 CLI（复算获批管线 → 仲裁 → 台账演练 → 写四份产物） |
| `../backend/tests/test_pickup.py` | 9 个 pytest 用例，覆盖全部规则分支与不变量 |
| `../backend/conftest.py` | 保证从仓库任意位置运行 pytest 可导入 `src` |

## 规则到实现的对应

1. **同一批纸样、每单两个不同系列、各领一张拟合样**：`validate_register` 强制
   `series_pair` 恰为两个不同系列且原配片属于所报系列；重配候选域默认
   `original_fit_group`（原 144 行参考拟合组），保证领的是“拟合样”。
2. **试拼用坏 → 已领+拟领一并移出原拟合组重分群**：`recluster(rows, removed_ids)`
   沿用 `algorithm.evaluate` 的确定性划分与全部参数，仅把移出片从拟合用参考集剔除后
   重新缩放、拟合 OPTICS 并重建支持半径；移出片本身仍按新家族打分以判定对族。
3. **每对仍同族 + 原留样归族率达原门槛才发**：`check_configuration` 同时校验
   两单各自两片同属一个非 `unassigned` 家族、`holdout_supported_share_raw >= 0.70`、
   四片唯一；门槛常量直接取自 `domain.decision.RULE`。
4. **两单并发、原配法不合格就重配**：`run_pickup` 先校验 `original_picks` 的联合口径；
   不合格时 `search_joint` 枚举未领槽位（已领槽位固定），按既定目标选优。
5. **无法两单都发按登记先后发合格单**：联合搜索无可行解时 `resolve_priority`
   按 `sequence` 逐单在全局已扣片集合上求解，合格即发、不合格暂缓。
6. **已领样不换**：`already_collected[series]` 必须等于该槽 `original_picks`，
   搜索中作为固定键，候选还排除全部锁定片。
7. **同一张纸样只发一次 / 重试不重复扣片**：`PickupLedger` 以请求键幂等、
   以纸样号去重；同键重试返回缓存配片并记 `retry_replay`（`deducted=false`），
   异键重复申领抛 `PieceAlreadyIssued` 并记 `duplicate_rejected`。
8. **按领样单回读配片和验算依据**：`pickup-readback.md/.json` 与两份 CSV
   均以 `order_id` 为主线回读，并附 SHA-256、参数、家族表、支持比、搜索组合数与台账。

## 复现

```bash
# 生成/刷新本目录全部产物（无需 PostgreSQL/Redis/Docker）
python3 /workspace/backend/scripts/pickup_readback.py

# 指定登记或输出目录
python3 /workspace/backend/scripts/pickup_readback.py \
  --register /workspace/pickup/scenario_orders.json \
  --out-dir /workspace/pickup/reports

# 规则与不变量测试（9 项，约 30 秒，含一次 CLI 子进程端到端）
PYTHONPATH=/workspace/backend \
  python3 -m pytest /workspace/backend/tests/test_pickup.py -q
```

预期：脚本退出码 0，输出 `mode=repaired_joint`、两单均在 `issued_orders`、
`fidelity_passed=true`、`ledger_drill_passed=true`；测试 `9 passed`。

## 口径说明（便于复核）

- “原留样归族率”按获批算法的同一确定性留出集（固定种子排列的 `shuffled[::5]`，
  36 行）在重拟合模型上计算，即原 `holdout_supported_share` 指标；若被领片中含
  留出样，JSON 另给 `holdout_supported_share_remaining`（仅对未移出留样计）。
  本轮 4 张领片均在参考拟合组，两个口径均为 1.0。
- 重配选优目标是确定性的：可行组合中最小化“四片在各自重分群模型下的支持比之和”，
  并列时取排序后纸样号元组字典序最小；因此任何环境重跑结果逐 ID 一致。
- 本交付是对既有获批计算管线的离线、纯函数扩展；未改动 `backend/src` 既有应用代码，
  也不依赖数据库与 Redis。若要在完整 Compose 栈中走 HTTP 流程，可在具备
  PostgreSQL/Redis 的环境中按主 README 启动后，以同一引擎挂载新路由（引擎与存储无关）。
