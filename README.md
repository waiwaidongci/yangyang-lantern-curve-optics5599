# 纸灯罩折叠几何打样选样

弦月社区活动站四人纸样组，制作节庆纸灯罩的无灯源展示外壳的纯后端工作流。纸样员量折面展开宽度、压扁高度、弹回弧长和边缘偏差。固定半径会冲淡密排平折样，又容易丢掉几何分散的弧折样。疏漏直到合页拼接时才暴露。把不同密度的几何家族和游离纸样交给拼接工位，按架位容量领用代表样或重新量弧。

## 本机启动

```bash
cp .env.example .env
python3 -c 'import pathlib,secrets; p=pathlib.Path(".env"); s=p.read_text(); p.write_text(s.replace("replace-with-a-random-string-of-32-or-more-characters",secrets.token_hex(32))); p.chmod(0o600)'
docker compose up -d --build --wait
curl --fail http://127.0.0.1:18311/healthz
curl --fail http://127.0.0.1:18311/api/workflow
```

直接访问 API 使用端口 19311，通过网关使用 18311，PostgreSQL 映射至 17811。所有对外端口绑定到回环地址。`/openapi.json` 提供请求与响应结构。Redis、PostgreSQL、API、后台作业和 Nginx 网关各自带健康检查。

首次启动会按 `SEED_DEMO=true` 准备 `xianyue-paperfold-S12.csv` 的合成观测及三种角色。可在容器里执行 `docker compose exec -T backend python -m scripts.seed_demo` 重跑装载。密码 `Local-lantern-2026!` 仅供本地演示。非演示部署应设置独立的 `JWT_SECRET` 和 `POSTGRES_PASSWORD`，禁用 `SEED_DEMO`，并按部署环境配置 TLS。手工清理使用 `docker compose down`。只有明确要清除本地数据时才加 `-v`。

| 用户 | 角色权限 |
|---|---|
| analyst | 导入观测、提交计算、浏览并下载已发布产物 |
| reviewer | 审核门槛、记录最终结论、读取审计、下载已发布产物 |
| reader | 查看观测、运行摘要和已发布产物 |

## 按班次交接

1. 分析员在 08:30 从 `POST /api/auth/login` 获得令牌。
2. 值班员通过 `GET /api/lantern-paper-fold-profiles` 定位 `xianyue-paperfold-S12.csv`。自有批次通过 `POST /api/lantern-paper-fold-profiles` 以名称和 JSON 行导入。
3. 通过 `POST /api/runs` 提交 `dataset_id` 及可选 `parameters`。重复请求复用 `Idempotency-Key`。
4. 运行从 `queued` 进入 `running`，最终保存 `succeeded` 或 `failed`。使用 `GET /api/runs/{id}` 获取结果。该结果的 `handoff.review_ids` 列出待复核项。
5. 审核员检查 OPTICS 可达性密度聚类 指标 `holdout_supported_share`。门槛为 ≥ 0.70，低质量输出只能拒绝。
6. 审核员向 `PUT /api/runs/{id}/review` 写入 `approve` 或 `reject` 及说明。
7. 下游从 `GET /api/runs/{id}/release` 取带输入 SHA-256 的发布清单，并从同前缀的 `release.csv` 获取观测级或特征级交付。

登录请求样例

```bash
curl --fail http://127.0.0.1:18311/api/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"username":"analyst","password":"Local-lantern-2026!"}'
```

后续请求需提供 `Authorization: Bearer <access_token>`。读接口使用 `limit`、`offset` 分页。数据名称在同一工程内唯一，重复上传相同内容返回同一批次 ID。

## 容量约束交接

审批通过后，`GET /api/runs/{id}/release/shade-template-checks?capacity=5` 生成本班次计划。
容量接受 0–500 的整数。容量为 0 时交接项为空，同时保留本批的需求摘要。下游可用返回的输入 SHA-256 定位源批次。

纸样组记录六套模板的几何尺寸，样本中兼有集中平折形、松散大弧形和少量游离样。值班员导入 `xianyue-paperfold-S12.csv` 对应的 JSON，再向纸样拼接工位发布需实物带去的样片号。

