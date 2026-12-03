# 电台版权月结 API

按 UTC 月份核算每首曲目中各权利人的实播秒数，用于版权用量申报。FastAPI + SQLite（WAL），
Docker Compose 一条命令启动。

## 启动

```bash
docker compose up --build -d
curl -s http://127.0.0.1:8000/health        # {"status":"ok"}
python3 scripts/demo.py                     # 需要本机 httpx；也可直接看下方 curl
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

交互文档：`http://127.0.0.1:8000/docs`。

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

## 本地开发 / 测试

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
pytest -q
DB_PATH=data/dev.sqlite3 uvicorn app.main:app --reload
```

测试覆盖（`pytest -q`，共 23 条）：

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
- 非法月份 422、未知曲目 404、播出时间格式校验。

另有 `scripts/concurrency_check.py`（默认打 8001，可用 `BASE_URL` 覆盖）：20 线程重复提交同一播出号
只入库 1 条、100 条并发补录 + 20 次并发查询无冲突、秒数守恒。
