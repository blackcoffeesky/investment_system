# causual —— 因果归因层

> **更新日期：2026-11-15**
> 多代理协作约束见 [`../../AGENTS.md`](../../AGENTS.md)。

把宏观、制度与资金关系写成一张**显式的因果图**，每天算一次"这些机制现在把标的往哪边推"，
输出成一张人能读、能反驳的卡片，用来**辅助主观判断**（不是收益预测模型）。

支持两个资产：**国内黄金**（`gold`）与 **A 股中证全指**（`ashare`）。

> 项目整体架构、模块地图、依赖方向见工作空间根目录的 [`../../README.md`](../../README.md)。
> 本文件只讲 causual 自己：怎么跑、卡片长什么样、边界在哪。

> **文档导航**
> - 本文件：causual 的用法与卡片说明
> - [`DESIGN.md`](DESIGN.md)：causual 内部架构、文件职责、调用顺序
> - [`CHANGES.md`](CHANGES.md)：逐版变更
> - [`PROBLEM.md`](PROBLEM.md)：已知数据陷阱
> - [`SIGNAL.md`](SIGNAL.md)：信号层与 α 的推导细节

---

## 1. causual 在干什么

| 是 | 不是 |
|---|---|
| 一个**分层归因引擎**：长期看结构、中期看供需、当天看信号 | 一个收益率预测模型 |
| 每天一张卡片：状态 + 归因 + 供需位置 + 失效条件 | 自动交易系统 |
| 双品种（黄金 / A 股）、日频 | 多资产组合 |
| **α 只做信号层的当期归因**（t 日读数 → t 日收益） | 仓位建议 |

**α 不解释全部涨跌**。它只覆盖日/周频的信号层；长期趋势（制度、供需）不进 α。
所以"边全正但市场在跌"是正常现象——缺的那部分在长期层。

---

## 2. 代码结构

```
causual/
├── causual_core/                # 资产无关的因果层（**不含取数代码**）
│   ├── edge.py / nodes.py       # DAG 结构与节点池
│   ├── estimators.py            # DML / 分布滞后 / 事件研究
│   ├── signal_layer.py          # 贡献 = 剂量 × β × z × gate × active × 纯度
│   ├── macro_layer.py           # 结构层 + 供需层（位置 × 边际）
│   ├── (freshness.py 已删)       # 判过期搬到数据层：shared.adapter.freshness
│   ├── pipeline.py              # 出卡编排：面板 → 信号 → 叙事 → 落盘
│   ├── cli.py                   # 命令行：regime / edges / audit / daily
│   ├── card_split.py            # 把完整卡拆成日频卡 / 月频卡
│   ├── snapshot.py / evaluate.py / spec.py
│   └── （原 utils/ 已迁到 shared/utils/：time_align.py、data_processing.py）
│
│   # 卡片渲染在 causual/web/render.py（causual_core/narrative.py 2026-11-23 已删）；
│   # 状态模型拟合/外推在 state_layer（本模块只消费传进来的标签）。
├── causual_assets/
│   ├── common.py                # 面板组装公用件（列名映射 + 公布滞后）
│   ├── ashare/{pipeline,config}.py
│   └── gold/{pipeline,config}.py
├── port.py                      # **对外接口**：list_cards / get_card / to_html（`CardsPort`）
├── web/{routes,render}.py       # **对外接口**：FastAPI 路由（供 service 挂载）+ 卡片渲染
├── templates/                   # 卡片页面模板（extends service 的 base.html）
├── data/{snapshots,output}/     # 边快照与卡片产物
└── output/{asset}/cards/YYYY/MM/
```

**状态标签由状态层提供**（`state_layer/`）。causual 只把它当普通数据列 / `state["labels"]` 用，不 import 状态层的内部实现，只经 `StatePort`。

`causual_core` 里没有 `requests` / `akshare` / `db.read`——取数在 `datahub`，
面板组装在 `causual_assets`，两者通过注入的 `DataService` 连接。

---

## 2.1 与 service 层的接口

causual 不直接对外提供服务，而是暴露三样东西让 service 挂载：

| 接口 | 位置 | 契约 |
|---|---|---|
| `load_raw(panel)` | `causual_assets/{asset}/pipeline.py` | **只装配不取数**：按 `PANEL_COLS` 选列 + `_derived` 搬派生列（缺列 `KeyError`） |
| `build_panel(asof=None, panel=None, state=None)` | `causual_assets/{asset}/pipeline.py` | `prepare(load_raw(panel))` + 贴状态标签；`panel` 没传直接报错 |
| `pipeline.run(asset, panel, *, freshness, state, asof=None, quiet=...)` | `causual_core/pipeline.py` | 出卡：**只吃数据，不取数、不判过期**；`freshness` 由装配点算好 |
| `required_tables(asset)` / `panel_kind(asset)` | `port.py` | 装配用：要哪些表 / 要哪个耦合层面板（**都是纯声明，不取数**） |
| `generate(asset, panel, ...)` / `generate_macro(asset, month, panel, ...)` | `port.py` | 出卡（`panel` 由装配点取好） |
| `macro_month(freshness)` | `port.py` | 月频卡该覆盖的月份（月/季频行 `actual` 最大值所在月） |
| `list_cards(asset, start, end)` / `get_card(asset, date, kind)` / `to_html(md)` | `port.py` | 卡片检索与渲染 |
| `register_module()` | `web/routes.py` | 返回 `service.registry.Module`（路由 + 模板目录 + 导航） |