模型以展开跨度、压扁高度和弧长相对跨度的比例及边缘偏差为特征，通过拟合样本的中位数和四分位距缩放。OPTICS 按密度可达距离构造排序，邻域搜索上限为 0.85 个标准化距离单位，再按 xi 提取形态家族。对未参与拟合的样片，计算到各家族成员的最近距离除以该家族由核心距离统计导出的支持半径，取最小比例，只有比例不超过 1 的样片归入家族。门槛为留出已归组占比。若弧长小于跨度、压扁高度超过跨度，或聚类不足两个家族，作业失败。拟合最多取 420 条，所有样本均估计支持度。

`capacity` 计纸样架位。优先用能代表各家族的实物样片填满不同家族，再在余下位置中优先安排边缘偏差较大的游离样。模板系列已安排得较少的样片优先入余位。同一工位可用参考样与游离样对照重测。

检查容量为 0、5、覆盖全部候选时的装架变化，核对两个及以上家族至少各一件有参考样可供带去，并用不可能的几何尺寸验证失败记录。

## 观测与算法

每行均需提供批次内唯一的 `id`。范围、参数默认值和错误由 `/api/workflow` 与 API 共同约束。

| 字段 | 输入范围 |
|---|---|
| `template_series` | 类别字符串 |
| `span_mm` | 20–900 |
| `collapsed_mm` | 1–300 |
| `arc_after_open_mm` | 20–1500 |
| `edge_offset_mm` | 0–50 |

调优字段为 `xi`。可查阅 `backend/src/domain/algorithm.py` 中的拟合、指标和导出字段。`fixture.py` 固定模拟数据随机种子，作业保存输入哈希及算法参数。演示数据用于验证代码和交接流程，门槛为该模拟团队的验收设置。

## 源码

- `backend/src/domain/` 定义观测、算法、复核门槛和样本。
- `backend/src/routes/`、`schemas/`、`services/`、`models/` 分别处理 HTTP、数据结构、业务和查询。
- `backend/src/worker.py` 执行后台任务。PostgreSQL 保存队列和领取租约，Redis 加速唤醒并执行请求配额。
- `backend/migrations/` 保存数据库约束。角色、作业状态及审核枚举同时见 `backend/src/enums.py`。

本地开发使用 Python 3.11.2，容器构建时验证补丁版本。安装 `backend/requirements.txt` 并设置 `DATABASE_URL`、`REDIS_URL`、`JWT_SECRET` 后，在 `backend/` 执行 `uvicorn src.app:app` 及 `python -m src.worker`。也可以直接通过 Compose 验证完整工作流。

## 两单并发领样回读（拼接工位）

审批放行后，拼接工位对同一批 `xianyue-paperfold-S12.csv` 执行两单并发领料：每单报两个不同模板系列、各领一张拟合样，试拼用坏；沿用获批参数（`xi=0.07`、门槛 `holdout_supported_share >= 0.70`），把已领与拟领样片一并移出原拟合组重分群，要求每对仍同族且原留样归族率达标才发；原配法联合不合格则重配，无法两单都发时按登记先后发合格单；已领样不换、同一纸样只发一次、重试不重复扣片。

该班次计算已作为纯领域引擎落地：`backend/src/domain/pickup.py`（重分群、联合校验、确定性重配、登记优先兜底、幂等台账）、`backend/scripts/pickup_readback.py`（回读生成）与 `backend/tests/test_pickup.py`（9 项测试）。场景登记、按单回读报告（Markdown/JSON/CSV）和复现说明在 [`pickup/`](pickup/README.md)。离线复跑：

```bash
python3 backend/scripts/pickup_readback.py
PYTHONPATH=backend python3 -m pytest backend/tests/test_pickup.py -q
```

本轮确定性结论：LY-20261202-01 发 `xy-fold-001`（已领锁定，F3）+ `xy-fold-104`（重配，F3）；LY-20261202-02 发 `xy-fold-008`（重配，F1）+ `xy-fold-009`（已领锁定，F1）；重分群原留样归族率 1.0000，台账 4 片各扣一次、重试零重复扣片。

License: MIT
