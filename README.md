# 版画收藏证换证服务

展位在断网前会事先下载「验号清单」，断网后只凭本地清单 + 画号 + 证号核对收藏证。
本服务用 FastAPI 提供换证流程，状态全部存 SQLite，Docker Compose 一键启动，接口文档在 `/docs`。

## 启动

```bash
docker compose up --build
```

- 接口文档 / 演示入口：<http://localhost:8000/docs>
- 健康检查：<http://localhost:8000/healthz>
- 数据库：容器内 `/data/exchange.db`，由命名卷 `exchange-data` 持久化
- 端到端演示脚本：`./demo.sh http://localhost:8000`（起服务后另开终端运行）
- 演示辅助：compose 默认开启 `EXCHANGE_DEMO_CLOCK=1`，`POST /api/admin/clock/advance`
  可向前拨动时钟，在 `/docs` 里演示「清单到期 → 当场领证」；生产部署设 `EXCHANGE_DEMO_CLOCK=0` 即关闭

直接本地运行：

```bash
python -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
EXCHANGE_DB=/tmp/exchange.db .venv/bin/uvicorn app.asgi:app --port 8000
.venv/bin/pytest
```

## 业务规则与接口

| 功能 | 接口 | 说明 |
| --- | --- | --- |
| 预置画作 | `GET /api/prints` | 启动时写入 4 件版画，各 1 张收藏证 |
| 按画号批量取清单 | `POST /api/manifests` | 请求体 `print_nos` + `valid_seconds`，返回带 Ed25519 签名的清单包 |
| 签名公钥 | `GET /api/signing-key` | 展位离线验号所需 |
| 单画号取清单 | `GET /api/prints/{print_no}/manifest?valid_seconds=` | 便于在 `/docs` 直接点 |
| 本地验号 | `POST /api/verify` | 凭清单、画号、证号查验；清单到期即 410 拒绝，重放清单不需要联网查库 |
| 查看证状态 | `GET /api/certificates/{cert_no}` | 状态、挂失记录、换证结果或换证等待时间 |
| 挂失 | `POST /api/loss-reports` | 按旧证号挂失；重复挂失沿用原记录（`already_reported: true`） |
| 领取新证 | `POST /api/claims` | 有清单仍认旧证 → 返回 `exchange_wait`（最晚到期时间）；无 → 当场发新证 |

关键规则：

1. **清单签名**：Ed25519 签名覆盖清单正文（含 `expires_at`、`items` 与签发公钥）。
   公钥由 `GET /api/signing-key` 分发展位；展位用「本地清单 + 公钥 + 本地时间」即可离线验号。
   服务端复核时发现有效期被改、条目被加都会拒绝（422）。
2. **到期即拒绝**：`checked_at >= expires_at` 返回 410；临界时刻都不再认可。
3. **挂失后新清单去掉旧证**：导出的清单只收录 `status='active'` 的证。挂失与导出共用
   SQLite 写事务（`BEGIN IMMEDIATE`），并发时不会出现「挂了失却仍导出旧证」。
4. **换证等待时间**：只要某张**未到期**清单的条目里仍含旧证（不论它是挂失前还是挂失后导出），
   领取时就不发证，返回 `retry_at`（所有这类清单的最晚到期时间）与 `wait_seconds`。
   导出与挂失同时发生时，若清单仍认旧证，其有效期自然计入等待时间。
5. **无等待即可领**：没有任何未到期清单认旧证时，当场生成新证号；新清单只含新证。
6. **重试幂等**：挂失重试返回同一 `loss_report_id` 与原挂失时间；领过证后再领返回同一新证号，
   且不再重新计算等待时间。挂失时间、发证结果、签名密钥都落在 SQLite，**重启后行为一致**。
7. **密钥持久化**：首次启动生成 Ed25519 密钥对并写入 SQLite（也可用 `MANIFEST_PRIVATE_KEY` /
   `MANIFEST_PUBLIC_KEY` 环境变量预置），因此重启后之前发出的清单仍能通过验签。

## 预置数据

| 画号 | 作品 | 作者 | 证号 |
| --- | --- | --- | --- |
| PR-001 | 晨雾中的桥 | 林之远 | C-001-A |
| PR-002 | 潮汐图 | 沈砚 | C-002-A |
| PR-003 | 旧城窗影 | 顾青 | C-003-A |
| PR-004 | 雪夜鹿群 | 周牧 | C-004-A |

## 测试

`tests/` 覆盖：批量清单与有效秒数、到期边界（到期前一瞬可通过、恰好到期拒绝）、清单外证号、
签名篡改、挂失幂等、等待时间取多张清单最晚到期、挂失后导出不认旧证、导出/挂失并发、
重启后挂失/领证/验签一致性。
