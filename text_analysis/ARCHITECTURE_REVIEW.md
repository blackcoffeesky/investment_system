# Text Analysis 6A 架构审查与目标方案

基线 02beee2。本文是待确认的实施方案。仅阅读源码和部署入口，在临时库复现失败状态，并在独立进程检查 PDF 输出。

## 实际调用关系

```text
正式 CLI structured
  ├─ ReportPages(DataPort, db) → 借用 originals 和 db
  ├─ ReportIngestion → DataPort.list_report_originals / read_report_file
  │  └─ structured.parse → PDF / layout / OCR / tables / figures
  │     └─ images.render_images → 内存 PNG 和证据
  ├─ DocumentStore → 图文事务、版本、按页及证据查询
  └─ ReportIngestion → 另开 SQLite 维护 document_failure

旧 CLI parse / pending / query / migrate → ReportPages
  ├─ pdf_text.parse_pdf → pypdf → report_page
  └─ 工作区附加调用 images.records → image_evidence

历史图像实验 CLI → images.extract → ReportPages / Poppler / 文件 PNG
DeepSeek v2.1 → v1 的入口与共用规则 → ReportPages → report_evaluation
```

扫描 text_analysis、tests/text_analysis、tests/cross、shared/adapter、全仓命令字符串、部署脚本及历史验收目录。已核对服务器登录用户 cron、systemd 定时器及可见服务脚本，未发现旧解析命令。人工执行史和其他账号的私有任务未经验证。既有未提交修改包括 DataHub DESIGN 和 README，Text Analysis DESIGN、README、images.py、pages.py。未跟踪 chart_crops.json、report_eval.py、report_eval_v2.py。旧原型只出现在工作区和历史材料，阶段五提交中 images.py 为自动渲染和图文导出。

## 调用点与处理建议

| 文件或函数 | 当前职责和实际调用方 | 问题 | 建议 |
| --- | --- | --- | --- |
| __init__.py | 包说明 | 无 | 保持轻量 |
| __main__.py | 正式及旧命令装配，CLI 组装单块返回 | 正式入口因路径和端口初始化依赖 ReportPages | 单独装配正式路径，共用数据库路径及原件库隔离校验。块定位纳入正式查询契约 |
| ingestion.py | 选源、优先级、逐篇运行、失败查询和写入 | 直接管理 SQLite；未失败候选长期满额时失败项饥饿 | 保留编排，SQL 移交 Store；增加显式失败批次选项，调用同一个 run_one |
| document_store.py | 图文验证、JSON 摘要、原子提交、页和图查询 | query 与 _read 重复装配只读连接；配置/状态表检查分散 | 统一读快照、写连接和失败 schema。先留一个 Store 文件，查询和写事务复杂度明确增长后再拆 |
| structured.py | 冻结依赖和模型校验，协调打开 PDF、解析、渲染 | 文件名依赖新旧相对概念 | 6D 将解析编排和冻结配置归入 parsers 的入口。先走查历史脚本 import |
| parsers/pdf.py | 原生行、显示坐标、网格和页面渲染 | read_pages(bytes) 与 document_pages(doc) 并存 | 正式路径复用打开的 PDF。检查历史验证脚本后归档只转发的 read_pages |
| parsers/layout.py | 版面、OCR 目标及合并、阅读顺序、解析编排 | OCR 可独立验证，辅助函数和几何共享 | OCR 拆小文件，保留 targets、merge_ocr、supplement 的规则及测试。提取应逐字段验收 |
| parsers/tables.py | 网格、表头、跨页关联及数字风险 | 任务较多，但互用坐标和表契约 | 这一轮先保持用例与职责边界。未来可独立提取表格风险判定。证据函数有专项和历史验收调用，保留供数值证据消费者使用 |
| parsers/figures.py | 候选、图组、题注和裁剪框 | 与渲染层职责清楚 | 保持几何算法；只输出裁剪位置和质量标记 |
| images.py | render_images 和证据键供正式解析、持久化，export_document 等供人工验收 | 渲染与文件输出同文件。工作区另有手工裁剪 SQL、读取、CLI | 共用一次渲染和同一证据键；文件导出独立于正式 BLOB。手工 records/resolve/extract 及坐标一并归档；先验历史复跑从归档可取 |
| pages.py、pdf_text.py | 旧命令、旧评测、跨模块和 DataHub PDF 契约测试 | 保留独立 SQLite 路径；工作区 query 耦合旧图片索引 | 先去手工证据挂载。迁移后旧 query 由统一存储投影，旧 parse/pending 确认调用迁移再退役 |
| ReportPages.migrate_legacy | 把旧 DataHub 页表转入独立旧文本库，跨模块测试专门覆盖 | 和拟做 report_page 到统一模型的转换是不同的操作 | 现有现场已有独立页库，先确认其他安装点与备份，再归档旧命令及测试用途。保留旧源表位于副本的复跑说明 |
| report_eval.py / report_eval_v2.py | v2 共用 v1 分类、评分、分块、标准化和 CLI。各自 Prompt、JSON 校验、证据校验、API 重试及写 report_evaluation | 两次实验均有独立 SQL，v1 与 v2.1 消费同一旧页接口。历史图表脚本引用 v2.final | 一起归档实验代码及运行环境、提示词、评测记录和模拟测试，保留可复跑依赖。等内容分析任务决定哪些规则移植。此阶段不运行模型 |
| tests/text_analysis | 版面、表格、图组、内容证据、事务和 CLI | 文件导出辅助函数有测试直接调用 | 保留业务级断言及纯函数测试 |
| tests/cross、tests/datahub/test_pdf_text.py | 库隔离、旧迁移、CLI、pypdf 契约 | 退役会影响公共测试 | 先告知 orchestrator，保留库隔离和原件校验断言。迁移专属断言转验证新统一结构 |
| requirements-structured.txt、structured._check_runtime | 解析直接依赖与模型哈希 | 安装与资产核验分散于 README 和代码 | 保留有效依赖及 CPU 配置，6E 核对新环境复跑。pypdf 依赖随最后调用点退役 |

