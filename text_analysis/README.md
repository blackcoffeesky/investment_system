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
