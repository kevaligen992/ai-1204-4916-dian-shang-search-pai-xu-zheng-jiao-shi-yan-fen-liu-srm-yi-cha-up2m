# 系统契约与架构规范（SPEC）

## 1. 模块依赖拓扑（无环 DAG）

所有跨模块调用仅经公开门面（`__init__.py`、`contracts.py`、`service.py`）进行，禁止跨模块访问私有引擎文件。

- `core/ab_state_db.py`：提供 SQLite WAL 事务封装与策略配置加载，不依赖任何领域模块。
- `M1 exp_layer_catalog` → `core`
- `M3 crowd_rule_matcher` → `core`
- `M4 exposure_attribution` → `core`, `M1.contracts`
- `M5 srm_chi2_watchdog` → `core`, `M4.contracts`
- `M6 auto_circuit_breaker` → `core`, `M1.contracts`, `M5.contracts`
- `M2 salt_hash_assigner` → `core`, `M1.contracts`, `M3.contracts`, `M3.service`, `M6.contracts`
- `M7 search_exp_ledger` → `core`, `M1.contracts`, `M2.contracts`, `M4.contracts`, `M5.contracts`, `M6.contracts`

拓扑序：`core -> (M1, M3) -> M4 -> M5 -> M6 -> M2 -> M7`，严格无环。

## 2. 跨模块状态与版本传播链路

1. **目录版本落盘（M1）**：`exp_layer_catalog` 将激活正交层配置写入 SQLite WAL 表 `exp_layers` 与 `exp_layer_revisions`，生成 `catalog_digest`。
2. **规则校验与分流（M3 + M2）**：`salt_hash_assigner` 读取 `CatalogSnapshot` 与 `BreakerSnapshot`，对搜索请求执行人群与半开放量窗校验后，以 `SHA-256(layer_id|layer_salt|user_id) % 10000` 分配变体并按复合指纹缓存。
3. **曝光归因与指标汇总（M4）**：`exposure_attribution` 过滤早于曝光或超过归因窗的转化事件，输出分桶曝光计数与安全转化指标。
4. **SRM 卡方检测（M5）**：`srm_chi2_watchdog` 对实际曝光分布与预期权重执行 Pearson 卡方检验，计算上尾精确 p-value 与最大相对漂移。
5. **自动熔断回切（M6）**：SRM 违约时，`auto_circuit_breaker` 在 `layer_circuit_states` 将该层状态由 `CLOSED` 切换为 `TRIPPED`，递增 `breaker_epoch` 并写入 `breaker_transitions`，导致 `breaker_digest` 变化。
6. **缓存即时失效与对照回切（M2）**：后续请求进入 `salt_hash_assigner` 时检测到 `breaker_digest` 变化，自动失效旧缓存并将熔断层 100% 流量回切至对照组，同时保持其余未熔断正交层继续正常分流。
7. **守恒对账与原子导出（M7）**：`search_exp_ledger` 汇总决策表、SRM 审计表与熔断转换表，校验每层分桶计数守恒及强制回切变体一致性，并通过“临时文件 + `fsync` + `os.replace`”原子导出 JSON 报告。
8. **目录与路由共用同一版配置（联合快照）**：分流入口通过 `SentinelOrchestrator.open_coordinated_routing_view()` 在单条 SQLite WAL 锁（`AbStateDB.coordinated_read()`）内依次读取目录快照与熔断快照，返回不可变 `CoordinatedRoutingView`。同一次分流只读同一版目录和同一版熔断状态，目录维护（M1）与分桶路由（M2）之间不存在跨代际的撕裂读取；写事务（`BEGIN IMMEDIATE`）在同一把锁上竞争，无法插入两次读取之间。
9. **熔断期默认对照组变更的回退裁定（M6 `fallback_policy`）**：熔断（`TRIPPED`/`HALF_OPEN`）期间目录的 `control_variant_id` 被调整时，系统按以下规则自行裁定，且熔断器持久化的 `fallback_variant_id` 默认保持钉住、不被 SRM 巡检隐式改写：
   - 原回退组仍存在于最新目录变体集合（仍在线）→ **沿用原回退组**，保持止损观察连续，回执 `fallback_reason=fallback_pinned_original_live_group`、`fallback_rebased=false`；
   - 原回退组已从最新目录移除（已下线）→ **回退到当前对照组**，避免复通后把流量送给不存在的组，回执 `fallback_reason=fallback_rebased_to_current_control_group`、`fallback_rebased=true`；
   - 运维显式调用 `sync_layer_fallback()` 立即换组时，回退组被主动 re-base，回执标记当前实际生效组。
   每条强制回退决策的回执都显式携带 `effective_fallback_variant_id`（实际回退到哪个组）、`fallback_reason` 与 `fallback_rebased`，裁定结果可审计。
