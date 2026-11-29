# 已知问题清单（**只记仍开放**）

> **2026-11-29 起本文件只保留仍开放的问题。**
> 已修复 / 已过时的 28 条（P1~P34 里除下面 6 条）**原文**已迁到
> [`history/archive/events/2026-11-29-causual-problem-log-resolved.md`]
> (../../history/archive/events/2026-11-29-causual-problem-log-resolved.md)，
> 每条都附了「现状核对」（跑什么/看哪个字段能确认它确实不在了）。
>
> **收录门槛**：每条必须能回答"**怎么判断它现在还有没有**"——给出可跑的命令、
> 可查的文件/字段、或可复算的数字。只写"感觉不稳定"不算条目。

最后更新：2026-11-29 ｜ 仍开放 6 条（P7 / P12 / P13 / P14 / P20 / P30）

---

## 状态总览（P1~P34）

| 编号 | 标题 | 状态 | 现在怎么确认 |
|---|---|---|---|
| P1 | 国际金价压住其他边 | 已修复 | `gold.EDGES` 无 `XAU*` 源；`xau_usd` 只在 `confounders` |
| P2 | 季频供需边不可识别 | 已修复 | `gold.EDGES` 无 `MINE_SUPPLY`/`JEWELRY_DEMAND`/`TECH_DEMAND` |
| P3 | 央行存量假清仓 −2355 吨 | 已修复 | `cb_holdings` 由 WGC 87 国篮子给出；单月无 >300 吨跳变 |
| P4 | ETF 净流入反向因果 | 已过时 | `ETF_FLOW` 现 `layer=associative`、`use_in_alpha=False` |
| P5 | `USDCNY→GOLD` 符号恒负 | 已修复 | 当前 β 四组**全正**（+0.071/+0.122/+0.189/+0.026） |
| P6 | 图表读数误差 ±2 吨 | 已过时 | 央行月度数据走数据层 WGC intake，无人工读数 |
| **P7** | **月度流量与年度锚点不自洽** | **仍开放** | 见下 |
| P8 | 归因残差大 | 已过时 | 已解释（恒等式另一半），卡片保留参照线 |
| P9 | WGC 文件命名歧义 | 已过时 | 历史路径 `data/manual/gold_Q1_annually/` 已不存在；锚点改由数据层 `wgc` intake 提供 |
| P10 | 年报缺失不均匀 | 已修复 | 固定 87 国篮子 |
| P11 | 研究/日常两套 β | 已过时 | `causual.py` 已删，只剩日常一套 |
| **P12** | **250 天阈值是拍的** | **仍开放** | 见下 |
| **P13** | **发布延迟是估计值** | **仍开放** | 见下 |
| **P14** | **央行购金边不显著** | **仍开放** | 见下 |
| P15 | 旧模块删不掉 | 已修复 | v4 旧文件（`paths.py`/`signal.py`/`narrative.py`…）全部不存在 |
| P16 | 社融抓不到 | 已过时 | `SOCIAL_FINANCING` 节点与映射已删 |
| P17 | LPR 事件太少 | 已过时 | `EDGES` 里没有 LPR 边 |
| P18 | 黄金状态与 v4 不一致 | 已过时 | 标签体系此后又变过多次，对比无意义 |
| P19 | 沙箱装不了 pytest | 已过时 | `tests/run_tests.py` 可用（208 条全绿） |
| **P20** | **涨跌停池无历史** | **仍开放** | 见下 |
| P21 | 中证全指无成交额 | 已修复 | adapter 面板**有** `amount`；`PANEL_COLS` 不选它是选择 |
| P22 | ETF 份额拿不到 | 已过时 | `national_etf` / `national_etf_event` 已是派生列 |
| P23 | 社融与净融资缺失 | 已修复 | `EQUITY_SUPPLY` `n_obs=60`、`path` 非空 |
| P24 | A 股标签轻微错配 | 已过时 | 现词表 `range/trend_up/trend_down`，无 `panic` |
| P25 | PMI 边已删 | 已修复 | `EDGES` 里没有 PMI 边 |
| P26 | 内部人增持不支持"增持后走强" | 已过时 | `INSIDER_NET` 边已删 |
| P27 | ETF 份额采集耗时 | 已过时 | 采集归数据层 |
| P28 | 深交所无历史份额 | 已过时 | 国家队口径用上交所 300ETF+50ETF |
| P29 | 内部人月频/周频不一致 | 已过时 | 边已删 |
| **P30** | **国家队事件方向与直觉相反** | **仍开放** | 见下 |
| P31 | USDCNY 弱效应不是被美元抢走 | 已过时 | 已澄清，不是缺陷 |
| P32 | 内部人纯度 0.99 是假象 | 已过时 | 边已删；教训已进 DESIGN §3.5 |
| P33 | ETF dispersion 组数断点 | 已修复 | 固定三组 |
| P34 | `dividend_annual` 硬依赖 | 已修复 | 已从 `REQUIRED_TABLES` 移除，改 `dividend_yield` |

