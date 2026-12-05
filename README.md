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

测试（141 个，全部通过）：

```bash
python3 -I run_tests.py          # 全部
python3 -I run_tests.py engine   # 纯引擎
python3 -I run_tests.py http     # 端到端 HTTP
python3 -I run_tests.py coldroom # 冷房分装/召回/告知
python3 -I run_tests.py stocktake # 货架盘点/盘亏冻结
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


## 冷房分装、批次召回与客户告知

合作社冷房把成批来货分装成带独立封签的包裹，包裹还能再次分装。供货批次召回时，站点要拦下在库受影响库存，并知道已交货的货该通知谁；分装单更正（串写补正）后，还要能纠正已经发出的通知。这一整套业务实现在 `coldchain/coldroom.py`，沿用 `stations` 站点登记与同一个 SQLite 库，与既有温区判定/应急转运互不干扰。

### 可复跑演示

```bash
# 终端 1
python3 -I runner.py --db data/coldroom_demo.sqlite3 --port 8091
# 终端 2（可反复重跑：固定 op_id 回放首次写结果；确认按待办 id 幂等）
python3 -I seed_coldroom_demo.py --base http://127.0.0.1:8091
```

演示脚本走完「收货两批次 → 串写分装单（来源封签互换）→ 两整包交货带回执 → 按批次召回 → 确认召回待办 → 完整更正分装单 → 分别确认更正待办与新召回待办 → 第二批次召回/解除/更正」全流程，并打印每起召回当前涉及的在库封签、已交货回执、确认记录与可核对来源链。

### 领域语义

- **登记**：在已登记站点（`POST /stations`，冷房站点建议 `cold_room: true`）收货时登记供货批次 `batch`、唯一封签 `seal` 和**正整数**重量 `weight`。批次可由收货自动建档，也可先用 `POST /coldroom/batches` 登记（带 `supplier`）。
- **分装单**：一次分装在**同一站点**、一个立即事务内**一次性用完**一组仍在库（`status=in_stock`）且**未命中任何生效召回**的输入包裹；生成若干**新封签**产出包裹。提交完整矩阵：每个产出逐个注明从每个输入取的正整数重量。
  - 守恒：每个输入的分配重量之和必须等于其登记总重；每个产出的重量等于其分配之和（若显式给 `weight` 则必须相等）。任一不平返回 `409 weight_mismatch` 且整单回滚，不留任何封签/状态变更。
  - 输入封签必须存在、同站、在库、未封存；产出封签不得与既有封签重复。
  - 分装后输入包裹置 `consumed`，产出为 `output` 类在库包裹。
- **来源批次**：来自同一包裹的**任何正重量**都携带该包裹的**全部**来源批次。因此产出的来源批次集合 = 其当前矩阵各输入来源集合的并集，沿当前修订版分装单递归到收货叶子。重量大小不影响归属，只有「哪条正重量边存在」影响。
- **更正**：`POST /coldroom/repacks/{code}/corrections` 按**完整分装单**提交；必须保持原输入/产出封签集合，以及每个输入、产出的**各自总重**（行和/列和不变）。每次提交生成新 `revision` 并保留全部历史矩阵；已发生的后续分装与交货原样有效（封签与总重不变，后续平衡不被破坏），所有后代包裹的来源按新矩阵**实时重判**。
- **召回与封存**：值班员按供货批次发起**具名召回**（`code` 唯一）或解除。召回 `active → lifted`，记录永不删除。同一包裹可同时命中多起召回。在库包裹只要命中任一生效召回即视为封存（视图 `sealed=true`、`matched_recalls=[...]`）；**交货与分装入口都拦截**，返回 `409 parcel_sealed` 并列出命中召回。解除一项或更正来源后，仍命中其他召回的包裹继续封存。
- **交货**：一次交出**整包**，记录 `customer` 与全局唯一 `receipt` 回执。交货后包裹置 `delivered`，不能再次交货（`parcel_already_delivered`），也不能用于分装（`parcel_not_in_stock`/`parcel_used_in_repack`）；回执号重复返回 `receipt_exists`。
- **告知待办状态机**：对**每起召回 × 每张交货回执**，在每次写操作（召回发起/解除、分装、更正、交货、确认）的同一事务内执行对账：
  - `hit` = 该召回仍生效 **且** 回执包裹当前来源含其批次（召回解除或来源被更正掉都算不命中）。
  - `last` = 该 (召回, 回执) 对最近一条**已确认**告知的类型：`recall`（召回告知）/ `correction`（更正告知）/ 无。
  - `hit=true` 且 `last ≠ recall`（没发过，或最后发的是更正）→ 生成 **recall 待办**。
  - `hit=false` 且 `last=recall`（最后发的是召回，现已不命中）→ 生成 **correction 待办**。
  - 其余情况无待办。
  - 不再需要的 `open` 待办立即置 `invalidated`（`invalidate_reason=no_longer_needed`）；同一需求之后再次出现会创建**全新 id/code** 的待办。用旧 id 确认返回 `409 todo_invalidated`（details 里给出当前 open 待办），绝不能用旧编号确认新待办。
  - `POST /coldroom/todos/{id}/confirm` 表示站点确认已通过线下方式（电话/短信/邮件，本服务不连接）发出告知：写一条不可变 `notification_confirmations` 记录（含类型、确认人、时间），待办置 `confirmed`，并再次对账生成后继待办（例如确认更正后当前仍命中 → 新召回待办）。
  - **重送已确认编号**：同一 todo id 重复确认直接返回**首次确认时冻结的响应**（含原确认 id/时间），即使之后又发生了更正；确认记录与交货回执都落 SQLite，重启后继续办理。
- **操作顺序**：所有写都是单个 `BEGIN IMMEDIATE` 事务（SQLite 串行化），对账、事件、幂等记录与业务行一起提交；GET 用一致读快照。交错的召回/更正/交货在查询里只可能看到某个完整操作之后的状态，`GET /coldroom/events` 给出 `coldroom_*` 逻辑事件流。

### 接口一览（规范前缀 `/coldroom`，多数资源另有顶层别名）

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| POST | `/stations` | 沿用既有站点登记（冷房 `cold_room:true`） |
| POST/GET | `/coldroom/batches`（别名 `/supply-batches`、`/batches`） | 登记/列出来货供货批次 |
| POST | `/coldroom/inbound`（别名 `/coldroom/receipts`、`/inbound`） | 收货登记：`{op_id?, site, batch, seal, weight}` |
| GET | `/coldroom/parcels`（别名 `/parcels`） | 包裹列表，过滤 `site/status/kind/seal/batch/sealed` |
| GET | `/coldroom/parcels/{seal}` | 包裹详情（当前来源批次、命中召回、相关分装单、来源边） |
| GET | `/coldroom/parcels/{seal}/chain` | 可核对来源链：递归边 `{slip, revision, from_seal, to_seal, weight}` + 叶子批次 |
| POST | `/coldroom/repacks`（别名 `/repacks`） | 提交完整分装单（见下） |
| GET | `/coldroom/repacks`、`/coldroom/repacks/{code}` | 分装单当前矩阵与全部修订历史 |
| POST | `/coldroom/repacks/{code}/corrections`（别名 `.../correct`） | 按完整分装单更正（保封签、保总重，revision+1） |
| POST/GET | `/coldroom/recalls`（别名 `/recalls`） | 发起具名召回 / 召回列表 |
| GET | `/coldroom/recalls/{code}` | 该召回当前涉及的**在库封签**、**已交货回执**（均带来源链）与 open 待办 |
| POST | `/coldroom/recalls/{code}/lift` | 解除召回 `{op_id?, by?, note?}` |
| POST/GET | `/coldroom/deliveries`（别名 `/deliveries`） | 整包交货 `{op_id?, seal, customer, receipt, site?}` / 回执列表（可按 `customer/receipt/seal/recall` 过滤） |
| GET | `/coldroom/deliveries/{receipt}` | 原交货回执 + 包裹当前来源 + 每起召回的命中/最近告知/待办状态 |
| GET | `/coldroom/todos`（别名 `/notification-todos`、`/coldroom/notification-todos`、`/todos`） | 待办列表，过滤 `status/kind/recall/receipt` |
| GET | `/coldroom/todos/{id}`（同样有 `/notification-todos/...` 别名） | 单张待办（id 或 `TODO-000001` 编号均可） |
| POST | `/coldroom/todos/{id}/confirm` | 确认待办已发出 `{confirmed_by?, note?}`；已确认重放原结果，已失效返回 409 |
| GET | `/coldroom/confirmations`（别名 `/notification-confirmations`） | 发送确认记录（可查、重启保留） |
| GET | `/coldroom/events?limit=200` | 冷房业务逻辑事件流 |

错误仍统一为 `{"error": {"code", "message", "details"}}`。新业务常见错误码：`missing_field` / `invalid_field`（400）、`not_found`（404）、`seal_exists` / `slip_exists` / `recall_exists` / `receipt_exists` / `op_id_conflict`（409）、`weight_mismatch` / `duplicate_allocation` / `unknown_input` / `empty_output` / `duplicate_input` / `duplicate_output` / `mixed_sites` / `slip_seals_mismatch` / `parcel_not_in_stock` / `parcel_used_in_repack` / `parcel_already_delivered` / `parcel_sealed` / `recall_not_active` / `todo_invalidated`（409）。

### 分装单请求体

嵌套矩阵（推荐）：

```json
{
  "op_id": "rp-1",
  "code": "SLIP-1",
  "site": "COLD",
  "inputs": ["SEAL-A", "SEAL-C"],
  "outputs": [
    {"seal": "PKG-X", "allocations": [
      {"input": "SEAL-A", "weight": 60},
      {"input": "SEAL-C", "weight": 40}]},
    {"seal": "PKG-Y", "allocations": [
      {"input": "SEAL-A", "weight": 40},
      {"input": "SEAL-C", "weight": 40}]}
  ]
}
```

也接受扁平矩阵 `{"lines": [{"output": "PKG-X", "input": "SEAL-A", "weight": 60}, ...]}` 与常见别名字段（`station`/`batch_code`/`seal_code`/`lines` 等）。更正请求体去掉路径已有的 `code` 即可，矩阵必须是覆盖原封签集合的完整新矩阵。

### 通知对账示例（串写更正）

```text
收货 A=批次B(100)、C=批次OK(100)
SLIP-1 rev1（串写）：PKG-ALPHA←C100，PKG-BETA←A100
交货 ALPHA→Green Market/RCPT-ALPHA-001；BETA→River Shop/RCPT-BETA-001
召回 RCL-1 批次B
  → 仅 (RCL-1, RCPT-BETA-001) 生成 recall 待办 TODO-000001
