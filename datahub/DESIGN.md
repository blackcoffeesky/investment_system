# DataHub 设计

## 1. 模块职责与整体流程

DataHub 负责取得原始数据、校验与落库、读取与派生计算、覆盖和完整性检查。外部通过
[DataPort](port.py) 使用这些能力。常用命令和文件格式见 [README](README.md)。

读代码时先分清三个对象。**来源**决定从哪里取数据，**数据集**决定一次输入要满足什么条件、写入哪些表，
**业务表**决定数据如何保存和查询。三者不一定一一对应。例如点名更新 `m1_level`，到期时会调用一次
`cn_money`，用同一份响应校验并更新四张表。反过来，手工 PDF 和东方财富日更各有一份输入声明，
最后都登记到 `report_original`。

```text
                           registration.load_registry()
                           装配声明、计划和目标库
                                      │
Service Fetch / CLI → sync.run → 选择来源、判断到期、fetch ──┐
Web / CLI / DataPort → intake.submit_file → submit ────────┤
内存数据 / 单行补录 ───────────────────────→ submit ────────┘
                                      ↓
                         pipeline.execute → prepare
                         解析、整批校验、按表分组
                                      ↓
                     独立导入比较差异 / 日更按约定截窗
                                      ↓
                         Dataset 写入回调 → core/write
                                      ↓
                业务库 SQLite → core/read、derive、check → DataPort
```

回填复用 `prepare()` 和单表写入回调，自己管理批次事务。研报 PDF 由来源或手工解析器保存到文件系统，
交给 pipeline 的是原件登记行。业务库默认在 `datahub/datahub.sqlite`，金融表和研报登记表共用这个库。

