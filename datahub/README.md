# DataHub

DataHub 负责金融数据与研报原件的获取、登记、查询和检查。以下命令从仓库根目录运行，使用项目 Python 环境。
默认业务库为 `datahub/datahub.sqlite`，来源所需的本地配置见项目根目录 `.env`。架构与事务约定见 [DESIGN](DESIGN.md)。

来源按处理流程分组：[feeds/](sources/feeds/) 自动获取结构化记录，[manual/](sources/manual/) 接收人工导入，
[reports/](sources/reports/) 处理研报发现、筛选及 PDF 原件。东财一致预期在 `feeds/`，东财研报在 `reports/`。

| 要做的事 | 入口 | 执行前注意 |
|---|---|---|
| 按来源更新数据 | `python -m datahub.sync` | 默认实际执行全部启用来源，包括研报下载 |
| 比较手中的文件与库内记录 | `python -m datahub.intake` | 默认预览，加 `--load` 才写入 |
| 补历史数据 | `python -m datahub.sync --backfill` | 按来源分批提交，不支持预演 |
| 浏览数据与补录 | Web 的 `/data` | 默认显示手工维护的表，`/data?only=all` 查看全部登记表 |
| 查缺口与文件状态 | `python -m datahub.check` | 查看输出中的问题清单，`--ack` 会写入确认记录 |
| 在 Python 中读取 | [DataPort](port.py) | 可用 `DataPort(db_path=...)` 指向现有副本 |

## 日更与回填

### 先验证来源，再正式同步

```sh
python -m datahub.sync --only vix,csi_all --end 2026-12-04 --dry-run
python -m datahub.sync --only vix,csi_all --end 2026-12-04
python -m datahub.sync --only m1_level --start 2026-10-01 --end 2026-11-30 --force
```

- `--only` 填目标表名，多个表用逗号分隔。点名 `m1_level` 会调用一次 `cn_money`，同时处理四张货币表。
  也可以点名默认未启用的计划。仅手工维护的表走独立导入。
- 日期使用 `YYYY-MM-DD`。两端省略取上海业务日期当天，只填一端取该单日，两端都填包含首尾。
  来源可能为冷启动、历史修订或补缺而返回窗口外的记录。通过校验的返回行都会交给写入器；历史回测须独立限制可用信息。
  常规状态机的续跑窗口由 Service 管理。
- `--dry-run` 会联网并消耗接口额度，跳过日更到期判断，报告响应规模。正式运行仍可能因已覆盖而跳过。
  `--force` 可绕过到期判断，适合已确认需要重抓的历史修订。
- `--param KEY=VALUE` 临时覆盖来源参数，可重复指定。参数会传给本次所选来源，建议配合单一来源使用。

### 分批回填

**以下命令会写库。** 回填单独使用 `--max-calls` 和 `--chunk-calls`，不要用 `--dry-run` 试跑回填。
日更的日期、选源和参数覆盖选项不控制回填分支。

```sh
python -m datahub.sync --backfill adj_factor --max-calls 20 --chunk-calls 10
```

目前声明回填入口的表有 `stock_daily`、`adj_factor`、`shares_history`、`etf_shares`。
实际分批取决于来源。中断或额度用尽后，已提交批次保留，重跑前先看累计行数与同步时间。

## 手工导入

准备原始工作簿或标准 CSV 后，先省略 `--load` 查看每张表的新增和修订，再用同一份文件提交。
提交会根据当时的库内数据重新比较。若同时提供 `--dry-run` 和 `--load`，优先预览。

```sh
python -m datahub.intake wgc_etf ETF_Flows.xlsx
python -m datahub.intake wgc_etf ETF_Flows.xlsx --load
python -m datahub.intake wgc cb_hold.xlsx
python -m datahub.intake equity_fin_monthly equity.csv --kind standard
python -m datahub.intake insider_net insider.csv --kind standard
python -m datahub.intake vix vix.csv --kind standard
python -m datahub.intake cn_money money.csv --kind standard
```

