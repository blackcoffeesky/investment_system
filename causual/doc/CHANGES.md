# 变更台账（索引）

> **2026-11-29 起本文件只保留「索引 + 仍有效的约束/未决项」。**
> 70 条历史条目（`v2` ~ `v5.61`，2026-10-18 ~ 11-28）已**原样**迁到
> `history/archive/events/`（6 个主题文件，逐字未改写；逐条校验通过）。
> 该目录不在版本库内（`.gitignore: history/`），但**全文仍可从 git 历史取回**——
> 本文件在 `b4b9a72`（2026-11-28）及更早的版本都是完整台账。
>
> 新增条目：写进 `history/archive/events/` 对应主题文件（按当天日期追加一节），
> 同时把"仍是长期约束"的部分提炼进下面第 1 节。**不要再往本文件里堆条目。**

---

## 1. 仍有效的约束（改代码前先看）

| # | 约束 | 为什么（一句话） | 落点 |
|---|---|---|---|
| 1 | `label_signature` = **primary 组的标签指纹**；换特征 / 换滚动窗口 → 签名变 → **必须重估 edges**；加分组不变 | 签名只哈希 primary 的标签序列 | DESIGN §3.4、`causual_core/spec.py` |
| 2 | 签名与边快照不一致时**直接拒卡**（`CardRejected`），不做降级 | 宁可不出卡，也不要拿旧 β 配新标签（fail-closed） | `pipeline.run`、`snapshot.load` |
| 3 | 各边的**样本区间不一致**：DML 用"有标签的交易日"、事件研究用**事件**、分布滞后用**月度观测**；α 是这些分段 β 相加 | 三类估计器的样本单位本来就不同，硬切没有口径道理 | DESIGN §3.5（逐边 `n_obs`/`fitted_until` 表） |
| 4 | **纯度（purity）逐边**按该边自己的 β 与 CI 算 | 删别的边、别的边换估计器都不改它；跨边比纯度只在"同一次估计、同一份标签"下有意义 | `signal_layer._purity_of` |
| 5 | `AMOUNT_SHOCK` 的 `n_obs` **随数据修订波动**（实测 34 → 22 → 34） | 它按 `VOLUME_Z` 的事件数计，成交量历史被日更重写过；**不是**标签或边结构变化的信号 | DESIGN §3.5、readme §10 |
| 6 | **签名 `8890155f7213` 及更早**（2026-11-23 之前）的纯度/α **不可与新结果直接比较** | t-HMM 曾用"最后一次 refit 的命名映射"重写整段历史 → 名字被整体置换，方向一致性虚高（实测纯度 0.99 → 0.13、α −0.13 → +0.00） | `history/archive/events/2026-11-22-28-*.md`、readme §9 注 |
| 7 | `INSIDER_NET` / `SHIBOR3M` 两条 A 股边**已弃用，别复活** | `INSIDER_NET`：用户决定只在宏观层用（列仍在 `PANEL_COLS` 里供 `NET_SUPPLY`）；配套 `validate_insider` 因四等分后每段 16~18 月 < `max_lag+16=22` 而**结构性失效**，一并退役。`SHIBOR3M`：用户不关注 + 数据表已删 | DESIGN §3.5「两条已退役的 A 股边」 |
| 8 | 当前边数：**A 股 8 条 / 进 α 7**；**黄金 11 条 / 进 α 9** | 与 `EDGES` 实测一致；改边必须同步 DESIGN §3.5 的三处 | DESIGN §3.5「当前边数」 |
| 9 | v2 `spec` **没有** `spec["data"]`；`profile` 不在 spec 里，由装配点放进 `state["profile"]` | 按 `schema` 分支读，不靠 `try/except KeyError` 猜 | DESIGN §3.4、`spec.py` |
| 10 | 快照里可能残留**已删边**的模型：`snapshot.load` 跳过并向 stderr 出声 | 改 DAG 是正常操作，不该打断出卡；静默丢掉又会让人以为那条边还参与计算 | `snapshot.load`（当前残留：`INSIDER_NET`） |
| 11 | `/fit` 页**不显示拟合日期**（只显示 `fit_id`） | v2 spec 不存拟合日期；不拿文件 mtime 冒充 | `web/routes.py::_asset_state` |

## 2. 未决 / 待办

| # | 事项 | 现状 | 影响 |
|---|---|---|---|
| 1 | `CB_GOLD_BUY` 一直 `n_obs=0`（样本不足，未估计） | 仍在 `EDGES` 里，不进 α（`ETF_FLOW`、`CB_GOLD_BUY` 都不进） | 详情卡常年显示"未估计"；是保留占位还是删掉，待定 |
| 2 | 快照里的 `INSIDER_NET` 旧模型 | `edges_20261124.json` 里还有 10 条模型、DAG 只有 9 条 | 出卡时被跳过 + 提示；不为清这一条单独重估（会动全部 β），等下次重估自然清掉 |
| 3 | `history/` 不在版本库（`.gitignore: history/`） | 迁移后的 70 条历史只在本机 + 备份里 | 跨机器留存依赖备份；需要长期留档时由 orchestrator 决定同步方式 |
| 4 | readme 里"旧版结构（v4，已废弃）"一节 | 2026-11-29 已迁到 `history/archive/compatibility/` | 若外部文档引用过该锚点需同步改链接 |

## 3. 历史（已迁 `history/archive/events/`）

| 文件 | 版本 | 主题 |
|---|---|---|
| `2026-10-18-foundation-regime-and-gold-data.md` | v2 ~ v4.4 | 信号层重写、接入 WGC/CFTC、状态标签化与三模块拆分、央行数据改手工 |
| `2026-10-21-ashare-plugin-and-purity.md` | v5.0 ~ v5.5 | 三模块重构 + A 股插件落地、内部人增持、方向纯度 |
| `2026-10-22-27-estimators-and-layered-dag.md` | v5.6 ~ v5.14 | 时间轴一致性、`split_contemp`、分布滞后当期口径、按时间尺度分层、按长期状态分组估计 |
| `2026-10-28-11-04-supply-layer-cards-and-service.md` | v5.15 ~ v5.39 | 供需层与结构层、手工 intake、接入 datahub、卡片分家、服务层、新鲜度与锁 |
| `2026-11-14-18-columns-derived-and-datahub.md` | v5.40 ~ v5.52 | ETF 代码归一、列名统一、派生列沉进耦合层、`series` 通道删除、`freshness.py` 删除、WTM 换源 |
| `2026-11-22-28-spec-v2-labels-and-cleanup.md` | v5.53 ~ v5.61 | spec v2 多分组、A 股 K=3、t-HMM 标签置换修复与重估、边弃用/删除、零调用清理、文档同步 |

> 逐条对账（2026-11-29 迁移时执行）：70 条全部在且**逐字**出现在唯一一个目标文件里；
> 原文条目体 3,805 行 → 归档 3,929 行（多出的 124 行是 6 个文件头 + 分隔线）。
