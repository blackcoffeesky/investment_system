# Text Analysis 设计

## 职责与数据流

DataHub 负责原件发现、登记和校验。CLI 注入公开 DataPort 和独立的 Text Analysis 库路径。ReportIngestion 负责选取、单篇执行与重试。解析器只消费 PDF 字节及冻结配置，SQLite 写入集中在 DocumentStore。内容分析可以按完整解析身份引用页、块和图片证据。

```text
CLI → ReportIngestion → DataPort 原件列表与字节
                     → parsers.engine → PDF / 版面 / OCR / 表格 / 图表
                     → DocumentStore → SQLite 文档、页、证据与 BLOB
查询端 → DocumentStore → 精确版本、物理页、块、证据和图片字节
```

| 文件 | 契约 |
| --- | --- |
| __main__.py | 参数、运行时装配、调用和输出 |
| ingestion.py | 增量清单、失败重试、单篇运行结果 |
| parsers/engine.py | 正式解析身份、依赖及模型核验、一次打开 PDF 并生成内存结果 |
| parsers/pdf.py、layout.py、ocr.py | 原生坐标和渲染、版面与顺序、OCR 区域和冲突 |
| parsers/tables.py、figures.py | 金融表格与质量风险、图表区域及题注 |
| images.py | 区域渲染、证据身份、显式文件导出 |
| document_store.py | 统一存储、事务及查询 |
| pages.py、pdf_text.py | 旧 pypdf 数据及命令兼容 |

公开原件端口提供 list_report_originals 和 read_report_file。登记行的 relative_path 可为空，表示目前没有可读文件。读原件由 DataPort 验证实际哈希，engine 再确认它与目标身份一致。金融面板 adapter 的字段对齐契约与原件读取独立。

## 解析身份、坐标和阅读顺序

正式身份为原件 SHA-256、text_analysis.layout、版本 1。依赖、ONNX 文件哈希和关键参数纳入配置哈希。同一版本在同库须使用相同配置。规则、权重或参数改变解析产物时升级 parser_version；序列化变更升级 format_version；渲染规则变化升级 extraction_version，证据随之改变时也升级解析版本。开发版布局与显式文件导出可使用独立身份。

页码始于 1。几何以 PDF 应用自身旋转后的显示页为准，单位 pt，左上原点，x 向右、y 向下。模型像素框按渲染实际尺寸转换。渲染长边 1200 像素供检测。原生文字在 OCR 前保留，阅读正文由 layout.reading_text 从块序投影。OCR 在稀疏页或异常区域运行；与原生文字相同的候选消重，冲突保留 alternatives 供复核。数字 OCR 默认待核。布局按原生文字、版面框和栏间留白组织，侧栏、页眉和页脚保留独立类型。

## 表格和图像证据

表格保留物理区域、原始格、坐标、表头层级及单位候选。跨页关联只保存候选，不自动把两页并成一表。缺表头用临时列名展示且保留首行数据。表格质量与单元格质量分别记录，evidence_status 综合页、表头、文字来源和单位决定数字能否直接作为证据。review 表中的 ok 格仍需核对归属。ok 表示没有识别到已知解析风险。

图表发现融合版面、原生位图和矢量区域，再做图组拆分和去重。共享轴、图例或不足以拆分的图保留整组。题注和来源引用同页块序。网格失败截图使用 table_review。显式渲染按 3 px/pt 直接读取原页，不用 OCR 重画。evidence_id 绑定原件、解析版本、物理页、量化至 0.1 pt 的裁剪框及渲染版本。image_sha256 是 PNG 字节哈希，可跨版本和位置共享。显式导出使用相对路径；正式查询用证据 ID。

## SQLite 与事务

| 表 | 内容 |
| --- | --- |
| document_parse | 复合身份、格式版本、配置及语义负载摘要、页数、状态与错误 |
| document_page | 物理页、几何、原生文字、阅读投影和含块序、表格、OCR 候选的 JSON |
| document_image | 证据、页与块位置、用途、裁剪框、渲染版本及 PNG 哈希 |
| image_content | 按实际字节哈希去重的 PNG BLOB |
| document_failure | 当前版本仍未解决的失败、最近尝试与次数 |

原件读取、OCR 和 PNG 渲染在写事务外完成。BEGIN IMMEDIATE 内检查配置和身份，再原子写入文档、页、证据和 BLOB。重复任务只接受相同结果。完整版本不可被失败或 partial 覆盖；同配置 partial 可由完整文档替代。回滚后原状态可查。共享 BLOB 在替换 partial 时继续保留。内容摘要覆盖语义结果，排除运行耗时与导出位置。

完整提交在同一事务清除同身份的失败记录。失败登记在同一写事务检查完整状态，晚到失败不会污染已完成结果。只读 failures 排除既有残留，不写库。查询明确指定目标版本；partial 需显式诊断，review 可存在于完整结果中。普通查询不读取 BLOB，单图字节查询校验 SHA-256。

## 增量、兼容和消费

pending 和 batch 从登记清单扣除目标配置下已完整身份，未失败项优先，再按最近尝试时间从早到晚选取。retry 只选择当前版本未解决项，沿用同一单篇路径；单篇错误不阻止其他报告。失败结果不计完成。

旧 parse、pending、query、migrate 保持 pypdf 语义，因此正式命令暂用 structured 命名空间。纯文本副本迁移以格式版本 0 表达缺失几何和结构，无需构造空白块。生产副本全量核对、切换旧命令及消费者、验证可恢复以后，再安排旧表及命令退役。手工裁剪及历史评测已经归档。

未来内容分析按原件及明确解析版本读取完整页面，对证据保留物理页和块序。表格采用分层风险取证，图片用证据 ID 单独读取；解析、推理和模型结果持久化各有独立版本。

## AI 分析与静态阅读

analysis.inputs 读取明确解析身份与内容哈希，构造全篇稳定的正文、表格行和图片编号。分块和汇总请求分别限制实际可用引用。校验后的结果保存真实文档、物理页、块序及行列或图像证据标识。数字由原始证据回填，未知单位保持缺失，视觉或风险数字保留复核。analysis.evaluate 负责 DeepSeek JSON 请求、一次有界修复及程序评分。

analysis.store 在同一文本库以 report_analysis 按配置与运行 ID 留档，包含解析内容哈希、提示词、调用记录及结果 JSON。旧 report_evaluation 保持独立。analysis.site 从已提交结果解析证据和 BLOB，输出转义的 HTML 与相对路径资产。静态页面生成只读分析和解析产物。
