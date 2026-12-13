# Text Analysis

页解析由 `pdf_text.py` 执行。解析器 ID、版本、物理页码和 no_text 规则保持历史契约。

`pages.py` 通过 DataHub 的公开端口读取经 SHA-256 校验的原件。解析在库外执行。页集合在
一个事务中提交，主键为 (sha256, parser_id, parser_version, page_number)。
重复版本仅接受逐页一致的结果。读取按版本核对页集合完整性，再应用页码筛选。

待解析集合由已登记有文件路径的原件减去已提交的当前解析器版本。`__main__.py` 提供解析、
待解析批处理、查询和旧页表迁移命令。迁移确认旧页都有原件且内容完整，目标提交后再删除源表。

## DataHub 依赖

原件访问使用公开端口的两项能力：

| 方法 | 返回结构 |
| --- | --- |
| `list_report_originals(sha256=None)` | 每份原件一个字典，包含 `sha256`、可空的 `relative_path`、`size_bytes`、`published_date` 和 `origins` 列表。每条出处包含来源、info_code、标题、机构、日期及 URL。 |
| `read_report_file(sha256)` | 返回经过内容哈希校验的 PDF bytes。缺失和校验失败通过异常报告。 |

CLI 直接注入公开原件端口，金融面板 adapter 保持独立。页库按原件哈希引用。

阶段性全量验收先冻结哈希清单，再逐篇检查目标版本和文件。版本完整时复用，失败项按哈希记录并继续。
`pending(limit)` 只查询当前候选，无法充当遍历游标。使用 `structured retry` 单独处理失败项。

## 结构化文档解析

此路径独立于已提交的页文本。调用者向 parsers.layout.parse_layout 提供经校验的 PDF 字节，
得到内存结果。旧 ReportPages 继续提供 pypdf 页文本兼容。手工图片索引与两版研报评测实验已经归档。

| 文件 | 输入与职责 | 输出 |
|---|---|---|
| parsers/pdf.py | 用 PyMuPDF 读取物理页，拆原生行内有明显间隔的 span，转换旋转坐标，渲染 RGB | 页面属性、原生行、渲染图 |
| parsers/layout.py | RapidLayout CDLA 检测，区域匹配与分栏排序 | 文档、页面、内容块和正文投影 |
| parsers/ocr.py | 区域选择、OCR 及原生文字冲突判定 | 候选文字、坐标及复核信息 |
| parsers/tables.py | 原生网格和对齐文字、风险校验及续表候选 | 表块、原始单元格和复核依据 |
| parsers/figures.py | 融合版面、旋转后的位图和矢量簇，判定图组、去重、关联文字、调整裁剪框 | visual_candidates 与按阅读顺序插入的 figure |
| images.py | export_document 在一次打开的 PDF 上解析并按区域渲染，显式发布文件 | document.json、reading.md 和相对路径 PNG |

### 正式存储和增量解析

结构化 CLI 调用 ingestion.ReportIngestion，经 DataPort 读取已登记的 PDF；structured.parse 验证哈希、冻结依赖和模型摘要，复用打开的 PDF 完成布局、OCR、表格和 PNG 渲染。SQLite 写事务只接收内存中的结果。显式文件导出与入库共用渲染，目录产物用于人工检查。

| 表 | 权威数据 |
| --- | --- |
| document_parse | 原件哈希与解析器版本、格式、配置摘要、语义负载摘要、页数、状态和错误 |
| document_page | 物理页、几何、原生文字、阅读投影及包含完整表格、OCR、块序和证据引用的 JSON |
| document_image | 出现位置、裁剪框和渲染版本，引用物理页和 PNG 哈希，图题与来源引用原块序 |
| image_content | 由实际 PNG 字节计算 SHA-256，全库去重 |
| document_failure | 目标版本的最近失败、累计次数及尝试时间 |

DocumentStore.save 在 BEGIN IMMEDIATE 后检查身份与配置，文档、页、BLOB 和证据一次提交。已存在的图片字节须相同，完整版本只接受相同结果。相同配置的 partial 可以被完整结果替代，级联删除旧证据，保留共享图片内容。故障回滚保留旧状态。摘要不含执行计时和导出路径。原生文字在 OCR 前采集，正文缓存由 layout.reading_text 生成。

正式身份为 text_analysis.layout / 1。影响解析内容的规则、模型或配置更改需要新解析版本；JSON 编排变更使用 format_version；裁剪或 PNG 编码规则变更需要新 extraction_version，证据变化也需新解析版本。资产摘要及关键依赖见 parsers/engine.py。正式查询使用明确的版本。partial 只在显式诊断读取中可见，review 可用于完整报告。正文查询按物理页和块序且不加载图像字节，图片按证据 ID 单独读取并校验。未来模型输入使用完整版本的 reading_text、页块与 image 接口，引用固定解析身份及物理位置。

