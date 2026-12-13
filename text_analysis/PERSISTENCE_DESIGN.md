# Text Analysis 第五阶段持久化设计

状态为待评审。当前依据为结构化文件出口、旧页文本 CLI 及本地和服务器的只读盘点。

## 调用与遗留盘点

| 文件或能力 | 当前作用与调用方 | 建议与依据 |
|---|---|---|
| __init__.py | 包入口，目前无存储编排 | 保持轻量，公开接口等实现落地后登记 |
| __main__.py | parse、pending、query 装配 ReportPages，migrate 处理旧库 | 保留旧命令语义，结构化解析使用明确版本选项。核实部署后再归档旧迁移入口 |
| pages.py / pdf_text.py | CLI 调用 ReportPages 读 DataPort 原件，pypdf 产出旧版本物理页，query 检查连续页集合。跨模块测试使用解析、查询及旧库迁移 | 保留旧查询、页码和 no_text。后续把结构化写入放在本模块的存储入口，解析器仍独立 |
| images.py 已提交部分 | export_document 调用 layout 并发布 PNG、JSON、Markdown，resolve_image 校验相对路径和哈希 | 复用图像发布和内容校验。目录 JSON 仍可作为便携产物 |
| images.py 工作区追加约 100 行 | extract 从已完成旧页版本读取原件，按配置用 Poppler 裁剪，records / resolve 查 image_evidence。旧图表实验脚本使用 | 保存实验和旧证据，先盘点迁移，再把手工配置及命令归档。正式结构化解析直接生成证据 |
| pages.py 工作区差异 | query 用只读事务读取旧页和 records，按物理页附 images，依赖未提交的 images.py 尾部 | 成组处理兼容，保留快照一致性。使用实验库复验后再解除依赖 |
| chart_crops.json | 三个手工坐标，旧图片 CLI 与验收使用 | 留作固定视觉对照 |
| report_eval.py / report_eval_v2.py | 两个未跟踪实验。v2 导入 v1 的 AXES、CATEGORIES、chunks、main、normalized，替换 evaluate。验收脚本亦使用 v2.final。两者读 ReportPages 并写 report_evaluation | 保留可复跑性，未来分析阶段再迁输入契约。先保留共用依赖 |
| parsers/ | pdf 提供几何与渲染，layout 编排 RapidLayout / OCR，tables / figures 恢复结构，images 消费解析结果 | 复用并冻结版本及依赖资产，解析器继续用字节输入且不接触 SQLite |

## 现有数据库

2026-12-13 对默认位置用 mode=ro 及 query_only 检查。规模为主文件字节数。

| 库 | 本地 | linux-server |
|---|---|---|
| text_analysis/text_analysis.sqlite | 225,280 字节，report_page 0 行，report_evaluation 34 行 | 27,799,552 字节，report_page 8,679 行、561 个哈希，版本 datahub.pdf_text / 1+pypdf.6.21.1 |
| datahub/datahub.sqlite | 2,326,708,224 字节，report_original 0 行 | 2,418,176,000 字节，report_original 564 行 |

默认两个文本库均未发现 image_evidence。旧实验 DDL 用 evidence_id 作主键，并以哈希、parser_id、parser_version、页码外键引用 report_page。report_page 由对应四字段复合主键自带索引，page_count 每页重复，状态限 text / no_text。report_evaluation 使用原件、旧解析身份、模型和提示版本的复合键，outcome 作为 JSON 文本。DataHub 原件表以哈希为主键，保存路径、体积、发布日期和出处。文件可用性以公开读取端口实际核验为准，登记数只代表记录规模。

## 方案对照

| 维度 | A 页面 JSON | B 内容块独立表 |
|---|---|---|
| 整篇、单页和摘要 | 一次按页排序查询，按块序取值 | 多表或聚合查询，需要重组 |
| 单表、单图 | 单表从一页 JSON 取，单图按证据 ID 直查 | 块可以直接按类型查询，适合跨报告筛选 |
| 引用 | 版本 + 页 + 块序，单元格再加行列键，图证据单独索引 | 相同定位，可加外键约束至块 |
| 体积 | 保持结构紧凑。重复正文投影占用少量空间，可用实测决定 | 多条记录及页、类型索引占用额外空间，更新粒度更细 |
| 迁移与旧库复用 | 三张表可新增，旧查询独立保留 | 多一层迁移及约束，旧 pypdf 数据仍需兼容 |

推荐 A。解析结果一经提交即视为不可变，按页读取符合当前上下游。跨报告筛选明确出现后可添加派生索引。表头、单元格和风险保留在页面 JSON。

## 建议表结构

表名是设计草案。普通字段负责约束和导航，JSON 带格式版本，所有写连接启用 foreign_keys。

