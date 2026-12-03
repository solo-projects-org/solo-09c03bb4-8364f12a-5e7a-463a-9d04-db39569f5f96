# 电台版权月结 API

按 UTC 月份核算每首曲目中各权利人的实播秒数，用于版权用量申报。FastAPI + SQLite（WAL），
Docker Compose 一条命令启动。

## 启动

```bash
docker compose up --build -d
curl -s http://127.0.0.1:8000/health        # {"status":"ok"}
python3 scripts/demo.py                     # 需要本机 httpx；也可直接看下方 curl
python3 scripts/demo_confirmation.py        # 核销批次分次确认全流程（带断言）
```

数据落在命名卷 `monthly-data` 的 `/data/monthly.sqlite3`，重建容器不丢；`docker compose down -v` 清空。

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 |
| POST | `/tracks` | 建曲目 `{"name": "..."}` |
| GET | `/tracks` | 曲目列表 |
| PUT | `/tracks/{id}/rights` | **整份**更换权利表，`{"entries":[...]}` |
| GET | `/tracks/{id}/rights` | 当前生效权利表与版本号 |
| POST | `/airings` | 播出/补录，播出号幂等 |
| GET | `/reports/monthly?month=YYYY-MM[&track_id=N]` | UTC 月结报表 |
| POST | `/batches` | 按 `{"month":"YYYY-MM","track_id":N}` 建核销批次（生成快照行） |
| GET | `/batches[?month=YYYY-MM&track_id=N]` | 批次列表（可按月份/曲目过滤） |
| GET | `/batches/{id}` | 批次详情：带行号明细、权利人对账、回执记录 |
| GET | `/batches/{id}/lines` | 仅带行号的应报明细 |
| GET | `/batches/{id}/summary` | 仅各权利人应报/已确认/待补汇总 |
| POST | `/batches/{id}/receipts` | 提交核销回执 `{"receipt_id":"...","lines":[{"line_no":1,"seconds":30}]}` |
| GET | `/batches/{id}/receipts` | 该批次全部回执 |
| POST | `/receipts` | 顶层回执入口，请求体多一个 `batch_id`，与嵌套路径等价 |

`/confirmation-batches` 是 `/batches` 的完整别名（同样支持 `/{id}`、`/{id}/lines`、
`/{id}/summary`、`/{id}/receipts`）。交互文档：`http://127.0.0.1:8000/docs`。

### 时间约定

- 一律 UTC，ISO-8601，精确到秒：`2026-01-31T23:30:00Z`（拒绝小数秒；无时区按 UTC 解释）。
- 区间是**半开** `[start, end)`，`end` 必须晚于 `start`。
- 月界即 UTC 每月 1 日 00:00:00Z。

### 权利表条目

```json
{"holder": "甲版权方",
 "valid_from": "2026-01-01T00:00:00Z",
 "valid_to":   "2026-02-01T00:00:00Z",
 "share_bps": 6000}
```

- `share_bps` 为万分比整数：10000 = 100%。
- 同一权利人同一曲的有效期 `[valid_from, valid_to)` 不能重叠；条目合计可小于或大于 10000。
- 整份校验在写事务外完成；任何一条不合法 → `422`，当前表原封不动（响应里写明“沿用旧表”和原因）。

## 核算规则

1. **分段**：播出与查询月份的可见区间先按月界裁剪，再按该曲当前权利表所有条目
   有效期端点切段，每段只会包含“全段生效”的权利人。
2. **精确分摊**：段长 `L`，段内份额合计 `S`。
   - `S <= 10000`：可分配总数 `floor(L*S/10000)`；每个权利人先 `floor(L*w/10000)`，
     剩余整秒按“最大余数”分配，余数并列时按权利人名称、条目 id 稳定排序，结果确定可复现。
     未分出的整秒记为**待认领**（份额合计不足 100%）。
   - `S > 10000`：该段**整段暂缓申报**，不做任何分摊。
   - `S = 0`：整段待认领（权利有效期已结束但仍在播）。
3. **报表**给出每曲每权利人的 `billable_seconds`、两类异常秒数，并在
   `unclaimed_segments` / `deferred_segments`（曲目级和顶层汇总）列出
   `airing_no`、播出原起止 `airing_start/airing_end`、分段 `start/end`、秒数与原因。
4. **补报幂等**：同播出号 + 同曲目 + 同起止 → `200 duplicate_ignored`，只计一次；
   同号任一处不同 → `409`，原记录不变。