service 侧的 `CausalPort` 只调 `pipeline.run`，不碰 causual 内部。
**装配点在三个地方**（`cli.py` / `web/routes.py` / service）：它们各自 `get_data(...)`
取一份面板，然后只传 DataFrame 下去——**没有"两边各拼一份"的问题了**。

**约束**：`causual_core` 不 import service，也不调 `get_data`；数据一律由参数进来。

---

## 3. 快速开始

```bash
# 依赖（装进 global_venv）
uv pip install --python D:\desktop\workspace\global_venv\Scripts\python.exe ^
    numpy pandas scikit-learn statsmodels hmmlearn econml scipy akshare xlrd openpyxl

cd D:\desktop\workspace\quant
set PYTHONPATH=D:\desktop\workspace\quant
```

**日常（秒级，读已有快照 + 外推最新标签）**：

```bash
python -m causual.causual_core.cli daily --asset ashare
python -m causual.causual_core.cli daily --asset gold
```

**维护（数据更新 / 结构变化时）**：

```bash
python -m causual.causual_core.cli regime --asset ashare   # 重拟状态模型（转发到 state_layer.cli）
python -m causual.causual_core.cli edges  --asset ashare   # 用新标签重估所有边 → 快照
python -m causual.causual_core.cli audit  --asset ashare   # 方向一致性审计
```

**数据抓取**（各资产独立）：

```bash
python -m datahub.fin.intake <source> <raw 文件路径> [--load]   # 手工源入库
```

自动抓取与日更归数据层（`datahub/`），命令见 `datahub/README.md`；
causual 只消费 `get_data` 的输出。

`daily` 的拒绝条件（fail-closed）：没有状态模型 / 没有边快照 /
快照签名与当前标签体系不一致 / 快照超过 250 天未重估。

产出：

```
output/{asset}/cards/YYYY/MM/card_YYYY-MM-DD.md      # 每日状态卡（主产出）
output/{asset}/cards/YYYY/MM/detail_YYYY-MM-DD.md    # 模型详情（β、CI、纯度、滞后路径）
output/{asset}/cards/YYYY/MM/macro_YYYY-MM.md        # 月频卡（同上，另有 macro_detail_*）
data/snapshots/{asset}/edges_*.json + latest.json    # 边估计快照 + 指针（含 label_signature）
```

> 状态模型产物**不在这个模块**：由状态层写到 `state_layer/saved_models/{asset}/`
> （`spec.json` / `groups.csv` / 模型文件）。causual 通过 `StatePort` 读，不碰它的文件。

> 旧的 `saved_models/{asset}/hmm_last.pkl`（最后窗口模型）已随状态层重构废弃：
> 外推走 `state_layer` 的模型链，没有任何代码再写它或读它。

**手工维护的数据**（无法自动抓取，需人工更新）：

| 文件 | 用途 | 频率 |
|---|---|---|
| 无（全部走数据层） | 手工源由 `datahub/fin/intake/` 统一入库 | — |

> 早年的 `causual/data/manual/*.csv`（`cb_gold_monthly`、`equity_supply_monthly`、
> `ETF_Flows_*.xlsx`、`市场概况_*.xlsx`、`gold_Q1_*.xlsx`）已经迁进数据层，**本模块不再读任何文件**。
>
> ⚠️ 一处例外：结构层的人工判断仍读 `data/manual/structural_state.csv`（`macro_layer.STRUCTURAL_CSV`）。
> 该文件**当前未录入**，所以卡片的结构层显示「尚未录入」——这是有意的降级，不是 bug。

---

## 4. 数据

**所有数据都来自 `datahub`**——一个同级独立包，SQLite 存储。causual 不再自己抓数据、
不读 CSV 面板，也不依赖 `data/` 下的任何文件。

### 4.1 取数路径

```
datahub/datahub.sqlite
   ↓  装配点（cli / web 路由 / service）：shared.adapter.get_data(Panel.CAUSUAL_*)
       列名映射 + 公布滞后 + 对齐策略 + **派生列也算好**
causual_assets/{ashare,gold}/pipeline.py::load_raw(panel)
   ↓  只装配：按 PANEL_COLS 选列，_derived 搬派生列
causual_assets/{ashare,gold}/pipeline.py   prepare() 算特征与供需层
   ↓
regime（状态） / signal（边） / narrative（卡片）
```

