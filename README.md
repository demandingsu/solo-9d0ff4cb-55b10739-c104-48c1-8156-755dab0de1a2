# 社区电台重播单编排服务

给播放器发重播单：按顺序列出录音编号与要播的毫秒区间；同一段录音可在多期
节目里反复用。编辑可撤播录音中的一段，确认撤播后取单会把每处重叠换成等长
静音，后续片段仍按原定时间开播。已下发的单凭下发单号回查当时内容。

播放器按场次回报播了什么（下发单号、回执号、按节目时间线计的已播区间）。
编辑按录音号查各场实播毫秒数与合计，用于和授权方对账。

- 编排 / 撤播 / 取单 / 回查 / 回执 / 实播统计：FastAPI（`/docs` 可直接试）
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
6. `POST /api/receipts` 报送播放器回执（`session_no / delivery_no /
   receipt_no / spans`），同回执号再报即整份更正
7. `GET /api/recordings/{recording_id}/playback` 查该录音各场实播与合计

## 时间口径

- 录音与撤播区间都用录音内的半开区间 `[start_ms, end_ms)`。
- 单张播放单按 `position` 升序排；每个条目在节目时间线上的
  `timeline_start_ms` 是前面所有条目 `duration_ms` 之和。
- 条目 `duration_ms = end_ms - start_ms`，撤播只把相交部分**替换成等长静音**，
  条目时长不变，所以后续片段的开播时间不受影响。
- `mute_spans` 给出每处静音在录音坐标中的 `start_ms/end_ms`，以及在本片段内的
  `offset_ms`（相对片段开头），播放器按 `offset_ms` 插入静音即可。
  条目若整段都被撤播，`fully_muted = true`。
- 回执 `spans` 用**节目时间线**的半开区间 `[start_ms, end_ms)`，相对该场次
  首次受理的那张下发单的 `timeline_start_ms` 起点。播放器报的是实际播出位置，
  服务器不假设它是“从片头连续播”。

## 回执与实播统计

**受理规则**

- 回执字段：`session_no`（场次）、`delivery_no`（下发单）、`receipt_no`
  （回执号）、`spans`（节目时间线已播区间，可多段）。
- 同一场次只认**首次受理**的下发单：场次首次受理时绑定该 `delivery_no`，
  之后同一场次报别家下发单一律 409 退回；换一场次则分开计时。
- 区间必须是半开、`end_ms > start_ms`；任一段 `end_ms` 超出该下发单
  `total_duration_ms` 即 409 退回，**原回执照旧**（整份不写库）。
- 同一 `receipt_no` 再次报送即**整份更正**：用本次 `spans` 整体替换旧区间，
  `revision + 1`。更正里把某段删掉、缩短、加长都只以最后一次为准，
  不会和旧值累加；`spans: []` 表示该回执清零。
- 更正不能把回执号改挂到别的场次或下发单（409，原回执照旧）。
- 一次报送在单个写事务里完成，失败整份回滚。

**计秒口径**

- 只算下发单里真实可播的部分：区间先裁到对应条目的
  `[timeline_start_ms, timeline_start_ms + duration_ms)`，再扣掉该条目的
  `mute_spans`（撤播静音）。静音段与超条目范围的部分不计实播。
- 同一场次内所有有效回执的区间先并集再计时：**同场重叠时段只计一次**。
  一次播出报成多份回执（各回执号）时也不会重复加。
- 一条录音在一张单里出现两处（或同一场里播了两处）时，按单内 `position`
  分别出明细；换场次播出则另出一条明细，均汇到同一录音的合计。
- 明细里 `sessions[].positions[]` 给每个播出位置的实播毫秒，
  `sessions[].played_ms` 是该场合计，顶层 `total_ms` 是跨场合计。

**查询一致性**

`GET .../playback` 与 `GET /api/playback` 在一个只读事务（WAL 快照）内读完
全部回执与下发单再计算：更正提交前看到整份旧值，提交后看到整份新值；
返回的明细之和恒等于合计，不会把两份状态拼在一起。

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
| POST | `/api/receipts` | 报送回执；同回执号再报即整份更正 |
| GET | `/api/recordings/{recording_id}/playback` | 按录音号查各场实播与合计 |
| GET | `/api/playback` | 全部录音的实播汇总 |

## 并发一致性

