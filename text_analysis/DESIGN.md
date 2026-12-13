# Text Analysis

页解析由 `pdf_text.py` 执行。解析器 ID、版本、物理页码和 no_text 规则保持历史契约。

`pages.py` 通过 DataHub 的公开端口读取经 SHA-256 校验的原件。解析在库外执行。页集合在
一个事务中提交，主键为 (sha256, parser_id, parser_version, page_number)。
重复版本仅接受逐页一致的结果。读取按版本核对页集合完整性，再应用页码筛选。

待解析集合由已登记有文件路径的原件减去已提交的当前解析器版本。`__main__.py` 提供解析、
待解析批处理、查询和旧页表迁移命令。迁移确认旧页都有原件且内容完整，目标提交后再删除源表。

## 结构化文档解析

此路径独立于已提交的页文本。调用者向 parsers.layout.parse_layout 提供经校验的 PDF 字节，
得到内存结果，不读取或写入 SQLite。现有 ReportPages、图片索引和摘要继续按原版本工作。

| 文件 | 输入与职责 | 输出 |
|---|---|---|
| parsers/pdf.py | 用 PyMuPDF 读取物理页，拆原生行内有明显间隔的 span，转换旋转坐标，渲染 RGB | 页面属性、原生行、渲染图 |
| parsers/layout.py | RapidLayout CDLA 检测，局部 RapidOCR 补充，区域匹配与分栏排序 | 文档、页面、内容块和正文投影 |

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
