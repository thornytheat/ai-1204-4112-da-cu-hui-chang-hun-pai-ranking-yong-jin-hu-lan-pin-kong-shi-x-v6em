# 接口契约与数据字典（promo_slot_allocator）

## 1. 核心数据对象

### 1.1 用户意图特征（`PromoIntentFeature`）

| 字段 | 类型 | 约束 | 说明 |
| --- | --- | --- | --- |
| `user_id` | `str` | 非空 | 用户标识 |
| `campaign_stage` | `str` | `preheat` / `peak` / `encore` | 大促阶段先验 |
| `flash_clicks_1h` | `int` | `>= 0` | 近 1 小时秒杀坑位点击数 |
| `coupon_claims_24h` | `int` | `>= 0` | 近 24 小时领券次数 |
| `brand_repeat_orders` | `int` | `>= 0` | 历史复购品牌单数 |
| `organic_browse_depth` | `int` | `>= 0` | 自然浏览深度 |
| `cart_value_cny` | `float` | `>= 0` | 购物车商品总额（元） |
| `channel_logits` | `object` | 4 通道有限实数 | `flash_burst`、`coupon_hunter`、`brand_loyal`、`organic_browse` 原始 logit |

### 1.2 混排候选条目（`CandidateListing`）

| 字段 | 类型 | 约束 | 说明 |
| --- | --- | --- | --- |
| `sku_id` / `brand_id` / `shop_id` | `str` | 非空 | SKU、品牌与店铺主键 |
| `category` / `tier` | `str` | 非空 | 类目与商家层级（用于毛利规则匹配） |
| `channel` | `str` | `organic` / `sponsored_ad` / `flash_deal` | 候选来源通道 |
| `list_price` / `platform_subsidy` / `landed_cost` | `Decimal` 字符串 | 价格 > 0，其余 >= 0 | 吊牌价、平台补贴与到仓成本 |
| `commission_rate` / `ad_bid_cpm` | `Decimal` 字符串 | `>= 0` | 平台抽佣率与广告千次曝光出价 |
| `predicted_ctr` / `predicted_cvr` | `float` | `[0, 1]` | 模型预估点击率与转化率 |
| `historical_position` / `logged_propensity` | `int` / `float` | `>= 1` / `(0, 1]` | 历史曝光位次与日志采样倾向度 |
| `stock_remaining` / `stock_initial` | `int` | `>= 0` / `>= 1` | 剩余库存与初始活动库存 |
| `countdown_end_iso` | `str` | ISO-8601 UTC | 活动倒计时截止时刻 |

### 1.3 大促坑位策略（`CampaignPolicySpec`）

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `campaign_id` / `venue_id` | `str` | 活动 ID 与会场 ID |
| `version` | `int` | 单调递增策略版本号 |
| `effective_from` / `effective_to` | `str` | 半开生效时间窗 `[effective_from, effective_to)` |
| `ad_ratio_cap` / `flash_ratio_target` | `float` | 广告占比硬上限与秒杀目标占比 |
| `brand_window_cap` / `shop_window_cap` | `int` | 滚动时间桶内单品牌 / 单店铺最大坑位曝光数 |
| `min_ad_gap` | `int` | 两条商业广告之间的最小非广告间隔坑位数 |
| `urgency_gamma` / `post_deadline_penalty` | `float` | 倒计时紧迫度增益系数与过期后惩罚系数 |
| `policy_hash` | `str` | 策略全字段规范化 SHA-256 前 24 位指纹 |

## 2. SQLite WAL 表结构

