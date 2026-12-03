# 交付说明：版权申报明细的分批确认（核销批次 + 回执）

任务：版权方分几次确认同一条申报明细的秒数。新增“按 UTC 月份 + 曲目建批、
月结规则生成带行号应报明细、回执分次确认、幂等与整份退回、按批次对账、重启续核销、
Docker Compose 启动并附演示请求”的完整能力。

## 一、完成内容

### 新增接口（`app/main.py`，主路径 `/batches`，另有 `/confirmation-batches` 全量别名）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/batches` | 建批，body `{"month":"2026-01","track_id":N}` → 201（新建）/200（同 `(曲目,月)` 已存在，`result:"existing"`，返回原批次） |
| GET | `/batches` | 批次列表，可选 `?month=YYYY-MM&track_id=N` 过滤 |
| GET | `/batches/{id}` | 批次详情：元数据、`lines` 带行号明细、`holders` 权利人对账、`receipts` 回执记录 |
| GET | `/batches/{id}/lines` | 仅明细行 |
| GET | `/batches/{id}/summary` | 仅各权利人应报/已确认/待补 + 批次总额 |
| GET | `/batches/{id}/receipts` | 批次回执列表 |
| POST | `/batches/{id}/receipts` | 提交回执 `{"receipt_id":"...","lines":[{"line_no":1,"seconds":30}]}` |
| POST | `/receipts` | 顶层等价入口（body 多 `batch_id`） |

`/confirmation-batches...` 与上表一一对应；OpenAPI（`/docs`）已注册全部路由。

### 领域与存储

- 新模块 **`app/confirmation.py`**：
  - `build_batch_snapshot`：在单个读快照内复用月结引擎
    （`reporting.iter_allocated_segments`，由原 `compute_track_report` 抽出的
    同一切段/最大余数分摊生成器，行为不变），把每个“分段 × 权利人”的正秒数
    分摊结果物化为行；行号按 `(播出时刻, 播出 id, 分段起点, 权利人, 条目 id)`
    确定性排序，批内 1 起编号。
  - 每行字段：`line_no`、`airing_no`、`airing_start/airing_end`（播出原起止）、
    `start/end` 与 `segment_start/segment_end`（分段起止）、`holder`、`share_bps`、
    `due_seconds`（应报）、`confirmed_seconds`（已确认）、`pending_seconds`（待补）；
    另给 `id`、`billable_seconds`、`remaining_seconds` 等同义别名。
  - `receive_receipt`：在调用方的 `BEGIN IMMEDIATE` 写事务内完成
    “幂等查询 → 内容比对 → 行归属/累计额度校验 → 写回执与明细 → 刷新批次汇总”，
    任一校验失败抛 `ReceiptRejected`，事务整体回滚，保证整份退回、原确认量不变。
- **`app/db.py`**：新增 4 张表 `confirmation_batches`、`batch_lines`、
  `confirmation_receipts`、`confirmation_receipt_items` 及索引；全部
  `CREATE TABLE IF NOT EXISTS`，服务启动 `init_db` 自动建表，旧卷可平滑升级。
  状态全部在文件型 SQLite（Compose 中为命名卷 `monthly-data:/data/monthly.sqlite3`）。
- **`app/reporting.py`**：仅做行为保持的重构——抽出 `iter_allocated_segments`
  供报表与批次共用；月报表播出查询补选 `id`。原有 23 条测试全部仍通过。
- **测试 `tests/test_confirmation.py`（新增 13 条）**：行明细与月结规则一致、
  分次累计与权利人对账、重送幂等、同号异文 409、错行号/超额/重复行/非法整数
  整份回滚、快照在补录+换表后不变、重复建批返回原批、新 TestClient 模拟重启续核销、
  12 线程并发不超发、别名路由等价。
- **演示 `scripts/demo_confirmation.py`（新增，可执行、带断言）**：
  一键跑完“建批 4 行（甲 6/36、乙 4/24）→ 首张回执 20+ 结清小额行 →
  原样重送 → 同号异文 409 → 错行 422 → 超额 422 → 补录+换 30/70 后原批快照不变、
  实时报表变甲 24/乙 56 → 第二张回执补齐到 completed”。
