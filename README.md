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
- 旧数据卷整理：`GET /api/admin/backfill` 查看条目索引整理进度（生产可查）；
  演示环境另可用 `/api/admin/backfill/run|pause|resume` 手动驱动「整理中断 → 重启续跑」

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
| 领取新证 | `POST /api/claims` | 有清单仍认旧证 → 返回 `exchange_wait`（全部等待清单编号+最晚到期时间）；无 → 当场发新证 |
| 整理进度 | `GET /api/admin/backfill` | 旧清单条目索引的总数/已整理/待整理；生产环境也可查 |
| 整理控制 | `POST /api/admin/backfill/run\|pause\|resume` | 仅演示时钟开启时可用，手动驱动分批整理/中断/续跑 |

关键规则：

1. **清单签名**：Ed25519 签名覆盖清单正文（含 `expires_at`、`items` 与签发公钥）。
   公钥由 `GET /api/signing-key` 分发展位；展位用「本地清单 + 公钥 + 本地时间」即可离线验号。
   服务端复核时发现有效期被改、条目被加都会拒绝（422）。
2. **到期即拒绝**：`checked_at >= expires_at` 返回 410；临界时刻都不再认可。
3. **挂失后新清单去掉旧证**：导出的清单只收录 `status='active'` 的证。挂失与导出共用
   SQLite 写事务（`BEGIN IMMEDIATE`），并发时不会出现「挂了失却仍导出旧证」。
4. **按旧证号直查，空清单自动跳过**：每张清单的条目同步登记到 `manifest_entries` 索引，
   柜台查证（`GET /api/certificates/{证号}`）与领证（`POST /api/claims`）按旧证号**直接定位**
   仍认它的未到期清单，不再逐份翻看清单正文；空清单不产生任何条目，天然跳过。
   返回仍是全部等待清单编号 `manifest_ids` 与其中的最晚到期时间 `retry_at`。
5. **换证等待时间**：只要某张**未到期**清单的条目里仍含旧证（不论它是挂失前还是挂失后导出），
   领取时就不发证，返回 `retry_at`（所有这类清单的最晚到期时间）与 `wait_seconds`。
   导出与挂失/领证同时发生时，若清单仍认旧证，其有效期自然计入等待时间。
6. **领证不清理清单**：领证（及导出）不再 `DELETE` 任何清单，尤其不会顺带清掉其他画的
   过期清单；过期清单只是不计入等待，仍原样保留在库里。
7. **无等待即可领**：没有任何未到期清单认旧证时，当场生成新证号；新清单只含新证。
8. **重试幂等**：挂失重试返回同一 `loss_report_id` 与原挂失时间；领过证后再领返回同一新证号，
   且不再重新计算等待时间。挂失时间、发证结果、签名密钥都落在 SQLite，**重启后行为一致**。
9. **密钥持久化**：首次启动生成 Ed25519 密钥对并写入 SQLite（也可用 `MANIFEST_PRIVATE_KEY` /
   `MANIFEST_PUBLIC_KEY` 环境变量预置），因此重启后之前发出的清单仍能通过验签。
10. **旧数据卷原地升级与后台整理**：旧库只有清单正文、没有条目索引。启动时自动补列
    （`manifests.indexed`）并新建 `manifest_entries`，**不改动任何旧清单内容**；后台线程
    分批（每批 100 张，独立事务提交）回填索引，整理中断后重启从断点续跑、不重复不遗漏。
    整理与普通请求共用同一把写锁，期间柜台照常查证/领证；读路径对尚未整理的旧清单
    （`indexed=0`）保留正文兜底扫描，**仍有效的旧清单一张也不会漏**。展位手里的清单是
    离线验号，完全不依赖服务端整理结果。可用 `EXCHANGE_AUTO_BACKFILL=0` 关闭自动整理。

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

`tests/test_backfill.py` 另覆盖本次提速与旧卷整理：

- 挂失后 **500 张空清单**被索引直接跳过，等待清单编号与最晚到期时间仍准确；
- 真正的旧版 schema 数据卷**原地升级**（补 `indexed` 列、建 `manifest_entries`），旧清单不丢不改；
- 整理**分批提交、中断重启续跑**，无重复条目；整理进行到一半时索引+兜底凑齐全部有效旧清单；
- 整理期间柜台查证/领证**一张有效旧清单不漏**，已到期旧清单不计入等待；
- 领证**不清理**本画/他画的过期清单；
- 导出与领证**并发**压力下，凡发出且仍认旧证的清单都稳定计入等待。