5. **换表语义**：权利表不做时间版本化，查询使用“当前表”核算**所有已入库播出**，
   因此换表前已入库的补录会在新表生效后按新份额重算；换表期间照常可查账、可补录。
6. **单快照**：每次月结查询在一个 SQLite 读事务内取曲目、当前表、播出和汇总，
   换表或补录若在查询中提交，本次要么全看到、要么全看不到（WAL 保证读不阻塞写）。

## 核销批次与分次确认

版权方有时会对同一条申报明细分几次确认秒数。批次把“月结算账”和“回执核销”
拆成两个阶段：

1. **建批（快照）**：`POST /batches` 传 `{"month":"2026-01","track_id":N}`，
   服务端在一个读快照内沿用上面的月结规则（月界裁剪 → 权利端点切段 →
   最大余数精确分摊），把每个“分段 × 权利人”的正秒数结果物化为**带行号**的明细行。
   每行包含 `line_no`（批内 1 起、确定可复现）、`airing_no`、播出原起止
   `airing_start/airing_end`、分段起止 `start/end`（另有 `segment_start/end` 别名）、
   `holder`、建批时份额 `share_bps`、`due_seconds`（应报）、
   `confirmed_seconds`（已确认）、`pending_seconds`（待补）。
   同一 `(track_id, month)` 重复建批返回既有批次（200 `result:"existing"`），不重算。
2. **快照不可变**：批次行在建批时落库。此后补录播出、整份换权利表都不会改写
   原批次的行与应报秒数；核销永远对照建批时的明细。实时 `/reports/monthly`
   仍按当前表重算，两者互不影响。
3. **回执（增量确认）**：`POST /batches/{id}/receipts`，
   `{"receipt_id":"RCP-001","lines":[{"line_no":1,"seconds":30}]}`。
   `seconds` 是**本次**确认的正整数秒（必须是 JSON 整数，拒绝 0/负数/小数/字符串/布尔）；
   一张回执可含多行、一行可出现在多张回执中（分次确认）。
4. **幂等与整份退回**（所有校验在同一个 `BEGIN IMMEDIATE` 写事务内，失败即回滚）：
   - 同一 `receipt_id` + 完全相同的行内容原样重送 → `200 duplicate_ignored`，只计一次，
     不新增回执记录；
   - 同一 `receipt_id` 但内容有变 → `409`，整份退回；
   - `line_no` 不属于该批 → `422`；
   - 某行 `confirmed_seconds + 本次 seconds > due_seconds` → `422`，
     回执中**哪怕夹带了合法行也全部不入账**；
   - 以上任何退回都保留此前各回执已确认的量。
5. **对账查询**：`GET /batches/{id}`（或 `/summary`）返回每个权利人的
   `due_seconds`（应报）、`confirmed_seconds`（已确认）、`pending_seconds`（待补）
   及批次总额；全部行核销满后批次 `status:"completed"`、`fully_confirmed:true`。
6. **持久化**：批次、行、回执都在 `/data/monthly.sqlite3`（Compose 命名卷
   `monthly-data`）。重启容器/进程后 `GET /batches/{id}` 仍在，可继续提交回执。

可运行的带断言演示：`BASE_URL=http://127.0.0.1:8000 python3 scripts/demo_confirmation.py`
（它会跑完下面 curl 的全部场景并断言，含重送、三类退回、换表快照冻结、权利人对账）。

### 分次确认 curl 演示