| 表 | 主键与外键 | 其他数据 |
|---|---|---|
| document_parse | (sha256, parser_id, parser_version) | config_json 和 config_sha256，保存模型文件摘要、检测/OCR/表格参数及渲染环境。page_count、state、created_at_utc、payload_sha256、stats_json、errors_json、format_version |
| document_page | 解析身份 + page_number，外键指 document_parse | width_pt、height_pt、rotation、status、native_text、reading_text、payload_json。JSON 保留 blocks、嵌套文字及坐标、候选、风险。表格存原始单元格、合并表头、单位、跨页候选 |
| document_image | evidence_id，外键指 document_page 的完整版本与物理页 | block_order、purpose、figure_type、status、crop_bbox_json、pixel_width、pixel_height、extraction_version、image_sha256、relative_path。题注以页面块序引用，表格复核用途单列 |

为证据表建立解析身份与页码索引，另建 image_sha256 索引供修复和回收。页面表主键支持顺序读取。文档计数、连续页码、引用块存在性、块序和表格嵌套完整性由写入前验证器检查。页面有效状态含 text、no_text、partial、failed。图像相对路径由文件哈希生成，禁止路径越界。PDF 原件跨库引用由 DataPort 核对。

## 版本和查询

输出文字或排序、版面模型及阈值、OCR 资产、表格和图组规则、坐标规范变化时升级 parser_version。只改索引、压缩或等价序列化可升级存储格式。影响裁剪或 PNG 的变动升级 extraction_version，若改变记录在文档中的证据同时升级解析版本。用启动装配冻结配置，拒绝相同身份对应不同 config_sha256。解析版本固定在任务开始时，查询默认优先已启用的完整结构化版本，未就绪时回退至旧完整版本，返回实际使用身份。允许调用方明确指定旧版及页码，不按版本字符串排序。旧 query 可在迁移期保持原返回结构，新公开查询返回结构化结果。

建议把单页不可用的整篇标记 partial，允许精确指定身份并显式选择诊断读取。review 表示已提交且有可定位内容需核验，仍可属于完整文档。打不开原件或无法完成校验时仅记录尝试及错误，独立于可查询的成功结果。将来的分析身份绑定完整解析身份和分析配置，证据绑定页、块或图片 ID。校验证据对应版本，避免旧摘要自动漂移。坐标使用旋转后的左上原点 pt，按现有 0.1 pt 渲染键。图片哈希可跨 PDF、页、版本复用，证据身份仍按出处独立。

## 事务及文件生命周期

1. 调用公开 DataPort 读取并验证原件。布局、OCR、渲染及所有图片哈希检查在写事务外执行。单篇结果先经过完整性校验。
2. 用临时文件和同文件系统原子发布写入配置证据根。内容寻址，同名已有文件须校验。收集清单及引用后，短 BEGIN IMMEDIATE 内二次检查身份并一次写入文档、页和证据。读端使用单一只读快照。
3. 重跑发现相同完整身份时复用。两个执行者重复解析时由主键和事务内二次核验裁决。完全相同返回已有记录，内容不同则记录确定性冲突。显式重试可以事务内把诊断用 partial 替换为完整结果。旧完整版本始终可查。
4. 文件先发布时可能留下孤儿。事务提交失败仍可重跑复用。回收仅在协调暂停发布或持有跨进程维护锁时执行，按全部引用取根并留保留期，先列清单，再删除失去所有引用的文件。共享文件不会随某版本删除而直接清理。
5. 有行无文件或哈希错时继续返回页文本，并显式标出证据故障。按同一原件和冻结引擎补渲染，期望哈希相同才原子替换。哈希不同则保留旧记录并按新渲染/解析版本执行。图片修复不得静默重定向旧引用。

## 增量、旧数据及实施顺序

使用 list_report_originals 和 read_report_file，按已登记且可用的哈希减去目标完整版本得到待解析集合。单篇和限量批次共用执行，坏文件按哈希报告且继续。固定排序，失败延迟重试或移到独立失败队列后再应用 limit。支持精确重跑、升级形成新版本、对照清单校验并修复损坏文件。暂由模块 CLI 装配。

旧 pypdf 页表保持原位及原查询，三张新表并存，旧文本无须复制为 JSON。旧图片索引若有真实消费，先导出索引和文件并校验，旧 ID 继续由旧接口解释。正式切换前使用 SQLite backup API 生成一致库副本，协调图片发布和回收，把相对路径根目录及哈希清单同步快照。恢复先核对库完整性和路径，再复验旧查询、结构化查询与抽样图证据。分别在本地和服务器副本演练。

1. 新增结构化 schema 和只读查询，使用样本 JSON 验证字段、顺序、表格和引用往返。
2. 接通单篇解析、原子登记及修复，覆盖分页失败、图片丢失、COMMIT 故障、并发和孤儿回收演练。
3. 接通 CLI 和增量选择，复跑固定样本及坏文件、重试、新旧版本并存。验证旧 8,679 页查询，演练备份与回滚。
4. 按调用证据整理手工裁剪和评测实验。确认消费方后独立切换默认读取和部署。

待确认的主要决定为是否采用方案 A 且原样保留旧页库、是否允许精确查询 partial 诊断产物、默认版本切换时机以及图片保留期与备份根。建议首次上线保留旧查询契约，显式启用结构化版本后再切换默认读取。
