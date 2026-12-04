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

测试（46 个，全部通过）：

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

## 代码结构

- `coldchain/timeutil.py`：左闭右开区间运算
- `coldchain/timeline.py`：换箱截断、连续性检查
- `coldchain/coverage.py`：逐箱有效免赔覆盖
- `coldchain/engine.py`：纯函数判定引擎（无 IO，可单测）
- `coldchain/snapshot.py`：从 SQLite 组装证据快照
- `coldchain/db.py`：schema、逻辑时钟、证据版本与失效逻辑
- `coldchain/service.py`：业务编排与输入校验
- `coldchain/server.py` / `runner.py`：HTTP 路由
- `tests/`：`test_engine.py`、`test_offsets.py`（纯引擎）、`test_http.py`（端到端 + 重启）