```bash
BASE=http://127.0.0.1:8000

# 0) 准备曲目、60/40 权利表、两条 1 月播出（10 秒与 60 秒）
T=$(curl -s -X POST $BASE/tracks -H 'content-type: application/json' \
  -d '{"name":"分次确认演示"}' | python3 -c 'import sys,json;print(json.load(sys.stdin)["track_id"])')
curl -s -X PUT $BASE/tracks/$T/rights -H 'content-type: application/json' -d '{
  "entries":[
    {"holder":"甲版权方","valid_from":"2026-01-01T00:00:00Z","valid_to":"2027-01-01T00:00:00Z","share_bps":6000},
    {"holder":"乙版权方","valid_from":"2026-01-01T00:00:00Z","valid_to":"2027-01-01T00:00:00Z","share_bps":4000}
  ]}' >/dev/null
curl -s -X POST $BASE/airings -H 'content-type: application/json' \
  -d '{"airing_no":"CONF-01","track_id":'$T',"start":"2026-01-15T00:00:00Z","end":"2026-01-15T00:00:10Z"}' >/dev/null
curl -s -X POST $BASE/airings -H 'content-type: application/json' \
  -d '{"airing_no":"CONF-02","track_id":'$T',"start":"2026-01-20T12:00:00Z","end":"2026-01-20T12:01:00Z"}' >/dev/null

# 1) 建批：4 行明细。行号确定性为
#    1=乙/CONF-01 应报4，2=甲/CONF-01 应报6，
#    3=乙/CONF-02 应报24，4=甲/CONF-02 应报36（以响应里的 line_no 为准）
B=$(curl -s -X POST $BASE/batches -H 'content-type: application/json' \
  -d '{"month":"2026-01","track_id":'$T'}' | python3 -c 'import sys,json;print(json.load(sys.stdin)["batch_id"])')
curl -s $BASE/batches/$B | python3 -m json.tool

# 2) 第一次回执：结清 CONF-01 两行（4+6），并把第 4 行（甲 36 秒）先确认 20 秒
curl -s -X POST $BASE/batches/$B/receipts -H 'content-type: application/json' -d '{
  "receipt_id":"RCP-001",
  "lines":[{"line_no":1,"seconds":4},{"line_no":2,"seconds":6},{"line_no":4,"seconds":20}]
}' | python3 -m json.tool
#    此时对账：甲 应报42/已确认26/待补16；乙 应报28/已确认4/待补24

# 3) 回执原样重送 → 200 duplicate_ignored，已确认仍是 30，回执记录仍只有 1 张
curl -s -w '\nHTTP %{http_code}\n' -X POST $BASE/batches/$B/receipts \
  -H 'content-type: application/json' -d '{
  "receipt_id":"RCP-001",
  "lines":[{"line_no":1,"seconds":4},{"line_no":2,"seconds":6},{"line_no":4,"seconds":20}]}'

# 4) 同 receipt_id 改内容（第 4 行 20→21）→ 409，原确认量不变
curl -s -w '\nHTTP %{http_code}\n' -X POST $BASE/batches/$B/receipts \
  -H 'content-type: application/json' -d '{
  "receipt_id":"RCP-001",
  "lines":[{"line_no":1,"seconds":4},{"line_no":2,"seconds":6},{"line_no":4,"seconds":21}]}'

# 5) 行号 99 不属于该批（夹带合法的第 4 行）→ 422，整份不生效
curl -s -w '\nHTTP %{http_code}\n' -X POST $BASE/batches/$B/receipts \
  -H 'content-type: application/json' \
  -d '{"receipt_id":"RCP-BAD-LINE","lines":[{"line_no":4,"seconds":5},{"line_no":99,"seconds":1}]}'

# 6) 第 4 行已确认 20/36，本次再报 20 → 累计 40 > 36 → 422，该行仍为 20
curl -s -w '\nHTTP %{http_code}\n' -X POST $BASE/batches/$B/receipts \
  -H 'content-type: application/json' \
  -d '{"receipt_id":"RCP-BAD-CAP","lines":[{"line_no":4,"seconds":20}]}'

# 7) 查批次对账（应报/已确认/待补）
curl -s $BASE/batches/$B/summary | python3 -m json.tool

# 8) 核销中途补录一条播出并换 30/70 表：原批次快照不变
curl -s -X POST $BASE/airings -H 'content-type: application/json' \
  -d '{"airing_no":"CONF-03","track_id":'$T',"start":"2026-01-25T00:00:00Z","end":"2026-01-25T00:00:10Z"}' >/dev/null
curl -s -X PUT $BASE/tracks/$T/rights -H 'content-type: application/json' -d '{
  "entries":[
    {"holder":"甲版权方","valid_from":"2026-01-01T00:00:00Z","valid_to":"2027-01-01T00:00:00Z","share_bps":3000},
    {"holder":"乙版权方","valid_from":"2026-01-01T00:00:00Z","valid_to":"2027-01-01T00:00:00Z","share_bps":7000}
  ]}' >/dev/null
curl -s $BASE/batches/$B | python3 -c 'import sys,json; b=json.load(sys.stdin); \
  print("批次仍为 v%d 快照：%d 行，应报 %d，已确认 %d" % (
    b["rights_version_at_generation"], b["line_count"],
    b["totals"]["due_seconds"], b["totals"]["confirmed_seconds"]))'
#    实时月结报表则按新表重算 80 秒 → 甲 24 / 乙 56
curl -s "$BASE/reports/monthly?month=2026-01&track_id=$T" | python3 -c \
  'import sys,json; t=json.load(sys.stdin)["tracks"][0]; print({h["holder"]:h["billable_seconds"] for h in t["holders"]})'

# 9) 第二次回执补齐：第 3 行（乙 24）与第 4 行（甲剩余 16）
curl -s -X POST $BASE/batches/$B/receipts -H 'content-type: application/json' -d '{
  "receipt_id":"RCP-002",
  "lines":[{"line_no":3,"seconds":24},{"line_no":4,"seconds":16}]
}' | python3 -m json.tool
curl -s $BASE/batches/$B/summary | python3 -m json.tool   # status=completed，各权利人 pending=0

# 10) 重启服务/容器后，同一批次仍可查询、可继续核销（数据在命名卷 /data/monthly.sqlite3）
docker compose restart api
curl -s $BASE/batches/$B | python3 -m json.tool
```