| 需要了解的行为 | 从哪里开始读 |
|---|---|
| 数据从哪里来，能否同步或手工补录 | [注册契约](#21-注册契约) → 提供方的声明 |
| 一次输入如何变成一张或多张表 | [统一处理流程](#3-统一处理流程) → [写入与事务](#4-写入与事务) |
| 为什么跳过、为什么写了数据却没有推进窗口 | [同步与回填](#5-同步与回填) |
| 研报文件、登记行和出处如何对应 | [研报原件](#6-研报原件) |
| 查询结果的形状、日期与可见性 | [存储读取与派生](#7-存储读取与派生) |
| 表已更新，为什么还有告警 | [覆盖与完整性检查](#8-覆盖与完整性检查) |

## 2. 根目录核心文件

### 2.1 注册契约

[registration.py](registration.py) 定义声明类型和装配规则。各提供方在自己的模块中定义业务规则，
`load_registry()` 把它们装配成可查询的 `Registry`。同步、文件导入、检查和数据页都从这里获取配置。

| 对象 | 要回答的问题 | 主要字段 |
|---|---|---|
| `Dataset` | 一份有效输入是什么，最终写到哪里 | `id`、允许的目标库 `targets`、有顺序的 `tables`、`inputs`、`validate`、差异和写入回调 |
| `IntakeOptions` | 哪些输入开放给文件导入 | `inputs`、展示名 `label`、补录说明 `note`、别名 `aliases` |
| `Parser` | 如何把特定格式的原件变成可校验的数据 | `id`、`formats`、`dataset`、`parse`、可选的 `parse_for_commit` |
| `Source` | 如何获取一次响应 | 目标 `dataset`、获取方式 `method`、`fetch`、`params`、`output`、可选的 `parser_id` 和 `accepts_dry_run` |
| `SyncPlan` | 来源何时运行，如何解释响应 | `source_id`、启用与冻结状态、最小间隔、空响应语义、结果类型、说明及回填入口 |
| `Registry` | 本次运行有哪些可用声明、执行顺序和实际库路径 | `datasets`、`parsers`、`sources`、`plans`、`targets` |

`Dataset.targets` 保存逻辑目标名，`Registry.targets` 将它绑定到实际路径。生产装配使用
`business`。把同一份声明绑定到另一份库，可以在副本上验证读写，无需替换模块全局变量。

**处理能力、开放导入、参与调度分别声明。** `Dataset.inputs` 规定能处理的输入，
`Dataset.intake.inputs` 只能开放其中的子集。计划通过 `source_id` 找到来源，来源再关联数据集。
文件入口认数据集 ID 和别名，日更的 `only` 认目标表名。

| 例子 | 文件导入 | 同步行为 |
|---|---|---|
| `gold_etf_holdings` | `wgc_etf` 别名，支持工作簿和标准 CSV | 没有抓取来源，按手工表维护 |
| `vix` | 标准 CSV | FRED 日更，健康分类仍为自动更新 |
| `cn_money` | 四列指标一起导入 | 点名任一目标表即可选择整个来源 |
| `stock_daily` | 未开放 | 支持日更和回填 |
| `research`、`report_original` | 前者接收本地 PDF | 后者接收东方财富生成的标准登记行 |

装配时检查重复 ID、目标库、输入种类、解析器和来源引用、日更 writer 及回填条件。
生产计划必须与 `_PLAN_ORDER` 一致。顺序影响依赖上游表的来源，新增计划时要同时检查其位置。
`scheduled_sources()` 按顺序产生来源、数据集和计划，检查和 Web 查询计划时无需运行同步器。

### 2.2 各入口的边界

| 文件 | 职责 |
|---|---|
| [intake.py](intake.py) | 解析文件别名、输入方式和目标库，选择解析器，发起独立预览或提交 |
| [sync.py](sync.py) | 选源、到期判断、获取与重试、回填、同步记录、覆盖复核和整轮报告 |
| [pipeline.py](pipeline.py) | 解析并校验一份输入，按模式确定候选行、调用 writer、管理提交和回滚 |
| [port.py](port.py) | 绑定数据库，向调用方提供读取、检查、同步和导入接口，将内部结果整理成端口报告 |
| [derive.py](derive.py) | 声明派生指标、依赖和结果形状，按请求计算 |

## 3. 统一处理流程

### 3.1 输入如何进入 pipeline

`submit_file()` 先查开放的文件导入清单，检查路径和输入种类，再转给 `submit()`。
内存数据和单行补录可以直接进入 `submit()`。它按数据集 ID、目标库和执行模式构造请求。
同步则在选源后调用 `fetch()`，把非空响应按来源声明包装成同一种 `pipeline.Input`。

```text
raw       → 按数据集、格式或 parser_id 选定 Parser → parse ─┐
standard  → CSV 解码，或直接使用内存中的 Series / DataFrame ─┘
                                   ↓
                          Dataset.validate
                                   ↓
                单表 DataFrame 或 {表名: DataFrame}
                                   ↓
                  核对目标表集合 → 按模式决定候选行
```

`raw` 必须能唯一确定解析器。手工提交时若声明了 `parse_for_commit`，由 intake 绑定目标库后替换本次解析函数。
`standard` 不接受解析器。标准输入仍需业务校验，例如股票代码、日期、重复键、数值范围和多表列集合。

`prepare()` 在写入前完成整份输入的校验。单表结果归入首张目标表，多表结果的键必须与声明完全一致。
声明决定写入顺序。日更将整份校验通过的规范化数据交给 writer，不按获取窗口裁剪。

### 3.2 如何阅读执行结果

`pipeline.execute()` 支持 `preview`、`commit`、`daily`。它返回的 `Execution` 有三组容易混淆的字段。

| 字段 | 含义 |
|---|---|
| `data` / `parsed_rows` | 校验后的规范化数据及总行数。多表按各表行数求和，同一个月的四个指标最多计四行 |
| `changes` / `flat_changes()` | 独立导入是与库内比较后的差异，日更是校验后送写的全部候选行。多表展开时附加 `table` 列 |
| `committed` / `written_rows` | 提交成功的表与 writer 返回的行数。预览没有已提交数据 |

例如同一条 VIX 记录连续提交两次，独立导入第二次比较后通常没有差异，写入零行。
日更收到相同的非空响应时仍可按键更新并计行。**写入行数不能直接解释为数据库净增加的行数。**

文件入口的 `DataPort.run_intake()` 返回 `IntakeReport`，提供目标表、解析行数、实写行数、消息和差异。
`DataPort.run_update()` 返回整轮 `UpdateReport`。调用方判断本轮是否完成，应看同步报告而非单次执行结果。

## 4. 写入与事务

### 4.1 为什么有两种 writer

`write` 和 `write_table` 区分回调一次接收的数据范围。**逐表调用 writer 和逐表提交是两个决定。**

| 回调 | 输入与返回值 | 使用场景 |
|---|---|---|
| `write(con, changes)` | 按表分组的差异行 → 表名与实写行数的映射 | 独立导入的批写路径，回调负责必要的 metadata 收尾。WGC、手工月表和手工 PDF 使用它 |
| `write_table(con, table, rows)` | 一张表的候选行 → 实写行数 | 日更、回填，以及需要复用同一写入逻辑的独立导入 |
| `finish_intake(con, tables)` | 本次写入的表名元组 → 无返回值 | 独立导入使用 `write_table` 时，所有变化表写完后统一维护 metadata |

独立提交优先使用已声明的 `write_table`，此时必须提供 `finish_intake`。未提供逐表 writer 时才调用
`write`。没有差异就不调用写入和收尾回调。回调使用传入的连接，不自行提交或关闭连接。

差异规则也属于数据集。单值表按日期比较，只新增或修订输入中出现的记录，文件里缺少某天不会删除库内对应行。
WGC 使用绝对差超过 `1e-9` 才计修订的规则，`cn_money` 的容差为零。研报则需要比较文件登记和出处。

### 4.2 谁决定提交边界

| 操作 | 事务边界 | 失败后还能看到什么 |
|---|---|---|
| 独立预览 | 路径目标只读打开，库不存在时按空库比较 | 不建业务库，不写业务行 |
| 独立提交 | pipeline 用 `BEGIN IMMEDIATE` 取得写锁后重算差异，业务行与 metadata 整批提交 | 任一环节失败整批回滚。独立导入不推进 `sync_log` 或 Service 的 Fetch 窗口 |
| 日更 | pipeline 按声明顺序，每表一次事务。sync 随后另行提交同步时间及来源说明，轮末刷新 metadata | 后表失败保留前表。同步记录或轮末刷新失败也不会撤销已提交业务行 |
| 回填 | sync 在每个非空批次内提交业务行和同步记录，metadata 单独刷新 | 失败批次一起回滚，早先批次及其同步时间保留 |

先预览、稍后再提交时，其他进程可能已经修订了同一条数据。预览结果只供查看，提交必须在锁内重新比较。
pipeline 接受路径或空闲连接，拒绝接管调用方尚未结束的事务。自开连接由 pipeline 关闭，借用连接保持打开。

以 `cn_money` 为例，第四个指标的日期或数值非法时，两个入口都在写入前失败。
若第二张表写入时发生数据库错误，独立提交会回滚第一张表，日更则保留第一张表。
只有 `commit()` 成功返回后才累计实写行数，异常通过 `IntakeError.committed` 把已提交部分传给同步报告。

## 5. 同步与回填

### 5.1 请求窗口、来源回看与入库范围

一次日更涉及三组日期。排查“为什么只请求一天却写入了历史数据”时，需要沿调用方向分别看。

1. **请求窗口**由调用方给出。`request_window()` 按上海业务日期解释，省略两端取当天，只给一端取该单日，
   两端都给则取闭区间。非法或反向日期在调用来源前拒绝。
   [Service Fetch](../service/ops/states/data.py) 在常规运行时通过 [Store](../service/ops/store.py)
   取得上次确认的终点，从该日重扫到本次业务日。没有确认记录时取当天。直接运行同步 CLI 不读写这份进度。
2. Date-aware providers honor supplied bounds. Only source contracts such as a fixed
   CPI training warmup, ETF batch reach, or a current-only snapshot differ; fixed
   warmup input does not enlarge returned statistical rows. Service selects requested
   periods before fetch. A new uninitialized database should be bootstrapped explicitly.
3. **入库范围**取决于来源实际交付并通过校验的行。`start`、`end` 仍传给来源，由来源决定如何使用；
   日更执行器不截掉请求窗之前或之后的有效记录。请求窗口不是历史可见性保证：回测与历史研究应按
   决策时点和信息实际可用时间约束输入，不能只看观测日期或本地库中是否有记录。

### 5.2 先选源，再判断是否到期

默认只执行启用的计划。指定 `only` 时从全部计划按目标表选择，可点名未启用的来源，
冻结来源会提示。一个来源即使命中多个表也只调用一次。单纯手工维护的表没有同步计划。
`force` 绕过到期判断，不改变选源范围、校验或事务。

| 表的情况 | 正式同步的判断依据 |
|---|---|
| 无 metadata 或日频 D | 进入抓取 |
| W、M、Q、Y | 业务日减发布滞后后，取最近已结束的周期。将 `metadata.end_date` 与期望日归到同一周期单位再比较 |
| SPARSE、EVENT | 看 `sync_log.last_at` 和 `min_interval_days`。未指定间隔默认 30 天，零表示每次进入，首次无记录时抓取 |

多表来源任一表到期即调用。事件表按最早的同步时间判断。`triggered_by` 记录触发调用的表，
间隔到期时可能为空。周期判断用运行时业务日，手工指定历史范围不会自动绕过到期判断。

例如月度表的观测日期记为 10 月 1 日，期望日期为 10 月 31 日，抓取判定认作同一个月。
这个判断不会改写数据库中的日期，也不会把两个日期合并成同一个主键。

### 5.3 来源调用与预演

```python
source.fetch(start=start, end=end, table=dataset.tables[0], **params)
```

`table` 是首个目标表名，完整目标集合取自 `Dataset.tables`。来源默认参数可由本次请求覆盖。
只有声明 `accepts_dry_run` 的来源会接收执行模式，禁止通过 `--param` 覆盖 `dry_run`。
来源可以直接返回数据，或返回带有 `warnings` 的 `FetchResult`。获取阶段通过
[sources/retry.py](sources/retry.py) 区分临时错误和结构错误，仅对临时错误自动重试。

**日更预演看响应规模，独立预览看库内差异。** 日更 `--dry-run` 不建立日更写连接，因此也跳过依赖该连接的
到期判断。它会实际请求来源，非空响应由 `_dry_report()` 统计，不经过完整的 pipeline 校验和提交。
多表预演明细中的分表计数也是响应规模。预演成功不能证明正式写入一定成功。

### 5.3.1 统一差异阶段和事务归属

标准化后调用 `pipeline.select_changes()`。无规则或当前模式未启用时原样传递全部行；配置规则须保留
所有目标表（没有变化的表保留空 DataFrame），只读使用调用方连接，不建连接、不写表、不提交。独立导入
仍需显式声明许可；预览不建库，提交在同一个写事务重新比较且一起写业务、收尾 metadata。
日更仍逐表提交：启用比较的表用 `BEGIN IMMEDIATE` 保证比较和写入基于同一次事务，未启用的表照常 upsert；
前表已提交、后表失败，报告保留实际提交数。回填每批在既有事务中复用选择逻辑，仍由回填把业务与同步记录一起提交；
四个现有回填默认不增加数据库比较读。

VIX、`cn_money`、WGC 两表、手工月表和研报手工导入仅在预览/提交比较；研报日更同 SHA/出处合并和比较从
writer 移入差异阶段，文件发现、发布、校验与实际提交行数不变。其他来源使用其原有写入契约。

### 5.4 同步记录、覆盖与窗口确认

正式日更在抓取决策前将已有表的频率、市场及发布宽限从 `FREQ_HINT` 更新到 metadata，
不扫描业务行，也不在预演写库。到期判断、写后覆盖复核及健康/完整性检查统一读取
`metadata.lag_days`；抓取间隔仍由同步计划单独控制。

日更写入成功后，sync 为每张目标表更新 `sync_log.last_at`，一并提交来源说明。
此时轮末 metadata 尚未刷新，`_still_behind()` 直接检查可判断周期的实体表 `MAX(date)`，
把仍未达期的表放入 `partial`。日频、稀疏事件和缺少频率信息的首次登记不靠这一项判断完整性。

| 情形 | 明细状态 | 更新同步时间 | 本来源窗口完成 |
|---|---|---|---|
| 已覆盖或抓取间隔未到，未调用来源 | 跳过 | 否 | 是 |
| 来源返回空，计划声明 `declares_unchanged` | 无新增 | 是 | 是 |
| 来源返回空，原因未确认 | 跳过 | 否 | 否 |
| 响应非空，规范化后所有表均无候选行 | ok | 是 | 否 |
| 至少一表有规范化行，比较后可能为零，写入及同步成功 | ok | 是 | 仅当 `partial` 为空 |
| 获取、校验、数据提交或同步记录失败 | 失败 | 未成功提交的同步时间不推进 | 否 |

上表适用于正式日更。**候选行非空和实际写入零行可以同时成立**，例如已登记的研报再次被抓取。
窗口判定使用规范化后的输入而非入库差异；比较确认的零变化仍为 ok / 0 行，区别于来源声明的空响应。
轮末 metadata 刷新失败会另加一条 `<metadata>` 失败明细，已成功的业务写入和同步记录保留。

`sync.run()` 返回明细 DataFrame，端口汇总为 `UpdateReport`。

- `ok`、`failed`、`unchanged` 统计相应明细，通常每个来源一条。`skipped` 只统计未调用来源的策略跳过。
- `rows` 包含失败来源已提交的行数。查 `details` 中的 `tables`、`committed`、`partial` 和 `stage`
  可以区分获取（source）、解析与校验（parse / validate）、写入（data）、同步记录（sync）和轮末刷新（meta）。
- `success` 只要求没有失败项。`window_complete` 要求明细非空且每一项都确认完成。
  Service 根据后者推进常规 Fetch 的 `confirmed_end`。未确认的空响应可以没有报错，但仍需下次重扫。

### 5.5 回填

回填处理长历史或受调用额度约束的单表数据。计划必须声明 `backfill`，数据集接受单表标准输入。
`sync.backfill()` 向来源提供 `table`、`on_chunk`、`chunk_calls` 和回填参数。
来源可回调交付批次，也可返回整批数据。每个非空批次经 `prepare()` 校验后调用 `write_table`。

一次回调的批量由提供方控制，不能把接口调用次数直接当成事务数。回填不走日更到期判断。
**CLI 一旦指定 `--backfill` 就进入实际回填，`--dry-run` 不会将其变成预演。**

## 6. 研报原件

[sources/reports/](sources/reports/) 单独承担研报流程，不把 PDF 下载策略混入结构化数据源。

- `eastmoney.py` 提供列表分页、来源分类映射及 PDF 传输。统一候选保留来源报告身份、原始分类及映射行业；
  只使用行业研报的 `industryCode/industryName`，不混用个股行业或另一套东财代码命名空间。
- `watchlist.toml` 定义采集策略的关注分组和主题集合；`policy.py` 给出下载、待确认、跳过和原因。
  换来源只补字段和分类映射；已映射行业的取舍只改一份白名单。
- `workflow.py` 收齐清单后按来源与 ID 合并同批候选，个股排除优先，同 ID 分类或关键元数据冲突待确认。
  预演和实跑使用同一筛选；预演返回清单，正式流程只对放行项下载。
- `originals.py` 负责共用的 PDF 校验、文件发布及登记契约，不保存未下载候选，不改原件表结构。
DataHub 管理文件身份、出处和可用性。页文本、解析版本和内容分析由
[text_analysis](../text_analysis/DESIGN.md) 管理。

| 路径 | 何时处理文件 | 交给 pipeline 的数据 |
|---|---|---|
| 手工 `intake research` | raw 解析器读取并校验文件，预览只生成候选行，提交时通过 `parse_for_commit` 发布文件 | 一份原件的候选登记信息，由 `differences` 对照库内出处 |
| 日更 `sync --only report_original` | `fetch()` 按发布日期分段、分页，筛选后只下载放行项。预演零 PDF 请求，仅展示带原因的清单 | 标准登记行，逐表 writer 在事务内按哈希合并，并仅写入有变化的记录 |

网络来源按最长七天分段。每段、每栏目独立按照**原始响应**校验完整性，再按 `publishDate`、指定 `info_code` 筛选，最后跨栏目去重。`infoCode` 的日期前缀不代表发布日期；单篇补抓也必须走完整清单校验和白名单。

- `hits` 为当前查询总条数，`TotalPage = ceil(hits / 请求的 pageSize)`，`size` 为本页原始条数，`pageNo` 为回显页号。实测 2026-12-14 行业列表请求每页 50 条，`hits=68`，两页分别为 50/18 条；历史空窗口三个栏目均为 `hits=TotalPage=size=0`、`pageNo=1`。超出尾页的空响应仍可能声明正的 `hits`，不代表空窗口。
- 核对必需字段、页码、页数及期望页长，并检查栏目内 `infoCode` 唯一性。页间计数漂移或栏目内重复视作可能发生名单移动，丢弃旧页，从第一页最多重读一次；仍异常则失败。同一 ID 跨栏目重复合法，留给下游规则处理。结构、页长错误和超过分页上限直接失败；网络异常继续用既有有限重试。上游未提供冻结版本，无法证明同总量且无重复的内容没有换位。
- 不完整清单不请求 PDF，不推进 `report_original` 的 `sync_log` 或 Service 常规 Fetch 窗口；完整空窗口、完整列表无放行项，以及全为超限，都可以确认无新增。超过 30 MiB 的篇目继续独立跳过，Service 保留原有的非阻塞超限告警。
手工文件超过限制或文件头不合法时直接拒绝。

### 东方财富映射与统一筛选

1. 列表请求的 `qType=0/1/2` 分别是个股、行业、宏观／策略；行字段 `reportType=2/3/4` 与之对应。
   个股入口、个股类型或非空 `stockCode` 任一条件命中，都按个股跳过，不受标题影响。其余类型缺失或与入口冲突则待确认。
2. 行业代码使用已验证的源站对照，行业名称经全半角、大小写和空白规范化后按别名**精确**匹配。
   已知代码优先；没有已知代码时接受可识别的名称。如果已知代码与提供的名称映射不一致（含名称无法识别），则待确认。
   例如 `1036 / 半导体` 映射为 `semiconductors`，`1287 / 工业金属` 映射为 `nonferrous`，
   `1033 / 电池` 映射为 `power_equipment`，不直接等同于储能。
3. 映射成功不等于放行。行业名单及已知大类适用的标题词由 [watchlist.toml](sources/reports/watchlist.toml) 决定；
   例如「电池」大类的报告可因标题出现「储能」按专题放行。宏观／策略独立使用标题主题，并优先排除例行简报。
   无法映射或同一来源 ID 的分类冲突归为待确认，不请求 PDF；正式运行汇总主要原因，不发逐篇告警。

同步报告的 `source_stats` 及日志区分：`discovered`（日期及定向范围内去重后的候选）、`allowed`、`skipped`、`review` 和聚合后的 `review_reasons`；正式运行额外记录 `pdf_attempted`（最终完成的源执行中的下载尝试）、`pdf_downloaded`（完整取得且通过校验的篇数）、`oversized`、`files_published` 与 `files_reused`（各按不同原件哈希计），以及 `registered_changes`（实际提交的 `report_original` 变化行数）。重复下载仍可能复用磁盘原件并产生零登记变化。预演不报告实际下载或登记指标，源执行中途失败也不猜测其部分统计。

### 统一来源契约

`ReportSource` 定义所有来源共用的字段，日更和手工入口均用它形成 `origins`。保留原字段
`source`、`info_code`、`title`、`org`、`date`、`url`。扩展字段缺失表示未知：

| 字段 | 定义 |
| --- | --- |
| `authors` | 来源声明的作者集合，去重排序；东财优先结构化作者，缺失时读分析师字段 |
| `report_type` | 来源确认的文档类型；东财个股／行业／综合宏观策略分别用 stock／industry／market，不从标题推断 |
| `concept_ids` | 已核实来源分类对应的直接 Ontology 节点集合，去重排序；不保存祖先，不从关键词推断 |
| `stock_code`、`stock_name` | 仅来源明确声明的主要证券；东财个股保留六位原代码，不把零值或概念 ID 当市场代码 |
| `observed_at` | 新出处在完整实跑名单中可证明的首次观察时点，UTC；已登记旧出处无法证明时保留未知 |
| `ontology_version` | 生成当前直接概念集合时使用的图版本；没有直接节点时不填 |

`date` 仅是来源发布日，不用于回填时间或证明市场可获取时点；`observed_at` 也不证明精确发布时间。
原件登记以 SHA-256 加各出处分别判断。同一来源 ID 指向新原件时，不以已有 SHA 的观察时点证明新原件何时可用。

东财通过 [Ontology](../ontology/DESIGN.md) 公开接口一次加载图、校验配置；未知来源与错误目标 ID
分别记为空分类与配置错误。文档类型 `market` 不映射到同名概念；标准映射也不参与现行策略决定。
代码和名称落在同一采集桶、但概念不一致时，标记 `classification_status="conflict"` 并清除既有直接概念和版本；单纯缺字段不撤回历史结论。新概念必须是当前图中的直接 ID，写入自动盖章；若调用方提供了版本则核对当前版本，未变的历史分类不重新盖章。明确且已核实的文档类型纠正可以清除不再适用的分类。详见[逐键映射](REPORT_SOURCE_AUDIT.md#9c-1a采集分组到标准概念的落地清单)。

正式出处不保存供应商行业原始编码、行类型或请求栏目；原始字段仅用于发现诊断与验收。
图哈希不能还原来源字段，后续重映射需复取公开名单、使用冻结响应或经审计迁移。
旧记录仍通过现有 DataPort 方法读取，Text Analysis 暂不切换；下一批应直接消费
`report_type` 和 `concept_ids`，兼容旧 `category/industry` 并把来源提示与正文证据分开保存。

### 文件身份与出处

- 原件按 PDF 字节的 SHA-256 标识，文件名为 `<sha256>.pdf`。默认目录为业务库所在目录下的
  `data/<库文件名去掉扩展名>-pdfs/`，设置 `DATAHUB_REPORT_DIR` 后优先使用指定目录。
- `report_original` 每个哈希一行，保存相对路径、字节数、已知最早发布日期和 JSON 出处列表。
  出处以 `(source, info_code)` 区分；新非空字段可修订旧值，稀疏输入通常保留已有信息。
  明确订正文档类型时移除无新依据的旧概念及证券信息；证券代码变化时不保留没有新依据的旧证券名。
  JSON 键顺序、出处／作者／节点顺序和重复集合元素不产生差异。已登记出处的首次观察时间不被重复采集刷新；
  直接概念集合不变时沿用其存量图版本，集合变更时概念和版本一起更新。
- 两个入口共用按哈希发布文件的函数。**文件发布早于数据库提交**，SQLite 回滚无法撤销文件发布。
  发布失败时本批不登记，数据库提交失败时磁盘可能已有原件，重跑可复用。
  登记行完全相同但文件缺失时，重新导入能补回文件，数据库实写仍为零行。

## 7. 存储、读取与派生

### 7.1 core/ 的职责

| 文件 | 职责 |
|---|---|
| [conn.py](core/conn.py) | 解析实际路径、连接与事务管理。`bind_database()` 让来源内部的隐式查询继承本次库绑定。测试模式保护默认库 |
| [schema.py](core/schema.py) | 公共表结构、EAV 和原件字段定义，维护已有库结构 |
| [metadata_maintenance.py](core/metadata_maintenance.py) | `sync_period_metadata()` 对齐周期配置，`ensure_metadata()` 补登记，`refresh_metadata()` 更新覆盖起止和行数，原件按发布日期单独统计 |
| [write.py](core/write.py) | 建表、补列、按业务键写入、通用差异比较及原件登记。日更抓取前的 `ensure_tables()` 使用空闲连接独立初始化 |
| [read.py](core/read.py) | 表类型识别、长表和静态表字段定义、按条件读取、长表透视及原件文件校验 |

`tables()` 从 metadata 取得登记表名。它与注册表中的计划清单、SQLite 中所有实体表的集合各有用途。
空库初次登记时，表结构决定 `kind`，频率、市场和滞后取自对应提示或默认值。新增月频等低频表时，
要验证新库首次登记得到的 `freq`、`market`、`lag_days`，不能只在已经配好 metadata 的库上检查。

`DATAHUB_TEST=1` 时，`connect()` 按解析后的实际路径识别默认库，即使显式传入默认库路径也只读。
其他指定库仍可写。文件系统不受 SQLite 只读模式保护，测试原件发布时应同时隔离数据库路径和原件目录。

### 7.2 按数据形状选择读法

| 类型 | 存储与更新 | 读取方式 |
|---|---|---|
| single | 每个日期一行 `date, value`，日期也可代表月、季度等观测期 | `read()` 返回单序列，`series_map()` 用表名作键 |
| multi | 一个日期多个字段。仅更新响应包含的列，保留未返回的列 | 读整表或指定 `column`，序列键为 `表名:列名` |
| long | 每个 `(code, date)` 一行，如股票日线 | `read()` 可按 `codes` 筛选。`series_map()` 优先取 close，否则取首个声明字段，键为 `表名:代码` |
| static | 每个代码一行，如公司信息 | `read()` 按代码取，`series_map()` 跳过并告警 |
| eav | 按实体、报告期和指标等复合键保存，财务指标保留文本精度 | 普通 `read()` 拒绝，`series_map()` 跳过并告警，完整性检查有单独口径 |
| document | 每份 PDF 一行 | `read("report_original")` 可按 `sha256` 或发布日期筛选，文件内容走原件端口 |

`read_many()` 只收集非空的单序列，按日期外连接。`series_map()` 允许混合原始时序和派生名，
原始长表的键集合随查询区间变化。单值和宽表忽略 `codes` 并告警。时间序列默认保留原频率，
按日期过滤时包含两端。消费层的面板对齐、可见日处理和缓存分别由 adapter 与 Service 负责。

### 7.3 derive.py 的日期口径

`DERIVED` 登记计算函数、依赖表、周期、结果列及形状。派生值按请求计算，不需要为每个指标建立同步计划。
常规派生结果由 `series_map()` 展开成 `指标名:列名`，长表形状按代码展开。

- **市值截面** `market_cap` 要求 `end`，`start` 省略或与其相同。用截止日内最近有效收盘价乘以实际取价日可用的股本，
  单位元。停牌股票的取价日可能早于请求日，股本也要匹配到取价日。缺股本时保留缺失值，索引标记请求日。
- **年度股息率** `dividend_yield` 的加权值为现金分红合计除以对应市值合计，未分红股票照计市值。
  中位数和计数只看分红股。两个比率以百分数表示。`start/end` 筛选结果年份，默认年度计算允许首条股本兜底。
- **历史截止** 直接调用 `derive.dividend_yield(asof=...)` 才会同时约束价格、分红、送转和股本，
  并返回部分年度标记及股本覆盖计数。普通 `series_map()` 的 `end` 不会自动转成这个参数。
  源记录只有有效日期时，无法据此重建当时尚未公告或后来被修订的值。

## 8. 覆盖与完整性检查

### 自动抓取前的只读查漏

`DataPort.source_coverage` 按同步计划显式声明的 `Source.periodic` requires explicit caller bounds; the Service defaults to three calendar months.
窗口起始不受库中第一行或上次成功抓取时间影响。日频以严格交易日历、本地收盘及
发布滞后为界，周/月/季/年只查窗口内完整、已应发布的整个统计期；日历或数据契约
不可信时标记未知，不猜有数或无数。当前开通的来源包括 A 股三项指数、沪金与持仓、
两融、国内部分统计月表、VIX、美国 CPI 意外指数、COT 和 XAUS。

`stock_daily` 按缺行交易日补抓。当天收盘后缺整日用快照，历史缺整日走
`historical-batch`，已存在交易日不按当前证券名单假造缺口：目前缺少可靠的历史逐日
上市、退市和停牌状态。历史接口如果部分失败不确认已经补齐；已写但仍欠缺的统计期
下次重算。只有真实写入或者明示已经完整覆盖，才确认该检查范围。源内固定回看、
研报名单、当前快照、人工和按需源保留现有策略，后置完整性检查与用户确认不变。

排查数据问题时，先区分“上次什么时候抓过”“库里最新记录是哪天”和“最终面板用到了哪天”。
它们分别来自 `sync_log`、业务表及 metadata、实际组装后的面板。

| 入口 | 检查对象 | 结果怎么读 |
|---|---|---|
| [coverage.py](check/coverage.py) 的 `data_health()` | 按表结合注册计划、频率、宽限和覆盖日期 | `category` 说明维护方式，`level` 为 ok、watch 或 alarm，另有期望日、实际日和提示 |
| `freshness()` | 支持的周期表及其期望日期 | 返回 `stale` 和 `overdue` 等字段，适合指定表的覆盖查询，未返回某表不能视为健康 |
| [integrity.py](check/integrity.py) 的 `run()` | 实体数据、历史缺口、交易日、EAV 覆盖和原件可用性 | `DataPort.check()` 返回问题清单。最新日期达标的表仍可能有中间缺口 |
| [acknowledgements.py](check/acknowledgements.py) | 已核实、允许保留的缺口 | `ack()` 写入 `missing`，`DataPort.missing()` 查询确认记录。确认不会向业务表补数据 |
| [service.panel_health](../service/panel_health.py) | 消费层实际得到的面板末日 | 独立验证面板鲜度，包含对齐和派生后的影响 |

### 健康判定

`data_health()` 同时遍历 metadata、已开放导入的表和同步计划涉及的表，因此能发现已配置却没有登记的金融表。
研报仅在已有 metadata 时返回文档覆盖信息。

启用来源归 `auto`，手工维护归 `manual`，有未启用来源的表可归 `on_demand`。
冻结、静态、EAV、未识别及文档表有各自分类。对需要日期覆盖的表，缺登记或无数据需要单独处理，
不能简单地把空日期替换成今天。

- `stale` 表示落后于期望，`overdue` 表示已超过宽限。落后但仍在宽限内通常显示 `watch`。
- 日频按最近已收盘交易日计算落后交易日数，允许天数为 `ceil(lag_days × 5 / 7) + 2`。
  周频按落后自然日数与 `lag_days + 7` 比较。月、季、年频在落后且超过期末加宽限日后告警。
- 手工月度表允许用月初标签表示整月覆盖，展示仍保留原日期。普通 SPARSE 表按最大允许年龄判断。
- `report_original` 展示已知最新发布日期，空发布日不计缺口。文件丢失、路径异常或哈希不符由完整性检查发现。

同步到期与健康检查回答不同问题。日频表即使健康也可以再次抓取，已在发布宽限内的表也可能尚未覆盖最新一期。
告警级别、阻塞与静音由 Service 根据执行报告和健康结果决定。

## 9. 来源、解析器与 Web

| 位置 | 职责 |
|---|---|
| [sources/feeds/](sources/feeds/) | 自动获取结构化记录，例如 API、网页 JSON 或公开 CSV；按提供方组织获取函数、数据集声明和计划 |
| [sources/reports/](sources/reports/) | 发现研报、映射来源字段、应用通用白名单、下载和登记 PDF 原件 |
| [sources/manual/](sources/manual/) | 手工月表和 WGC 数据集的校验、差异、写入规则与导入选项 |
| [sources/base.py](sources/base.py)、[guard.py](sources/guard.py) | 共用日期和数据清洗、历史回看，以及部分行情写入前的交易日守卫 |
| [parsers/](parsers/) | 读取 WGC 工作簿、处理表头和国家篮子映射，输出交由数据集校验 |
| [web/routes.py](web/routes.py) | 展示 metadata 和注册能力，适配上传、差异预览与单行补录 |

### 新增数据时从哪里改

1. 先确定业务键、单位、日期含义和目标表。已有形状尽量复用 core 的读写能力，新表检查空库登记及频率提示。
2. 在对应提供方声明 `Dataset`，给出输入、整批校验和写入规则。只需独立导入时可不声明来源。
   开放文件导入还需声明差异规则、`IntakeOptions` 及相应收尾逻辑。原始格式补充 `Parser`。
3. 需要自动获取时增加 `Source` 和 `SyncPlan`，注册提供方及执行顺序。确定空响应是否真的能确认无新增，
   明确请求范围、回看范围、来源交付范围和多表失败后的重跑行为。
4. 从正式入口验证首次写入、重复输入、历史修订、空响应和故障回滚。多表来源分别验证末表校验失败与后表提交失败。
   最后核对 metadata、`sync_log`、端口读取及健康分类，避免只验证来源能返回数据。

## 东方财富全市场一致预期

结构化接口 `RPT_WEB_RESPREDICT` 在 `sources/feeds/eastmoney.py`，不经过研报流程、CSV 或外部 SQLite。
它是来源当前覆盖的全量快照，不代表全交易所标的。每次按证券代码升序抓完，再共同核对成功标志、分页一致性、预期
每页行数、唯一且严格递增的六位代码和交易所、必需字段及数值格式。任何页失败都不产出可写快照；网络瞬时异常仅由
已有来源重试器整轮有限重试。不用最近研报去近似覆盖全集。平台未提供稳定分页版本或原始披露时点；即使数量与排序都符合，
同规模的跨页变更仍可能不被发现，观察时点记在整轮完成时。

`stock_consensus` 为长表，主键 `(code,date)`。代码保留前导零，市场另存。业务字段有公司名、行业、机构和各评级档数量、
源字段 RATING_LONG_NUM（保留原值，口径待核实）、四组年度／A（实际）或 E（预测）／EPS、目标价区间和覆盖状态。EPS 和目标价以 SQLite REAL 保留源数值，
不作展示四舍五入；评级计数为可空 INTEGER，缺失不改成零，EPS 可为负。评级各档和不强制等于机构数。
`date` 是实际观察的上海自然日，`observed_at` 为带时区时刻。同日不同有效值覆盖为最后存入的观察结果；
跨日仅在业务字段变化时追加，业务字段相同不刷新行上的原始观察时间。没有盘中历史回放，不把日终快照用于早于该观察的交易决策。
当前只写已见的有效覆盖（`is_active=1`），暂不自动判定退出；单次遗漏保留原记录并输出诊断，较历史覆盖量骤降超过四分之一
则拒绝整批写入。恢复后如值相同沿用原状态，如有变化追加。全量查询每轮一次批量取得证券最近状态，而不是逐股读库。

`read("stock_consensus", ...)` 读变化行；`DataPort.stock_consensus_asof(day, codes=...)` 只选 `date <= day`
的每股最后一行（上海日终口径，早于样本为空）。源端没有历史切片：历史或未来 end 被拒绝，支持常规窗口以前日开始、以
实际当前日结束，只写当前可观察状态，绝不回填中间日期。该源每日到期，不配 backfill；不会部署专用 CLI。

`metadata.end_date` 是最后一次业务变化日；`SyncPlan.freshness_from_sync` 使 DataHub 运维按完整抓取和同步成功的
`sync_log.last_at`（带上海偏移）判断，业务日期不伪造。稀疏变化记录不按交易日检测缺口。完整快照且比较结果为空仍正常
完成窗口；失败时不推进同步。DataHub 对新鲜度给出宽限 1 个自然日，Service 不加专用判断。


### 日期缺口与发布宽限

月、季和年频的新鲜度按所属期比较，保留源日期用于展示。周频完整性只检查已经结束的自然周；美国日频按纽约当地交易日与收盘时间判定。完整性报告保留原始缺口，同时提供 actionable_missing：在已有数据区间内的缺口，或超过来源宽限仍未覆盖的尾部缺口。

黄金 COT 继续仅保存已结束的周（日戳为周日，下一周即可抓取）；原来每周一条的值不变，改为半周发布后每周选最后一条有效观测，不用未结束周替换。美国 CPI 意外指数使用固定的长历史再按请求窗口裁剪输出，消除日更窗口太短导致同比数据不足、无法拟合的问题。


### Explicit ETF observations
The SSE adapter takes the requested date interval or supplied exact periods. The
same-day per-ETF release cutoff is unverified, so automatic coverage uses a conservative next-calendar-day lag. Manual explicit dates remain available.
The old eight-week optimization is retired; run-wide window or budget belongs to
Service. It queries actual SSE sessions, validates the dated exchange response,
and never interprets Shenzhen tickers as missing SSE holdings. Unknown historical
provider reach is not silently reported as coverage. FRED history is available by
dates; the four sequences without verified expectations are not automatically
classified as periodic repair targets in this change.
