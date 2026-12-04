# 冷藏交接与免赔后端

Python 标准库实现（`http.server` + SQLite），无第三方依赖。服务重启后所有证据、判定和认可记录都在。

## 运行

```bash
python3 -I runner.py --db data/coldchain.sqlite3 --port 8080
```

`-I` 隔离模式下 `runner.py` 会自行把项目目录加入 `sys.path`。数据默认落在 `--db` 指定的 SQLite 文件（WAL 模式）。

小型可复跑数据：

```bash
# 终端 1
python3 -I runner.py --db data/demo.sqlite3 --port 8080
# 终端 2
python3 -I seed_demo.py --base http://127.0.0.1:8080
```

`data/scenarios.json` 描述五个场景（exempt / claim / no-witness / coverage-gap / partial-cover）。种子脚本是幂等的：已存在的单证不会重复创建，只按当前证据重新判定。

应急转运演示（订单一整单、停接、改派全流程，可重复跑）：

```bash
python3 -I runner.py --db data/transfer.sqlite3 --port 8090 &
python3 -I seed_transfer_demo.py --base http://127.0.0.1:8090
```

脚本内的成功写操作都带固定 `op_id`，重跑只会回放首次结果，不会重复占用舱位。

测试（82 个，全部通过）：

```bash
python3 -I run_tests.py          # 全部
python3 -I run_tests.py engine   # 纯引擎
python3 -I run_tests.py http     # 端到端 HTTP
```

## 判定语义

- 全部时间区间为**左闭右开** `[start, end)`，整数秒；接受 ISO-8601 或 epoch 秒。
- **温区合同阈值**：每件托运物有 `over_temp_threshold_secs`；任一箱的**连续**超温跨度（同向、读数为区间常值、相邻区间相接即合并）达到阈值即为规则违背。
- **换箱**：货物旅程由若干实物箱串成。站点见证的交接以**同一个共同交接时刻**截断交出箱、开启接收箱（取两段区间的交集）。没见证的交接是证据空白；多次交接时间不一致、交接时刻落在箱区间之外、箱区间重叠/断档、读数设备时间倒序或两段有效校时冲突均为**记录矛盾**。
- **校时**：每个校准段给 `business = device + offset`，带界误差使可接受偏移成为一个整数区间 `[offset − bound, offset + bound]`。**同一校准段只允许一个共同偏移**，作用于该段全部读数和它覆盖的全部箱；绝不逐箱逐读数挑最有利值。不同校准段可有各自偏移，所有偏移组合都作为“可能时间线”枚举。外部温度按读数区间常数使用。
- **免赔文件**：只有覆盖在**全程**（`valid_from ≤ 装箱 < 卸箱 ≤ valid_to`）且覆盖**所有箱**的有效文件才算数；只覆盖部分箱或行程中某些时段即证据空白。
- **结论**：
  - 所有可接受偏移结果都合规 → `exempt`
  - 所有可接受偏移结果都超阈 → `claim_pending`
  - 仅部分偏移超阈（`offset_dependent_outcome`）、存在证据空白、或记录矛盾 → `manual_review`，并在 `reason_summary` 里逐条给出原因代码（如 `handover_unwitnessed`、`reading_gap`、`coverage_gap`、`coverage_not_all_boxes`、`record_does_not_cover_box`、`calibration_conflict`、`offset_dependent_outcome`）。**绝不因歧义自动免赔。**
- 判定是确定性的：同一证据版本重复调用 `POST …/verdicts` 返回同一个草案 id。

## 认可与对账

- 只有最新、且基于**当前证据版本**的判定可以认可；托运方 `shipper` 与收货方 `consignee` 各签一次后状态变为 `approved`（`decided_at` 落库）。只有双方都认可的**最新**判定会作为 `current_accepted_verdict_id`。
- 开立对账行 (`POST /consignments/{code}/reconciliation-lines`) 后，只有存在“双方认可 + 当前证据”的结论才能关闭；否则返回 409 `no_current_accepted_verdict`，不能拿过期结论关闭。
- 关闭后写入 `closed_verdict_id` / `closed_verdict_outcome`，按结论结算：`exempt` → 0，其余按申报金额。

## 延迟证据使已认可结论失效

下列录入都会把该托运物的证据版本 +1，并把“已认可”的结论标记为 `invalidated`（附 `invalidated_note`）：

- 迟到的见证（`POST /handovers/{id}/witness`，或补报一条原来缺见证的交接）
- 校时更正（新校准段自动取代旧的 active 段）
- 漏报箱补录（`POST /consignments/{code}/boxes` 再次补箱）
- 新读数、新免赔文件

失效后：