- **`README.md`**：接口表新增 9 行；新增“核销批次与分次确认”章节（语义、状态码、
  10 步可直接复制的 curl 演示，含重启核对）；测试说明更新为 36 条并列出新覆盖点。
- `Dockerfile`、`docker-compose.yml`、`requirements*.txt` **未改**：新模块在
  既有 `COPY app ./app` 内自动进镜像，无新增依赖。

### 关键语义对照（任务要求 → 实现）

- “按 UTC 月份和曲目建批，沿用月结规则生成带行号的应报明细，每行列出播出号、
  分段起止、权利人和应报秒数” → `POST /batches` + `batch_lines` 快照行。
- “补录或换权利表后，原批次仍按生成时的明细核销” → 行在建批时落库冻结，
  无任何更新路径会改写 `due_seconds`；测试与实测均验证。
- “回执带 receipt_id 和要确认的行号，每行填本次确认的正整数秒数” →
  `ReceiptCreate{receipt_id, lines:[{line_no, seconds}]}`，严格整数校验
  （拒 bool/float/字符串/0/负数）。
- “回执原样重送只计一次” → `UNIQUE(batch_id, receipt_id)` + 内容归一比对，
  重送返回 200 `duplicate_ignored`，不新增回执、不重复累加。
- “同号内容有变、行号不属于该批或累计确认超过本行应报秒数，整份退回并保留原确认量”
  → 409 / 422 / 422，单写事务原子回滚；有专门测试与实测。
- “按批次查各权利人的应报、已确认和待补秒数” → `GET /batches/{id}` 与 `/summary`
  的 `holders[].due/confirmed/pending_seconds`。
- “服务重启后仍可接着核销” → SQLite 文件持久化；已做真实进程 kill/重启实测。
- “用 Docker Compose 启动服务，附能演示分次确认的 API 请求” →
  既有 Compose 一键启动 + README curl 段 + `scripts/demo_confirmation.py`。

## 二、实测结果（本沙箱内真实执行）

1. **自动化测试**：`python3 -m pytest -q` → **36 passed**（基线 23 + 新增 13）。
   `python3 -m ruff check app tests scripts` → **All checks passed**。
2. **真实 HTTP 服务**：用与 Dockerfile 相同的入口
   `DB_PATH=/tmp/verify/demo.sqlite3 python3 -m uvicorn app.main:app --port 8011`
   启动（依赖装在用户 site，Python 3.11）：
   - `BASE_URL=http://127.0.0.1:8011 DEMO_RUN_TAG=live1 python3 scripts/demo_confirmation.py`
     → 全部断言通过（日志 `/tmp/verify/demo_run.log`，退出 0）；
     同脚本 `live2` 再跑一遍同样通过。
   - 最终代码在 8012 新库（`/tmp/verify/demo-final.sqlite3`）跑 `DEMO_RUN_TAG=final1`
     → `全部演示断言通过`，`DEMO_BATCH_ID=1`。
3. **退回路径实测**（README curl 块原样抽取执行，`/tmp/verify/readme_curl.log`）：
   - 原样重送 RCP-001 → `HTTP 200` `status=duplicate_ignored`，已确认保持 30；
   - 同号改 20→21 → `HTTP 409`；
   - 夹带合法行的错行号（line_no 99）→ `HTTP 422`
     `行号 99 不属于批次 2`；
   - 第 4 行 20/36 再报 20 → `HTTP 422`
     `累计确认 40 秒 超过本行应报 36 秒（已有 20 + 本次 20）`，该行仍为 20；
   - 补录 CONF-03 + 换 30/70 后查原批：`批次仍为 v1 快照：4 行，应报 70，已确认 30`；
     实时报表 `{'乙版权方': 56, '甲版权方': 24}`；
   - RCP-002（第 3 行 24 + 第 4 行 16）后批次 `completed`，
     甲 42/42/0、乙 28/28/0。