增量集合为已登记原件减去目标配置的完整结果。未失败候选优先，失败候选按最早尝试顺序轮转，单篇失败后继续。失败表仅展示未解决项，完整提交会清除该版本的失败。相同身份的完整结果复用。旧 report_page 仍通过原命令访问；退役前核对全版本页数、顺序、文本和状态，并先切换旧命令和评测消费者，单独完成备份与恢复验证。

失败表只记录当前未解决的解析身份。完整提交和清除失败在同一事务完成；晚到的失败写入在同一事务检查对应完整状态。旧残留不会显示在失败查询中。structured retry 按最久未尝试排序，仅处理当前版本未解决项。CLI 为结构化命令直接装配原件端口和库路径。

### 页面与证据定位

文档使用 sha256、parser_id、parser_version 标识，开发版本仅供文件验收。
pages 按物理页从 1 开始。width、height 为按 PDF 旋转后的显示尺寸，单位 pt。
bbox 为左、上、右、下，左上原点，向右向下。原生框先经页面 rotation_matrix，
模型像素框按实际 render_size 分轴缩放回 pt。OCR 子图先加像素偏移。重新裁图时使用
pdf.pixels 按目标图实际宽高映射，左上向下取整、右下向上取整，右下不含。已旋转的框不可二次旋转。

regions 保存模型原标签、模块类型、置信度和页内编号。blocks 按 order 从 1 起，
含 page_number、type、bbox、text、method、status、匹配区域编号和可选 confidence。
正文投影 reading_text 选 heading、paragraph、list、toc，目录 entry 保留编号对应。
sidebar、header、footer、reference、caption 和 unknown 可独立读取。table 和 figure
作为整体参与排序，lines 保留归属的原生或 OCR 子行，caption.related_regions 提供候选关联。
原始区域可能重叠或没有匹配行，不能以候选框数推断实际表格数。pending 表示结构尚未恢复，
review 表示需复核。内容块编号只在该次解析的页内有意义。

### 自动视觉块与文件证据

parse_layout 只生成内存文档。表格先恢复，图表候选与表格或主要文字重叠时记录排除原因。长句密集的误判图框按待核正文保留，扫码标记与相邻方形位图用于排除二维码。表格 failed 仅附 review_image，purpose 为 table_review。图片与被排除的有线网格大幅重叠也按 table_review 发布，不应作为独立图表。原生位图摘要用于判断重复装饰，不代替页面渲染。面积、边缘位置、题注和跨页重复共同参与筛选。相邻独立面板占据大部分父框且没有框外共享文字时允许拆分，否则保留整组。figure_regions 保留原模型块供诊断，正式输出只读 blocks。figure_type 默认 figure，未识别具体统计语义。候选框可能漏检或误收水印，不作为内容真实性判定。

labels 和 group_labels 按用途引用同页 order。图题和来源考虑横向重合、纵向距离及中间正文、标题或媒体屏障；并列候选记 label_candidates 和 review。组级来源可以和候选同时存在。插图不改变已有正文的相对顺序，续表引用在重新编号后同步更新。原框 bbox 与局部渲染框 crop_bbox 分开，后者保留邻近图注并限制来源行，不能保证所有无边框图均完整。

文件导出为每份文档使用独立目录。开发版布局使用 4.1-dev，原页长边 1200 像素供检测，局部按显示坐标 3 px/pt 重新渲染原 PDF，OCR 不参与绘制。images 清单保存尺寸、物理页、块号和渲染版本。evidence_id 绑定原件哈希、解析器及版本、物理页、0.1 pt 量化框和含引擎版本的渲染规则。跨量化边界会产生新编号。改变渲染算法应升级版本并另存目录。image_sha256 标识 PNG 字节，在目录内复用。临时文件写完后硬链接发布，已有文件必须校验哈希，损坏不覆盖。resolve_image 按文档身份、几何和校验和复核。单图错误在对应块和页面 errors 中记录，保留其他内容；目录或清单写失败向调用方抛错。JSON 是引用清单，Markdown 是阅读投影，两文件分别原子替换，不保证跨文件事务。

混合图组的行或列需要具备一致的总跨度，并在主轴上分离。同带允许一个通栏面板。
重叠、覆盖率和共享图例保护继续适用。父区拆分后，覆盖多个已确认面板的检测框不会再压掉子图。
图题碎片可在同图、同 caption 区域且行距相容时共同引用，原文字块保留。

### 阅读顺序与恢复

行按交叠比例匹配区域，优先局部框，结合位置、字号、列表符号和上下文纠正分类。
由重复宽正文行估计主栏左右边界，旁侧密集信息及作者联系方式另存。
按行首聚类寻找栏间留白，以两侧纵向重合、有效栏宽、跨栏行数量选择分隔位置。
跨栏块分隔上下阅读带，每带先左后右，同行按横坐标。目录按对齐关系配对数字和标题。
辅助信息排在主内容之后。行级排序未承诺跨页拼段或通用多栏嵌套。