- **已关闭**的对账行保留原关闭记录（`closed_at`、`closed_verdict_id`、原结论、原结算金额），并置 `needs_diff_review = true` 且写明原因；必须通过 `POST /reconciliation-lines/{id}/difference-review` 留痕复核（复核人、说明、可选定新金额），复核也不会抹掉原结论。
- **未关闭**的对账行不会被旧结论关掉：若其引用的是已失效结论则自动清空，`has_current_accepted_verdict` 为 false，关闭请求直接 409。

## 接口一览

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| GET | `/health` | 健康检查 |
| POST | `/transport-orders` | 运输单 |
| POST | `/consignments` | 托运物（阈值、申报金额） |
| GET | `/consignments`、`/consignments/{code}` | 查询（含证据版本、当前认可结论） |
| POST | `/boxes` | 实物箱 |
| POST | `/consignments/{code}/boxes` | 箱上车/下车时间 + 箱级温区（可批量，也可补录漏报箱） |
| POST | `/instruments` | 温度仪（最大采样间隔） |
| POST | `/instruments/{code}/readings` | 追加设备时间严格单调的读数 |
| POST | `/instruments/{code}/calibrations` | 校时（offset + 带界误差），新版本自动取代旧版本 |
| POST | `/consignments/{code}/handovers` | 交接（可先无见证，后可补见证） |
| POST | `/handovers/{id}/witness` | 补报见证 |
| POST | `/consignments/{code}/coverage-documents` | 免赔文件（`all_boxes` 或显式箱清单，修订自动取代） |
| POST | `/consignments/{code}/verdicts` | 判定（幂等） |
| GET | `/consignments/{code}/verdicts`、`/verdicts/{id}` | 判定及原因、覆盖、曝光明细 |
| POST | `/verdicts/{id}/approvals` | 双方认可（`party`: shipper / consignee） |
| POST | `/consignments/{code}/reconciliation-lines` | 开对账行 |
| GET | `/reconciliation-lines`、`?status=open`、`/reconciliation-lines/{id}` | 对账行 |
| POST | `/reconciliation-lines/{id}/close` | 关闭（要求当前双方认可结论） |
| POST | `/reconciliation-lines/{id}/difference-review` | 已关闭行差额复核 |
| GET | `/consignments/{code}/audit` | 逻辑时钟事件流（证据变更、结论失效、关闭） |

错误统一返回 `{"error": {"code", "message", "details"}}`。

## 应急转运

断电应急时，调度员把一批已登记的实物箱（`boxes`）送到可接收的站点。时隙一律是整数；一切区间按到达时隙计算，出发时隙 `<` 到达时隙。规模上限：**单张救援单最多 8 箱**；规划时只看**仍接单（accepting）的班次**，且单次排班候选班次不超过 **24 条**（超出返回 `too_many_candidate_trips`）。

### 基础资料

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| POST | `/stations` | 站点；`cold_room: true` 表示有应急冷房（可中转） |
| GET | `/stations` | 站点列表 |
| POST | `/trips` | 班次：`code`（唯一）、`origin`、`destination`、`depart_slot`、`arrive_slot`（须 > depart）、`temp_c`（固定车厢温度）、`capacity`（标准箱位数） |
| GET | `/trips`、`/trips/{code}` | 班次及已占/可用箱位、是否仍接单 |
| POST | `/boxes/{code}/cold-zone` | 登记箱子**闭合温区** `temp_min_c ≤ temp_max_c` |
| GET | `/boxes/{code}/transfer` | 该箱的温区、涉及其的所有救援单与全部路段 |

### 接单

`POST /rescue-orders`：

```json
{
  "op_id": "create-R1",
  "code": "RESCUE-1",
  "destination": "MARKET",
  "latest_slot": 220,
  "boxes": [
    {"box": "BOX-1", "origin": "FARM", "earliest_slot": 0},
    {"box": "BOX-2", "origin": "FARM", "earliest_slot": 5}
  ]
}
```

校验与约束：

- 每箱的起点与全单共同目的站必须不同；抵达目的站即结束该箱转运。
- 每段车厢温度必须落在该箱已登记的闭合温区 `[temp_min_c, temp_max_c]` 内。
- 中转**只在同一站点**接续；允许 `depart_slot == arrive_slot` 同刻换车；中转等待 `depart - 到达` 最多 **2 个时隙**（中转站必须有冷房）。
- 未装车的箱子只受其 `earliest_slot` 约束；最早可走时隙之后无额外等待上限。
- 箱位：一箱一段占一班一个箱位；已订（含其他救援单、已装、已到）的舱位不可被新单占用，也**永不**因停接而释放已装车部分。
- 同一箱不能同时出现在两张未送齐的救援单上（`box_in_use`）。

**整单成功或整单拒绝**：只要有一箱排不出同时可行的完整路线，返回 `409 no_feasible_route`，数据库不留任何新预订/舱位。允许分车、换车、任意可行解（求解器按到达时隙最早优先，确定且可复现）。