| 数据集（别名） | 文件与日期约定 |
|---|---|
| `gold_etf_holdings`（`wgc_etf`） | WGC 月报，或月末 `date,value` CSV。全球黄金 ETF 持仓，单位吨，非负 |
| `cb_holdings`（`wgc`） | WGC 央行季报工作簿。固定国家篮子季度末持仓合计，单位吨 |
| `equity_fin_monthly` | 月初或月末 `date,value` CSV，单位亿元。同一序列保持日期标签一致 |
| `insider_net` | 月末 `date,value` CSV，单位亿元 |
| `vix` | 自然日 `date,value` CSV，日期不可重复 |
| `cn_money` | 月初标签，四个指标列必须齐全。单个指标的空值不写入对应表 |

CLI 默认文件类型为 `raw`。标准 CSV 使用 UTF-8，保留列名，显式加 `--kind standard`。
下列数字只演示格式，不代表实际观测值。

```csv
date,value
2026-10-31,123.45
```

```csv
date,m1_yoy,m2_yoy,m1_level,m2_level
2026-10-01,1.2,3.4,100,200
```

Web 上传会先把文件保存到仓库的 `data/imports/raw/`，预览也会保存，重名文件会覆盖。上传上限为 20 MiB。
研报 PDF 建议使用下方 CLI，Web 的差异预览按带 `date` 列的表格数据展示。
单行补录只适用于开放标准输入的单表数据集。同日修订按数据集规则覆盖，重复值通常写入零行。
独立导入不推进来源同步时间或状态机进度。

## 研报原件

### 从本地文件登记

```sh
python -m datahub.intake research report.pdf
python -m datahub.intake research report.pdf --load
```

可追加 `--source`、`--info-code`、`--title`、`--org`、`--date` 和 `--url` 保存出处。
来源默认 `manual`，省略出处编号则用 PDF 的 SHA-256。仅研报导入 CLI 支持 `--db` 指定另一份业务库。
文件需要有效的 PDF 文件头，大小不超过 30 MiB。CLI 预览会打印哈希，不发布原件。

### 从东方财富获取

```sh
python -m datahub.sync --only report_original --dry-run
python -m datahub.sync --only report_original
python -m datahub.sync --only report_original --end 2026-12-02 --param info_code=AP202612021832308713
```

原件自动下载先读列表，再走 [通用白名单](sources/reports/watchlist.toml)。
首版偏向芯片算力、绿电、有色金属、电网设备、储能和银行／券商／保险；大类里的专题及宏观策略按配置限定。
筛选优先级是：个股（含带证券代码的报告）直接跳过；类型或行业无法确认则待确认；已识别的行业先看白名单、再看为该大类定义的标题词；宏观／策略先排除普通日报和晨会，再匹配主题。消费和创新药等不默认放行。
要改关注范围，只编辑 `sources/reports/watchlist.toml` 中的行业键、分类专题或宏观主题。新来源在自己的适配模块把源站分类映射为通用行业键，不复制白名单。

预演仅请求列表，按「会下载／待确认／跳过」输出候选 ID、标题、链接、源分类和理由，**不请求 PDF、不写库**。
单篇补抓也必须在指定发布日期窗口出现，并遵守相同筛选规则；确有需要的例外可通过手工入口登记。
调整白名单不删除已有原件，也不自动补抓旧日期；需要时可以指定日期预演。
正式运行在同步报告和日志列出发现、放行、跳过、待确认（汇总原因）、超限、完成下载、文件发布／复用及实际登记变化。待确认不下载、不阻塞日更。只有经原始分页核对的空窗口或全部筛掉的完整窗口才确认无新增；清单不完整时不会推进同步或 Service 常规 Fetch 窗口。
网络来源对超过 30 MiB 的单篇记录警告并继续。超限报告可能随窗口确认而跳过，需查看警告中的报告 ID。

默认库的原件保存在 `datahub/data/datahub-pdfs/<sha256>.pdf`。可通过 `DATAHUB_REPORT_DIR` 指定目录。
**备份或搬迁时同时保留数据库和原件目录。** 复制数据库后，先核对文件根目录是否仍指向原位置。
同内容改名不会生成新文件，多渠道出处可以合并。解析页文本见 [Text Analysis](../text_analysis/README.md)。