`shared/adapter` 是唯一知道"数据层表名 ↔ 语义列名"的地方；`causual_core` **不含任何取数代码**。
`load_raw(panel)` 只装配、不取数；`_derived(df, base)` 是派生列的唯一接缝（测试打桩它）。

**`_derived` 现在不计算任何东西**——它只是按 `DERIVED_COLS` 从面板里把耦合层算好的列搬进来
（缺列直接 `KeyError`）。留着它有三个理由：① 它是 `test_guard_turns_red_when_derived_vanishes`
的打桩点，没有它那几条断言就只能证明"今天数据是好的"；② 六列的装配关系只写在这一处；
③ 将来真要在 causual 里算点什么（不从面板拿的），加在这里，别内联进 `load_raw`。

`PANEL_COLS` / `DERIVED_COLS` 是**模块声明**，必须是 `COLUMNS[PANEL_KIND]` 的子集——
由 `tests/causual/test_causual_panel_derived.py::test_panel_cols_are_declared_by_adapter` 钉住。
运行期的 `panel[list(PANEL_COLS)]` 只是兜底，别当唯一防线（卡片是定时任务，半夜崩没人看得见）。

### 4.2 面板契约

`load_raw(panel)` 的输入/输出都是日频宽表：

- index = 该资产主价格表的交易日（A 股 `csi_all`，黄金 `gold_cny`）
- 列 = 耦合层的**语义列名**（`open` / `close` / `vix` / `cb_holdings` …），
  `prepare()` 与 `config.py` 只认这一套；退役的大写名（`CLOSE`/`VIX`…）由
  `tests/causual/test_causual_dead_columns.py` 的 `LEGACY_COLS` 拦住，不许回流
- **六列派生量也是面板列**（`etf_dispersion` / `size_flow` / `national_etf` /
  `national_etf_event` / `dividend_yield` / `cb_gold_buy` / `etf_flow`）——
  causual 不算它们，只是把列搬进来；**缺一列就 `KeyError`**（不静默 NaN）
- `prepare()` 自己产出的特征仍用大写名（`VIX_CHG` / `SUPPLY_Z` / `MARGIN_NET`…），
  与"来自耦合层的列"区分开
- 月频/季频变量按 `metadata.lag_days` **推后**再对齐；是 ffill 到每交易日
  还是只落在观测日，由耦合层**逐列声明**（`daily` / `raw` 两种策略）

例：2026-09-30 的 CPI，`lag_days=9` → 10-09 才进入面板。**这不是消费层的假设，
是数据层的属性**，所以放在 `metadata` 而不是写死在代码里。

### 4.3 派生列（数据层现算，不落表）

2026-11-16 起这七列**全部由数据层算好**（`datahub/fin/derive.py` 的 `DERIVED` 注册表），
adapter 落成面板列；causual 只读列，不再自己算：

| 列 | 算法 |
|---|---|
| `etf_dispersion` / `size_flow` / `national_etf` / `national_etf_event` | 宽基 ETF 分组份额 → 变化率 / 差分 / 滚动分位 |
| `dividend_yield` | 年度股息率（市值加权，%）；`period="Y"` → 对齐到**次年 1 月 1 日**再 ffill，防前视 |
| `cb_gold_buy` / `etf_flow` | 持仓存量差分，落在**发布可见日**（+45 / +40 天） |

判定标准：**去掉它之后能不能用库里其他数据算出来**。算得出来的就不入库。

### 4.5 已删除的东西（2026-11-16，别复活）

| 名字 | 曾经是什么 | 现在用什么 |
|---|---|---|
| `{表名: Series}` 的 dict 通道 | 装配点拼 27 张表 + 派生量，核心代码自己配对 | `panel: DataFrame`（`get_data(PANEL_KIND)`） |
| `cli._load_series` | 拉表 + 拼 dict → `(series, meta)` | `cli._load_panel` |
| `cli.derived_series` / `port.derived_series` | 把股息率装进 `series` | 面板列 `dividend_yield` |
| `pipeline._dividend_yield` / `DIVIDEND_YIELD_KEY` | 年度 → 次年 1/1 对齐 + ffill | 适配层按 `period="Y"` 做；缺列 `KeyError` |
| `DataPort.dividend_yield()` / `DataPort.breadth()` | 数据层专用方法 | `DERIVED` 注册表里的普通条目 |

> **坑（历史）：ETF 代码按裸 6 位归一。** 2026-11-14 数据层把 `etf_shares` 的键从
> `510300` 改成 `sh510300`，当时消费方按裸码字符串匹配 → 四列派生量整体消失且不报错
> （详见 CHANGES v5.40）。现在归一逻辑只有一份，在 `datahub/fin/derive.py` 的
> `bare_code`（分组知识归数据层），causual 不再碰代码格式。
> `tests/causual/test_causual_panel_derived.py` 盯着"列还在不在、新不新鲜"。

