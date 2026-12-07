# DataHub

DataHub 将外部来源与手工输入写入业务库 `datahub/datahub.sqlite`，通过 DataPort 提供查询和运维操作。数据文件和配置由本地环境管理。架构及事务契约见 [DESIGN](DESIGN.md)。

## 日更与回填

```sh
python -m datahub.sync
python -m datahub.sync --only vix,csi_all --end 2026-12-04 --dry-run
python -m datahub.sync --only shares_history --force --param max_codes=20
python -m datahub.sync --backfill adj_factor --chunk-calls 10
```

`--only` 按目标表选源，多表来源一次调用处理整组。`--force` 跳过到期判断。`--dry-run` 调用来源并展示数量，数据库不写入。回填入口由同步计划声明，每批数据和同步记录一起提交。

## 手工导入

```sh
python -m datahub.intake wgc_etf ETF_Flows.xlsx
python -m datahub.intake wgc_etf ETF_Flows.xlsx --load
python -m datahub.intake wgc cb_hold.xlsx --load
python -m datahub.intake equity_fin_monthly equity.csv --kind standard --load
python -m datahub.intake insider_net insider.csv --kind standard --load
```

| 表 | 输入与观测日期 |
|---|---|
| `gold_etf_holdings` | WGC 月报，或月末 `date,value` CSV，持仓单位吨 |
| `cb_holdings` | WGC 央行季报，固定国家篮子，持仓单位吨 |
| `equity_fin_monthly` | 月初或月末 `date,value` CSV，单位亿元 |
| `insider_net` | 月末 `date,value` CSV，单位亿元 |

默认预览。`--load` 提交变更，`--dry-run` 优先于 `--load`。`/data` 可上传文件，也可为已开放标准输入的单表直接补录一行。同日修订按数据集规则覆盖，重复值计零行。上传原件存于 `data/imports/raw/`。

## 检查与读取

```sh
python -m datahub.check --help
python -m datahub.check
python -m service.panel_health
```

`DataPort.data_health()` 提供按表健康分类，`DataPort.check()` 扫描完整性。面板健康命令用于独立核对实际数据鲜度。

```python
from datahub.port import DataPort

port = DataPort()
table = port.read("vix", start="2026-01-01")
series = port.series_map(["market_cap"], end="2026-06-30", codes=["sh600000"])
```

## 研报导入、获取与查询

```powershell
python -m datahub.intake research report.pdf --load
python -m datahub.sync --only report_original
python -m datahub.intake research --load --parse-pending 20
python -m datahub.intake research --load --parse-hash "<SHA-256>"
python -m datahub.sync --only report_original --start 2026-12-02 --end 2026-12-02 --param info_code=AP202612021832308713
```

文件导入省略 `--load` 可预览。可用 `--source`、`--info-code` 等参数登记出处。
`sync --only report_original` 更新自动窗口，`--dry-run` 获取并验证但不写库。补抓可传发布日期范围和报告 ID。某份下载失败时整批不登记，自动窗口留待重跑。
同一原件和解析版本可重用，手工登记同一东方财富出处时用来源名 `东方财富` 和相同报告 ID。

```python
from datahub.port import DataPort

report = DataPort().query_report("<SHA-256>", page=1)
pages = DataPort().read("report_page", sha256="<SHA-256>", page=1)
```

也可按 `parser_id` 和 `parser_version` 筛选。用 `DataPort().report_original_status(sha256)`
核对原件状态。PDF 默认保存于库旁 `data/<库名>-pdfs/`，可用 `DATAHUB_REPORT_DIR` 指定原件目录。
解析失败保留原件，重跑可把已保存的 PDF 交回 `datahub.intake`。
旧库需要先转换副本。源库用只读备份，失败时副本内的结构迁移回滚，源库仍可用于恢复。

```powershell
python -m datahub.migrate_research --source old.sqlite --copy research-copy.sqlite --pdf-root "<PDF 语料目录>"
```

`--copy` 必须是新路径。命令输出副本原件目录和可用、待补数量。后续读取该副本时，若设置过
`DATAHUB_REPORT_DIR`，应指向命令报告的目录。
