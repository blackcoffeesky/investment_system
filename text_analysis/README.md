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

## L0 索引与已有阅读

分析 CLI 需显式指定文本库，与 DataHub 原件库分离。用隔离库开始。构建索引读取公开的来源登记，无模型、无 PDF 请求；可选解析版本只读对应解析头。

~~~powershell
python -m text_analysis.analysis --db review.sqlite index-build --original-db originals.sqlite
python -m text_analysis.analysis --db review.sqlite index-list --history --as-of "2026-12-14T16:30:00+08:00"
python -m text_analysis.analysis --db review.sqlite index-list --sha256 "<SHA-256>"
python -m text_analysis.analysis --db review.sqlite index-list --report-type industry --org "某证券研究所" --published-from 2026-12-01 --published-to 2026-12-15
python -m text_analysis.analysis --db review.sqlite index-list --concept semiconductors --include-descendants
python -m text_analysis.analysis --db review.sqlite index-list --unassigned
python -m text_analysis.analysis --db review.sqlite list --task legacy_full
python -m text_analysis.analysis --db review.sqlite export reading
~~~

用浏览器打开 reading/index.html。索引能先于解析存在，日期过滤表示来源发布日，as-of 是本系统观察时间（含时区）。查看某个来源的修订可加 `--report-id`。历史记录无首次可用时间证据时留空。

来源索引不读 PDF 或图片，不解析、不调用模型。若确实要补已有解析的轻量头信息，可显式给 `index-build --version`。
默认 `--concept` 只匹配直接标签；加 `--include-descendants` 才按当前图纳入下位概念，结果包含命中的直接节点、来源赋值版本和查询图版本。
`--unassigned` 查缺来源概念，`--concept-conflict` 查来源赋值冲突。日期范围筛来源发布日；`--as-of` 筛索引观测，不证明历史可得。

`run` 仍执行原有全篇阅读，标记为 legacy_full，首次执行要求已提交的精确解析版本与预算，未命中时使用进程环境中的 DeepSeek_API_KEY；命中不要求密钥。多出处用 index-list 查 report_id 后显式选定。源元数据订正或解析/任务配置变化不会沿用旧键。force 追加记录；未确认、待复核、失败不算严格通过。

~~~powershell
python -m text_analysis.analysis --db review.sqlite run "<SHA-256>" --version 1 --original-db originals.sqlite --budget 0.10
python -m text_analysis.analysis --db migrated.sqlite migrate-copy --from-db old-eval.sqlite
~~~

`migrate-copy` 只允许新目标，通过 SQLite backup 保留源库，迁移和对照只发生在副本。已有旧库可直接 list/export，尝试写入会提示先迁移副本。旧结果不补造新指纹。当前未实现新版评级、短卡与深读。

固定样本工具在 `tests.text_analysis.evaluation`；`bench_report`、`contrast`、`baseline` 与下列回放命令是离线读取。付费 bench 须另行授权并使用新的隔离副本，不要覆盖冻结归档。

~~~powershell
python -m tests.text_analysis.evaluation.replay_phase8 history/archive/tasks/2026-12-14-phase8
~~~
