> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# Search A/B Sentinel (`search_ab_sentinel`)

电商搜索排序正交实验分流与样本比例失配（SRM）自动熔断服务。基于 Python 3.11 纯标准库实现，提供 CLI 工具、`ThreadingHTTPServer` HTTP API 与 SQLite WAL 持久化台账，无需任何第三方依赖包。

## 核心能力与跨模块状态传播

本系统围绕“搜索流量请求与多层正交实验版本配置 → 确定性无污染分桶决策单与 SRM 失配自动回切记录”构建 7 个物理隔离的领域子模块：

1. **`exp_layer_catalog`（M1）**：正交实验层配置版本管理、同槽位生效时间窗重叠拦截与 SQLite WAL 乐观锁并发更新。
2. **`salt_hash_assigner`（M2）**：多层正交盐值 SHA-256 确定性哈希分桶，绑定目录指纹与熔断指纹的路由缓存自动失效机制。
3. **`crowd_rule_matcher`（M3）**：渠道、人群、类目过滤规则与半开流量放量窗 `[start, end)` 归属校验。
4. **`exposure_attribution`（M4）**：搜索曝光与下单转化因果归因、未来转化事件穿越拦截与空正样本桶安全指标计算。
5. **`srm_chi2_watchdog`（M5）**：Pearson 卡方 SRM 失配检测（纯标准库不完全伽马 p-value）、Welford 大偏移稳定方差与 LogSumExp 极端 log-odds 归一化。
6. **`auto_circuit_breaker`（M6）**：SRM 超阈值自动触发实验层 `CLOSED -> TRIPPED -> HALF_OPEN -> CLOSED` 熔断状态机并将分流实时回切至对照组；内置 `fallback_policy` 裁定熔断期默认对照组变更后的实际回退组（在线则钉扎原组保持观察连续，下线则 re-base 到当前对照组），回退回执显式写明实际生效组。
7. **`search_exp_ledger`（M7）**：跨模块分桶决策、SRM 审计与熔断转换台账落盘、流量守恒对账与原子 JSON 导出；`decision_id` 与层版本/熔断代际解耦，配合 `(request_id, layer_id)` 唯一索引实现同一搜索单重试不重复记账。

### 分流一致性与回退裁定不变式

- **同版配置读取**：`SentinelOrchestrator.open_coordinated_routing_view()` 在单条 SQLite WAL 锁内读取目录与熔断快照，返回不可变 `CoordinatedRoutingView`；同一次分流只读同一版目录和同一版熔断状态，杜绝跨代际撕裂读取。
- **目录与路由共用最新配置**：分桶路由不缓存目录，每次分流均从联合视图取最新已提交版本；目录 digest 或熔断 digest 任一变化即清空路由缓存。
- **回退组裁定（系统自行裁定）**：熔断期间调整默认对照组时，原回退组仍在线则沿用（`fallback_pinned_original_live_group`），已下线则回退到当前对照组（`fallback_rebased_to_current_control_group`）；回执字段 `effective_fallback_variant_id` / `fallback_reason` / `fallback_rebased` 写明此后分流实际回退到哪个组。
- **并发改层**：陈旧 `expected_version` 提交在乐观锁事务内直接作废（HTTP 409 `stale_version_conflict`），最新提交不被覆盖。
- **重试幂等**：同一 `request_id` 重试分流返回相同 `decision_id`，台账 `INSERT OR IGNORE` 折叠重复行，`ledger_rows_inserted=0`。

## 目录结构

```text
.
├── configs/search_ab_policy.json    # 分桶、SRM 阈值与熔断策略配置
├── docs/
│   └── SPEC.md                      # 契约规范、DAG 拓扑与存储结构
├── sample_data/                     # 正交配置、正常流量、SRM 失衡与退化边界样例
├── src/search_ab_sentinel/
│   ├── core/ab_state_db.py          # SQLite WAL 连接与表结构管理
│   ├── exp_layer_catalog/           # M1 实验层目录与乐观锁
│   ├── salt_hash_assigner/          # M2 正交盐值哈希与缓存指纹失效
│   ├── crowd_rule_matcher/          # M3 人群规则与半开放量窗
│   ├── exposure_attribution/        # M4 曝光转化因果归因与空样本防护
│   ├── srm_chi2_watchdog/           # M5 卡方 SRM 检测与数值稳定统计
│   ├── auto_circuit_breaker/        # M6 自动熔断状态机
│   ├── search_exp_ledger/           # M7 守恒对账台账与原子导出
│   ├── cli.py                       # 命令行入口
│   └── api.py                       # ThreadingHTTPServer HTTP API 与纯 dispatch
└── tests/                           # 7 个模块独立单测 + 端到端集成测试 + 回退裁定/联合快照/幂等专项测试
```

专项测试：`tests/test_fallback_adjudication.py`（回退组裁定纯函数）、`tests/test_routing_consistency.py`（联合快照、并发乐观锁作废、重试幂等）、`tests/test_fallback_reconciliation.py`（钉扎/重基回退的守恒对账）。

## 快速运行

### 运行单元测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 运行 CLI 命令

```bash
# 全链路正常分流 -> SRM 触发熔断 -> 缓存失效回切对照 -> 台账守恒对账
PYTHONPATH=src python3 -m search_ab_sentinel.cli demo

# 退化与边界场景（槽位重叠、陈旧版本锁、半开窗边界、未来事件穿越、0转化桶、1e5+eps方差、±400 log-odds）
PYTHONPATH=src python3 -m search_ab_sentinel.cli degraded

# 单请求分流、SRM 巡检与台账对账
PYTHONPATH=src python3 -m search_ab_sentinel.cli assign --user-id u_1001 --query "wireless earbuds"
PYTHONPATH=src python3 -m search_ab_sentinel.cli watchdog --layer-id fine_rank_layer
PYTHONPATH=src python3 -m search_ab_sentinel.cli ledger
```

### 启动 HTTP API 或 Docker Compose

```bash
# 本地启动 HTTP API（默认监听 0.0.0.0:8000）
PYTHONPATH=src SENTINEL_PORT=8000 python3 -m search_ab_sentinel.api

# 容器构建与运行（宿主机映射 18216 -> 容器 8000）
docker compose up --build -d
curl -s http://127.0.0.1:18216/healthz
curl -s http://127.0.0.1:18216/routes
```