- `promo_policies`：按 `(venue_id, campaign_id, version)` 唯一约束存储策略版本、`status`（`active` / `superseded`）与 `policy_hash`；`retired_by_rollback=1` 标记因回滚而下线的高版本，记录仍可查询。
- `brand_slot_usage`：按 `(venue_id, campaign_id, policy_version, window_bucket, entity_type, entity_id)` 累加**单版本**实时品牌与店铺坑位曝光数（审计口径）。
- `brand_bucket_usage`：按 `(venue_id, campaign_id, window_bucket, entity_type, entity_id)` 累加**跨版本合并**的真实小时曝光，是频控判定的权威口径——同小时热升版不会把同一品牌曝光重复计账，也不会借升版透支双倍频控。
- `freq_bucket_cap_binding`：按 `(venue_id, campaign_id, window_bucket, entity_type, entity_id)` 记录实体在该时间桶**首次出现**时绑定的上限与版本；桶内粘性不改写，二版收紧不回切已超限品牌，二版放宽也不回补放大本小时额度。
- `freq_bucket_watermark` / `freq_bucket_closures`：记录会场/活动已推进到的最新时间桶，以及已结算（关闭）的历史桶；向已关闭桶倒填分配记录会被拒绝。
- `policy_rollback_events`：记录每次回滚的 `event_id`、`from_version`、`to_version`、状态与操作备注。
- `slot_receipts`：按 `receipt_id` 主键与 `request_id` 唯一索引存储每次坑位分配的策略版本、哈希、降级原因、审计摘要与指标 JSON；`window_bucket` 记录所属频控桶，`exposure_json` 记录本桶合并后的曝光快照（`brand:<id>` / `shop:<id>`）。
- `receipt_slot_items`：外键关联 `slot_receipts`，逐条记录终排坑位单的 SKU、通道、净毛利率与紧迫度倍率。
- `receipt_guard_blocks`：外键关联 `slot_receipts`，记录被毛利 / 佣金护栏拦截的候选及命中规则 ID。

### 2.1 同小时热升版频控延续口径（系统裁定）

同一小时内策略从一版升至二版时，系统采用**跨版本合并曝光 + 桶内首次绑定上限**：

1. 小时曝光以 `brand_bucket_usage` 合并口径为准，**不按版本清零重算**，真实小时曝光不会被低报超帽；
2. 品牌/店铺上限在**本桶首次出现时绑定**并粘性保留至该桶结束：二版收紧上限不会让已超新限的存量品牌突遭切停，二版放宽上限也不会让本小时额度重新放大；
3. 回滚仅恢复上一版本（沿用其原始 `policy_hash`），**不重置任何曝光计数、水位或上限绑定**，因此回滚不会放大本小时额度；被回滚下线的高版本以 `status=superseded` + `retired_by_rollback=1` 保留可查。

## 3. 错误码规范

| HTTP 状态码 | 错误码 | 触发场景 |
| --- | --- | --- |
| `400` | `INVALID_CANDIDATE` | 候选特征缺失、NaN/Inf、概率越界或非法通道 |
| `400` | `MARGIN_VIOLATION` | 毛利规则配置非法或非有限 Decimal |
| `400` | `SLOT_BUDGET_ERROR` | 坑位预算越界或通道占比和为 0 |
| `404` | `POLICY_NOT_FOUND` | 请求时刻无匹配生效策略 |
| `404` | `RECEIPT_NOT_FOUND` | 指定 `receipt_id` 不存在 |
| `404` | `ROLLBACK_TARGET_NOT_FOUND` | 回滚目标版本不存在、或无更早版本可恢复 |
| `409` | `POLICY_WINDOW_OVERLAP` | 新发布策略与同会场生效策略时间窗重叠 |
| `409` | `POLICY_VERSION_CONFLICT` | 已发布版本号被不同参数重发布（禁止就地改写） |
| `409` | `BUCKET_CLOSED` | 向已结算关闭的时间桶倒填迟到分配记录 |

## 4. CLI 命令规范

- `python3 -m promo_slot_allocator.cli demo [--db PATH]`：执行峰值会场分配、发布返场 v2 策略并输出全链路 JSON。
- `python3 -m promo_slot_allocator.cli degraded [--db PATH]`：注入极端 logits、重叠策略、负毛利商品与过期秒杀，输出安全降级 JSON。
- `python3 -m promo_slot_allocator.cli publish-policy --input FILE [--supersede] [--db PATH]`：发布策略。
- `python3 -m promo_slot_allocator.cli rollback-policy --campaign-id ID [--target-version N] [--notes TEXT] [--db PATH]`：回滚至上一（或指定）已发布版本。
- `python3 -m promo_slot_allocator.cli allocate --input FILE [--db PATH]`：执行单次坑位分配。
- `python3 -m promo_slot_allocator.cli receipts [--venue-id ID] [--limit N] [--db PATH]`：查询落库回执。
