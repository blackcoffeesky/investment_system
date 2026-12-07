# DataHub 设计

## 1. 模块职责与整体流程

DataHub 编排金融表同步和独立导入，通过业务读端口提供查询和健康检查。研报通过统一导入入口写入显式绑定的文档库。

```text
计划任务 / CLI → sync ─┐
手工文件 / Web → intake ├─ registration → pipeline → core writer → 金融表 SQLite
                        ┘                                     ├→ core/read → DataPort
                                                              └→ check → 运维健康
本地 PDF / 显式来源获取 → intake → 研报 Dataset / PDF Parser → pipeline → core/write → SQLite → core/read → DataPort
```

## 2. 根目录核心文件

### registration.py

| 对象 | 定义与校验 |
|---|---|
| `Dataset` | `targets` 和 `tables` 限定目标库与表，`inputs` 声明可处理的 raw 或 standard 输入。校验回调返回规范化数据。独立导入另需 `differences` 和写入契约。 |
| `Parser` | 声明解析器 ID、原始格式和目标数据集。注册表按数据集和格式匹配，歧义时需要显式 ID。解析结果继续交给同一数据集校验。 |
| `Source` | 声明获取函数、参数、目标数据集和输出形态。原始输出需要关联解析器。 |
| `SyncPlan` | 通过 `source_id` 关联来源，定义启用、冻结、节流、空结果语义和回填能力。注册表统一维护生产执行顺序。 |

`Dataset.inputs` 中包含 `standard` 表示数据集可处理标准输入。文件 CLI 和 Web 另查可选的
`Dataset.intake` 来决定开放的输入和别名，`submit()` 则按指定的数据集契约处理调用方提交的数据。
四张手工表在零 `Source` 时可独立导入，VIX 可同时开放导入并参加自动同步。
覆盖检查和 Web 查询注册结果时无需加载同步执行器。

普通来源统一调用 `Source.fetch(start=start, end=end, table=Dataset.tables[0], **params)`。
`table` 是首个目标表名，完整目标集合以 `Dataset.tables` 为准。日期参数是请求范围。
使用哪个日期字段、边界是否包含以及抓取后是否再裁剪，由来源和数据集契约分别规定。
提供方专用参数放在 `Source.params`。回填单独调用 `SyncPlan.backfill`，传入
`table`、`on_chunk`、`chunk_calls` 和回填参数。

### pipeline.py、intake.py、sync.py 与 port.py

```text
独立导入  CLI / Web / DataPort → submit_file()，内存输入与单行补录 → submit()
日常同步  sync CLI / DataPort.run_update() → sync.run() → 选源 / 到期判断 / 获取
                                     ↓
                     pipeline.execute() → prepare()
                       raw → Parser.parse ─┐
            standard → CSV 解码或内存数据 ─┤
                                          ↓
                          Dataset.validate → 按目标表分组
                                          ↓
                  独立比较差异 / 日更按截止日裁剪 → 写入
```

`submit_file()` 解析开放的数据集别名并适配文件，`submit()` 核对目标库和输入。
CLI、Web 和 DataPort 分别展示或转接执行结果。同步通过 `--only` 按表选源，多表来源只调用一次。
到期判断读取 metadata 的覆盖日期，周期比较以观测期为单位，事件节流读取 `sync_log`。
`--force` 跳过到期判断，`--dry-run` 获取响应并报告规模，独立导入预览则返回库内差异。

`prepare()` 校验整个响应及目标表集合，单表可返回 DataFrame，多表返回按表索引的映射。
校验先于第一笔写入，因此末表结构错误时首表也不会提交。日更随后按 `daily_cutoff` 处理日期，
自然日数据保留 `date <= end`，早于请求开始日的历史缺口仍可写入。
公司静态字段和财务报告期服从来源范围。回填复用 `prepare()`，批次范围由来源确定。

### 写入回调与事务所有权

| 回调 | 输入与返回值 | 调用入口与现有数据集 | 提交者 |
|---|---|---|---|
| `Dataset.write` | SQLite 连接、按表分组的差异行 → 表名与写入行数的映射。回调内更新必要的 metadata。 | WGC 两表和手工月表的独立提交。 | pipeline 整批提交。 |
| `Dataset.write_table` | SQLite 连接、表名、该表的待写 DataFrame → 写入行数。 | 日更与回填。VIX、`cn_money` 的独立提交也复用它。 | pipeline 日更逐表提交、独立导入整批提交。回填由 `sync.backfill()` 按批提交。 |
| `Dataset.finish_intake` | 同一 SQLite 连接、已写入的目标表名元组 → 无返回值。 | 采用逐表 writer 的独立提交，在有差异写入时收尾 metadata。当前为 VIX、`cn_money`。 | pipeline 在该回调成功后整批提交。 |

