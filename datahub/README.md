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

## 研报原件

```powershell
python -m datahub.intake research report.pdf --load
python -m datahub.sync --only report_original
```

手工导入支持可选出处。默认以 `manual` 标记，缺少记录编号时使用 SHA-256。
省略 `--load` 可预览。原件目录通过 `DATAHUB_REPORT_DIR` 配置。
原件信息和校验后的文件通过 `DataPort.list_report_originals()` 和
`DataPort.read_report_file()` 获取。解析与查询见 [Text Analysis](../text_analysis/README.md)。
