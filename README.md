# 社区电台重播单编排服务

给播放器发重播单：按顺序列出录音编号与要播的毫秒区间；同一段录音可在多期
节目里反复用。编辑可撤播录音中的一段，确认撤播后取单会把每处重叠换成等长
静音，后续片段仍按原定时间开播。已下发的单凭下发单号回查当时内容。

- 编排 / 撤播 / 取单 / 回查：FastAPI（`/docs` 可直接试）
- 存储：SQLite（WAL、`BEGIN IMMEDIATE` 写事务）
- 启动：Docker Compose

## 快速开始

```bash
docker compose up --build
# 打开 http://localhost:8000/docs
```

`/docs` 试用顺序：

1. `POST /api/recordings` 建两条录音（如 `REC-A` 60s、`REC-B` 40s）
2. `POST /api/playlists` 编排一张单，`items` 按顺序给出
   `recording_id / start_ms / end_ms`（`end_ms - start_ms` 为毫秒时长）
3. `POST /api/playlists/{playlist_no}/dispatch` 取单，记下返回的 `delivery_no`
4. `POST /api/recalls` 发起撤播 → `POST /api/recalls/{id}/confirm` 确认
5. 再取一次单，重叠处变成静音；用 `GET /api/dispatches/{delivery_no}`
   可回查第 3 步那张单的原始内容

## 时间口径

- 录音与撤播区间都用录音内的半开区间 `[start_ms, end_ms)`。
- 单张播放单按 `position` 升序排；每个条目在节目时间线上的
  `timeline_start_ms` 是前面所有条目 `duration_ms` 之和。
- 条目 `duration_ms = end_ms - start_ms`，撤播只把相交部分**替换成等长静音**，
  条目时长不变，所以后续片段的开播时间不受影响。
- `mute_spans` 给出每处静音在录音坐标中的 `start_ms/end_ms`，以及在本片段内的
  `offset_ms`（相对片段开头），播放器按 `offset_ms` 插入静音即可。
  条目若整段都被撤播，`fully_muted = true`。

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/recordings` | 建录音（编号、标题、总时长） |
| GET | `/api/recordings` | 录音列表 |
| POST | `/api/recalls` | 发起撤播申请（`pending`） |
| POST | `/api/recalls/{id}/confirm` | 确认撤播，之后取单生效 |
| GET | `/api/recalls` | 撤播申请列表 |
| POST | `/api/playlists` | 编排重播单 |
| GET | `/api/playlists` | 单列表 |
| GET | `/api/playlists/{playlist_no}` | 按当前撤播状态查看整单 |
| POST | `/api/playlists/{playlist_no}/dispatch` | 取单（生成冻结快照） |
| GET | `/api/dispatches/{delivery_no}` | 凭下发单号回查当时内容 |

## 并发一致性

`dispatch`（取单）和 `confirm`（撤播确认）都在单个 `BEGIN IMMEDIATE`
事务里完成读写：整张单要么整体是撤播前状态，要么整体是撤播后状态，不会出现
部分条目已静音、部分未静音的混合快照。每个请求独占一条 SQLite 连接，
WAL + `busy_timeout=30s` 负责写串行化。

## 自测

```bash
pip install -r requirements.txt pytest httpx
pytest tests -q
```

覆盖：部分撤播只静音相交段、整段撤播、复用段的多条目一致性、后续片段开播
时间不变、撤播后旧下发单内容不变、未确认撤播不生效、非法输入、静音区间合并
（相交/相邻/跨界裁剪）、8 路并发取单 + 同时确认（重复多次）。

## 实测结果（2026-12-01，本机无 Docker）

- `pytest tests -q`：**9 passed**（并发用例额外连跑 10 次全通过）。
- 用 `uvicorn app.main:app` 起服务（与容器 CMD 相同），`GET /docs` 返回 200，
  `GET /openapi.json` 暴露全部 9 条路径。
- HTTP 端到端实测（真实网络请求，非 TestClient）：
  - 编排 3 段（A 1000–11000、B 0–40000、A 20000–30000），时间线
    `[0, 10000, 50000]`，总长 60000ms。
  - 确认撤播 A `[5000,7000)` 后，仅第 1 段（A 前段）出现
    `mute_spans=[{start:5000,end:7000,offset:4000,duration:2000}]`，其余不受影响；
    时间线仍为 `[0, 10000, 50000]`，每条时长不变。
  - 撤播前下发的单号回查内容与下发时逐字节一致；新取单为撤播后状态。
  - 8 路并发取单 + 同时确认 A `[5000,22000)`（同时压中第 1、3 段）：
    0 错误，各单静音状态集合为 `{(True,False,False), (True,False,True)}`，
    没有出现 `(True,False,False)` 这种半旧半新；时间线与回查一致性均通过。

## 已知未完成 / 限制

- 本机没有 Docker，`docker compose up` 未实际跑过；仅用 uvicorn 直连 +
  HTTP 端到端实测了同一镜像启动命令（见交付说明）。
- 撤播只支持录音区间，不支持按“某期节目的某个条目”单独撤播。
- 未做鉴权、分页与下发单过期/重放策略；单号用随机 hex。
- 撤播申请不能撤回（未提供 cancel 接口）。
