# Text Analysis

本模块通过 DataHub 公开端口读取已登记 PDF，在自己的 SQLite 保存完整解析版本。
默认库为模块下的 `text_analysis.sqlite`，可设置 `TEXT_ANALYSIS_DB` 或传 `--db`。

```powershell
python -m text_analysis parse "<SHA-256>"
python -m text_analysis pending --limit 20
python -m text_analysis query "<SHA-256>" --parser-version "<版本>" --page 1
python -m text_analysis --original-db "<原件库副本>" migrate
```

迁移按版本校验页集合和原件引用。可在核对结果后加 `--drop` 退休源页表及其 metadata。
源库删除在独立目标库提交后发生，可以安全重跑。已有版本内容冲突会报错。
解析器沿用原 ID 和版本规则。物理页码从 1 开始，no_text 页保留。解析失败不进入写事务，
完整版本一次提交，查询只返回完整版本。

## 正式结构化解析

在 Python 3.12 项目环境中安装根依赖和 text_analysis/requirements-structured.txt。准备 CDLA 模型时可先运行 layout._layout()，由 RapidLayout 的模型下载器写入包的 models 目录。离线部署可预置同一个 layout_cdla.onnx，启动解析会核对文件及 OCR 包内权重的 SHA-256。依赖和哈希见 parsers/engine.py。

~~~powershell
python -m pip install -r text_analysis/requirements-structured.txt
python -c "from text_analysis.parsers.layout import _layout; _layout()"
python -m text_analysis structured pending --limit 10
python -m text_analysis structured batch --limit 10
python -m text_analysis structured parse "<SHA-256>"
python -m text_analysis structured versions "<SHA-256>"
python -m text_analysis structured query "<SHA-256>" --version 1 --page 7 --block 3
python -m text_analysis structured image "<证据 ID>" --output evidence.png
python -m text_analysis structured failures "<SHA-256>"
python -m text_analysis structured retry --limit 10
~~~

全篇查询省略 --page 和 --block，partial 需要确切版本及 --diagnostic。库路径选项 --db 和 --original-db 放在 structured 之前。旧 parse、pending、query 仍服务 pypdf 页文本。图片默认只返回证据字段，需要之时单独导出。

## 结构化阅读实验

使用独立 Python 3.12 环境，在仓库根目录安装可选依赖。PyMuPDF 使用 AGPL 或商业许可，
对外分发前需确认授权。现有页库命令无需安装这组依赖。

~~~powershell
python -m pip install -r text_analysis/requirements-structured.txt
~~~

~~~python
from pathlib import Path
from text_analysis.parsers.layout import parse_layout, reading_text

doc = parse_layout(Path("report.pdf").read_bytes())
for page in doc["pages"]:
    print(page["page_number"], page["status"], page["errors"])
    print(reading_text(page))
~~~

也可直接传 DataPort.read_report_file 返回的字节。检查 blocks 和 regions 可查看正文之外的
侧栏、图表等区域。开发版结果只返回内存，不改变现有解析版本及图片证据。

### 导出带图文档

使用上述独立环境，输出目录需支持硬链接。每份 PDF、解析和渲染版本使用独立目录。

~~~python
from pathlib import Path
from text_analysis.images import export_document, resolve_image

root = Path("review/report-01")
doc = export_document(Path("report.pdf").read_bytes(), root)
for item in doc["images"]:
    ref = resolve_image(doc, root, item["evidence_id"])
    print(ref["page_number"], ref["purpose"], root / ref["image_path"])
~~~

打开 reading.md 阅读，document.json 核对页码、框、表格和图题引用。images/ 随目录移动。
table_review 是网格失败或图表归属冲突的复核截图，不计入正式插图。检查各页 errors 和块状态，修复失败后用相同输入重跑。
仅需坐标时调用 parse_layout，不创建产物。以上流程无需页库或人工裁剪配置。

reading_text 含待复核行。核对原文时查看 page["blocks"] 中 status 为 review 的行和媒体子行，
结合 bbox、alternatives 和原 PDF 检查候选差异。

结构化结果中按 b["type"] == "table" 选择表格块，读取 headers、cells、notes 和 reasons。
候选排除理由见 page["table_candidates"]。failed 块只供定位，review 块须对照原页。

核对金融数字时保留单元格 text，联合检查表格及单元格 status、reasons、alternatives 和
unit_candidates。候选单位为空时须回看原页，不自动补全。
