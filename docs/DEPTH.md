# 周配菜箱复购入口的模块与故障回归

- 领域：AI/ML - 搜索与推荐
- 生鲜周配增长运营员根据生鲜周配会员的续箱曝光请求生成带稳定分桶及熔断原因的续配入口。

## 功能模块

| 模块 | 操作 | 入口 | 核心文件 | 测试 |
| --- | --- | --- | --- | --- |
| M1 renewal_policy | 增量登记、发布、回滚并记录当前激活代际 | `POST /releases` | `src/harvestlane/renewal_policy/contracts.py`  `src/harvestlane/renewal_policy/service.py` | `tests/test_renewal_policy.py` |
| M2 renewal_recall | 标题、标记、分面独立召回，按有并列处理的 RRF 合并；起送日/预算/账号类型/忌口/组件避选在融合后作为独立约束层过滤，不进入类目通道打分 | `POST /route-renewal` | `src/harvestlane/renewal_recall/contracts.py` `src/harvestlane/renewal_recall/rank_fusion.py` `src/harvestlane/renewal_recall/filters.py` `src/harvestlane/renewal_recall/service.py` | `tests/test_renewal_recall.py` `tests/test_renewal_filters.py` |
| M3 cohort_routing | 按实验优先级与稳定主体分桶互斥分流，按期限内曝光失败率熔断 | `POST /route-renewal` | `src/harvestlane/cohort_routing/contracts.py` `src/harvestlane/cohort_routing/allocator.py` `src/harvestlane/cohort_routing/service.py` | `tests/test_cohort_routing.py` |
| M4 box_composition | 逐项校验配包件的有效期、总件数、必备项与禁止项 | `POST /route-renewal` | `src/harvestlane/box_composition/contracts.py` `src/harvestlane/box_composition/kit.py` `src/harvestlane/box_composition/service.py` | `tests/test_box_composition.py` |
| M5 checkout_lane | 按组权重使用最大余数法分配位置，可在类别稀缺时回收容量 | `POST /route-renewal` | `src/harvestlane/checkout_lane/contracts.py` `src/harvestlane/checkout_lane/quota.py` `src/harvestlane/checkout_lane/service.py` | `tests/test_checkout_lane.py` |
| M6 exposure_journal | 记录决定与后续结果，按窗口查阅去重后的观测 | `GET /activity` | `src/harvestlane/exposure_journal/contracts.py`  `src/harvestlane/exposure_journal/service.py` | `tests/test_exposure_journal.py` |
| M7 delivery_schedule | 按配送线路、下单日期和会员条件核算可送日期 | `POST /route-renewal` | `src/harvestlane/delivery_schedule/contracts.py` `src/harvestlane/delivery_schedule/delivery_schedule_rules.py` | `tests/test_delivery_schedule.py` |

## 边界回归

| 编号 | 故障 | 处理位置 | 测试 |
| --- | --- | --- | --- |
| TRAP-23 | 闭区间会重复纳入已经到期的记录 | `src/harvestlane/box_composition/service.py` | `tests/test_box_composition.py::TestVisibility::test_explicit_end_is_exclusive` |
| TRAP-26 | 陈旧激活代际覆盖新变动 | `src/harvestlane/renewal_policy/service.py` | `tests/test_renewal_policy.py::TestCatalog::test_adjacent_versions_compare_epoch` |
| TRAP-41 | 进程重启不能丢失已发布代际 | `src/harvestlane/renewal_policy/service.py` | `tests/test_renewal_policy.py::TestCatalog::test_commit_and_restart` |
| TRAP-42 | 熔断聚合只读取请求前已落账的曝光结果 | `src/harvestlane/cohort_routing/service.py` | `tests/test_cohort_routing.py::TestSignal::test_circuit_ignores_future_outcomes` |
| TRAP-43 | 空查询无候选也有确定结果 | `src/harvestlane/renewal_recall/service.py` | `tests/test_renewal_recall.py::TestRetrieval::test_empty_request_distinct_from_dirty_row` |
| TRAP-50 | 通道量纲变更不应改变融合排名 | `src/harvestlane/renewal_recall/service.py` | `tests/test_renewal_recall.py::TestRetrieval::test_fusion_scale_invariance` |
| TRAP-53 | 加入其他候选不改变已存在候选的信号 | `src/harvestlane/cohort_routing/service.py` | `tests/test_cohort_routing.py::TestSignal::test_candidate_invariance_in_mixed_batch` |
| TRAP-54 | 修改字典后下游不复用上一份索引 | `src/harvestlane/renewal_recall/service.py` | `tests/test_renewal_recall.py::TestRetrieval::test_upstream_dictionary_replacement` |

发布安装同一个版本的索引、信号、限制与排序策略。服务以一次读取获得内容和实时限制，每张回执记录使用的版本与激活代际。

## 筛选条件与融合隔离

续配请求常携带起送日（`delivery_from`）、预算（`budget`，与 `attributes.price_cents` 同量纲）、账号类型（`account_type`，`single` 拦截 `subscription_only` 菜箱）、忌口食材（`avoid_tags`）与组件避选（`avoid`，配包件 kind 列表）。这些键及其别名统一登记在 `model.CONSTRAINT_FACET_ALIASES`，`Request.parse` 会把同名顶层键归一进 `facets`。

- 打分隔离：`renewal_recall.filters.scoring_facet_terms` 只把非约束 facet 值送入 facet 通道，筛选条件不稀释类目分、不改变 RRF 名次；带约束与不带约束的请求对未受限菜箱给出逐字段相同的分数与证据。
- 后置过滤：`rank_fusion.query` 先完成多路融合与 `term_cap*3` 截断池，再由 `Constraints.apply_constraints` 按融合序顺序保持地剔除；不重排、不重算分数，相同输入结果确定可复现。
- 两条排除谓词互相独立：组件避选命中 `attributes.components[].kind` 记 `REQUEST_EXCLUDES_COMPONENT`，忌口命中 `attributes.ingredients` 记 `EXCLUDED_MENU`，任一约束缺失不影响另一条生效；预算超限记 `MEMBER_BUDGET_LIMIT`，账号类型记 `MEMBERSHIP_NEEDED`。
- 可达性：预算刷掉高分订阅箱后，截断池内的单买备选仍在返回列表中（池外候选不承诺补位）；拒绝计数经 `inspect_query` 的 `search.constraint_filter.denied` 与 `flow.evaluate` 合并进响应 `filtered`，与 M4/M7 的计数不重复。
- 起送日的日历可送性（闭店日、周排班、改期覆盖、空窗口）仍由 M7 `delivery_schedule` 裁决并附 `operator_check` 证据，召回层只保证它不污染类目佐证。

回归见 `tests/test_renewal_filters.py`：分数/排位不变性与可复现、组件与忌口各自生效及组合不漏滤、`term_cap=3` 截断池内预算场景下备选可达、顶层键归一与全链路回执。