> 想重复运行整段 curl：先 `docker compose down -v` 清空演示卷，或把 `CONF-*`、
> `RCP-*` 换成带时间戳的唯一名（`scripts/demo_confirmation.py` 就是这样做的）。

## 可演示请求（curl）

```bash
BASE=http://127.0.0.1:8000

# 1) 曲目 + 权利表
TRACK=$(curl -s -X POST $BASE/tracks -H 'content-type: application/json' \
  -d '{"name":"跨月曲目"}' | python3 -c 'import sys,json;print(json.load(sys.stdin)["track_id"])')

curl -s -X PUT $BASE/tracks/$TRACK/rights -H 'content-type: application/json' -d '{
  "entries":[
    {"holder":"甲版权方","valid_from":"2026-01-01T00:00:00Z","valid_to":"2027-01-01T00:00:00Z","share_bps":6000},
    {"holder":"乙版权方","valid_from":"2026-01-01T00:00:00Z","valid_to":"2027-01-01T00:00:00Z","share_bps":4000}
  ]}'

# 2) 跨月播出 + 重复补报 + 同号异文
curl -s -X POST $BASE/airings -H 'content-type: application/json' \
  -d '{"airing_no":"X-001","track_id":'$TRACK',"start":"2026-01-31T23:30:00Z","end":"2026-02-01T00:30:00Z"}'
curl -s -X POST $BASE/airings -H 'content-type: application/json' \
  -d '{"airing_no":"X-001","track_id":'$TRACK',"start":"2026-01-31T23:30:00Z","end":"2026-02-01T00:30:00Z"}'   # 200 duplicate_ignored
curl -s -X POST $BASE/airings -H 'content-type: application/json' \
  -d '{"airing_no":"X-001","track_id":'$TRACK',"start":"2026-01-31T23:30:01Z","end":"2026-02-01T00:30:00Z"}'   # 409

# 3) 月结：1 月和 2 月各 1800 秒，按 60/40 分成 1080 / 720
curl -s "$BASE/reports/monthly?month=2026-01" | python3 -m json.tool
curl -s "$BASE/reports/monthly?month=2026-02" | python3 -m json.tool

# 4) 换表为 30/70（已入库的 1 月播出按新表重算）
curl -s -X PUT $BASE/tracks/$TRACK/rights -H 'content-type: application/json' -d '{
  "entries":[
    {"holder":"甲版权方","valid_from":"2026-01-01T00:00:00Z","valid_to":"2027-01-01T00:00:00Z","share_bps":3000},
    {"holder":"乙版权方","valid_from":"2026-01-01T00:00:00Z","valid_to":"2027-01-01T00:00:00Z","share_bps":7000}
  ]}'

# 5) 校验失败沿用旧表（同一权利人的有效期重叠）
curl -s -o /dev/null -w '%{http_code}\n' -X PUT $BASE/tracks/$TRACK/rights \
  -H 'content-type: application/json' -d '{
  "entries":[
    {"holder":"甲版权方","valid_from":"2026-01-01T00:00:00Z","valid_to":"2026-06-01T00:00:00Z","share_bps":3000},
    {"holder":"甲版权方","valid_from":"2026-05-01T00:00:00Z","valid_to":"2027-01-01T00:00:00Z","share_bps":3000}
  ]}'      # 422

# 6) 余量待认领（合计 60%）与整段暂缓（合计 60% + 50%）
UNDER=$(curl -s -X POST $BASE/tracks -H 'content-type: application/json' \
  -d '{"name":"余量待认领曲目"}' | python3 -c 'import sys,json;print(json.load(sys.stdin)["track_id"])')
curl -s -X PUT $BASE/tracks/$UNDER/rights -H 'content-type: application/json' -d '{
  "entries":[
    {"holder":"甲版权方","valid_from":"2026-01-01T00:00:00Z","valid_to":"2026-02-01T00:00:00Z","share_bps":6000}
  ]}'
curl -s -X POST $BASE/airings -H 'content-type: application/json' \
  -d '{"airing_no":"X-002","track_id":'$UNDER',"start":"2026-01-15T00:00:00Z","end":"2026-01-15T00:00:10Z"}'

OVER=$(curl -s -X POST $BASE/tracks -H 'content-type: application/json' \
  -d '{"name":"整段暂缓曲目"}' | python3 -c 'import sys,json;print(json.load(sys.stdin)["track_id"])')
curl -s -X PUT $BASE/tracks/$OVER/rights -H 'content-type: application/json' -d '{
  "entries":[
    {"holder":"甲版权方","valid_from":"2026-01-01T00:00:00Z","valid_to":"2026-02-01T00:00:00Z","share_bps":6000},
    {"holder":"乙版权方","valid_from":"2026-01-01T00:00:00Z","valid_to":"2026-02-01T00:00:00Z","share_bps":5000}
  ]}'
curl -s -X POST $BASE/airings -H 'content-type: application/json' \
  -d '{"airing_no":"X-003","track_id":'$OVER',"start":"2026-01-16T00:00:00Z","end":"2026-01-16T00:01:00Z"}'

# 报表里 unclaimed_segments / deferred_segments 带播出号与起止
curl -s "$BASE/reports/monthly?month=2026-01" | python3 -m json.tool
```

