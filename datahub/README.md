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

## 本地研报入库与查询

```powershell
python -m datahub.intake research report.pdf --db reports.sqlite --load --source 东方财富 --info-code AP202612021832308713 --title "研报题名" --org "机构" --date 2026-12-02 --url "https://data.eastmoney.com/report/info/AP202612021832308713.html"
python -m datahub.research --db reports.sqlite query "<SHA-256>" --page 1
```

省略 `--load` 可预览。出处可省略。需要记录出处时，至少提供 `--source` 与 `--info-code`。
查询也可指定 `--parser-id` 和 `--parser-version`。八份原件的同库结构对照和复跑脚本见
`history/archive/tasks/2026-12-06-research-pipeline/`（本地任务归档）。
## 从东方财富按小批清单获取

清单是 1 至 20 项的 JSON 数组。每项填写采集清单中的 `info_code`、`title`、`org` 和 `date`。

```json
[{"info_code":"AP202612021832308713","title":"研报题名","org":"机构","date":"2026-12-02"}]
```

```powershell
python -m datahub.research_fetch --db reports.sqlite --manifest reports.json
python -m datahub.research_fetch --db reports.sqlite --manifest reports.json --load
```

逐份输出 JSON 结果。添加 `--load` 后，每份完整研报单独提交。出现失败时继续处理其余项，命令返回 1。
可重跑原清单，已保存的原件和解析版本自动复用。手工导入同一东方财富出处时，使用 `--source 东方财富` 和相同的 `--info-code` 可复用出处记录。