### 班次停接

`POST /trips/{code}/stop-accepting`（`{"op_id": ...}`）。停接后该班：

- 不再接受新预订（新的救援单规划时直接跳过它）。
- 不能兑现**未装车**的旧预订；凡后续预订用了该班的未送齐救援单全部转为 `pending_reroute`。
- 该单**全部未装车**的路段立即 `released` 释放舱位；已装车、已到站的记录原样保留。
- 已经装车的箱子仍可正常报到站，装车占用的舱位**永久**计在该班（`loaded_or_arrived_slots`）。

返回 `{"trip": {...}, "reassigned_orders": [...], "released_legs": [...]}`。

### 装车与到站

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| POST | `/rescue-orders/{code}/boxes/{box}/load` | 兑现该箱**当前有效的下一段**预订 |
| POST | `/rescue-orders/{code}/boxes/{box}/arrive` | 报到站（可在班次出发前登记装车，到站回执可补报） |

装车规则：

- 只能兑现 `next_leg`（查询里给出的该箱尚可装车的下一段）；可选用 `"trip"` 指明，若与预订不符返回 `wrong_leg`。
- 首次装车前箱子在救援单登记的起点；中转前一段必须**先报到站**，否则 `409 awaiting_arrival`；装载时还需货箱确实位于该段始发站（`wrong_station`）。
- 待改派 (pending_reroute) 期间拒绝装车（`order_pending_reroute`）；已送达/无后续段另有明确错误码。
- 到站回执只由装载中的该段触发；到达目的站后救援单自动转 `completed`。
- 续接时间一律按班次**登记的到达时隙**计算，不依赖回执的实际时间。

### 改派

`POST /rescue-orders/{code}/reroute`：`{"op_id": "...", "earliest_slot": 140}`。

- 仅对 `pending_reroute` 的单可用（其他状态 `invalid_order_status` / `completed`）。
- 提交一个「最早还能新排班的时隙」；从**箱子当前已确认的站点**继续接续，一次为**全部未送达的箱子**补齐剩余路线。
- 仍在中转起点、没装过车的箱子，`earliest_slot` 取**原登记的**最早可走时隙与本次改派 floor 的较大者。
- 已装车未到的箱子按该班的**预定到达时隙**续接；下一段仍须等报到站回执后才能装车。
- 已抵达中转站或仍在途的箱子，等待上限从该班时刻表的**到达时隙**算起（不受回执时间影响）。
- 改派订不到时返回 `409 no_feasible_route`，单保持 `pending_reroute`，**不留下任何部分新预订**。

### 查询

`GET /rescue-orders/{code}`（或 `GET /rescue-orders`）里每箱给出：

- `legs`：已订/已装/已到的全部路段及状态（`reserved`/`loaded`/`arrived`/`released`）；
- `current_location` + `location_kind`（`origin`/`transferred`/`in_transit`/`delivered`）；
- `confirmed_arrival_slot`（最后确认到站的中转站时隙）与 `in_transit`（在途班次）；
- `next_leg`：尚可装车的下一段（没有则为 `null`）。

### 并发与幂等

- 接单、停接、改派、装车、到站都是**单个 SQLite 立即事务**：写操作串行化，查询只看到一次完整操作后的状态，舱位不会超用（`test_concurrent_bookings_never_oversell` 用 8 个并发线程验证只有 3 个 1 箱位班次成功）。
- 每个成功写操作必须带调用方 `op_id`。同号同内容重送返回首次结果（含首次状态码/响应体，落库在 `operations` 表，重启后仍生效）；同号改内容返回 `409 op_id_conflict`。**校验失败不消耗 op_id**，修正后可复用。


## 代码结构

- `coldchain/timeutil.py`：左闭右开区间运算
- `coldchain/timeline.py`：换箱截断、连续性检查
- `coldchain/coverage.py`：逐箱有效免赔覆盖
- `coldchain/engine.py`：纯函数判定引擎（无 IO，可单测）
- `coldchain/snapshot.py`：从 SQLite 组装证据快照
- `coldchain/db.py`：schema、逻辑时钟、证据版本与失效逻辑
- `coldchain/service.py`：业务编排与输入校验
- `coldchain/transfer.py`：应急转运（站点/班次/接单/停接/装车/到站/改派，写操作幂等）
- `coldchain/planner.py`：纯函数路线规划（同站接续、温区、等待上限、箱位）
- `coldchain/server.py` / `runner.py`：HTTP 路由
- `tests/`：`test_engine.py`、`test_offsets.py`（纯引擎）、`test_planner.py`（纯规划）、`test_http.py`（端到端 + 重启）、`test_transfer.py`（应急转运端到端）
