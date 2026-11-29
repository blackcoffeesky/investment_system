"""A 股（中证全指 000985）的因果图。

设计原则（与用户讨论后确定）
--------------------------
1. **只把相对外生的变量当因果边**：利率、汇率、美债、股票供给。
   成交量/换手/两融/风格比价这些内生于价格的，只做状态与修饰，不做因果边。
2. **状态枚举是 A 股自己的一套**，与黄金不共享。
3. `latency` 与 `regime_valid` 必须独立配置：同样是 FED_RATE，黄金是"1-3 月"，
   A 股是"1-2 日"。
"""

from __future__ import annotations

from causual.causual_core import nodes as N
from causual.causual_core.edge import Edge
from causual.causual_core.nodes import Node

# 资产专用节点的传输特性：决定估计器（slow → 分布滞后，fast → 当期 DML）
LOCAL_NODES: dict[str, Node] = {
    "PMI": Node("PMI", "M", "natural", "slow", 3, "制造业 PMI"),
    "MARGIN_BALANCE": Node("MARGIN_BALANCE", "D", "asset", "fast", 1, "两融余额"),
    "NATIONAL_ETF": Node("NATIONAL_ETF", "D", "asset", "fast", 0, "国家队 ETF 份额"),
    "EQUITY_SUPPLY": Node("EQUITY_SUPPLY", "M", "natural", "slow", 6, "月度净融资额"),
    "AMOUNT_SHOCK": Node("AMOUNT_SHOCK", "D", "asset", "fast", 0, "放量冲击"),
}
# `SOCIAL_FINANCING`（社融存量同比）**没有接入**：数据层没有这条序列。
# 接入时把节点 + `SF_YOY_CHG` 派生列 + 需要它的 `confounders` 一起加，别只加一半。

ASSET = "ashare"
TITLE = "中证全指因果状态卡"
TARGET = "CSI_ALL"



# 状态标签：因果层只用这几个字符串做**分组**（哪些边在什么行情下有效）。
# 完整词表在状态层；这里不 import 它，靠 test_label_vocab_matches_state 守着一致。
#
# A 股 `short_price` 是 K=3，**没有 `distribution`**（那是黄金 K=4 才有的标签）。
# 往 `ORDER` 里加标签前先确认状态层的资产词表真有它，否则 `regime_valid` 会永远不命中。
RANGE = "range"
TREND_UP = "trend_up"
TREND_DOWN = "trend_down"
ORDER = (RANGE, TREND_UP, TREND_DOWN)
ALL = ORDER
# 极端日不走常规 regime（regime_valid=False）
RISK_OFF = (TREND_DOWN,)
BULL = (TREND_UP,)

TREATMENT_COL: dict[str, str] = {
    N.FED_RATE: "FED_CHG_BP",
    N.USD_INDEX: "USDX_CHG",
    N.REAL_YIELD: "RY_CHG_BP",
    N.VIX: "VIX_CHG",
    N.USDCNY: "USDCNY_RET",
    "PMI": "PMI_CHG",
    "MARGIN_BALANCE": "MARGIN_NET",
    "NATIONAL_ETF": "national_etf_event",
    "EQUITY_SUPPLY": "SUPPLY_Z",
    "AMOUNT_SHOCK": "AMOUNT_SHOCK",
}

SOURCE_COL: dict[str, str] = {
    N.FED_RATE: "fed_rate",
    N.USD_INDEX: "USDX_CHG",
    N.REAL_YIELD: "RY_CHG_BP",
    N.VIX: "VIX_CHG",
    N.USDCNY: "USDCNY_RET",
    "PMI": "pmi",
    "MARGIN_BALANCE": "MARGIN_NET",
    "NATIONAL_ETF": "national_etf",
    "EQUITY_SUPPLY": "equity_fin_monthly",
    "AMOUNT_SHOCK": "VOLUME_Z",
}
# 这两条**故意不在表里**，再写回来前先看原因：
#   `N.CPI_SURPRISE` —— A 股面板里没有这一列；写进来等于让配置指着一个不存在的名字，
#                      估计时会被静默 continue（最坏的一种失败）。
#   `SOCIAL_FINANCING` —— 桩列，见上方节点注释。
# `PMI` 保留：列有数据、供需层在用，只是当前没有 PMI 边（可作混杂/效应修饰）。