## 检查与读取

### 常用查询

```python
from datahub.port import DataPort

port = DataPort()
names = port.tables()
meta = port.metadata()
vix = port.read("vix", start="2026-01-01")
close = port.read("csi_all", column="close", start="2026-01-01")
caps = port.series_map(["market_cap"], end="2026-06-30", codes=["sh600000"])
```

`caps["market_cap:sh600000"]` 是指定日期的市值截面，单位元。其他时序和派生指标的日期约定见
[存储、读取与派生](DESIGN.md#7-存储读取与派生)。

```python
reports = port.list_report_originals()
if reports:
    digest = reports[0]["sha256"]
    state = port.report_original_status(digest)
    if state and state["status"] == "available":
        pdf = port.read_report_file(digest)
```

`list_report_originals()` 查询登记信息。每个 `origins` 条目可另带作者 `authors`、
文档类型 `report_type`、直接概念 `concept_ids` 和 `ontology_version`，以及能证明的观察时间
`observed_at`。旧记录或来源缺失字段时按未知处理；这些字段不会改变下载白名单。
[查看来源契约](DESIGN.md#统一来源契约)。`report_original_status()` 检查实际文件，未登记返回
`None`。`read_report_file()` 只返回通过大小与哈希校验的字节。

### 根据现象定位问题

```sh
python -m datahub.check
python -m service.panel_health
```

| 现象 | 先检查什么 |
|---|---|
| 同步没有报错，下一轮仍从旧日期开始 | 看 `UpdateReport.window_complete`、未确认的空响应和 `partial`，见 [同步报告](DESIGN.md#54-同步记录覆盖与窗口确认) |
| 同步失败但表里已有新数据 | 查失败阶段、`committed` 和 `rows`。日更逐表提交，回填逐批提交 |
| 表最新日期正常，历史中间缺数据 | 用 `port.check()` 扫描完整性，`port.missing()` 查看已确认缺口 |
| 页面提示数据过期 | 用 `port.data_health()` 查目标表的期望日、实际日和宽限，再运行面板健康检查 |
| 有登记却读不到 PDF | 核对根目录、相对路径和文件状态。缺文件可重传同一份原件，登记未变时仍可能显示写入零行 |

仅在确认某个缺口应保留后，使用 `python -m datahub.check --ack "表名:日期,日期" --reason "核实原因"`。
该命令写入缺口确认记录并重新扫描，不修改原始观测值。

### 差异比较与零变化

标准数据校验后按数据集和执行模式选择差异。正式日更保持逐表事务；比较确认零变化可以推进同步和常规窗口，
但不算业务写入。未确认的空响应仍等待重跑。预览、提交及回填的事务规则见 [设计](DESIGN.md#531-统一差异阶段和事务归属)。

### 东方财富一致预期

`stock_consensus` 随正式日更执行；只针对当前上海日期，可用 `python -m datahub.sync --only stock_consensus`
点名。`--dry-run` 会请求公开来源但不写库。`--backfill stock_consensus` 不支持；历史 `--end` 不会伪造数据。

```python
port.read("stock_consensus", start="2026-12-01")  # 变化行
port.stock_consensus_asof("2026-12-14", codes=["000001"])  # 上海日终已保存状态
```

没有业务变化不重复写行。覆盖检查和成功采集看 `sync_log`，数据表日期仍显示最近一次真实变化。
年度需结合 A/E 标记；平台评级分布是聚合数据，不能当作逐家机构评级或评级定义。


### Windows and source coverage
Explicit `python -m datahub.sync --only stock_daily --start YYYY-MM-DD --end YYYY-MM-DD`
fetches only the supplied historical interval; `--backfill stock_daily` also requires
both bounds. DataHub's coverage API reports facts inside the caller's interval.
The Service owns the default three-month window, whether to skip a source, and the
selected per-source request bounds. Explicitly declared source-specific calendar
and warmup rules remain data contracts (for example, a fixed CPI model history).