---

## 仍开放

### P7 央行月度流量与年度锚点不完全自洽

- **现象**：月度流量（全球口径）与年度锚点（87 国篮子）每年有 2~3% 残差：
  2024-04~2025-03 锚点 +295 吨 vs 流量 +301 吨；2025-04~2026-03 锚点 +251 吨 vs 流量 +258 吨。
- **影响**：每年 3 月锚点"校正"一次 → 持仓 6~7 吨跳变（≈0.02%）。
- **怎么判断现在还有没有**：

  ```bash
  python -m causual.causual_core.cli audit --asset gold     # 看 CB_GOLD_BUY 的 path lag0
  ```
  再查 `cb_holdings` 每年 3 月前后的日差：`df["cb_holdings"].diff()` 里若仍有 6~7 吨的单日跳变，
  这条就还开着。
- **状态**：仍开放（待定）——残差若持续扩大，应改为按年缩放月度流量。

### P12 快照 250 天时效阈值是拍的

- **现象**：`pipeline.run(max_age=250)` 没有依据，只是"大约一年"。
- **怎么判断现在还有没有**：`causual/causual_core/pipeline.py` 里 `max_age: int = 250`
  这个默认值还在 → 问题就还在（它决定"超过多少天未重估就拒卡"）。
- **状态**：仍开放（待定）——更好的做法是看系数漂移，而不是天数。

### P13 月频发布延迟是估计值

- **现象**：央行购金 30 天、ETF 持仓 10 天，按经验设的，不是官方发布时间表。
- **影响**：可能引入 1 个月的前视/后视偏差。
- **怎么判断现在还有没有**：看数据层 `metadata` 里 `cb_holdings` / `gold_etf_holdings` 的
  `lag_days`（`shared.adapter.freshness` 用的就是它）；若仍是手填的整数而非常量表，问题仍在。
- **状态**：仍开放（待定）——归数据层裁定，本模块只消费。

### P14 央行购金边不显著（现在是"估不出来"）

- **现象**：`CB_GOLD_BUY→GOLD_CNY` 当前 `n_obs=0`、`notes="滚动 z 全为 NaN"`，
  **根本没进入估计**（历史上是 109 个月、+0.842%/月、p=0.137）。
- **怎么判断现在还有没有**：

  ```bash
  python -m causual.causual_core.cli audit --asset gold
  ```
  或看 `causual/data/snapshots/gold/latest.json` 指向的快照里 `CB_GOLD_BUY` 的
  `n_obs` / `notes`：`n_obs=0` 就说明它仍未估计；详情卡那行会显示"未估计"。
- **状态**：仍开放（未解决）——这条边是机制核心但样本不足，当前只在详情卡占位、不进 α。

### P20 涨停/跌停池没有历史

- **现象**：`stock_zt_pool_em(date=...)` 只有最近约 1 个月；`stock_dt_pool_em` 在本版 akshare 不存在。
  `limit_ratio`（涨停−跌停）无法构造历史序列。
- **怎么判断现在还有没有**：`causual/causual_assets/ashare/pipeline.py::PANEL_COLS`
  里没有 `limit*` 列 → 仍用 `up_day_ratio` + `volume_z` 替代。
- **状态**：仍开放（已绕过）——要恢复需 Tushare Pro `limit_list_d` 或付费源。

### P30 国家队 ETF 事件方向与理论相反

- **现象**：`NATIONAL_ETF`（300ETF+50ETF 份额 z>1.28）事件后 CAAR **−0.404%/事件**、
  `t=−1.45`、`n_events=200`——份额骤增后偏弱，与"国家队托底"直觉相反，仍不显著。
- **怎么判断现在还有没有**：

  ```bash
  python -m causual.causual_core.cli audit --asset ashare    # 看 NATIONAL_ETF 那行的一致性
  ```
  或直接读快照：`edges_*.json` 里 `NATIONAL_ETF` 的 `caar` 为正（且显著）才算解决。
  卡片上这行现在标「方向冲突」。
- **状态**：仍开放（待定）——可试更严阈值或"连续 3 日净申购"这类组合条件。
