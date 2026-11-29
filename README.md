# 闭门器回位性能台架筛查

汐岬公共场馆设备交付组的纯后端工作流。从通过标定的闭门器台架记录学习回位时间、反弹角与到位力的组合边界，新到货批次由设备交付岗按边界挑选复验样品。向收货工位交接参考边界、留出标定件通过率和待复验闭门器。

## 本机启动

```bash
cp .env.example .env
docker compose up -d --build --wait
curl --fail http://127.0.0.1:18268/healthz
curl --fail http://127.0.0.1:18268/api/workflow
```

直接访问 API 使用端口 19268，通过网关使用 18268，PostgreSQL 映射至 17768。所有对外端口绑定到回环地址。`/openapi.json` 提供请求与响应结构。Redis、PostgreSQL、API、后台作业和 Nginx 网关各自带健康检查。

首次启动会按 `SEED_DEMO=true` 准备 `closer-spring-R9.csv` 的合成观测及三种角色。可在容器里执行 `docker compose exec -T backend python -m scripts.seed_demo` 重跑装载。密码 `Local-door-2026!` 仅供本地演示。非演示部署应设置独立的 `JWT_SECRET` 和 `POSTGRES_PASSWORD`，禁用 `SEED_DEMO`，并按部署环境配置 TLS。手工清理使用 `docker compose down`。只有明确要清除本地数据时才加 `-v`。

| 用户 | 角色权限 |
|---|---|
| analyst | 导入观测、提交计算、开封盲验、浏览并下载已发布产物 |
| reviewer | 封存盲样与故障标签、审核门槛、记录最终结论、读取审计、下载已发布产物 |
| reader | 查看观测、运行摘要、盲验回读和已发布产物 |

## 边界发布前的盲验

边界在放行前必须先通过盲验，规则由数据库约束与队列租约共同保证：

1. **候选先锁定训练件和参数。** 候选就是一次 `succeeded` 训练运行；其训练数据集 SHA-256 与 `parameters`（如 `nu`）在运行创建时固定，盲验复用同一条确定性拟合管线（`domain/algorithm.py` 的 `fit_envelope`），不重新选参。
2. **训练件与盲样物理隔离。** 开封时按闭门器 `id` 校验训练批次与盲批不相交；同一实物不能既训练又盲验，重叠返回 422 `training_blind_overlap`，且不占用盲样。
3. **故障标签由复核员封存。** `POST /api/blind-batches`（仅 reviewer）随观测一起封存 `fault_ids`。校验和覆盖观测与标签，封存后明细接口不回传逐件故障标记。
4. **一读即占用，换批名无效。** analyst 通过 `POST /api/blind-trials/runs/{candidate_run_id}/open/{blind_batch_id}` 开封即占用该批盲样。相同观测与标签换个名称封存会因相同校验和被拒绝（409 `blind_sample_sealed`）；同一候选只能开一次封，重复开封幂等返回原占用，不能转用别的盲批。
5. **中断可恢复、重试不重复占用。** 占用行在计算中断（`failed` 或租约过期）后保留；`POST /api/blind-trials/{trial_id}/retry` 让原候选回到 `queued` 重新领取，盲批校验和仍只绑定这一条占用。
6. **并发开封只认先成功者。** `blind_trials` 上 `UNIQUE(candidate_run_id)` 与 `UNIQUE(blind_checksum)` 在提交时仲裁，两个候选并发开封同一盲批时，先提交的占用成功，另一个收到 409 且不留下任何占用。
7. **原放行门槛照旧。** 盲验报告里的 `reference_acceptance` 仍须满足 `decision.RULE`（≥ 0.7）；并且**确认的故障件必须全部被判为 `manual_retest`**（`gate.passed`，零漏报）。两个条件同时满足，候选才可被 reviewer 批准并发布；漏报时批准与发布都返回 409 `blind_gate_failed`。误报不阻断发布，仅在报告中列出。
8. **回读可核对。** `GET /api/blind-trials/{trial_id}/readback` 返回候选锁定的训练数据集 SHA-256、参数、运行状态，盲批校验和，以及盲验结果；发布清单 `GET /api/runs/{id}/release` 内嵌 `blind_verification` 段。

盲验任务与训练运行共用同一 worker，各自有独立的队列表、`SKIP LOCKED` 领取和三分钟租约，连续三次租约过期才判失败。

## 按班次交接

1. 分析员在 08:30 从 `POST /api/auth/login` 获得令牌。
2. 值班员通过 `GET /api/closer-bench` 定位 `closer-spring-R9.csv`。自有批次通过 `POST /api/closer-bench` 以名称和 JSON 行导入。CSV 文件通过 `POST /api/closer-bench/csv?name=<文件名>` 上传，请求类型为 `text/csv`。
3. 通过 `POST /api/runs` 提交 `dataset_id` 及可选 `parameters`。重复请求复用 `Idempotency-Key`。
4. 运行从 `queued` 进入 `running`，最终保存 `succeeded` 或 `failed`。使用 `GET /api/runs/{id}` 获取结果。通过 `GET /api/runs/{id}/triage` 分页取得待复核项。
5. 审核员检查 单类支持向量机 指标 `reference_acceptance`。门槛为 ≥ 0.7，低质量输出只能拒绝。
6. 审核员向 `PUT /api/runs/{id}/review` 写入 `approve` 或 `reject` 及说明。
7. 下游从 `GET /api/runs/{id}/release` 取带输入 SHA-256 的发布清单，并从同前缀的 `release.csv` 获取观测级或特征级交付。

登录请求样例

```bash
curl --fail http://127.0.0.1:18268/api/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"username":"analyst","password":"Local-door-2026!"}'
```

后续请求需提供 `Authorization: Bearer <access_token>`。读接口使用 `limit`、`offset` 分页。数据名称在同一工程内唯一，重复上传相同内容返回同一批次 ID。

## 下游接口

批准后可从 `GET /api/runs/{id}/release/pattern-catalog` 获取群组与异常分数目录。下游可按 `mode=all|routine|review` 筛选，并以 `limit` 和 `offset` 分页。每次分页都返回发布批次 SHA-256。

## 观测与算法

每行均需提供批次内唯一的 `id`。范围、参数默认值和错误由 `/api/workflow` 与 API 共同约束。

| 字段 | 输入范围 |
|---|---|
| `closing_ms` | 100–18000 |
| `rebound_deg` | 0–25 |
| `latch_force_n` | 0–200 |
| `baseline` | 0–1 |

调优字段为 `nu`。可查阅 `backend/src/domain/algorithm.py` 中的拟合、指标和导出字段。`fixture.py` 固定模拟数据随机种子，作业保存输入哈希及算法参数。演示数据用于验证代码和交接流程，门槛为该模拟团队的验收设置。

## 源码

- `backend/src/domain/` 定义观测、算法、复核门槛和样本。
- `backend/src/routes/`、`schemas/`、`services/`、`models/` 分别处理 HTTP、数据结构、业务和查询。
- `backend/src/worker.py` 执行后台任务。PostgreSQL 保存队列和领取租约，Redis 加速唤醒并执行请求配额。
- `backend/migrations/` 保存数据库约束。角色、作业状态及审核枚举同时见 `backend/src/enums.py`。

本地开发可在宿主机运行 Python 3.11。安装 `backend/requirements.txt` 并设置 `DATABASE_URL`、`REDIS_URL`、`JWT_SECRET` 后，在 `backend/` 执行 `uvicorn src.app:app` 及 `python -m src.worker`。也可以直接通过 Compose 验证完整工作流。

License: MIT