4. **重启续核销实测**：阶段 A 建批次 3（2026-02，单行应报 120）并确认 50；
   `kill` uvicorn 进程（端口确认关闭）后用**同一 DB 文件**重启；
   `/tmp/verify/restart_check.py 3` 验证：重启后 `confirmed_seconds=50`、
   回执 `RCP-RESTART-1` 仍在；旧回执重送 200 幂等；再确认 70 →
   `status=completed`、`confirmed=120`，输出 `RESTART_PERSISTENCE_OK`。
5. **并发实测**：
   - pytest 内 12 线程 TestClient 并发回执（100 秒行、每张 10 秒）→ 10×201 + 2×422，
     最终 100、回执 10 张（测试 `test_concurrent_receipts_are_serialized_without_over_cap`）；
   - 真实 uvicorn 上 `/tmp/verify/receipt_concurrency.py` 同样结果
     `RECEIPT_CONCURRENCY_OK`；
   - 回归：`scripts/demo.py`（5 个老场景）全部断言通过；
     `scripts/concurrency_check.py` →
     `并发补录 101 条（含 1 条重复），20 次并发查询无冲突；合计 6060 秒，甲/乙各 3030 秒`。
6. **Compose/交付物核对**：`docker-compose.yml` YAML 解析与关键字段
   （build `.`、`8000:8000`、`DB_PATH=/data/monthly.sqlite3`、卷 `monthly-data:/data`、
   healthcheck、restart 策略）校验通过；Dockerfile 的 `COPY app ./app` 与
   `CMD ["uvicorn","app.main:app",...]` 与实测入口一致；`/openapi.json` 列出全部新路由。

## 三、待办与环境限制

1. **本沙箱没有 Docker**：无 `docker`/`docker-compose` 二进制、无 `/var/run/docker.sock`、
   非特权用户命名空间被禁（`unshare -Urn` → Operation not permitted），
   尝试下载 Compose 二进制时 GitHub 连接中途超时。因此未能在本机实跑
   `docker compose up --build`；Compose/Dockerfile 沿用基线未改，应用已用
   **同一 uvicorn 入口 + 文件 SQLite** 完成全部功能与重启实测。
   在有 Docker 的交付环境建议执行：
   ```bash
   docker compose up --build -d
   curl -s http://127.0.0.1:8000/health
   python3 scripts/demo_confirmation.py        # 默认 BASE_URL=http://127.0.0.1:8000
   pytest -q
   ```
   （若镜像内未装 httpx/pytest，演示脚本可在宿主机 `pip install httpx` 后运行，
   或直接照 README 的 curl 段操作。）
2. **批次唯一性策略**：实现为同一 `(track_id, month)` 仅一个批次，重复建批返回原批；
   即“换表/补录后想按新口径再出一批”目前需换月份或新曲目。若业务要求同月多批/
   允许重建，可去掉 `UNIQUE(track_id, month)` 并让 `batch_no` 带批次序号
   （表结构与核销逻辑已按批次 id 隔离，改动很小）。
3. **未做鉴权/多用户**：与基线一致，面向内网或受信演示；生产化需加认证、
   操作审计与回执签名。
4. **批次生命周期**：全部行足额后自动置 `completed`，暂无手动关闭/作废/红冲端点；
   回执一经接受只增不改（退回仅发生在提交校验阶段）。
5. 验证产生的演示数据库在 `/tmp/verify/`（仓库外）；仓库内未生成 `data/`，
   工作区新增/修改均为源码、测试、脚本与文档。

## 四、改动文件清单

- 修改：`app/db.py`（+4 表）、`app/reporting.py`（抽取共享分段生成器，行为不变）、
  `app/main.py`（批次/回执路由与模型，版本 1.1.0）、`README.md`（接口与 curl 演示）。
- 新增：`app/confirmation.py`（批次与回执领域逻辑）、
  `tests/test_confirmation.py`（13 条测试）、
  `scripts/demo_confirmation.py`（端到端断言演示）、`DELIVERY.md`（本文件）。
- 未改：`Dockerfile`、`docker-compose.yml`、`requirements.txt`、`requirements-dev.txt`、
  既有 `app/rights.py`、`app/timeutil.py`、`tests/test_api.py`、`tests/test_reporting.py`、
  `scripts/demo.py`、`scripts/concurrency_check.py`。