> **坑：差分必须在原始频率上做。** 不能对日频 ffill 后的列再 `resample().diff()`——
> 月末/季末落点依赖交易日，会错位一到两期（实测 ETF 流入相关性从 0.999 掉到 0.32）。

### 4.4 更新数据

```bash
python -m datahub.fin.update                       # 自动源（FRED / akshare / CFTC / XAUS / WTM）
python -m datahub.fin.intake wgc <xlsx> --load     # 手工源：WGC 季报
python -m datahub.fin.intake wgc_etf <xlsx> --load # 手工源：WGC ETF 月报
python -m datahub.fin.check                        # 完整性（按交易日历判缺）
```

### 4.5 已知数据问题

| 变量 | 问题 |
|---|---|
| `industrial_yoy`、`exports_yoy` | akshare 只有财经日历接口，停在 2025-08 |
| `world_tension`（替代 `geopolitic_risk`） | 2026-11-18 换源：GPRC 停更（冻结在 2026-10-19），改用世界紧张度指数 WTM（0–100）。**只有 2026-03-23 起**，之前全 NaN；两段重叠 139 天、相关 0.41，**没有做缩放**——是换测量不是换源 |
| `cb_holdings` | 2026Q2 有 23/87 国 `AWAITED`，按 Q1 补齐 —— 结果是**低估** |
| `gold_cpi_surprise` | 标准 AR(1) 配方与旧序列相关性 0.75（同源不同参数） |

---

## 5. DAG 结构

> v5.0 起是三模块架构。**新代码只在下面这三个包里**；
> 第 4.x 节描述的是黄金资产插件内部的边表。

```
regime_engine/            独立顶级包：通用隐状态引擎（不含资产知识）
├── api.py                fit_regime(features_df, k, seed) —— 唯一入口
├── hmm.py  select.py  bhattacharyya.py
└── serialize.py          saved_models/{asset}/hmm.pkl（纯参数字典）

causual/causual_core/     与资产无关的因果内核
├── nodes.py              全局节点池
├── edge.py               Edge 数据类
├── estimators.py         DML / 分布滞后 / 事件研究
├── signal_layer.py       贡献 = 剂量 × β × z × gate × active × 纯度
├── macro_layer.py        结构层 + 供需层
├── snapshot.py           边模型快照（β / CI / n_obs / fitted_until）
├── spec.py               吃两种状态层 spec 结构（v2 / legacy）
├── evaluate.py           方向审计
└── cli.py                regime / edges / audit / daily

causual/causual_assets/   资产插件
├── gold/                 config(11 边) label pipeline
└── ashare/               config(8 边)  label pipeline
```

日常三条命令：

```bash
python -m causual.causual_core.cli daily --asset gold
python -m causual.causual_core.cli daily --asset ashare

# 维护
python -m causual.causual_core.cli regime --asset gold     # 重拟状态模型（转发）
python -m causual.causual_core.cli edges  --asset gold     # 重估边 → 快照
python tests/run_tests.py                                  # 验收测试
```

### 4.0 旧版结构（v4，已废弃）

v4 时代的目录结构（`paths.py` / `fetch.py` / `signal.py` / `narrative.py` …）在 2026-10-21 的
三模块重构后全部废弃，**原文与新旧路径对照已迁到**
[`history/archive/compatibility/2026-10-19-v4-directory-structure.md`](../../history/archive/compatibility/2026-10-19-v4-directory-structure.md)。
现行结构见上面的 §2。

### 4.1 三层节点

- **外生**：`FED_RATE` `CPI_SURPRISE` `USD_INDEX` `GEOPOLITIC_RISK`（列 = `world_tension`）`CB_GOLD_BUY`
- **中间**：`REAL_YIELD_10Y` `VIX` `USDCNY` `ETF_FLOW` `COMEX_INVENTORY`
  `MINE_SUPPLY` `JEWELRY_DEMAND` `OPEN_INTEREST` `ETF_PREMIUM`
- **终端**：`GOLD_CNY`

### 4.2 11 条边

`层` 分为 **因果**（机制有明确先后）与 **关联**（与金价同期共同决定，只能算条件关联 + 滞后传导）。
标 ★ 的边**不进入 α**（样本不足或符号不可靠），只做结构展示与符号审计。