回调和底层 writer 参与调用方的事务，均不自行提交或关闭连接。**逐表调用 writer 和逐表提交是两个决定。**
例如 WGC 工作簿经解析与校验后，独立提交由批写回调同时更新持仓和 metadata，提交失败则两者一起回滚。
`cn_money` 独立提交可以逐表调用 writer，最后调用 `finish_intake` 并提交整个批次。
`cn_money` 日更由 pipeline 在每张表后提交，后表失败时已成功的前表仍可见。

### 事务、结果与失败语义

| 模式 | 候选数据与事务 | metadata、同步记录和失败后可见的数据 |
|---|---|---|
| 独立预览 | 比较已校验的输入与目标库，返回逐表 `changes`。路径目标按只读打开，库不存在时以空库比较。 | 无业务写入，`committed` 为空。 |
| 独立提交 | `BEGIN IMMEDIATE` 取得写锁后重算差异。全部差异、writer 和 metadata 收尾在同一次事务中。 | 显式 `commit()` 成功后才记 `committed`。失败回滚整批，`sync_log` 与整轮 fetch 状态保持原值。重复输入无差异时写入零行。 |
| 日更 | 对已校验并按规则裁剪的响应执行 upsert，每张表单独提交。`changes` 表示送给 writer 的候选行。 | 后表失败时前表仍可见，错误携带已提交行数。全部表成功后由同步入口另行提交 `sync_log` 与来源说明，metadata 在轮末独立刷新。同步或元数据失败保留已经提交的业务表。 |
| 回填 | 每批校验后，业务数据与 `sync_log` 在同一笔事务提交，成功后计入批次和行数。 | metadata 独立刷新。失败批次回滚，早先批次与其同步时间保留。重跑按来源范围抓取并按业务键 upsert。 |

借用连接前要求它处于空闲状态，已有事务由调用方继续管理。执行结束后借用连接仍由调用方持有，
pipeline 自己打开的连接会关闭。预览借用连接时只调用差异查询。

独立导入的 `Execution.data` 是规范化结果，`changes` 是候选差异，`committed` 只统计提交成功的表。
日更报告的 `partial` 由同步入口根据业务表实际日期判断覆盖，表示仍落后的目标表。
失败阶段和已提交行数分开报告，覆盖不足也可能出现在成功响应中。

- **重复的非空响应**仍按日更规则执行 upsert，行数按 writer 的执行结果计，成功后推进同步记录。
- **来源直接返回空**时，仅在计划明确约定空响应确认无新增时推进同步记录，普通空响应留待下次重试。
- **非空响应截窗后零行**仍按日更事务执行，若成功则记录零行并推进同步。这里的覆盖结果仍由实体表检查决定。

### 研报导入与查询

注册表从 `sources/crawlers/eastmoney.py` 装配研报数据集、PDF 解析适配与东方财富来源。本地导入能力由同一数据集的 `IntakeOptions` 声明，通用逐页提取由 `parsers/pdf_text.py` 提供。研报使用通用业务库绑定，调用方可以用 Registry 指向临时副本。
`intake` 传入文件或字节及可选出处。解析在事务外完成，校验后分为原件、出处、解析版本和页面四张关系表。
预览读取候选差异，提交在同一个 `BEGIN IMMEDIATE` 内重算差异并按外键顺序批写。
研报使用数据集批写回调，提交由 pipeline 负责。失败回滚该次导入的全部变更。

解析失败标记为 `parse`，错误保留 `open_failed` 或 `partial` 及失败页信息。数据库写入和提交失败标记为 `write`。
查询经 `DataPort.query_report()` 使用绑定库。存储层使用专用 SQL，按 SHA-256 找原件，按原件、来源和报告标识关联出处，
按原件、解析器 ID 和版本匹配不可变的解析结果，再按物理页码查询。
已有版本可以添加或修订出处，完全重复的请求提交零行，`no_text` 页随完整版本持久化。