稀疏页或无文字页可整页 OCR。有正文时检查缺少有效文字的标题、正文、说明及局部图片，
跳过疑似大图和边角小块。乱码行可触发局部 OCR，图表内乱码标记复核。
位置相交且规范化文本相同才消重，重合冲突写入 alternatives，保留原生行。
含数字的 OCR 新行一律待核验。每页 ocr 记录裁剪像素、原因和合并计数。
无法打开 PDF 时向调用方抛出异常。页面不可读标记 failed，局部异常保留可用内容及
errors，页面标记 partial。无可用文字时保留 no_text 和区域。版面与 OCR 推理器按进程懒加载，
建议每个工作进程串行运行。

### 阅读与复核

reading_text 只按内容类型投影，保留 review 行，适合连续阅读，不保证事实已核验。
review 表示有乱码、候选冲突或数字等需复核的风险。OCR 补充与已有行冲突时保留先取得的文字
（原生行优先），另存 alternatives 的候选文本、坐标和分数。人工检查请打开对应物理页，
按 bbox 回看。下游应读取 blocks、嵌套 lines、status、method、alternatives 及页面 errors，
勿仅从纯文本推断可信度。ok 仅表示未触发当前检查。

## 表格恢复

parsers/pdf.py 在当前页读取一次原生网格及单元格框。parsers/tables.py 在阅读排序前
合并网格、文字对齐和版面候选。table_candidates 记录接受、排除或恢复失败的理由。
重复年度序列和独立指标列可拆成两张并排表。原生单元格按左上锚点保存，row 和 column 从零开始，
rowspan 和 colspan 含锚点自身。headers 按列保存父子路径，原始表头仍在 cells 中。
table 块带有页码、顺序、表题和来源候选，reading_text 不展开网格。
无边框推断、表头缺损、稀疏网格或多行歧义标记 review。相邻页边界重复表头只给出
possible_previous 候选，保留各自的页码、行列和坐标，不自动拼接。

### 金融数字和 OCR

3-dev 沿用页面和原件标识。表格原文始终保存在 text，kind 是候选语义，不做单位转换。
表头和行名中的单位保留为 unit_sources 和 unit_candidates，未声明单位时不凭经验补值。
证券代码、预测年份、带符号或括号的数字、百分数、千分位和缺失标记均保留原串。
空白不表示零。数字引用应组合原件哈希、版本、页码、表格顺序、行列、原始表头路径和 bbox。

表格与正文共用页面渲染和 OCR 过滤。原生文字异常或表区缺字时触发补充识别，同一位置
出现冲突时以原文为主，保留 alternatives。仅 OCR 有值时保留候选并标记 review。
异常字形、单元格内多值、合并数据歧义和单位冲突记入 reasons。表级 review 对整表生效，
不能单凭单元格 ok 或 OCR 高分确认事实。无可靠网格的扫描区域仍需按原页核对。

若表头路径重复或首行含多个疑似数据值，表格整体需复核。无表头的续表在前页底部与本页顶部
列边界相符时保留首行数据，header_rows 为 0，candidate_headers 只供回看，不能视为已确认绑定。

### 表格引用与复核

物理页上的表格和单元格各自保留。link_pages 只在相邻物理页之间按列数、归一化列边界、表头和标题编号筛选，continuation_candidates 保存候选页码及块序号。唯一候选才有 possible_previous，多解留待复核。上页候选表头 candidate_headers 不能替换正式表头。页底、页顶仅是必要位置条件，列位置相近也无法证明业务连续。

header_state 分 present、suspect、missing、candidate。original_headers 保留初始识别，重复年份序列和居中父标题的框及列区间保存在 header_evidence，区间左闭右开。缺表头或只有候选时，展示用 display_headers 生成临时列名，按 header_rows 取正文，零表示从第一行开始。表下注释须有标记、横向重合且在页高 7.5% 内，其他图表、标题可截断归属。unassigned_notes 保留不能确认的候选。

引用时调用 tables.evidence_status(page, table, cell)，不把上层状态复制到每格。表块同时承载网格结构状态。页、表或格 failed 时不生成结构化事实。页面不完整、表或格 review、表头未确定、非原生文字、数值缺单位或单位冲突均需复核。表 review 且格 ok 可以回看文字，字段归属仍需检查。表 ok 且格 review 必须回查区域。两者均 review 只作候选。method 指原始文字来源，OCR 异读见 alternatives。numeric_evidence 只允许完整页、可靠表头下通过上述检查的原生正文数值，引用仍需附文档哈希、解析版本、物理页和单元格框。ok 仅表示未发现已知解析风险，不保证原文真实或经过人工核准。