`dispatch`（取单）、`confirm`（撤播确认）与 `POST /api/receipts`（回执受理/
更正）都在单个 `BEGIN IMMEDIATE` 事务里完成读写。取单 / 确认不会出现部分条目
已静音、部分未静音的混合快照；回执不会出现区间已删一半、明细新旧混杂。
每个请求独占一条 SQLite 连接，WAL + `busy_timeout=30s` 负责写串行化；
统计查询用 `BEGIN DEFERRED` 只读事务，整次计算共用同一已提交快照。

## 自测

```bash
pip install -r requirements.txt pytest httpx
pytest tests -q
```

覆盖：部分撤播只静音相交段、整段撤播、复用段的多条目一致性、后续片段开播
时间不变、撤播后旧下发单内容不变、未确认撤播不生效、非法输入、静音区间合并
（相交/相邻/跨界裁剪）、8 路并发取单 + 同时确认（重复多次）。

回执部分（`tests/test_receipts.py`）覆盖：按录音/场次/播出位置归集实播、
跨条目边界按条目拆分、静音段不计、同场重叠回执只计一次、整份更正删除/缩短/
加长/清零、越界更正退回且原回执照旧、场内换单退回、回执号不能改挂场次、
非法区间校验、明细与合计恒等、更正与查询并发只看到整份旧值或整份新值。

## 实测结果（2026-12-01，本机无 Docker）

- `pytest tests -q`：**24 passed**（既有 9 项 + 回执 15 项；回执用例另外连跑
  3 次全通过）。
- 用 `uvicorn app.main:app` 起服务（与容器 CMD 相同），`GET /docs` 返回 200，
  `GET /openapi.json` 暴露全部 14 条操作（11 条路径）。
- HTTP 端到端实测（真实网络请求，非 TestClient）：
  - 编排 3 段（A 1000–11000、B 0–40000、A 20000–30000），时间线
    `[0, 10000, 50000]`，总长 60000ms。
  - 确认撤播 A `[5000,7000)` 后，仅第 1 段（A 前段）出现
    `mute_spans=[{start:5000,end:7000,offset:4000,duration:2000}]`，其余不受影响；
    时间线仍为 `[0, 10000, 50000]`，每条时长不变。
  - 撤播前下发的单号回查内容与下发时逐字节一致；新取单为撤播后状态。
  - S-1 回执 `[0,5000)`、`[12000,20000)`、`[52000,57000)`：REC-A 合计 10000
    （位置 0/2 各 5000），REC-B 合计 8000。
  - S-1 再报 `RCP-2 [3000,6000)`：与 `RCP-1` 重叠，REC-A 位置 0 计
    `[0,6000)=6000`（不是 5000+3000），合计 11000。
  - 整份更正 `RCP-2` 为 `[6000,7000)`：合计仍 11000；再把 `RCP-1` 改回
    `[0,5000)` 得 6000，说明每次更正都是整份替换。
  - 越界更正 `RCP-1 [0,61000)`（下发单总长 60000）返回 409，随后正确报
    `RCP-1` 的 `revision=2`（被拒那次不计数、不写库）。
  - 同场 `S-1` 换报第二张下发单返回 409；另立 `S-2` 用第二张单得 REC-A
    合计 13000（S-1 6000 + S-2 7000）。
  - 实网并发：1 线程循环整份更正 `RCP-1`，4 线程各查 80 次 REC-A 实播，
    320 次读取只出现 `{5000, 14000}` 两个整份结果，0 错误，每次
    合计 = 各位置明细之和。
  - 8 路并发取单 + 同时确认 A `[5000,22000)`（同时压中第 1、3 段）：
    0 错误，各单静音状态集合为 `{(True,False,False), (True,False,True)}`，
    没有出现 `(True,False,False)` 这种半旧半新；时间线与回查一致性均通过。

## 已知未完成 / 限制

- 本机没有 Docker，`docker compose up` 未实际跑过；仅用 uvicorn 直连 +
  HTTP 端到端实测了同一镜像启动命令（见交付说明）。
- 撤播只支持录音区间，不支持按“某期节目的某个条目”单独撤播。
- 未做鉴权、分页与下发单过期/重放策略；单号用随机 hex。
- 撤播申请不能撤回（未提供 cancel 接口）。
- 回执没有单条查询与删除接口，也不能撤回已受理的回执；场次与下发单的绑定
  一旦建立不能解除（这符合“只认首次受理”的口径，但运营上若需纠错只能另报
  场次）。
- 实播按回执上报的节目时间线区间计，不核对播放器本地时钟与服务器时间；
  同一播出位置内不同回执号的区间做并集，不做优先级裁决。
- 回执不接受“按录音坐标”报的区间；如果播放器只能报录音内偏移，需要另加换算
  层（当前要求按节目时间线报）。