| 源 → 目标 | 机制 | 方向 | 权重 | 频率 | 层 | 估计器 |
|---|---|---|---|---|---|---|
| FED_RATE → REAL_YIELD_10Y | 政策利率推高实际收益率 | +1 | .85 | 日 | 因果 | 事件研究 |
| CPI_SURPRISE → FED_RATE | 通胀驱动政策反应 | +1 | .50 | 月 | 因果 | 事件研究 |
| REAL_YIELD_10Y → GOLD_CNY | 持有黄金的机会成本 | −1 | .85 | 日 | 因果 | DML |
| USD_INDEX → USDCNY | 美元向人民币传导 | +1 | .70 | 日 | 因果 | DML |
| USDCNY → GOLD_CNY | **人民币计价渠道（汇率主通道）** | +1 | .80 | 日 | 因果 | DML |
| GEOPOLITIC_RISK → GOLD_CNY | 避险资本流 | +1 | .35 | 事件 | 因果 | 事件研究 |
| VIX → GOLD_CNY | 避险需求 | +1 | .40 | 日 | 因果 | DML |
| CB_GOLD_BUY → GOLD_CNY | 央行结构性需求 | +1 | .55 | **月** | 因果 | 分布滞后 |
| ETF_FLOW → GOLD_CNY ★ | ETF 净流入 | +1 | .50 | **月** | 因果 | 分布滞后 |
| OPEN_INTEREST → GOLD_CNY | 沪金持仓拥挤度 | −1 | .25 | 日 | **关联** | DML |
| COT_NET_LONG → GOLD_CNY | CFTC 非商业净多头 | −1 | .35 | **周** | **关联** | DML |

**已删除（v4.1）**：`XAU_USD → GOLD_CNY` 与 `USD_INDEX → XAU_USD`。
国际金价与国内金价是近似恒等式（`GOLD_CNY = XAU × USDCNY / 31.1035 ×(1+溢价)`），
当因果边既无经济含义、又会以 β≈+0.6 压住其他机制。`XAU_USD` 现在只作为
**混杂控制变量**留在 `confounders` 池里（阻断「美元 → 汇率 → 金价」的后门路径），
并在卡片的「今日归因」里作为**参照线**出现，不进 α、不做因果解释。

**已删除（v4.2）**：`JEWELRY_DEMAND`、`TECH_DEMAND`、`MINE_SUPPLY` 三条季频边。
它们只有 WGC 季频数据（~35 个季度），去趋势后全部不显著，且合计只占黄金需求的小部分；
恢复时需把三列加回 `REQUIRED_COLUMNS`。

**A 股边表见 DESIGN §3.5**（此处不复制，避免两处漂移）：8 条边、其中 7 条进 α，
逐边的估计器 / `n_obs` / 拟合区间、以及「各边样本区间不一致」的说明都在那张表里。
**已删除（2026-11-23 / 11-28，别复活）**：

- `INSIDER_NET → CSI_ALL`（内部人净增持）——用户：内部人增持**只在宏观层用**。
  数据列 `insider_net` 仍在面板里，供宏观层算「净供给（融资−增持）」；
  配套的分段稳健性诊断 `validate_insider` 一并退役（四等分后每段 16~18 个月，
  够不到分布滞后的 `max_lag+16=22` 下限，方法本身结构性失效）。
- `SHIBOR3M → CSI_ALL`（银行间流动性）——用户：不在关注信号集；数据层同时删了
  `shibor3m` 表。它没被任何别的边当 `confounder`，所以删它只影响 α 加总（它自己约 −2bp）。

三个刻意的设计：

1. **`direction` 只审计，不参与乘法**。估计符号与理论不符时在卡片标 ⚠，不强行翻转。
2. **`magnitude` 是主观先验**，没有统计依据，只决定相对权重（改它会线性改变贡献）。
3. **`regime_valid` 存标签而非 HMM 编号**。编号会随数据漂移，标签不会。

已删除：`ETF_PREMIUM → GOLD`（境内 ETF 溢价长期贴 0，信息量不足，用 `COT_NET_LONG` 替代）。
未入图：`RECYCLED_SUPPLY`（回收金）——它由价格驱动（价高→回收多），作为"原因"是反向因果。

---

## 6. 三层结构（v5.15 起）

分层的依据是**因果深度**，不是数据频率。

价值与资金的供需层、制度与政策的结构层，更接近股市涨跌的**深层结构**；
信号层是表层扰动。层次越深，数据的自然频率通常越低——**频率是深度的副产品，
不是分层依据**。所以不要因为"VIX 是日频、社融是月频"就以为分层是为了对齐频率。

| 层 | 内容 | 典型频率 | 进 α | 估计方式 |
|---|---|---|---|---|
| `structure` | 制度、政策态度 | 年/事件 | 否 | 只有定性：判断 + 证据 + **证伪条件** |
| `supply` | 资金与筹码的供需、价值、大股东态度、央行购金 | 月/季 | 否 | 描述统计（同比 / 分位 / 同期相关 / 自相关） |
| `signal` | VIX、汇率、两融、国家队、放量 | 日/周 | **仅此层** | 因果回归（DML / 分布滞后 / 事件研究） |