## 失败状态与事务

临时库复现为失败记录 1 条，重跑 complete 后 pending 移除该原件，failures 仍为 1 条，随后模拟晚到失败令 attempts 变为 2。未解决失败与完整产物可以同时存在。现策略按无失败标记优先，当新增量长期大于批量 limit，旧失败可能无限延后。

6B 让 document_failure 表达未解决状态。统一由 Store 执行。完整提交与清理同一身份失败记录使用同一写事务，重复复用也能清理历史遗留。失败写入在 BEGIN IMMEDIATE 内检查同身份是否已经完整。成功先到则失败跳过；失败先到则成功提交清除。partial 继续可重试，别的解析版本保持原状态。只读 failures 对已完整身份做过滤，以兼容既有残留。回归须用独立连接验证两种完成次序、失败重跑、partial、版本隔离及回滚。建议新增 structured batch --retry-failed 用最早尝试优先的稳定顺序，仍经过同一解析入口。默认批次沿用当前排序。

优先复用 db 路径装配、超时和只读连接。写侧统一开启外键、由 Store 显式提交。初始化 DDL 留在一次写事务或初始化入口。读侧不触发建表。旧备份和实验仍可有独立工具。

## 统一存储和退役条件

本地默认库含 report_page 0 行、report_evaluation 34 行。阶段五服务器只读副本含 report_page 8,679 行、561 个哈希，版本 datahub.pdf_text / 1+pypdf.6.21.1。副本记录规模已知，生产实时规模未经本批重取。正式新表为 document_parse、document_page、document_image、image_content、document_failure。

先在副本把旧版本映射到 document_parse 和 document_page，原解析器 ID、版本、页数、物理页、文本及 no_text 原样保留。缺失几何用 NULL，区分历史文本格式，避免构造虚假块。按哈希和精确版本逐条对照原 query、指定页、重复导入及恢复副本。切换 CLI 和评测兼容读取后才能排期旧表退役。原件对应关系仍从 DataHub 公开端口验证。生产切换、原表删除及保留期另行确认。

## DataHub 边界与目标文件职责

| 方案 | 耦合效果 |
| --- | --- |
| CLI 直接注入 DataPort | 当前只依赖两个公开方法；解析和测试可直接接收 PDF 字节及替身。推荐保留 |
| 加到现有 datahub_adapter.py | 该 adapter 消除金融表名、面板日期及语义列差异；原件方法已返回所需信息，增加转发和面板依赖 |
| 在 adapter 目录新增原件入口 | 只有多个消费者需要共同处理来源去重、权限或元数据转换时才有独立价值，当前证据不足 |

目标路径为 CLI → 注入原件端口与库路径 → ingestion → parsers 解析入口 → document_store → 公开查询。parsers 内按 PDF 原生、版面、OCR、表格、图表划分。images 提供截取与证据身份，文件导出属于调用方显式选择。正式查询由 Store 提供读取并校验完整版本，CLI 仅处理参数与输出。布局拆分以现有测试和固定样本同快照对照为准。保留一套结果、BLOB 证据和事务。shared、DataHub 和 Service 无需改动。

## 批次及确认事项

6B 先修未解决失败、调度及 SQLite 归属，记录独立进程确定性结果并决定是否需要在版本冻结前修正。6C 归档手工图片和 AI 实验，试演旧文本转换；继续保留已证实有消费方的旧查询。6D 完成正式装配和解析职责整理。6E 用临时库和服务器只读副本重验版本、回滚、并发及固定报告，并重写现行 DESIGN 和 README。全量、Pyright 与差异检查在实现批次执行。

请确认未解决失败的语义及显式重试入口、旧查询的兼容期，以及是否按上述职责开展 6B。生产表退役单独批准。

## 6A 确定性实测

选择阶段五存在旧产物几何或元数据差异的 15 号和 4 号，用冻结正式版 text_analysis.layout / 1。在同一 Windows CPU 环境中，每篇各启动两个独立 Python 进程，从原 PDF 重新解析、渲染并写入各自临时库。比较从 Store 查询的完整对象，仅排除创建时间字段，未归一化坐标或风险。两组配置哈希及 payload_sha256 都逐篇相同，整个读取对象零差异，包括物理页、块序、表格坐标、单元格文字和状态、证据 ID 和图像哈希。15 号摘要前缀 09144a283638，4 号前缀 68ffb639161f。仅覆盖这两个样本与当前运行时；阶段五与历史开发版本间的 24 页差异不能据此归因为浮点噪声，也未复现为正式版重复执行冲突。复跑脚本和完整输出保存在本地任务归档。