东方财富是追加在 31 条金融计划之后的逐件提交计划。按任一研报表点名均选中同一来源，
例如 `python -m datahub.sync --only report_original`。
来源按发布日期的闭区间分页，在个股、行业和策略三类中以报告 ID 去重，再逐份下载。
计划的 `commit_policy` 为 `items` 时，发现结果是带报告 ID 和延迟获取函数的 `SyncItem` 列表。
PDF 解析结果没有按金融日期裁剪。每篇通过 pipeline 原子提交四表，单篇失败收录报告 ID
及阶段，其他篇继续处理。完整空窗口确认无新增。分页达到上限时整窗报失败
并保留进度，可用 `--param max_pages=...` 提高单类上限。

自动窗口进度存在 `report_sync.window_start`。首次用当天登记起点，之后从最后一次完整窗口的截止日重扫。
任何发现、下载、解析或写入失败都会保留窗口起点。指定起止日期或用 `--param info_code=...`
补抓时沿用同一来源和事务，保留自动窗口进度。研报不写金融 `sync_log`。
研报表和窗口进度均排除在金融 metadata、健康扫描和 `/data` 金融表清单之外。

## 3. 子目录实现

### core/

`conn.py` 管理 SQLite 连接、事务和测试默认库只读保护。同步入口按 Registry 绑定业务库，来源内部的隐式读连接继承该绑定。`read.py` 和 `schema.py` 提供读取与结构契约。
`write.py` 的底层 writer 参与调用方事务。单值和宽表按日期写入，宽表只更新本次出现的列。
长表按 `(code, date)`，公司静态表按代码，财务 EAV 按报告期与复合键写入并保留指标文本。
金融表 metadata 由对应维护入口更新。DataPort 提供原频率读取和派生查询，面板可见日对齐由 adapter 装配。
派生字段与参数以 `derive.DERIVED` 为准。

`schema.py` 定义研报四表，`write.py` 按依赖顺序批写，`read.py` 提供只读快照查询。研报数据集声明维护差异规则。原件文件仍由语料目录持有，数据库登记身份与文本产物。

| 表 | 业务键与含义 |
|---|---|
| `report_original` | PDF 字节的 SHA-256。文件路径和文件名不参与身份。 |
| `report_source` | `(sha256, source, info_code)`。保留来源标识、标题、机构、发布日期和来源 URL。多个渠道各有记录。 |
| `report_parse` | `(sha256, parser_id, parser_version)`。登记完整解析的页数。不同解析版本并存。 |
| `report_page` | 解析结果键加物理页码。保存逐页文本和状态，包括 `no_text`。 |

解析在事务外完成。原件、出处、解析结果及所有页面由同一 SQLite 事务写入，失败时整笔回滚。
同一解析版本已存在时只维护出处，页面不重复写。查询用只读快照按 SHA-256 返回出处和版本，
可按解析器、版本及物理页码过滤，版本和页面分别按键排序。指定版本或页码没有匹配时列表为空。
失败重跑可以继续使用同一原件，已有成功版本仍可查询。

### sources/

`sources/api/` 按提供方声明数据集、获取函数和同步计划。`sources/manual/` 声明仅手工维护的数据集及开放选项。
新增来源在提供方模块定义并交由注册表装配。限流重试与共用清洗工具位于来源目录。

### parsers/

WGC 解析器将原始工作簿转成业务数据。新增原始格式时在这里实现内容解析，金融输入由注册表映射到数据集。
`pdf_text.py` 接收文件路径或 PDF 字节，输出 SHA-256、物理页数、解析器 ID 与版本及逐页结果。
页码从 1 起，保留原件顺序和提取文本换行。`no_text` 表示本页未提取到文本；页面异常记
`failed` 并保留错误，后续页继续提取，整份标为 `partial`。无法打开则标为 `open_failed`，
文件字节不可读时哈希为空。

### check/

`data_health()` 根据频率、发布宽限、覆盖日期、冻结和手工补录能力判定健康。
完整性扫描单独处理历史缺口、非交易日和 EAV 等结构检查。实际面板鲜度由 `service.panel_health` 核对。

### web/

数据页从注册表读取同步与导入能力，上传和单行补录进入 `intake`，运维动作通过 DataPort 进入同步。
Web 负责输入适配和显示执行结果，校验和事务由下层控制。

## 4. 文档维护

行为变化更新本设计对应章节，常用命令维护在 README。一次性迁移、实测结果和兼容细节进任务归档。
新增阶段性验证目录时附短 README，写明用途、复跑方式和归档时机；持续使用的工具归入实际职责模块。
阶段收尾核对文件职责、入口与文档目录。