**α 只覆盖信号层。** 所以出现「边全正但市场在跌」时不是模型出错——缺的那部分在
长期层，它本来就不该进当日归因。

结构层是人工维护的：`data/manual/structural_state.csv`（**当前不存在，未录入**），列
`date, area, judgement, evidence, falsifier, stance`。每条都必须写**证伪条件**，
否则定性判断会退化成"事后怎么都能解释"的叙事。

供需层明确标注"不是因果估计"：它只回答"这个指标处在什么位置、和市场正相关还是负相关、
它自己有多粘"。

### 6.0 为什么没有"传导结构"（v5.21 移除）

早期版本给过 60/120/180 日条件均值差（指标高时未来 h 日收益 − 低时），后来**移除了**：

高自相关的序列（CPI 的 AR1 = 0.97、PPI = 0.99）在任何滞后阶都会测出相关，
但那是**序列自身的延续性**，不是传导。用未来收益做条件均值，混进去的是
"因素粘性 + 股市均值回归"，不是"这个因素花了多久传到股市"。

所以现在只保留三样能说清的：

| 列 | 含义 |
|---|---|
| 同比(趋势) | 指标自身的变化方向（各类口径见 6.2） |
| 与股市同期相关 | 同一个月「指标值 vs 当月收益」的相关，**同期、非领先、非因果** |
| 自相关(AR1) | 因素自身的粘性。>0.8 高粘性 / 0.5~0.8 中 / <0.5 低 |

传导速度目前无法定量给出，详见卡片第 3 节的说明。

### 6.1 供需层的两个维度（v5.28 起）

| 维度 | 问的是 | 口径 |
|---|---|---|
| **位置** | 在自身历史的什么位置 | 原始值 / 滚动和 的分位 |
| **边际** | 在变好还是变差 | 同比 / 环比差 / 同比 MA3 一阶差 的分位 |

两者都只给分位，不给绝对值——不同量纲没法横向比。窗口统一（最多 60 期）。

**读法按方向分化**：

| 位置 | 边际 | 正向指标（+） | 负向指标（−） |
|---|---|---|---|
| 高 | 改善 | 强势且仍在增强（拥挤度上升） | 压力持续加大 |
| 高 | 恶化 | 见顶信号 | 压力见顶（转好） |
| 低 | 改善 | 左侧机会 | 压力开始累积 |
| 低 | 恶化 | 右侧回避 | 压力出清中 |

方向为「不定」的（如 CPI）不做自动判读。

### 6.2 四个小节

| 小节 | 内容 |
|---|---|
| 3.1 供需总量 | M1 / 总市值 |
| 3.2 供需增量 | ΔM1、净供给（融资−增持） |
| 3.3 宏观环境 | 社零、工业增加值、PMI、M1−M2、CPI、PPI、出口 |
| 3.4 增长转化 | 大股东净增持 |
| 3.5 股东回报 / 估值 | 股息率（市值加权）——**只有位置维度**，年度 11 个点算不出可信边际 |

### 6.3 为什么不再给"传导结构"

早期版本给过 60/120/180 日条件均值差，v5.21 移除：

高自相关的序列（CPI 的 AR1 = 0.97、PPI = 0.99）在任何滞后阶都会测出相关，
但那是**序列自身的延续性**，不是传导。用未来收益做条件均值，混进去的是
"因素粘性 + 股市均值回归"，不是"这个因素花了多久传到股市"。

现在只保留三样能说清的：同比趋势、同期相关（已不展示）、自相关。

## 7. 卡片导读

`output/{asset}/cards/card_YYYY-MM-DD.md`，按层分节（无内容的层自动跳过并重新编号）：

| 节 | 回答的问题 | 怎么用 |
|---|---|---|
| 1 市场状态 | 现在什么状态？后验、黏性、模型多旧 | 先确认状态可信（Bhattacharyya、模型时效） |
| 2 结构层 | 制度/政策处于什么状态 | 只有定性，看证伪条件什么时候会被触发 |
| 3 供需层（3.1~3.4） | 总量/增量/宏观/转化各自在什么位置 | 看分位与传导结构，不看单点数值 |
| 4 净指向分解（信号层） | 今天哪几条机制在贡献 | **主看这节**：看机制，不看 α |

第 4 节的事件边会标出**滞后期**（如「窗口 1~5 日」）和**是否激活**；
关联型边（如放量）标「关联·方向不定」，不做方向冲突判定。

`detail_YYYY-MM-DD.md` 八节：状态模型、边清单、**供需层明细（位置/边际的原始值与窗口）**、
分状态 β/CI、分布滞后逐期系数（lag0 进 α，lag1+ 仅参考）、贡献计算、数据新鲜度、
**供需层口径说明（含 2×2 读法矩阵）**。

---

## 8. 日常命令

