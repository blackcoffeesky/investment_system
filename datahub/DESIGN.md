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

同步请求使用 Asia/Shanghai 业务日期。省略两端取当天，只给一端取当日，两端闭区间。
Service Fetch 持有常规窗口，DataHub 校验并执行。源级未确认空、失败或覆盖不足使窗口未完成。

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
本地与网络导入共用原件存储。默认目录为库旁的 `data/<库名>-pdfs/`，可通过
`DATAHUB_REPORT_DIR` 配置。预览从输入读取并计算差异，不创建数据库或原件目录。
提交校验 PDF 文件头和 30 MiB 上限，在原件目录以临时文件发布 `<sha256>.pdf`，随后由
pipeline 登记原件。数据库提交失败可重用已经发布的文件。已存在的文件会校验大小和哈希。

解析在原件登记之后、页写事务之外进行。整个解析版本一次提交。解析、写入或提交失败时
保留已登记原件与此前完整版本，报告记录已提交行数。可用已发布 PDF 重新走本地导入。

东方财富追加在原有 31 项金融计划之后。正式抓取入口为
`python -m datahub.sync --only report_original`。来源按发布日期闭区间分页，
跨个股、行业和策略按报告 ID 去重。完整下载的批次走标准输入、单表 writer 和一次数据库提交；
分页或下载失败不登记该批。指定报告 ID 未命中时返回失败和搜索范围。

自动采集每段最多 7 天，从 `sync_log.pending_from` 或上次 `scanned_through` 的闭区间边界重扫。
`last_at` 记录最近成功执行时间，完整窗口的业务提交或确认空窗后才推进 `scanned_through`。
原件提交和游标推进分属两个事务，游标写失败后重跑会复用已发布 PDF，原件差异为零。
显式历史段和按报告 ID 补抓保留游标。显式段超过 7 天须分段。

抓取不解析页面。使用 `datahub.intake research --load --parse-pending LIMIT` 选择缺当前解析版本的已登记 PDF。
指定 `--parse-hash SHA256` 可复跑，缺文件或哈希不符单独报错。手工导入可顺序完成两步。

两张业务表以 SPARSE 登记在 metadata、tables() 和 /data。页表日期覆盖来自关联原件。
覆盖报告分别列出最新发布日期与采集窗口起点，空发布日不作为缺口。
完整性检查报告原件待补、未解析、文件损坏和不完整版本。旧表在副本迁移后退役。

## 3. 子目录实现

### core/

`conn.py` 管理 SQLite 连接、事务和测试默认库只读保护。同步入口按 Registry 绑定业务库，来源内部的隐式读连接继承该绑定。`read.py` 和 `schema.py` 提供读取与结构契约。
`write.py` 的底层 writer 参与调用方事务。单值和宽表按日期写入，宽表只更新本次出现的列。
长表按 `(code, date)`，公司静态表按代码，财务 EAV 按报告期与复合键写入并保留指标文本。
金融表 metadata 由对应维护入口更新。DataPort 提供原频率读取和派生查询，面板可见日对齐由 adapter 装配。
派生字段与参数以 `derive.DERIVED` 为准。

| 表 | 业务键与含义 |
|---|---|
| `report_original` | 一份 PDF 一行，以内容 SHA-256 为键。保存相对路径、字节数、已知最早发布日期，以及 JSON 出处列表。事务内按来源及 `info_code` 合并，保留其他出处。空字段保留该出处已有值。 |
| `report_page` | 一页一行，键为 `(sha256, parser_id, parser_version, page_number)`。保存文本、提取状态和版本总页数。完整物理页集合与 `no_text` 页一起提交。 |

`DataPort.query_report()` 从同一只读快照组装兼容旧格式的出处、解析版本和页面。
`DataPort.report_original_status()` 单独检查 PDF 文件，区分待补、存在、缺文件和哈希不符。
`migrate_research` 以只读连接备份源库，再在副本事务内转换旧出处和页版本、核对记录并清理旧表。
旧 `report_sync.window_start` 作为含边界日的重扫起点迁入 `sync_log.pending_from`，
只有成功采集后才有 `scanned_through`。较新的已知进度保留。普通读写只使用新结构。
从语料按 SHA-256 找回原件，无法找到的以空路径和空大小保存，原有文本继续可查询。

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

金融来源的观察日期回看由各自负责。FRED 日频和行情类源默认回看 14 天，CFTC 回看 28 天，月频宏观、交易所月统计和 CPI surprise 回看 120 天。CPI surprise 另保留模型所需 800 天输入。
上述长历史源在实体表尚无数据时从各自冷启动日期获取。ETF 份额沿用 8 周缺口范围，股本事件按标的已有日期续抓并为新标的保留历史起点。公司、财报、复权和股票日线沿用各自快照、缺口或回填入口。
