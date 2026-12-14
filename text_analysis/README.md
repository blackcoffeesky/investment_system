# Text Analysis

从 DataHub 已登记的 PDF 生成结构化文档、金融表格和图片证据，统一保存到独立 SQLite。输入原件用 SHA-256 标识。

## 安装

使用 Python 3.12 项目环境。Windows 和 Linux 都需要对应平台的 PyMuPDF、ONNX Runtime 与 OpenCV 可用构建。安装根依赖与本模块锁定的直接解析依赖，再准备 CDLA 权重。RapidLayout 可下载该文件，也可以离线预置到 rapid_layout/models。解析前检查其 SHA-256、OCR 内置权重和依赖版本。当前实际验证环境为 Windows CPU，Linux 解析吞吐与部署安装另验。

```powershell
python -m pip install -r text_analysis/requirements-structured.txt
python -c "from text_analysis.parsers.layout import _layout; _layout()"
```

结构化只读查询及图片导出需要项目基础环境和 SQLite；无需加载布局、OCR 权重或打开 PDF。历史 pypdf 解析需项目的 pypdf 依赖。

## 解析与重试

```powershell
python -m text_analysis structured parse "<SHA-256>"
python -m text_analysis structured pending --limit 20
python -m text_analysis structured batch --limit 20
python -m text_analysis structured failures
python -m text_analysis structured retry --limit 10
```

数据库默认位于 text_analysis/text_analysis.sqlite，可用 TEXT_ANALYSIS_DB 或全局 --db 指定。原件库可用全局 --original-db 指定。全局选项放在 structured 之前，两库必须独立。已完整的当前版本直接复用。partial 与失败仍可重跑，批次中单篇失败继续处理其余项。

## 查询和导出

```powershell
python -m text_analysis structured versions "<SHA-256>"
python -m text_analysis structured query "<SHA-256>" --version 1
python -m text_analysis structured query "<SHA-256>" --version 1 --page 7 --block 3
python -m text_analysis structured image "<证据 ID>" --output evidence.png
```

查询默认不加载图片字节。表格块含表头、原始单元格与风险。--page 使用物理页，--block 使用页内顺序。诊断 partial 时给出确切版本并加 --diagnostic。现有完整版本与指定版本不同会返回缺失。images.export_document 可从 PDF 字节显式生成 JSON、Markdown 和 PNG 到独立目录，用于人工审阅。

旧 pypdf 命令保持原参数和返回结构。例如 python -m text_analysis query "<SHA-256>" --page 1。旧 pypdf 数据与正式结构化查询的兼容及退出条件见 [DESIGN](DESIGN.md)。

## AI 研报阅读原型

分析通过独立入口运行，需要已提交的精确解析版本以及进程环境中的 DeepSeek_API_KEY。建议从隔离库开始。图文采集与网页导出使用正式 SQLite 结果。

~~~powershell
python -m text_analysis.analysis --db review.sqlite run "<SHA-256>" --version 1 --original-db originals.sqlite --budget 0.10 --image-limit 3
python -m text_analysis.analysis --db review.sqlite list --sha256 "<SHA-256>"
python -m text_analysis.analysis --db review.sqlite export reading
~~~

打开 reading/index.html 使用筛选与阅读。相同配置默认复用成功结果，使用 --force 会新建运行。失败保留错误及调用历史，可重新运行。冻结配置和真实评测范围见 ANALYSIS_EVALUATION.md 和任务验收归档。

新版分析由模型选择正文 N 编号或表格 B 编号与原始列号，再由程序回填。源自图表的视觉读数仍需复核。新旧配置独立；重跑不会覆盖旧结果。第八阶段离线基线回放见 ANALYSIS_EVALUATION.md。

运行状态分 complete（通过本轮严格契约）、review（待复核阅读结果）和 failed（失败）；非 complete 的 CLI 返回非零。分析仍不能自动证明复合判断的语义正确，质量验收单独人工核对。

开发期可用 `python -m experiment.text_analysis.bench <隔离归档目录> cal` 校准，`freeze` 冻结后再执行 `formal`、`hold`、`fresh`。这个入口只用于本地固定样本，要求已有隔离 SQLite 和样本清单；真实 API 费按持久化流水累计。用 `python -m experiment.text_analysis.bench_report <隔离归档目录>` 离线生成对照表，不发送请求。