```bash
# 出卡（秒级，读快照 + 外推最新标签）
python -m causual.causual_core.cli daily --asset ashare
python -m causual.causual_core.cli daily --asset gold

# 数据（在 datahub 里）
python -m datahub.fin.update
python -m datahub.fin.check

# 维护
python -m causual.causual_core.cli regime --asset ashare   # 重拟状态模型
python -m causual.causual_core.cli edges  --asset ashare   # 重估边 → 快照
python -m causual.causual_core.cli audit  --asset ashare   # 方向一致性审计

# 股息率：已经是面板列（get_data(...)["dividend_yield"]，数据层现算），
# 出卡时自动带上，没有单独的缓存命令了
```

**手工维护的数据**（全部在 `datahub/intake/`）：

| 文件 | 内容 | 更新方式 |
|---|---|---|
| `raw/ETF_Flows_*.xlsx` | WGC ETF 月报 | `python -m datahub.fin.intake wgc_etf <file> --load` |
| `raw/GDT / WGC 季报` | WGC 央行储备季报 | `python -m datahub.fin.intake wgc <file> --load` |
| `clean/insider_net.csv` | 内部人净增持（东财导出） | 手工追加行 |
| `clean/equity_fin_monthly.csv` | 人行社融表解析后导出 | 手工追加行 |

`data/manual/structural_state.csv` 是结构层的定性判断来源（文本、不入库），**当前未录入**；
其余早年手工数据（`cb_gold_monthly.csv` 等）已迁进数据层 `datahub/fin/intake/`，本模块不再读文件。

---

## 9. 评估口径

| 指标 | 定义 | 为什么 |
|---|---|---|
| **Rank IC** | `Spearman(α_t, r_{t+h})`，带 20 日块 bootstrap 95%CI | α 是方向判断，排序一致性比幅度拟合更贴切；日频自相关强，需块重采样 |
| Rank IC 稳定性 | 样本外分 4 段，看均值/标准差/同号比例 | 单点 IC 可能是运气 |
| 分层收益 | α 五分位对应的未来收益 | 检查单调性，而不只是相关系数 |
| 参数回收 | 合成数据上估计值 vs DGP 真值 + CI 是否覆盖 | 唯一能验证"估计器在估什么"的硬标准 |

`--synthetic` 参考结果（seed=42，**只证明管线正确，不代表真实可得收益**）：

| 指标 | 结果 |
|---|---|
| 状态数 | K=3（BIC 容忍带 + Bhattacharyya ≥ 0.4） |
| 最小 Bhattacharyya | ≈1.06 |
| Rank IC（次日） | 0.238，95%CI [0.174, 0.286] |
| Rank IC 稳定性 | 四段 0.262 / 0.164 / 0.297 / 0.217，均值 0.235，同号 100% |
| 分层（次日） | Q1 −21.8bp → Q5 +47.2bp，单调，Q5−Q1 +0.69% |
| 参数回收 | 各边 95% CI 基本覆盖 DGP 真值 |

> 合成数据的信噪比是人为设定的。真实数据上，日频单品种的 Rank IC 能稳定在
> 0.03~0.05 就已经不错；这里 0.24 是 DGP 决定的，不是框架的功劳。

### 真实数据（2016-12 ~ 2026-10，2382 个交易日，v3.1）

> ⚠️ **v3.1 口径（2026-10 及之前）**：标签体系是**黄金 K=4 / A 股 K=4**，且含 `extreme_*` 链；
> `label_signature` 当时是**按特征清单哈希**的。
> 2026-11-22 起：A 股降为 **K=3**、extreme 链移除、`label_signature` 改为**按标签序列**算
> （`sha1("日期:标签")` 前 12 位，只哈希 primary 组 → **加分组不变**，换特征/换窗口会变）。
> 2026-11-23 又修了一个 t-HMM 的 bug（历史每段都被贴上"最后一次 refit 的命名映射"，
> 名字被整体置换）——**那之前的纯度与 α 不可与之后直接比较**，详见 `CHANGES.md` v5.60。
> **下表数字仅作历史参照，不可与当前卡片直接对比**——同一日期在旧标签下落在哪个状态、
> 用的是哪套 β，都已经变了。

| 指标 | 结果 |
|---|---|
| 数据覆盖 | 23 列中 22 列自动（COMEX 库存边已注释，不再需要） |
| 状态数 | K=4（Bhattacharyya 1.13） |
| 滚动重估 | 15 次，样本外 1823 天（2019-04 起），最近重估 2026-04-21 |
| 可用边 | 14 条直接 + 4 条上游 |
| 结构估计 | `XAU_USD→GOLD` β=+0.65、`RY→GOLD` β=−0.28（符号均正确） |
| Rank IC（收盘→收盘，次日） | 0.523 |
| Rank IC（**开盘→收盘**，次日） | **0.414**，95%CI [0.362, 0.464] |