确认 TODO-000001（recall 告知已发）
更正 SLIP-1 rev2：PKG-ALPHA←A100，PKG-BETA←C100（封签与各 100 总重不变）
  → (RCL-1, RCPT-ALPHA-001) 新 recall 待办（新编号）
  → (RCL-1, RCPT-BETA-001) 因最后告知是 recall 而当前不命中 → correction 待办
确认 correction 待办 → 客户告知链闭环；旧 TODO-000001 重放仍返回原召回确认
```

### 并发与持久化

- 收货、分装、更正、召回、解除、交货都是单 SQLite 立即事务；待办对账在同一事务内完成。`tests/test_coldroom.py` 用 8 个并发交货同一包裹、6 个并发分装同一输入组验证只有一个成功、库存不被重复占用。
- 带 `op_id` 的写操作复用 `operations` 幂等表（同号同内容回放首次响应，同号改内容 409，校验失败不消耗 op_id）；待办确认以 todo id 自身幂等并冻结首次响应。
- 所有表在同一个 SQLite 文件（WAL），重启后封签、分装修订与来源链、召回、回执、待办、确认记录全部可查；`TestRestartPersistence` 与 `seed_coldroom_demo.py` 的重启/重跑均验证这一点。


## 货架盘点与盘亏冻结

冷房边营业边按货架盘点：库位操作、交货、分装、召回与盘点交错进行，所有写操作都是单个 SQLite 立即事务并由持久化逻辑时钟定序，因此任何查询看到的都是「某一次完整操作依次生效」后的状态。实现于 `coldchain/stocktake.py`，与分装/召回共用同一 SQLite 库与 `operations` 幂等表。

### 库位模型

- 每个站点可登记多个货架（`POST /coldroom/shelves`，货架编码全局唯一）。
- 收货来的旧库存、分装产出的新包裹起初都是**未上架**（`location_kind=unracked`）。员工把本站在库封签放上指定货架（`POST /coldroom/shelves/place`），或在本站货架间移库。同一封签同一时刻至多有一个开放在架记录（`shelf_stays` 上有部分唯一索引保证）。
- 重复登记到**原货架**视为原地未动（返回 `moved=false`，stay 不变）；换到另一货架则结束旧 stay、开启新 stay。跨站放置返回 409 `wrong_site`。
- 交货或被分装耗用后包裹**离架**（开放 stay 自动以 `delivered`/`consumed` 结束）；之后若再回架（例如新包裹）是全新 stay。中途离架又回来的包裹按**新入架**处理。

### 扫描分类（以服务接受扫描时的账面为准）

每轮盘点针对一个货架（`POST /coldroom/stocktake/rounds`，`code` 可由服务生成 `ROUND-000001`）；同一货架可以有独立的重叠轮次，互不影响。开盘后逐个提交实扫封签（`POST .../rounds/{ref}/scans`），分类在**接受那一刻**判定并冻结在扫描行上，之后的账面变化不能改写这条实扫：

| classification | 含义 | valid |
| --- | --- | --- |
| `on_shelf` | 当时确实在该货架（只证明落中的那一次连续在架） | true |
| `other_location` | 账上有货但在其他货架，或仍未上架 | false |
| `unknown_seal` | 账外货：封签在系统中不存在 | false |
| `delivered_or_consumed` | 已经交货出库或被分装耗用 | false |

每条扫描都保存 `snapshot`（当时的包裹状态/库位/stay id）与 `shelf_at_scan`；对已结盘轮次再扫返回 409 `round_not_open`。

### 结盘语义

`POST .../rounds/{ref}/close` 对**结盘时仍在该架**的每个包裹落一条结果项并冻结整轮结果（`result_json` + `stocktake_round_items`，重启后可查）：

- `verified`：本次连续在架有本轮有效扫描（按 **(封签, stay)** 匹配——离架前的扫描不能证明回来后的新 stay）。
- `shortage_candidate`：无有效扫描，且自开盘以来一直在架（stay 起点早于开盘时刻）。账上一直在这里却没找到的包裹。
- `recount`：盘点途中新入架、或离架后又回来（新 stay 起点不早于开盘），需要复点。

另有 `counts.offbook_scans` 统计账外扫描；扫描记录与结盘结果永久保留，`GET /stocktakes/{ref}` 随时可查。

### 主管冻结与现场找回

主管按某轮的盘亏候选确认冻结（`POST .../rounds/{ref}/freezes`，`{seal, by}`），必须**同时**满足，否则拒绝处置且原盘点记录原样保留：

1. 该封签确实是本轮的 `shortage_candidate`（否则 `not_shortage_candidate`）；
2. 包裹仍处于该次连续在架（开放 stay 与结果项记录的 stay 一致，否则 `stay_changed`）；
3. 自本轮开盘以来，没有在**别的轮次**被有效扫到（否则 409 `seen_elsewhere`，details 给出是哪一轮）；
4. 包裹尚无生效盘亏冻结（否则 `freeze_exists`）。

冻结（原因固定为 `stocktake_loss`）后禁止移库、交货和用作分装输入，三处入口统一返回 409 `parcel_sealed` 并在 details 给出冻结编号。员工现场找到后，凭该次冻结与所在货架确认找回（`POST /coldroom/stocktake/freezes/{ref}/recover`，可带 `shelf` 校验），解除该条盘亏冻结；找回本身记为一条 `source=recover_sighting` 的**有效见货**，自动写入该货架所有未结轮次。

批次召回封存与盘亏冻结**独立生效**：召回是实时派生的 `sealed`，盘亏冻结是独立的 `loss_frozen`；解除任一原因都不能绕过另一种限制。包裹查询（`GET /coldroom/parcels/{seal}`）可看到当前库位（`location_kind`/`shelf`/`on_shelf_since`）、冻结原因（`freeze_reasons`）及完整处置记录（`freezes`，含已解除项）。

### 接口一览（规范前缀 `/coldroom`，括号内为别名）

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| POST/GET | `/coldroom/shelves`（`/shelves`） | 登记货架 / 货架列表（可按 `site` 过滤） |
| GET | `/coldroom/shelves/{code}`（`/shelves/{code}`） | 货架详情：当前在架封签、相关轮次 |
| POST | `/coldroom/shelves/place`（`/shelves/place`、`/placements`） | 上架/移库；同架重复登记为原地未动 |
| POST/GET | `/coldroom/stocktake/rounds`（`/stocktakes`） | 开盘（指定 `shelf`，可选 `code`）/ 轮次列表（`shelf`、`status` 过滤） |
| GET | `/coldroom/stocktake/rounds/{ref}`（`/stocktakes/{ref}`） | 轮次详情：全部扫描、账外扫描、冻结结果项与 counts |
| POST | `/coldroom/stocktake/rounds/{ref}/scans`（`/stocktakes/{ref}/scans`） | 提交实扫，分类按当时账面冻结 |
| POST | `/coldroom/stocktake/rounds/{ref}/close`（`.../close`） | 结盘并保存结果 |
| POST | `/coldroom/stocktake/rounds/{ref}/freezes`（`/stocktakes/{ref}/freezes`） | 主管确认盘亏冻结 |
| GET | `/coldroom/stocktake/freezes`（`/freezes`） | 冻结列表（`status`/`reason`/`seal` 过滤） |
| GET | `/coldroom/stocktake/freezes/{ref}`（`/freezes/{ref}`） | 单次冻结与处置记录 |
| POST | `/coldroom/stocktake/freezes/{ref}/recover`（`/freezes/{ref}/recover`） | 现场找回，解除冻结并记有效见货 |
| GET | `/coldroom/stocktake/scans`（`/stocktake-scans`） | 扫描记录查询（`round`/`seal`/`classification`/`valid`） |
| GET | `/coldroom/stocktake/events`（`/stocktake-events`） | `stocktake_*` 逻辑事件流 |

新业务错误码：`round_exists` / `round_not_open` / `round_not_closed` / `not_shortage_candidate` / `stay_changed` / `seen_elsewhere` / `freeze_exists` / `freeze_not_active` / `wrong_site` / `wrong_shelf` / `parcel_not_on_shelf`（均为 409，校验类仍为 400、资源不存在为 404）。

### 持久化、幂等与测试

- 货架、stay、轮次、扫描、结盘结果、冻结全部落 SQLite（WAL）；服务重启后可继续未结盘点或处置，结盘结果与扫描记录不变。
- 所有新写操作支持调用方 `op_id`：同号同内容重送回放首次响应（重启后仍生效），同号改内容 409 `op_id_conflict`，校验失败不消耗 op_id。
- 测试：`python3 -I run_tests.py stocktake`（25 个端到端用例，覆盖四类扫描与冻结、结盘三分类、离架回归按新入架、重叠轮次独立、冻结四条前置条件、召回与盘亏独立、op_id 重放/冲突、重启续办与 6/8 线程并发串行化）。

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
- `coldchain/coldroom.py`：冷房分装（批次/封签/矩阵守恒/修订更正/来源链）、具名召回与封存拦截、整包交货回执、(召回×回执) 告知待办状态机与确认幂等
- `coldchain/stocktake.py`：货架登记与在架 stay、盘点轮次/实扫分类（按扫描时账面冻结）/结盘三分类、盘亏冻结与找回见货、库位与冻结查询
- `coldchain/server.py` / `runner.py`：HTTP 路由
- `tests/`：`test_engine.py`、`test_offsets.py`（纯引擎）、`test_planner.py`（纯规划）、`test_http.py`（端到端 + 重启）、`test_transfer.py`（应急转运端到端）、`test_coldroom.py`（冷房分装/召回/告知端到端，含交错顺序、旧编号失效、确认重放、重启与并发）、`test_stocktake.py`（货架盘点/盘亏冻结端到端，含扫描冻结、结盘语义、冻结前置条件、召回独立、op_id 重放、重启与并发）
- `seed_demo.py` / `seed_transfer_demo.py` / `seed_coldroom_demo.py`：三个可重复跑的演示种子（幂等）