10. **并发改层旧版本作废（M1 乐观锁）**：同一层并发更新时，仅持有最新 `expected_version` 的提交可提交；陈旧版本在事务内 `UPDATE ... WHERE version=?` 影响行数为 0 时抛 `StaleVersionConflictError`（HTTP 409），旧版本提交直接作废，已提交版本不被覆盖。
11. **重试分流幂等不重复记账（M2 + M7）**：`decision_id` 仅由 `SHA-256(request_id|layer_id)` 派生（`make_decision_id`），与层版本、熔断 epoch 解耦；`assignment_ledger` 同时以 `decision_id` 主键和 `(request_id, layer_id)` 唯一索引兜底，`INSERT OR IGNORE` 使同一搜索单重试（即使跨越目录版本或熔断代际）折叠到原始行，返回 0 新增行，流量不重复记账。

## 3. SQLite WAL 表结构

| 表名 | 所属模块 | 关键字段与约束 |
| --- | --- | --- |
| `exp_layers` | M1 | `layer_id PRIMARY KEY`, `slot_id`, `layer_salt`, `control_variant_id`, `effective_start_ts`, `effective_end_ts`, `version`, `config_digest` |
| `exp_layer_revisions` | M1 | `revision_id AUTOINCREMENT`, `layer_id`, `version`, `config_digest`, `change_reason`, `committed_ts` |
| `layer_circuit_states` | M6 | `layer_id PRIMARY KEY`, `state`, `breaker_epoch`, `fallback_variant_id`, `consecutive_breaches`, `clean_probe_checks`, `tripped_ts` |
| `breaker_transitions` | M6 | `transition_id AUTOINCREMENT`, `layer_id`, `from_state`, `to_state`, `breaker_epoch`, `chi2_stat`, `p_value` |
| `assignment_ledger` | M7 | `decision_id PRIMARY KEY`（由 `request_id|layer_id` 稳定哈希派生）, `request_id`, `user_id`, `layer_id`, `variant_id`, `forced_control_fallback`, `crowd_matched`, `cache_hit`, `effective_fallback_variant_id`, `fallback_reason`, `fallback_rebased`；唯一索引 `(request_id, layer_id)` 保证重试幂等 |
| `srm_audit_log` | M7 | `check_id PRIMARY KEY`, `layer_id`, `total_exposures`, `chi2_stat`, `p_value`, `is_srm_breach` |
| `reconciliation_runs` | M7 | `run_id PRIMARY KEY`, `total_requests`, `total_decisions`, `conserved`, `report_json` |

## 4. HTTP API 契约

- `GET /healthz`：服务健康检查、SQLite WAL 模式确认与台账行数摘要。
- `GET /routes`：返回全部已注册路由列表。
- `GET /api/v1/layers`：获取当前活跃正交实验层快照与 `catalog_digest`。
- `POST /api/v1/layers`：注册正交实验层；同槽位时间窗重叠返回 HTTP 409。
- `POST /api/v1/layers/update`：乐观锁更新实验层；陈旧 `expected_version` 或槽位重叠返回 HTTP 409。
- `POST /api/v1/assign`：基于单锁联合快照（`CoordinatedRoutingView`）执行多层正交分流并幂等写入决策台账；响应包含 `routing_view`（本次读取的 `catalog_digest`/`breaker_digest`/`view_ts`）、`fallback_receipts`（每个强制回退层的实际回退组与裁定原因）及 `ledger_rows_inserted`（重试为 0）。
- `POST /api/v1/attribution`：执行因果曝光转化归因与空正样本安全统计。
- `POST /api/v1/watchdog/srm`：执行 SRM 卡方检验并推进熔断状态机。
- `GET /api/v1/breakers`：查看全量熔断器状态快照与转换历史。
- `POST /api/v1/breakers/reset`：人工触发熔断或复位至 `CLOSED`。
- `GET /api/v1/ledger/reconcile`：执行跨层流量守恒对账。
- `POST /api/v1/demo/run`：在隔离内存库运行端到端演示链路。

## 5. 流量守恒与数值不变式

- 每层变体权重和必须精确等于 `10000` bps，且 `control_variant_id` 必须存在于变体集合中。
- 对任意已记录实验层：`sum(variant_counts.values()) == total_decisions == crowd_matched + crowd_unmatched`。
- 任意标记 `forced_control_fallback == True` 的决策记录，其 `variant_id` 必须严格等于该层 `control_variant_id` 或仍在线的钉扎回退组，且必须等于回执中的 `effective_fallback_variant_id`；该生效回退组必须存在于当次联合快照的层变体集合中（禁止把流量送给已下线组）。
- 同一 `(request_id, layer_id)` 在 `assignment_ledger` 中至多一行：同一搜索单任意次重试的新增行数为 0，`sum(variant_counts)` 不因重试增长。
- 统计计算在 `1e5 + eps` 偏移指标与 `±400` 极端 log-odds 输入下均必须产生有限浮点数（`math.isfinite == True`）。