EDGES: list[Edge] = [
    Edge(source=N.REAL_YIELD, target=TARGET,
         mechanism="全球无风险利率（估值折现）", direction=-1, magnitude=0.70,
         latency="1-2 日", regime_valid=ALL, estimator="causal_forest",
         reading_mode="diff", reading_desc="美债 10Y 实际利率日变化（bp）",
         confounders=("fed_rate", "usd_index"),
         falsifier="内资定价主导时，美债利率对 A 股解释力下降"),
    Edge(source=N.USDCNY, target=TARGET,
         mechanism="汇率→外资流向", direction=-1, magnitude=0.55,
         latency="当日", regime_valid=ALL, estimator=None,   # fast 节点 → 自动用 DML
         reading_mode="return", reading_desc="美元兑人民币日变化（%）",
         # 仅在审计里标注：趋势下行时贬值是利空，震荡市出口链逻辑可能占优
         direction_by_label={
             "trend_down": -1,
             "range": +1, "trend_up": +1,
         },
         confounders=("usd_index",),
         falsifier="央行逆周期调节，汇率与股市脱钩"),
    Edge(source=N.USD_INDEX, target=TARGET,
         mechanism="美元走强压制新兴市场风险偏好", direction=-1, magnitude=0.45,
         latency="1-2 日", regime_valid=ALL, estimator="causal_forest",
         reading_mode="return", reading_desc="美元指数日变化",
         confounders=("fed_rate",),
         falsifier="人民币同步走强时，美元指数影响被抵消"),
    Edge(source=N.VIX, target=TARGET,
         mechanism="全球风险偏好（恐慌外溢）", direction=-1, magnitude=0.55,
         latency="当日-隔夜", regime_valid=RISK_OFF, estimator="causal_forest",
         reading_mode="diff", reading_desc="VIX 日变化",
         confounders=("usd_index",),
         falsifier="国内政策对冲时，外盘恐慌不传导"),
    # `SHIBOR3M` 与 `PMI` 都**不成边**：前者用户不关注（数据层的 `shibor3m` 表已删），
    # 后者符号与理论相反且样本小。两者都可以回来当混杂/效应修饰，但不要单独成边。
    Edge(source="MARGIN_BALANCE", target=TARGET,
         mechanism="两融净流入（杠杆资金）", direction=+1, magnitude=0.45,
         latency="1-2 日", regime_valid=BULL, estimator="causal_forest",
         reading_mode="net_flow", reading_desc="当日融资净买入（亿元）",
         confounders=("vix",), layer="associative",
         falsifier="去杠杆阶段，两融下降反而加速下跌"),
    # `INSIDER_NET` **已弃用**（只在宏观层用；`insider_net` 列仍供 `NET_SUPPLY`）。
    # 别再加回来当边：分段稳健性在月度样本下跑不起来，本该只作结构展示。
    # `SIZE_FLOW` 同理不成边：份额差测的是资金分歧/避险偏好，不是方向（已作 HMM 特征）。
    Edge(source="NATIONAL_ETF", target=TARGET,
         mechanism="国家队增持（300ETF+50ETF 份额单日超 60 日 95 分位）", direction=+1, magnitude=0.45,
         latency="当日-5 日", regime_valid=ALL, estimator="event_study",
         reading_mode="event", reading_desc="份额变动 > 滚动 60 日 95% 分位",
         event_from_flag=True, event_window=(-1, 5),
         confounders=("vix",), layer="associative",
         falsifier="份额增加来自套利盘而非国家队，后续无支撑"),
    # 不要把恒 NaN / 零方差的列写进 `confounders`：两个估计器都会**静默跳过**
    # 这种控制变量（`fit_dml_edge` 的 `notna().any()`、`fit_distributed_lag` 的 `sd 有限`），
    # 于是配置上写着"控制了 X"、实际根本没控。宁可少写一个，也不要写个桩。
    # （社融序列接入后，连带 `SF_YOY_CHG` 与 `SOCIAL_FINANCING` 节点一起加。）
    Edge(source="EQUITY_SUPPLY", target=TARGET,
         mechanism="股票供给（月度净融资额）", direction=-1, magnitude=0.50,
         latency="1-6 月", regime_valid=ALL, estimator="distributed_lag",
         reading_mode="level_z", reading_desc="IPO+定增−回购（亿元/月）",
         confounders=(),
         freq="ME", max_lag=6, detrend=True, split_contemp=True,
         tier="supply", use_in_alpha=False,   # 股票供给 = 供需层，不进 α
         falsifier="融资顺周期：牛市里融资多，同期反而正相关；"
                   "社融总量数据未接入，本轮未控制该混杂"),
    Edge(source="AMOUNT_SHOCK", target=TARGET,
         mechanism="放量冲击（z>3）", direction=-1, magnitude=0.30,
         latency="1-5 日", regime_valid=ALL, estimator="event_study",
         reading_mode="event", reading_desc="成交量 60 日 z 值",
         event_threshold=3.0, event_window=(1, 5), event_sign=+1,
         layer="associative",
         # 放量多伴随大涨，direction=-1 不成立；关联型边只报符号，不判"方向冲突"
         direction_unclear=True,
         falsifier="放量突破时，高换手是确认而非反转"),
]

# 只被派生列用到、不在映射里的表
EXTRA_TABLES = ("etf_shares",)

# 面板里**已知没有数据**的列：{列名: 原因}。
#
# 写在这里 = "我知道它是空的，并且打算接数据"。**没写在这里却整列 NaN，测试当场红**
# （`tests/causual/test_causual_dead_columns.py`）。
# 数据接上之后**必须删掉对应条目**——测试反向检查这件事（声明了却已经有值 → 红），
# 否则这张表会烂成"永久豁免清单"，跟没有测试一样。
#
# 这个 dict 现在是空的，但**留着机制**：下一个"声明了但没接数据"的列必须在这里登记。
NOT_CONNECTED: dict[str, str] = {}