`scripts/demo.py` 会一次跑完上面全部场景并断言结果，输出可粘贴进交付说明。
运行它会往当前库里写一批带时间戳的演示数据；想得到干净的报表，先 `docker compose down -v`。

`scripts/demo_confirmation.py` 则对运行中的服务跑“核销批次 + 分次确认”全流程并断言：
建批行号与应报秒数、20+16 分次确认、重送幂等、同号异文 409、错行号/超额 422
整份退回且保留原量、补录换表后批次快照不变、按权利人对账到 `completed`。
用法 `BASE_URL=http://127.0.0.1:8000 python3 scripts/demo_confirmation.py`。

## 本地开发 / 测试

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
pytest -q
DB_PATH=data/dev.sqlite3 uvicorn app.main:app --reload
```

测试覆盖（`pytest -q`，共 36 条）：

- 跨月播出的月界裁剪，1 月/2 月各 1800 秒；
- 月内份额有效期变动自动分段（6000 → 4000）；
- 最大余数分摊的精确性与输入顺序无关的确定性；
- 有效期结束但仍在播的区间记为待认领；
- 随机 6 曲 + 跨月播出的守恒不变量：`可报 + 待认领 + 暂缓 == 月内可见秒数`，
  并强制覆盖“正常分摊 / 待认领 / 整段暂缓”三类时段；
- 播出号同号同文幂等（200）与同号异文退回（409）；
- 权利表字段级、有效期重叠、份额范围的 422 校验，失败后当前表不变；
- 换表后用新份额重算已入库补录；
- 并发换表事务未提交时，查询仍读到完整旧快照；提交后读到完整新表；
- 非法月份 422、未知曲目 404、播出时间格式校验；
- 核销批次按月结规则生成带行号明细（播出号/分段起止/权利人/应报秒数，跨月裁剪、
  待认领上下文）；
- 一张行分多次回执累计确认，按权利人汇总应报/已确认/待补，齐额后 `completed`；
- `receipt_id` 原样重送 `duplicate_ignored` 只计一次；同号异文 409 且保留原量；
- 行号不属于本批、单行累计超额、回执内重复行号、秒数非正整数/非整数 → 422，
  整份回滚（同回执夹带的合法行也不入账）；
- 补录与换表后原批次仍锁定生成时快照，而实时报表按新表重算；
- 同一 (曲目, 月份) 重复建批返回既有批次；
- 新 TestClient 指向同一文件库模拟重启，旧确认量与回执仍在并可继续核销；
- 12 线程并发回执打向 100 秒行：恰好 10 张 201、2 张 422，最终确认 100 不超发；
- `/batches` 与 `/confirmation-batches`、`/receipts`、`/lines`、`/summary` 路由等价性。

另有 `scripts/concurrency_check.py`（默认打 8001，可用 `BASE_URL` 覆盖）：20 线程重复提交同一播出号
只入库 1 条、100 条并发补录 + 20 次并发查询无冲突、秒数守恒。