⚠ **0.41 这个数字我仍不敢当作可交易 alpha**，理由见下。

五个值得记录的真实数据发现：

1. **时区造成的假 alpha（最重要）**。COMEX/美债/VIX 的 t 日收盘在上金所收盘之后。
   直接把 t 日面板当信号，Rank IC 0.53；整体右移一天后掉到 −0.03——那 0.5 全是
   「用了当时还不存在的信息」。
2. **开盘价不是「等于前收」**。实测上金所 Au99.99 开盘等于前收的只占 5.3%，
   与 AU0 开盘的缺口相关只有 0.35，说明开盘**部分**反映隔夜外盘、剩余在日内补涨。
   这正是 `fwd_oc` 高 IC 的可能来源。
3. **合成数据复现不出这个效应**。同样的 DAG、同样的 30% 滞后结构，合成数据的
   `fwd_oc1` 只有 0.067，而真实数据是 0.414。两者差 6 倍，说明高 IC 不是"因果传导"
   带来的，而是真实市场里 SGE 开盘滞后于外盘的**微观结构**效应。
4. **实际利率的效应是隔夜显现的**。`RY_CHG` 与当日金价相关 −0.09，与**次日** −0.21。
5. **持仓拥挤的反转假设被数据否定**。`OI_CHG` 与金价同日相关 +0.17，方向与 DAG 相反，
   正好命中该边 `falsifier` 里写的情形——这是一条应该被改写的边。
   未解决，已在 CHANGES 里记录。

---

## 10. 已知限制

| 限制 | 影响 |
|---|---|
| `industrial_yoy` / `exports_yoy` 停在 2025-08 | 卡片第 3.3 节这两行是陈数据 |
| `GEOPOLITIC_RISK` 只有 8 个月历史 | GPRC 停更后换 WTM（2026-03-23 起，约 160 个观测）；`GEO→GOLD_CNY` 这条边样本从 10 年掉到 8 个月，CI 宽、容易掉出激活——这是换测量的真实代价，不调参 |
| `cb_holdings` 2026Q2 有 23/87 国 `AWAITED` | 按 Q1 补齐 → 净购金**低估** |
| 季频供需只有 ~42 个季度观测 | 央行购金的置信区间宽，单条边难以显著 |
| 慢变量用固定期数摊销 | 真实滞后分布被压平 |
| 结构层是人工文本 | 与供需层的实证可能互相矛盾，卡片不会自动调和 |
| 状态模型靠外推 | 模型超过 2 个月没重训就会失真，卡片只标"龄期"不阻断 |
| ~~新鲜度只看 `freshness.WATCH*` 里的表~~ | **2026-11-18 已修**：手写清单删除，改按 `tables_of(panel)` 全表判（口径在数据层）。旧清单只盯 11 张日频表，`geopolitic_risk` / `gold_open_interest` / `xau_usd` 过期了根本没人报（实测补上后 ashare / gold 卡片各多一条告警） |
| 新鲜度按 `lag_days` 判"该不该有" | `lag_days` 描述的是**发布节律**，判不出"连续 15 个月没更新"这类停更——只能靠卡片的"数据滞后"提示与 readme 第 4.5 节人工盯 |
| `AMOUNT_SHOCK` 的 `n_obs` 会随数据修订来回变（实测 34 → 22 → 34）| 它按 `VOLUME_Z` 的事件数计，而成交量历史被日更重写过。**读这条边的 n 之前先看数据日期**，别把它当成标签或边结构变化的信号 |
| 各边的样本区间不一致（DML 用有标签的日子、事件研究用事件、分布滞后用月度）| α 是把不同区间上估出来的 β 相加，只能是"各段各自成立"的粗略合成；逐边区间见 DESIGN §3.5。**不是 bug，是暂不统一的口径** |
| 纯度（`purity`）逐边按自己的 β 与 CI 算 | 删掉别的边、别的边换估计器，都不会改它；**跨边比纯度只在"同一次估计、同一份标签"下有意义** |
| `label_signature` 变了就必须重估 edges | v2 起签名 = primary 组的标签指纹：**换特征 / 换滚动窗口会变**，**加分组不变**。对不上时出卡直接 `CardRejected`（fail-closed） |

## 11. 使用建议

1. 每天读第 2 节：看**哪条机制在推动**，而不是 α 的数值。
2. 读第 4 节：符号冲突是最有价值的信号——要么 DAG 错了，要么市场结构变了。
3. 读第 8 节：它告诉你"什么情况下该推翻这个判断"，这是量化模型最缺的东西。
4. 把 `α`/bp 只当作方向倾斜与事后归因的依据，不当作收益率预测。

---

## 12. 版本

当前 v5.49（2026-11-16）。逐版变更见 [`CHANGES.md`](CHANGES.md)。
