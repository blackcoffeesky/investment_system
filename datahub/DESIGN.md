# datahub 设计文档

> **更新日期：2026-11-28**　｜　使用说明见 [`README.md`](README.md)

---

## 1. 一句话定位

**把五花八门的外部数据，变成一张张"一看就懂、拿来就用"的表。**
它不判断数据有没有用、不计算派生指标、不关心谁在消费。

三条硬约束：

1. **一个表 = 一条（或一组同源同频的）序列**
2. **写接口不对外**：对外只有 `fin.read`（进程内）与 `port.DataPort`（跨模块），
   写库只发生在 `update` / `intake` 内部
3. **数据层不依赖任何上游包**（`causual` 不能反过来被 import）

---

## 2. 分层与数据流

```
            外部世界
   FRED / akshare / CFTC / XAUS / WTM / WGC 文件
                    │
        ┌───────────┴────────────┐
        │  registration.py      │  自动源注册表
        │  intake/ (parsers)     │  手工源解析
        └───────────┬────────────┘
                    │  sync.py / intake/cli.py
                    ▼
          datahub.sqlite
          ├── metadata   每个变量的元信息
          ├── missing    已确认的正常缺口
          ├── sync_log   事件型表的上次抓取时间
          └── <表>       一表一序列
                    │
                    │  read() / port.DataPort
                    ▼
              任何消费方
```

**关键分界**：`sources/api/` 提供取数实现与来源声明，`sync.py` 只负责"怎么写"。
两者之间只有 `Series / DataFrame` 一种约定，没有别的情感纠葛。

---

## 3. 文件职责

```
datahub/
├── __init__.py            只放 ROOT / DB_PATH / __version__（+ 读仓库根 .env）
├── port.py                **唯一对外面**：DataPort / get_port，其他模块只能走这里
├── registration.py        数据集、来源、解析器和目标库装配
├── sources/               API 提供方和取数助手
│   ├── api/               客户端、获取函数、来源与数据集声明
│   ├── retry.py           获取重试和错误分类
│   └── base.py            跨来源助手
├── parsers/               原始工作簿解析器、国家篮子及声明
├── exports/               WGC 差异 CSV
├── archive/               版本化历史资料
├── check/                 覆盖、完整性与缺口确认
├── derive.py              派生计算与注册
├── pipeline.py            数据集解析、校验、差异与事务执行
├── intake.py              注册式获取、解析、校验、差异预览与事务提交
├── sync.py                按统一注册选源、日更、分批回填与报告
├── update.py              旧同步命令的转发入口
├── core/
│   ├── conn.py            SQLite 连接、事务和测试库守卫
│   ├── schema.py          DDL 与旧库迁移
│   ├── read.py            表读取、列类型及 pivot
│   ├── write.py           writer、单值差异与持仓写入
│   └── metadata_maintenance.py  新表登记和覆盖范围刷新
└── web/
    └── routes.py          /data 页（表清单 + 手工录入），经 port 取数
```

| 文件 | 职责 | 谁调用 |
|---|---|---|
| `port.py` | 跨模块唯一面：读、装配、受控动作（update / intake / backfill）、`freshness`（`catalog` 已于 2026-11 移除） | service / 各模块 cli / web |
| `registration.py` | 装配并校验数据集、源、解析器与目标库路径的关系 | `intake.py` / 测试 |
| `intake.py` | 调度来源获取、解析、数据集校验与差异规则，执行独立导入事务并返回结果和来源 | 手工导入 CLI / Web / 独立来源 |
| `parsers/{wgc_holdings,wgc_etf}.py` | WGC 工作簿解析、数据集及文件源声明 | 注册装配 |
| `registration.py` | 装配来源，并从文件来源声明提供上传选项和表级补录提示 | CLI / Web / 检查 |
| `core/conn.py` | 连接超时、事务边界、DDL 执行 | fin |
| `core/schema.py` | 所有 DDL 的唯一出处 + 老库补列（`migrate_metadata` / `migrate_data_tables`） | update / intake |
| `core/read.py` | 只读 API + 表结构定义（列名与类型） | 服务层 / 脚本 / port |
| `sources/base.py` | `Source` 契约 + 跨源共享的清洗工具 | 各取数模块 |
| `sources/api/ashare.py` | ashareapi 的 HTTP 客户端与 4 个取数函数（限速器必须同模块） | `sources/__init__` |
| `sources/api/akshare.py` | akshare 的全部取数（含 `INDEX_ETFS` / `ALL_ETFS`） | `sources/__init__` |
| `sources/api/fuyao.py` | 同花顺：`stock_daily` 日更/补历史、`finances`、`adj_factor`（**所有 fuyao 调用只走它**） | `sources/__init__` / intake |
| `sources/guard.py` | `write_guard()`：四条写库闸（今天 / 已收盘 / 是交易日 / 库里没有更新） | `fuyao` / 将来的快照源 |
| `sync.py` | 直接消费统一注册，日更逐表提交、回填逐批提交 | DataPort / CLI |
| `core/metadata_maintenance.py` | 业务表登记和 metadata 刷新，事务由入口控制 | update / intake |
| `sources/api/fred.py` | FRED 客户端与序列声明，含 VIX 标准输入 | registration / 日更调度清单 |
| `sources/api/{cftc,world_tension,xaus}.py` | 各提供方 API 获取与声明 | registration / 日更调度清单 |
| `sources/api/_http.py` | World Tension Meter 与 XAUS 的 HTTP 请求和错误处理 | 各 JSON API 来源 |
| `check/coverage.py` | `data_health` / `freshness` 读取覆盖与新鲜度 | DataPort |
| `check/integrity.py` | `run` 扫描完整性，`find_gaps` 提供原始缺口事实 | `fin.run_check` / Fuyao / CLI |
| `check/acknowledgements.py` | 查询、登记和匹配已确认的缺口 | `fin.missing` / 完整性扫描 / CLI |
| `sources/retry.py` | `classify_error` / `call_with_retry`（transient 才重试） | `update` |
| `derive.py` | 派生量现算，年度股息率复用按取价日匹配股本的市值计算 | port / 脚本 |
| `sources/manual/monthly.py` | 股票融资和内部人净增持的标准导入、校验和写入声明 | `registration.py` |
| `sources/manual/wgc.py` | ETF 与央行黄金持仓的导入契约、别名、校验与写入声明 | `registration.py` |
| `parsers/wgc_etf.py`、`parsers/wgc_holdings.py` | 解读 WGC 工作簿并返回持仓序列，央行解析器读取同目录国家篮子 | `sources/manual/wgc.py` |
| `core/write.py` | **所有表写入的实现**：`write_multi` / `write_long` / `write_static` / `write_eav`（**接收连接、不提交**）+ 抓取前独立初始化 `ensure_tables`+ 服务层入口 `upsert_single` / `write_frame`（自有事务） | `update` / `intake` / `web/routes.py` |
| `parsers/wgc_etf.py` | WGC ETF XLSX 解析及解析器声明 | 注册导入 / 旧 CLI |
| `core/write.py` | 单值差异比较、持仓写入与 metadata 同事务刷新 | WGC / VIX / AkShare |
| `web/routes.py` | `/data` 页：清单 + 上传 + 录一个数 | `service.registry` |

测试运行器默认启用 `DATAHUB_TEST=1`。共享连接先解析目标路径，省略路径或显式指向默认库时
使用 SQLite 只读连接。其他显式路径保持可写。`run()` 和 `backfill()` 均使用 `update.connect`
绑定，写入测试在该绑定注入临时库。覆盖与完整性扫描、缺口查询通过共享连接以只读模式执行。
旧库缺少 `missing` 表时按空确认记录处理，确认写入入口在自己的事务内初始化金融表结构并登记。

完整性扫描使用覆盖模块的冻结规则、时间规范化和稀疏表年龄配置，
并使用缺口确认模块的查询和周期匹配。缺口确认复用同一连接构造。交易日历位于
`shared/utils/trading_calendar.py`。调用方从 `datahub.check` 导入公开入口。

业务表清单来自 `metadata`。运维状态由 service 的独立 SQLite 库保存。

## 4. 关键设计决定

### 4.1 为什么一表一序列，而不是宽表

宽表（一行日期、几十列）看着省事，但：
- 每列的频率不同（日/周/月/季），宽表必然要 ffill，**ffill 出来的假行会污染分位与差分**
- 加一列要改表结构，SQLite 的 `ALTER TABLE` 又笨

代价是表多（当前 45+ 张），但每张表的语义单一，`SELECT * FROM vix` 就是全部。

**例外**：同源、同频、同生命周期的多列才合并（OHLCV、ETF 份额）。

### 4.2 为什么频率要还原

历史面板是日频 ffill 过的，月频变量每天一行。若原样入库，`cpi_yoy` 就成了"日频"，
之后任何 `resample` 或分位计算都会错。所以入库前要还原成月末一行
（`sources._cn_month` 把统计局/央行的「月份」标签统一推到月末），
并且**截断尾部 ffill 撑出来的假行**（源数据 8 月停了，9/10 月仍被填成 8 月的值）。
当年做这件事的 `import_panels.py` 已删除，口径留在这里。

### 4.3 为什么要有 `lag_days`

「2026-09-30 的 CPI」指的是**9 月 CPI**，但它 10 月 9 日才公布。
如果消费层在 9-30 就用它，回测会偏乐观。`lag_days` 把这个"数据期 → 可见日"的滞后
变成数据层的属性，消费层照着推后即可。

### 4.4 为什么检查要用交易日历

"缺行"有两种：真的漏了，市场本来就没开市。用 SSE/NYSE 日历把后者排除后，
剩下的才需要人看。否则 A 股每年 ~10 天长假会造成几十张表同时告警，告警就废了。

### 4.5 文件预览与显式导出

原始输入按各数据集的解析器和校验规则处理。预览直接返回新增或修订，不写数据库。
调用方可通过 CLI 的 `--export <CSV 路径>` 或 DataPort 的 `export=` 显式导出差异。
提交模式先完成数据库事务，成功后再处理导出。历史导出继续存放在原有目录。

---

## 5. 日常调用顺序

### 5.1 每天（自动源）

```
python -m datahub.sync
  │
  ├─ for source, dataset, schedule in registry.scheduled_sources():
  │     obj = source.fetch(start=, end=, table=, **source.params)
  │     if "|" in s.table: 按列拆成多张单表
  │     _write(con, table, obj, end)                       # upsert，不删历史
  │     _apply_note(con, s, tables)                        # 把 note 落到 metadata
  │
  ├─ _ensure_meta(con)          # 补 metadata 行 + 老库补列 + 清掉误登的基础设施表
  ├─ refresh_metadata(con)      # 重算 start/end/n_rows（static 表只算行数）
  └─ 失败 → data/missing/update_failures.log
```

### 5.2 每月/每季（手工源）

```
① 文件可放入 data/imports/raw/
② python -m datahub.intake wgc <file> --load
     ├─ 原始工作簿 → 注册解析器 → 季末持仓校验
     ├─ 写事务内计算差异，写业务表与 metadata
     └─ 仅在指定 --export 时提交后写出差异 CSV
```

### 5.3 检查

```
python -m datahub.check
  ├─ 按 metadata.freq + market 生成"应有日期"（交易日历）
  ├─ 与实际日期做差（M/Q/Y 按**周期**比，不按天）
  ├─ 减掉 missing 表里已登记的缺口
  ├─ 低频表同期多行 → 报「同月多行」，算重复不算缺口
  └─ 分「近期缺」与「历史缺口」两档报告（只报不改）
```

### 5.4 消费方

```
from datahub.core.read import read
s = read("vix")               # Series
d = read("csi_all")           # DataFrame
```

跨模块**不走这条**——其他模块只准 `from datahub.port import DataPort`（AGENTS §2①）。

---

## 6. 扩展点

| 想加什么 | 改哪里 |
|---|---|
| 新自动源 | 在提供方模块声明取数函数、目标表、返回形状和调度配置；新提供方由 `registration.api_declarations()` 显式装配 |
| 新的 long/static 表 | `read.py` 的 `LONG_SCHEMAS` / `STATIC_SCHEMAS` 登记列与类型 |
| 新手工数据集 | `sources/manual/` 声明数据集，有原始格式时在 `parsers/` 声明解析器 |
| 新元信息字段 | `schema.py` 的 `METADATA_DDL` + `update._ensure_meta` + `_apply_note` |
| 新市场日历 | `shared/utils/trading_calendar.py` |

**都不要改 `core/read.py` 的公开函数签名**——读接口是稳定契约，改了所有消费方都要跟着动。

---

## 7. 已知的技术债

| 项 | 影响 | 建议 |
|---|---|---|
| `sources.fred` 里 `os.environ.setdefault` 设代理 | 全局副作用，可能污染其他请求 | 改成显式传 `proxies=` |
| `cfc` 查询 `$limit=50000` 硬编码 | CFTC 历史若继续增长会被截断 | 加分页或检测截断 |
| `check` 只检查「有没有这个日期」 | 不检查数值突变（如 10 倍跳变） | 加一层"与前值比值"的合理性检查 |
| **月频表同月两行**：`m1_yoy`/`m2_yoy`/`m1_level`/`m2_level`（397 行 / 225 月）、`total_shares`/`total_mktcap`（398/226）、`equity_fin_monthly`（162/81） | 月初 + 月末两行并存（值多数相同）→ `resample`/分位/差分**重复计数** | **已能报出来**（`check` 的「同月多行 N 期」）；数据迁移单独做，本轮不动库 |
| `check` 的 `long` 表只看日期集合，不看**标的覆盖度** | `stock_daily`/`dividend`/`shares_history` 只有 5 只也全部通过 | 加一层"标的数 vs `company` 行数"的覆盖检查 |
| FRED 同源 5 表 | 一次抖动 5 张表同时失败，噪声放大 5 倍 | `update` 里按源归并报一条（**未实现**） |
| `static` 表没有日期轴 | `check` 实际不检查它（只算行数） | 由 `company` 之外的来源保证新鲜度，或给 static 表加 `updated_at` |

---

## 8. 四种表结构

| kind | 形状 | 主键 | 例 |
|---|---|---|---|
| `single` | `date, value` | date | `vix`、`csi300` |
| `multi` | `date, 列…` | date | `csi_all`（OHLCV + 成交额/换手） |
| `long` | `code, date, 字段…` | (code, date) | `stock_daily`、`dividend`、`financials` |
| `static` | `code, 字段…` | code | `company` |

- **列名与类型**在 `read.py` 的 `LONG_SCHEMAS` / `STATIC_SCHEMAS` 里，是唯一出处
  （`metadata.columns` 只有列名、没有类型，建表需要类型）
- **写库**在 `sync.py`：`pipeline` 调用 `Dataset.write_table`，事务内复用底层 writer
- `multi` 用于"列是写死的"场景；`long` 用于"标的是数据"（五千只股票没法一列一只）
- **`code` 一律带市场前缀**：`sh600519` / `sz000001` / `bj920045`。
  `stock_daily`(1040 万行) / `adj_factor` / `etf_shares` 已从 Fuyao 的裸 6 位迁过来。
  新增数据一律过 `sources._with_prefix()` 归一，**不要再写裸码**——混格式会让
  `isin`/合并/派生全部对不上（`derive.py` 里原本有个 `_bare_code`，已删除）。
  迁移方式：`VACUUM INTO` 备份 → 建 `_new` 表 → `INSERT … SELECT` 加前缀 →
  校验行数 → `DROP` → `RENAME` → 重建 `idx_<表>_date`（不用 `UPDATE`，WAL 会炸）。

## 9. 什么时候跑（低频跳过）

| freq | 规则 |
|---|---|
| `D` | 每次都跑 |
| `W/M/Q/Y` | 按 `lag_days` 算"应到哪一期"，`metadata.end_date` 已覆盖就跳过 |
| `SPARSE` | 事件表，按 `sync_log.last_at` + 各自间隔（分红 7 天、股本 90 天） |

`--force` 可跳过判断强制更新。

---

## 10. 数据源

### 10.1 ashareapi（付费，额度制）

key 只在 `.env` / 环境变量 `ASHARE_API_KEY`，代码不存。

| 端点 | 用途 | 频率 | 单次上限 / 独立日额度 |
|---|---|---|---|
| `/v1/stocks` | 全市场清单 → `company` | 每月 | 1 次拿全 5,578 只 |
| `/v1/snapshot-batch` | 当日股本 → `shares_history` | 季度 | 200 只/次 · 200 次/日 |
| ~~`/v1/finance-batch`~~ | ~~三大报表~~ | — | **已停用**（`financials` 表已删，改 `finances`） |

**额度模型**：`total_quota=500000`、`per_min=300`；**每个批量端点有独立日额度**
（`heavy_quotas`），**没有全局日额度**（`daily_quota=null`）。计费：批量 1 次/只；
`market-kline` **500 次/次**；被 422 拒 **0 扣费**；非交易日打 `market-kline` 也 **0 扣费**。

**⚠️ 上游降级的两种表现，都必须防**：

- `ok:false` —— 看起来像"这只没数据"，实际是被限流（`reason=temporarily_unavailable`，
  `retry_after_s=60`）；
- `ok:true` 但**少表**（实测某只只回 `balance`）—— 静默缺数据。

⇒ 取数函数**逐只校验字段齐全**，缺的记失败、**不写半条**。

**续跑**：只抓"库里还没有的 code"，不靠跨天游标；`shares_history` 一次 28 次调用覆盖全市场。

**可用但没接的端点**：`/v1/changedist`（当期涨跌家数，只能对账、不能回补历史，
用来校验 `derive.breadth()` 的口径漂移）。

### 10.1.0 干净库：表必须先于源存在

**真实场景是"表都不存在"**：换机器、灾难恢复、新环境。
源可能一上来就要读"库里已有的最新日期"做增量（`shares_history` 就是这样），
那时表还没建 → `OperationalError: no such table`。

两条约定：

1. **`update.run()` 在调源之前 `ensure_tables()`**：按 `LONG_SCHEMAS` / `STATIC_SCHEMAS`
   建表（幂等），再补新列。**建表不该由人手动 `CREATE TABLE`，也不该等第一次写入**
   （`write_long` 里建表太晚——源已经读过了）。
2. **源读不到表 = 空库**：`SELECT ... FROM t` 捕获 `sqlite3.OperationalError` → 当成
   没有任何已抓日期 → 全量抓。不许把 `OperationalError` 抛给调用方。

⚠️ **这类 bug 本地永远测不到**（本地库一直有表）。测试必须在**全新临时库**上跑
（`tests/datahub/test_clean_db.py`：建表、源当空库、`run()` 建表后再调源）。
同理，"单测过 ≠ 命令能跑"（`table=` 那个 `TypeError`）、"能跑 ≠ 干净环境能跑"。

### 10.1.1 每个源函数**必须**接受 `table=` 和 `**_`

`update.run()` 对**所有**源的调用约定是：

```python
s.func(start=start, end=end, table=<表名>, **s.params)
```

少一个参数就是 `TypeError: <func>() got an unexpected keyword argument 'table'`。
2026-11-29 在服务器上端到端跑才暴露：`share_change()` 只在本地单测里被调过，
签名漏了 `table`，一上真实命令就炸。**新源函数照抄这个签名**：

```python
def xyz(start: str, end: str, *, table: str = "", **_) -> pd.Series | pd.DataFrame:
```

`run()` 实际传的是 `s.func(start=..., end=..., table=<表名>, **s.params)`——**`table` 和 `**_` 都必须收**，少一个就会在真实命令里 `TypeError`（单测测不到）。

### 10.2 Fuyao（同花顺，不限累计调用、只限流）

客户端在 `datahub/sources/api/fuyao.py`（**所有 fuyao 调用只走它**）：
请求头 `X-API-Key`（`Authorization: Bearer` 返回 200 但 `code≠0`，别用）；
限流（HTTP 429 / `code=4001`）按 1/2/4/8 秒退避。

| 用途 | 端点 / dump | 成本 |
|---|---|---|
| `stock_daily` 日更 | `prices/snapshot` 分页（`limit=2000`） | **3 页 / ~2 秒** |
| `stock_daily` 补历史 | `prices/historical-batch` | 单次 ≤**10 码** |
| 历史回补（10 年全市场） | dump `daily-k` | **182 MB / 366 秒** |
| 财务指标（`finances`） | `financials/indicators` | 一季 5,578 次 ≈ 31 分钟（默认关） |
| 除权事件（`adj_factor`） | `corporate-actions/adjustment-factors` | 5,578 次 ≈ 30 分钟（默认关） |

**三条必须知道的坑**：

1. **`date_ms` 是 UTC 毫秒**：直接 `pd.to_datetime(ms, unit="ms")` 会得到**前一天**
   （上海 00:00 = UTC 前一日 16:00）。必须 `tz_convert("Asia/Shanghai")`。
2. **`turnover` 是成交额（元）**，不是换手率；`volume` 是**股**。
3. **`thscode` 必须带交易所后缀**（`600519.SH`），库内是 `sh600519`；
   转换**只许有一份**：`fuyao.to_thscode()` / `to_raw_code()`。

**分页边界**：空页必须**报错**——上游异常/全市场停牌不能被当成"到末尾"静默退出。

**不限累计调用，只限流** ⇒ "全市场逐只抓"是可行的常态操作，**别拿 ashareapi 的额度/降级思路套它**。
`code=3002`（"No adjustment events"）是**这票没有分红**，不是错误。

### 10.3 外部 API（`sources/api/`）

**World Tension Meter 和 XAUS 的 GET 共用浏览器 UA**（`_BROWSER_UA`，一个常量）：Cloudflare 拦 `python-requests`
默认 UA，表现为 403 或返回挑战页后挂住（`ReadTimeout`）。

**非 200 必须抛**（`_get()` 统一做：UA + 超时重试一次 + 非 200 抛 `RuntimeError` 带响应前 120 字）。
**不许写"只在 200 时做事、其余静默 continue"**——那会把 403 吞成"没有数据"。

### 10.4 独立导入（`intake.py`）

`wgc`（WGC 季报 → `cb_holdings`）、`wgc_etf`（WGC 月报 → `gold_etf_holdings`）。
**文件导入表没有日更调度声明**，`update --only` 碰到它们会报错并给出可执行命令；
`registration.hint_for(table)` 是唯一出典。

`registration.load_registry()` 将目标 ID `business` 映射到默认库，测试可注入临时库。
提供方在各自模块声明获取来源和同步计划。注册表校验 `SyncPlan.source_id`，按唯一的生产顺序
装配计划，供执行器、覆盖检查和数据页面查询。来源只声明获取、输出形态和目标数据集。
启用、冻结、事件节流和回填入口属于同步计划；独立导入能力仍由数据集声明。

`Dataset` 声明允许目标和写入表。开放独立导入时再声明输入、校验器、差异规则与写入器。
`Source` 声明目标数据集、
获取方式、输出种类及解析器引用；`Parser` 声明适用的数据集和输入格式。装配拒绝重复
ID 和无效引用。手工原始文件按数据集和格式选择解析器，存在多个候选时由调用方指定
`parser_id`。标准 CSV 解码后和内存标准数据共用校验。

独立导入入口读取 `Dataset.intake` 的开放范围，来源运行直接使用数据集的输入契约。
`intake.submit()` 调用 `pipeline.execute()`。VIX、cn_money 和 stock_daily 日更也调用该入口，先校验整体响应，再按请求
截止日截取，逐表提交并记录已提交行数。独立提交在事务内重算差异，数据与 metadata 整批提交。
日更处理需要校验和逐表 writer，独立预览与提交还需差异规则。日更按数据集的截止日规则执行，
有自然日期的表按请求截止日截窗。日更借用调用方的空闲 SQLite 连接，pipeline 只提交
自己开启的逐表事务，连接仍由调用方关闭。`company` 和 `finances` 沿用各自的写入键，不按自然日截窗。
上市日期只是静态属性，财报报告期沿用来源请求配置；指标值仍按文本保存。
日更同步记录和轮末元数据由 `sync.py` 维护。计划来源必须声明数据集校验和逐表 writer。
`--dry-run` 只调用来源并生成预演报告，保留原响应规模。它与独立导入的差异预览分别执行。

原 `auto` 来源按返回结构分为单值 Series、单表宽表和多目标表。这三类计划来源
均已注册数据集并由 pipeline 处理。
它们共用日期和数值校验。宽表只更新响应中出现的 OHLCV 列，整行空值跳过；
月度统计按月初标签拆为两张单值表，缺失指标跳过，各表单独提交。

长表的日更按 `(code, date)` 检查主键，复用已登记字段和 `write_long()`。股本事件要求
`total_after` 列，ETF 份额要求 `shares` 列，送转事件要求 `dividend`、`bonus` 列。
旧日更长表原样写入响应，当前按请求 `end` 截窗，历史补写可早于 `start`。
事件冷却继续读取 `sync_log`，缺席字段沿用数据库已有值。

回填仅选择声明了 `Schedule.backfill` 的来源，当前为 `shares_history`、`etf_shares`、
`stock_daily` 和 `adj_factor`。每批先执行同一数据集的规范化与校验，再在同一事务写入行
和 `sync_log`。回填范围由来源请求决定，提交后才计数，元数据刷新是独立事务。

WGC 季报与 ETF 月报的手工上传、CLI 和 DataPort 进入 `intake.submit()`。WGC 的数据集由
`sources/manual/wgc.py` 声明，按注册的格式选用 `parsers/` 中的解析器。结果包含规范化数据、
逐表差异、提交计数和来源。失败阶段包括获取、解析、校验与写入。预览用只读连接，
新库路径不会被创建。预览和提交都调用数据集的差异规则；提交在写事务内重新比较，
再更新业务表与元数据。两项 WGC 持仓使用 `core/write.py` 的按日期单值比较，
容差为 1e-9。其他数据集按自身主键、字段和精度声明差异规则。
`run_source()` 在发起获取前校验目标库和执行模式。独立导入仅返回本次来源信息，
不推进日更同步记录或整轮运行状态。单值录入沿用原入口。

`sources/api/fred.py` 声明 FRED `VIXCLS`。日更从该声明取得 fetch 及默认参数，
沿用日期索引浮点 Series、非空 upsert、提交计数和同步逻辑。空 Series 保持跳过及重试。
独立入口使用精确值比较，只写新增和修订。相同非空输入日更仍可计已提交行并推进同步，
独立入口返回零行。独立导入整批与 metadata 原子提交；日更多表源由 update 按表提交，
前面已提交的表保留。货币供应首次登记使用现有库的月频、无市场日历及 12 天发布滞后，后续按观测月份判断覆盖。

`cn_money` 一次获取 `m1_yoy`、`m2_yoy`、`m1_level`、`m2_level`。
标准输入以不重复的月初日期为主键，须包含四个数值字段。空值跳过，有限值按日期新增
或覆盖，已有而本次未提供的日期保留。日更按原顺序逐表提交，全部成功后才推进同步记录。
独立导入在同一事务中写入全部差异及元数据，不推进日更同步记录。

CLI 支持显式导出差异 CSV。数据库提交后发现 CSV 写出失败时，先报告实际提交行数，
再报告产物错误，CLI 退出码为 3。DataPort 返回已提交行数及产物警告，网页显示提交提示。

---

## 11. 写库路径

### 11.1 multi 表：只更新本次返回的列

```sql
INSERT INTO t (date, c1, c2) … ON CONFLICT(date) DO UPDATE SET c1=excluded.c1, c2=excluded.c2
```

**契约**（`tests/test_write_upsert.py` 钉住）：

1. 同一份数据写两次 == 写一次；
2. **缺列不清空**：先写全列、再只写两列，其余列保持原值；
3. 主键语义不变（同一 date 一行）；
4. `single` / `long` 分支不受影响（它们本来就是 `ON CONFLICT`）。

⚠️ **禁止 `INSERT OR REPLACE`**：REPLACE = 删旧行 + 插新行，**本次没返回的列会变成 NULL**。
`csi_all` 的源只回 5 列，正是这样把 `amount`/`turnover` 清成 0 的。

**列熔断**：每次 multi 写入后比较各列非空数，某列从 **>50% 掉到 0** 就打 `[列熔断]` 到 stderr。
整列被清空不可能是正常业务——宁可吵。

### 11.2 日更守卫（`sources/guard.py::write_guard`）

任何"把当前快照当日线写"的源都必须走它。四条闸，返回 `(能不能写, 原因)`：

1. `trade_date` **就是今天**（周末/节假日接口会回上一个交易日的 `timestamp`）；
2. 今天**已收盘**（≥15:30）——盘中写进去是半天的量；
3. `trade_date` **是交易日**（快照在非交易日仍回 `timestamp=今天`，但值是上一交易日收盘）；
4. 库里**已有该日或更新**（边界 `>=`）→ 跳过（幂等，重复跑不写重）。

**判据**：问一句"这个源每一行的日期从哪来？"——来自**数据本身**（有 `date` 列）不需要守卫；
来自**"现在"**（快照/实时行情）**必须**走。

### 11.3 日更入口：先补历史、再取最新（`fuyao.stock_daily_sync`）

`stock_daily` 数据集校验交易所代码、无时区日期、`(code, date)` 唯一性和价格数值，
再将不晚于请求 `end` 的行交给 `write_long()`。同次日更获取的历史缺口行也参与，
无需达到请求 `start`。收盘价必须存在，其他数值字段可缺失；已有价格和成交量单位沿用来源。


1. `find_gaps()` 找缺口（**含中间的洞**，不只是尾巴）；
2. `historical_batch()` 补（每批 ≤10 码）；
3. 取 `prices/snapshot` 当天，过 `write_guard`。

⚠️ **只看 `MAX(date)` 查不出"中间缺一天"**：`stock_daily` 曾"11-18 有、11-19 无、11-20 有"，
`MAX=11-20` 完全正常。

---

## 12. 派生量

### 12.1 注册表（`derive.DERIVED`，10 条）

| 派生量 | 列 | 依赖 | warmup | 落位 |
|---|---|---|---|---|
| `breadth` | `adv/dec/…` | `stock_daily` | `warmup_days=400` | 交易日 |
| `market_cap` | 按标的的单日截面（元） | `stock_daily` / `shares_history` | 必须显式指定 `end` | 截面索引为请求日 |
| `dividend_yield` | 3 列 | `adj_factor`/`stock_daily`/`shares_history` | `warmup_years=0` | 年 Y → Y+1-01-01 → ffill |
| `etf_group_shares` | `sse50/csi300/csi1000` | `etf_shares` | `warmup_obs=2` | 观测日（不 ffill） |
| `etf_dispersion` | `dispersion` | `etf_shares` | `warmup_obs=2` | 观测日 → `daily` |
| `size_flow` | `flow` | `etf_shares` | `warmup_obs=2` | 观测日 → `daily` |
| `national_etf` | `net` | `etf_shares` | `warmup_obs=2` | 观测日 → `daily` |
| `national_etf_event` | `event` | `etf_shares` | `warmup_days=120` | 日频 0/1（头部为 0） |
| `cb_gold_buy` | `flow` | `cb_holdings` | `warmup_obs=3` | 稀疏（可见日） |
| `etf_flow` | `flow` | `gold_etf_holdings` | `warmup_obs=3` | 稀疏（可见日） |

**约束**：

- **不进 `metadata`**：派生量不落表、没有 `sync_log`；塞进 metadata 会让 `check` / `/data`
  分不清"缺表"和"该现算"。
- **`series_map` 认名字**，返回 `{名:列: Series}`，与普通表**形态同构**。
- **通用业务派生量也在 `DERIVED` 里**：`shared/utils/features.py` **已删**，别再往那儿加特征；派生的唯一出口是注册表 + `series_map`。
- **消费方不许直接 `import fin.derive`**：一律走 `port` / `series_map`
  （否则"装配"在第二处发生，两条路必然漂移）。
- **窗口不变量**：`func(start, end)` 恒等于 `func().loc[start:end]`。
- **warmup 三种单位**（`days` / `obs` / `years`），按"这个量要多少历史"选，不搞全局常量：
  pct_change 只要 1 个观测、60 日滚动分位要 60 个、**差分要"上上个"作基准**（所以是 3 不是 2）。
- **`depends_note` = "什么条件下这个数会变味"**（换源 / 改口径 / 分组变了 / 用当前股本近似），
  改派生量前先读它。

### 12.2 `dividend_yield` 的口径与对齐

| 口径 | 规则 | 为什么 |
|---|---|---|
| 单位 | **百分数**（2.1258 = 2.13%） | 与其它收益率列一致，不要再 /100 |
| 归年 | 按**除权日**归年，不是报告期 | 与报告期口径的表不可直接比（年报分红多数次年除权，两套口径错开一年） |
| 市值加权分母 | **全市场**（不分红股分子记 0、分母照算） | 否则退化成"分红股平均" |
| 中位数 | **只统计分红股** | 掺入 0 会把中位数拉到 0 |
| 股本 | **该年最后一个交易日时点的股本**（as-of `shares_history`）；没有更早记录时用该股**第一条**记录兜底 | `stock_daily` 不含退市股 → 幸存者偏差 |

年 Y 的值对齐到 **Y+1-01-01**（年 Y 的除息日全落在 Y 内，数据到 Y+1 才完整），再 ffill 到日频。
这是"数据期→可见日"的换算，与 `lag_days` 同类，**归适配层**。
它**只挂 causual.ashare**（算一次 3.7 秒，状态层不用）。

**全市场分红数据只能从 Fuyao / 交易所公告来，不能用 ashareapi**（`/v1/dividend` 已停用）。

默认模式返回整数自然年索引与上述三个业务字段。`year` 选择单年，年份不存在时抛 `KeyError`。
`start/end` 只筛结果年份，年中的 `end` 仍可能读入该日之后的记录。
取价日及以前缺少有效股本时，默认模式可用个股首条有效记录兜底。

直接调用 `dividend_yield(asof="YYYY-MM-DD")` 可指定计算截止日，包含当日。价格、除权事件和股本记录均按
各自的 `date` 截断。每股每年取截止内最后一条有限且为正的收盘价，匹配该取价日及以前的有效股本。
停牌股沿用最后有效收盘，截至当日的本年现金分红按同年送转折算到该收盘价的每股口径。
无分红股票的现金按 0 计，有有效价格和股本的股票进入加权分母。缺少适用股本的股票仍可计入分红股中位数和数量。
整年没有可用加权分母时，加权收益率为缺失。

显式模式沿用自然年索引，新增以下字段。

| 字段 | 含义 |
|---|---|
| `calculation_end` | 截止日与该年 12 月 31 日中较早的一日 |
| `is_partial` | 截止所在年尚未到 12 月 31 日。该标记表示截断边界 |
| `n_priced` | 有有效收盘价的标的数 |
| `n_with_shares` / `n_missing_shares` | 有价标的中可匹配有效股本的数量和缺失数量 |

只返回有有效价格的年份。表中没有公告时间或历史版本，`asof` 按现存记录的事件日期计算，
事后修订仍可能改变历史结果。注册表、DataPort 和 adapter 继续使用默认模式，年度对齐规则保持原样。
年度股息率只对年度候选收盘计算市值。

### 个股市值截面

从 `DataPort.series_map(["market_cap"], end="YYYY-MM-DD", codes=[...])` 查询绑定数据库，
每个标的返回一条 `market_cap:<代码>` Series。索引为请求的截面日期。
`end` 必填，`start` 可省略或等于 `end`，日期范围请求会报错。
标的筛选下推到价格和股本读取，缺股本时仍返回该代码，市值为 NaN。

内部截面保存实际取价日与股本匹配日。停牌或未交易日取最近的有限正收盘价（元/股），
乘以实际取价日能匹配的有限正总股本（股），市值单位为元。年度股息率继续按自然年分别取价。

### 12.3 已知欠账：`etf_group_shares` 的 `0.0`

某组当天**没有观测**时会被写成 `0.0`（pandas 对全 NaN 求和的默认行为，旧 `sum(axis=1)` 的遗产），
2016 年共 **162 格**。这不是"少一个值"，而是**伪造了一次 −100% 下跌再 +∞ 回升**，
会污染 `ETF_DISPERSION` / `SIZE_FLOW` / `NATIONAL_ETF` 的 2016 段（HMM 训练区间）。

**修复方式**：`reindex` 到观测日并集后**保持 NaN**，不要 `fillna(0)`。
⚠️ 修它会让特征变 → 标签变 → **边快照失效**，**必须同轮重拟合 + 重估 edges，不能单独改**。

### 12.4 为什么不入库

估值入库约 5000×2500×4 个浮点 ≈ 3 GB，且都是可推导量；一旦入库就要操心"股本变了要重算历史"。

---

## 13. 新鲜度与缺口检查

### 13.0 运维视角：`port.data_health()`（唯一的新鲜度裁决）

`freshness()` 服务**因果卡**（字段与输出保持不变）；运维判"该不该报、报几级"用
`data_health()`。两份判据**只在数据层定义**，service 不再自带阈值。

每表一行，**不静默跳过任何一类**（旧 `freshness()` 跳过的 `W` / `SPARSE` / 空表，
在这里都变成有结论的行）：

| 字段 | 说明 |
|---|---|
| `table` / `freq` / `lag_days` / `kind` | metadata 原值 |
| `expect` / `actual` | 期望覆盖日 / 实际覆盖日 |
| `empty` / `missing_meta` | 空表 / intake 登记了但库里没有 |
| `stale` / `overdue` / `days_behind` | 落后 / 超宽限 / 落后天数 |
| `category` | `auto` 启用源 · `manual` 手工导入 · `on_demand` 源存在但不启用 · `frozen` 有意停更 · `static` · `eav` · `unknown` |
| `level` | `ok` / `watch`（落后但在宽限内，**别报**）/ `alarm` |
| `text` | 可直接展示的原因（手工表带 intake 提示） |

**监控范围** = `metadata` 表 ∪ 手工导入表 ∪ **源注册表里出现的所有表**。
只按 metadata 遍历会漏掉"源登记了、表没建/元数据丢了"——那正是抓取会失败、检查也没有它
的情形。冻结源缺表不算问题（`level=ok`）。

判据（一处定义）：

```
expect   D=上一交易日  W=上一完整周周日  M=上月月末  Q=上季末  Y=上年末
         SPARSE 不用周期，改看 SPARSE_MAX_AGE（默认 90，shares_history 180）
overdue  D: 交易日落后 > ceil(lag*5/7)+2      ← 交易日走共享日历，不用 bdate_range
         W: 落后 > lag+7（日历天；漏一期正常，漏两期才报）
         M/Q/Y: today > expect+lag（严格大于，发布日当天入账算正常）
空表     stale=overdue=True，原因"还没有数据"——运维必须看到
frozen/static/eav  level=ok，text 说明为什么不算过期
```

**单位**：`lag_days` 是**日历天**（发布宽限）；日频的"2 个交易日余量"是**交易日**。
收盘边界用 `last_closed_trading_day(raw_now)`——传**带时刻**的 now，归一化会把 16:00
变成 00:00，于是"当天未收盘"退回上一交易日，少算一天。

日频/周频用"落后多少"而不是 `today > expect+lag`：这两档的 `expect` 每天都在前移，
`today > expect` 永远不成立，照搬会让它们**永远不报**。

### 13.1 两个布尔量（`fin.check.freshness`）

| `stale` | `overdue` | 含义 | 动作 |
|---|---|---|---|
| False | False | 已是最新 | 无 |
| True | False | **不可抗力**：源还没发布，在 `lag_days` 宽限内 | 等，不报警 |
| True | True | **忘记更新**：宽限**已过**（严格大于截止日）还没到 | 报警 |

`expect` 按 `freq` 推：`D`=上一工作日、`M`=上月月末、`Q`=上季末、`Y`=上年末；
`W` / `SPARSE` **有意不判**。每行带 `freq` —— 下游要筛月频表就**看这个字段**，
**不要维护手写清单**（`MONTH_TABLES` 已经漂过两次）。

**约束**：

- **`lag_days` 的权威来源是 `update.FREQ_HINT`**，不是 `metadata` 那一列：
  `_ensure_meta` 每轮都会用 `FREQ_HINT` 覆盖 `metadata.lag_days`，
  所以**手改 `UPDATE metadata SET lag_days=…` 会被下一轮冲掉**。
- **`lag_days` 同时承担两个职责**：①对齐日（数据何时可见）②新鲜度宽限。
  **设大了是双重损失**：既推迟可见（前视风险 / 历史对齐整体后移），又推迟报警。
- `lag_days ≥ 周期长度` 时 `overdue` **永远为 False**（`expect` 随今天往前滚）——
  低频表的 lag 不能设得比周期还长。
- 严格 `>`：`expect + lag` 当天是**发布截止日**（数据可能收盘后才入），当天不算 overdue。
  连带：`lag=0` 的日频表在严格 `>` 下**永远不会 overdue**，靠 `stale` 报。
- `static` / `eav` 跳过（没有日期轴）；**冻结表**（`Source.frozen=True`）也不进，
  否则同一张表 `freshness` 说"有意停更"、`check` 说"缺 N 天"，两处结论打脸。

### 13.1.1 「有意停更」和「手动节奏」是两件事

`enabled=False` 表示「**手动节奏**」（不参加每日全量，如 `shares_history` 季度跑、
`adj_factor` 按需回填），**不等于** `frozen=True`（**有意停更**，上游没了）。
两类表都要被 `check` 检查；只有 `frozen` 才跳过。

`Source` 的两个字段：

| 字段 | 含义 | `check` / `freshness` |
|---|---|---|
| `enabled=False` | **手动节奏**：不参加每日 update | **照旧检查** |
| `frozen=True` | **有意停更**：上游没了（`exports_yoy` / `industrial_yoy` / `geopolitic_risk`） | 跳过，并在 stderr 打一次清单 |

判据：`_frozen_tables()` = **所有源都 `frozen=True`** 的表。
把它们混成一个布尔，会让手动节奏的表**悄悄不被检查**（守卫形同虚设）。

### 13.2 `find_gaps`（`fin.check`）

```python
find_gaps(table, *, lookback=None, max_age_days=None, today=None, path=None) -> dict
# {"table", "freq", "missing", "stale", "expected_latest", "non_trading"}
```

**约束**：

- **不吃 `lag_days`**：宽限是 `freshness` 的语义，不是"数据缺"。只报事实，调用方自己套宽限。
- **低频表按周期比，不按日期相等**：`M/Q/Y` 的数据日期是"披露日/月末"之类的任意一天，
  逐日比会把整月算成缺口。
- **窗口起点不早于表首日**：表还没建的时候不算缺口。
- `lookback` 默认**按频率**：`D` 60 个交易日、`W` 26 周、`M` 24 月、`Q` 8 季、`Y` 5 年。
- **`today=None`** 可指定"今天是哪天"。⚠️ 传 `"2026-11-20"` 会被当 **00:00（未收盘）**
  → 退回前一个交易日；要表达"已收盘"就带时间（`"2026-11-20 16:00"`）。
  **测试必须传**，否则结果随真时间变、一天红一次。
- **`non_trading`**（库里有、但不是交易日）：**只查 `market=CN` 的 `D` 表**。
  美股/全球序列本来就有非交易日数据（`fed_rate` 每日历日都有值、FRED 美股假日照发、
  `world_tension` 是新闻指数）；`W/M/Q/Y` 的日期是周期末日，落在周末正常。
  判定走 `is_trading_day`（交易所日历）——A 股有**调休开市**、也有**节假日休市**，
  `weekday() < 5` 是错的。
- **交易日历只有一份，在 `shared/utils/trading_calendar.py`**
  （`trading_days` / `expected_periods` / `is_trading_day` / `last_closed_trading_day`）。
  datahub 只 import、**不再定义**——曾因同名函数覆盖（`trading_days` 两份），
  17 张日频表的缺口检查整体失效而页面只显示一条"日历失败"。

### 13.3.0 `data_health()` 的定位

`data_health()` **返回已登记数据表的覆盖情况与新鲜度判定**（每表一行）：
`ok` / `watch` / `alarm` = "已覆盖" / "落后但在宽限内" / "该报了"。
**消息级别、阻塞与静音由调用方决定**——数据层只给判定，不做通知策略。

### 13.3 `check.run()` 的报告

`run(path, recent_days=90, today=None) -> DataFrame`，每行带 `status`：

| status | 含义 |
|---|---|
| `data` | 数据真有问题（缺数 / 停更 / 重复 / 空值） |
| `warning` | **只有**非交易日脏数据 |
| `check_failed` | **检查本身没跑成**（日历失败），不是数据问题 |

报告三档：`非交易日数据 N 天` / `最新停在 X，应到 Y` / `近期缺 N 天` + `历史缺口 N 天`。
`unacked(missing, acked, freq)`：`D` 按日、`M/Q/Y` 按周期过滤已登记缺口。

⚠️ **分工**：`check` 报"数据缺了没"（事实）；面向用户的**到期告警文案**在
`service/ops/states/data.py::overdue_tables`（它自己套 `lag_days` 宽限）。两边都不许吞掉对方。

---

## 13.4 抓取节奏：放 `Source`，按源全部表判断

### 13.4.1 两个字段

| 字段 | 谁用 | 语义 |
|---|---|---|
| `min_interval_days` | **事件型源**（`freq=SPARSE/EVENT`） | 抓取间隔（天）。`shares_history=90`、`adj_factor=365`、其它事件源默认 30。**周期表（D/M/Q/Y）不要设** — 它们按"当期是否已覆盖"判 |
| `declares_unchanged` | 能**明确确认"没有新增"**的源 | 返回空表时记 `无新增`（进 `report.unchanged` 并推进 `sync_log`）。盘中/未收盘类源**不要开** |

**为什么节奏放 `Source` 而不是 `metadata`**：它是"抓取策略"，不是数据属性；
放 metadata 会让 schema 多一列只为两三个源服务。本轮**不改 metadata schema**。

### 13.4.2 触发规则：按该源**全部表**判断

多表源（`table="a|b|c"`）以前只看 `tables[0]`——首表覆盖了就整源跳过，后表永远补不上。
现在：**任一张表"应到而未到" → 调一次**，`details.triggered_by` 记落后的表；
全部已覆盖才跳过（`msg` 写明哪张表覆盖到哪天）。

`sync.py` 负责选源、`--force` 和 `--dry-run` 的控制、调用与写入，
并维护 `sync_log`。抓取到期判定与写后覆盖核对都使用本轮更新连接：
抓取前读 `metadata.end_date`，事件型表读取 `sync_log.last_at`。
写入后从 metadata 读取频率和发布滞后，再查询周期表的实际 `MAX(date)`。
更新器在轮末刷新 metadata。
两次读取共用应到期和观测期计算。`check/coverage.py` 负责消费端的新鲜度，
使用它自己的判定口径。

### 13.4.3 比较**观测期**，不是原始日期

`cn_money` 写的 `m1_*` 用**月初标签**（`2026-10-01` 代表 10 月），而"应到"是期末
（`2026-10-31`）。直接比日期会把"已有 10 月数据"判成未覆盖 → **反复抓**。
所以比较 `date.to_period(freq)`：月初 / 月末标签同属一期即算覆盖。
**库里的日期标签保持不变**（不要改成月末）。

### 13.4.4 报告：`UpdateReport` 的计数口径

| 字段 | 含义 |
|---|---|
| `ok` | 源被调用、**写入并提交**的次数 |
| `failed` | 失败次数 |
| `skipped` | 按策略**未调用**（已覆盖 / 事件源未到间隔） |
| `unchanged` | 被调用、且源**明确确认无新增** |
| `rows` | 已提交行数，含失败源已提交的部分 |

`details` **每源一条**：`table`（保持 `s.table` 原样）/ `status`（`ok`/`跳过`/`无新增`/`失败`/`dry`）
/ `rows` / `msg` / `tables` / `triggered_by` / `partial` / `kind`。

- **`partial`**：调用之后**仍落后**的表（列全空 / 最新有效值停在旧期）——如实说"调用了但没补齐"，
  **不拿总行数冒充每表成果**。
- **多表源逐表 commit**：后表失败时前表已落库 → 记 `失败` + `partial`，且**不推进节流**
  （下次仍会重试）。
- **`sync_log` 只在真正提交成功、或明确确认无新增时推进**；空结果（原因未确认）、失败、
  部分写入都**不推进**——否则"盘中返回空"会被永久压住。
- **空结果默认 = `跳过`（原因未确认）**：`declares_unchanged` 只有"源能**证明**没有新增"时才开。
  例：`share_change()` 会吞掉个别标的异常继续跑，**有失败时也返回空**——那种空不能被当成
  "确认无新增"，否则失败标的会被节流永久压掉。所以 `shares_history` **不开**这个开关。
- **`committed`（新字段）**：表 → 本次**真正 commit 成功**的行数。多表源逐表 commit，
  第二表失败时第一表已落库 → `status=失败`、`rows`=**已提交行数合计**（不是 0）、
  `committed={"m1_yoy": 2}`、`partial=["m1_level"]`（仍未覆盖）。
  `committed` 与 `partial` **不混用**：前者是"已写进去的"，后者是"还没补齐的"。
  失败时 `rollback()` 当前未提交的写入，保留已提交的表；`sync_log` 不推进（下次重试）。

### 13.4.5 `--force` 的边界

`--force` **只绕过到期判定**（`_source_due`），**不绕过选源**：`--only` 之外的源、
`enabled=False` 的源、手工源（走 `intake`）都不受影响。

## 13.5 事务边界：谁提交、何时可见、失败保留什么

### 13.5.1 两个单元，一个提交者

写入的**实现**在 `core/write.py`（接收连接、**不提交**）；**提交者**是 `run()` / `backfill()` /
`intake.cli` / 服务层写入口。`write.py` 里只有 `upsert_single` / `write_frame` 自带事务（它们被 service/intake 直接调用）：

| 单元 | 内容 | 提交点 |
|---|---|---|
| **数据单元** | `write_multi` / `write_long` / `write_static` / `write_eav` 的写入 | `run()` 里 `con.commit()` |
| **同步单元** | `sync_log`（`_mark_synced`）+ `metadata.note`（`_apply_note`） | 数据提交后**再一次** `con.commit()` |

long/static writer 使用单条 DDL 语句，建表、补列、索引与行写入参与调用方的事务。
`run()` 的结构化写入和 `backfill()` 的每个批次在调用 writer 前显式开启事务。
`ensure_tables()` 在抓取前使用没有挂起事务的连接，独立提交准备阶段的表结构，
让源函数可以从另一条连接读取初始结构。

多表源是**逐表提交**（后表失败时前表已落库），全部成功后写同步单元并一次提交。

### 13.5.2 失败保留什么 + `stage`（按阶段说，不要一概而论）

| `stage` | 含义 | 库里保留 | 下次会不会重试 |
|---|---|---|---|
| `source` | 还没拿到数据（源函数抛错 / 超时） | 无写入 | 会 |
| `data` | 写入阶段失败 | `rollback()` 本次未提交部分；**已提交的表保留** | 会 |
| `sync` | **数据已提交**，写 `sync_log`/note 失败 | 数据保留；同步记录**未提交** | 会（`sync_log` 没推进） |
| `meta` | 收尾的元数据刷新失败（数据与同步记录都早已提交） | 全部保留 | **视情况**：周期源可能因"已覆盖"而跳过 |

计数一律**提交成功之后**才累加：数据 `commit()` 成功才进 `committed`/`rows`；
回填每批 `commit()` 成功才 `written += n`。

**`sync` 之后的失败不撤销同步记录**：`meta` 阶段失败时 `sync_log` 已在库里，
周期源下次可能按"已覆盖"跳过——所以 `meta` 失败单独报一行（`table="<metadata>"`），
**不要**用"任何失败都不推进 sync_log"来理解它。

### 13.5.3 `backfill` 的批单元

一批 = 一个事务：`write_long()` + `_mark_synced(commit=False)` + `commit()`。
`refresh_metadata` 是**独立单元**（失败只 warn，不回滚已落库的数据）。
开头的 `_ensure_meta(commit=True)` 在任何写入之前，此时无挂起事务（提交是 no-op）；
收尾在 `finally` 里 `_ensure_meta(commit=True)` + `refresh_metadata(commit=False)` + `commit()`
（此时无挂起写入）。

### 13.5.4 手工写入

`upsert_single()` 和 `write_frame()` 自行打开连接和事务。数据写入与
`_bump_meta()` 更新的元数据起止日在同一事务中提交，任何一步失败都会回滚。
`intake --load` 在初始化基础表结构后，将导入行与元数据刷新纳入同一个事务。

## 14. 取数入口与缓存

- **`get_data(panel)` 是全系统唯一取数入口**，只在装配点调（`*/cli.py`、`service/**`、
  `*/web/routes.py`）。核心代码（`port` / `pipeline` / `features` / `analysis`）**只接收 DataFrame**。
  有静态测试钉住（`tests/cross/test_layering.py`），且带**反向校验**：
  "定义处"与"至少一个装配点"都必须真的存在，否则检查器会"永远绿"。
- **面板缓存不在本层**：进程内缓存已迁到 `service/panels.py::PanelService`，
  按 `PRAGMA data_version` 做全库失效（跨进程提交可见），见 `service/DESIGN.md` §3.2。
  数据层只负责构建 DataFrame（选列 / `lag_days` 推后 / 预热 / 派生量 / 截窗），
  `run_update()` 不再反向调用 `clear_cache()`——写入本身就让版本号变化。
  **边界**：多 worker 各一份；别的进程写库**不会**让它失效。
- `series_map(names, start, end, codes)` 三个参数**都落到 SQL**；`codes` **只对 long** 有意义，
  打到其它 kind **告警并忽略**（静默忽略 = 调用方以为筛过、实际拿全量）。
- **窗口不变量**：`get_data(p, start, end) == get_data(p).loc[start:end]`——
  每列在 adapter 的 `_WARMUP` 里声明往前多取多少天（0/10/45/130），取完再切。

---

## 15. 失败分类与重试（`sources/retry.py`）

| kind | 典型异常 |
|---|---|
| `transient` | `requests` 的 `ConnectionError`/`Timeout`/`ConnectTimeout`/`ReadTimeout`、`TimeoutError`、`ConnectionResetError`、`ssl.SSLError`、`urllib.error.URLError`、`http.client.RemoteDisconnected`、**`pandas_datareader` 的 `RemoteDataError`**、HTTP 5xx / 429 |
| `structural` | 解析失败、列名对不上、`KeyError`、认证失败、源返回空但本不该空、schema 变了 |

**约束**：

- 按**异常类型**判，不靠字符串（`type(e).__name__` 当兜底也不行）。
- **拿不准一律 `structural`**：宁可吵，不可静默。
- `RemoteDataError` **不继承** `requests` 异常（内部包 `urllib` 的 `HTTPError`）——必须按类名单独认，
  否则 FRED 的报错会被判 structural，降级失效。
- `call_with_retry(fn, retries=2, delays=(1,3))`：**只对 transient 重试**，structural 直接抛。
- `UpdateReport.all_transient`：有失败且**全是** transient 才 True（没失败 = False）。
  上层据此决定 error 还是 warn。

---

## 16. 已知限制与陷阱

| 项 | 说明 |
|---|---|
| `industrial_yoy` / `exports_yoy` | akshare 只有财经日历接口，数据停在 2025-08（`enabled=False`） |
| `geopolitic_risk` | FRED 无此序列，旧数据冻结；新数据用 `world_tension`（2026-03-23 起） |
| `world_tension` 口径 | 是**换测量**不是换数据源：**不做缩放**拼接；2026-03-23 之前是 NaN（预期） |
| `share` 类字段 | `statsmodels/table` 里的股本用**当前**近似，越往前越不准 |
| `adj_factor` | 回填**只增不改**：源函数只返回它认识的列，别让新字段把旧行清空（曾把 985 行配股清成 0） |
| `finances` | EAV 表（**不能 `read`**，4 列主键 + `value` TEXT）；`metadata.freq` 被写成 `D`（原始是季报），解冻后会天天报缺口 |
| EAV 登记 | "这张表是不是 EAV" **只认 `core/schema.EAV_TABLES`**，`metadata.kind` 只是缓存；**不要靠列名/形态去猜**（猜法一改就漏） |
| FRED 单点 | `vix`/`usdcny`/`usd_index`/`fed_rate`/`real_yield_10y` 全在 FRED 一家，一次抖动 5 表同时失败；按源归并**未实现** |
| `--backfill` | 主块必须在**文件末尾**（否则 `--backfill` 先执行、`NameError`）；**新增模块级函数不要往它后面追加** |
| 新鲜度类测试 | 阈值按**日历日**算：长周末/长假后会**假红**（5 天阈值遇上三天连休），见红先算工作日 |
| 备份 | **不能直接拷 `.sqlite`**：WAL 里有未落盘的页，要用 `sqlite3 .backup` 或 `VACUUM INTO` |

**不要做的事**：

- 不要回填 `dividend` 表（已并入 `adj_factor`；两边冲突时以 `adj_factor` 为准、`plan` 留空）。
- 不要在 `etf_group_shares` 里 `fillna(0)`（见 §12.3）。
- 不要把 ETF 代码/分组写进 adapter（分组知识只在 `derive._ETF_GROUPS`）。
- 不要用 `INSERT OR REPLACE` 写 multi 表（见 §11.1）。
- 不要回填 `dividend` 表（已并入 `adj_factor`；两边冲突时以 `adj_factor` 为准、`plan` 留空）。
- 不要为"宏观覆盖更全"把 `shibor3m` 加回来（源数 34→33 是刻意的）。
- **不要拿 GPRC 去补 `world_tension`**：两套尺子拼起来比缺一段更糟。

---

## 18. 股本变动历史（`shares_history`）

### 18.1 只有一类行：事件

| 列 | 含义 |
|---|---|
| `code` / `date` | 证券 + **股本变动生效日** |
| `event_code` / `event_type` | 变动原因编码（如 `015011`）+ 中文（如 `转增`） |
| `delta_total` | 与**上一笔**的总股本差（第一笔为 `NULL`） |
| `total_after` / `float_after` | 变动后总股本 / 流通股本（**股**） |

**没有 `kind` 列**。2026-11-28 之前曾用 `kind=base/event` 把"当期快照"和"历史事件"
混在一张表里——那是**为省事做的临时凑合**：5,578 行 `base` 全在 2026-11-14、
`event_code`/`event_type` 全空，`dividend_yield` 靠它兜底权重。

后果很具体：**2026 年新旧股息率"完全一致"是数据重叠造成的假象**
（清掉 `base` 重算后是 +0.01%，见 §18.5）。现在快照不再是"另一种行"——
它就是**最后一笔事件**。

### 18.2 三条口径（错一条就静默错）

1. **`定期报告` 不是变动**：约 **58%**（149,865 / 257,357 行）是季报/半年报/年报的例行快照。
   写进去会让股本曲线变成一堆平线，`delta_total` 也失真。**必须剔掉。**
2. **单位 ×1e4**：源是**万股**，库是**股**。600519 的 125,008.16 万股 = 1,250,081,601 股，
   与库内快照**逐股一致**（三个标的都核过）。
3. **代码按代码段加前缀**：`920xxx` / `43|83|87|88` → `bj`、`6xx` / `900` → `sh`、
   `0|3` / `200` → `sz`。**不能按首字符猜**（`920xxx` 首字符是 9，会猜成 sh）。
   86,089 行是前导零代码（`000001`），读 csv 时必须 `dtype=str`。

`delta_total` = 与**上一笔** `total_after` 的差；第一笔没有上一笔 → `NULL`
（硬填 0 会把"上市"记成 +0）。

### 18.3 `freq = SPARSE`（不是 Q）+ **显式的过时阈值**

事件表没有"每季该有几行"的概念。设成 `Q` 时 `check` 会报**「同季多行 141 期」**——
那是正常的（一股本一季可以有好几笔）。

`SPARSE` 只剩一个判断：**"最久多久没新增算过时"**。
阈值必须显式登记（`SPARSE_MAX_AGE` / `lag_days`）——**不写阈值，等于没人管它会不会悄悄停**。

| 表 | 阈值 | 依据 |
|---|---|---|
| `shares_history` | **180 天** | 巨潮正常季度内有新增；半年没动静一定是源坏了 |
| 其它 SPARSE 表 | 90 天（兜底） | `SPARSE_MAX_AGE_DEFAULT` |

实现：`check.coverage.SPARSE_MAX_AGE`（表级字典）+ `find_gaps` 的 SPARSE 分支；
`run()` 报 `最新停在 X，超过 180 天未更新`。**改阈值也改 `metadata.note`**（人看得到）。

### 18.4 首次回填 vs 增量

| 场景 | 用什么 | 成本 |
|---|---|---|
| 首次回填（1990 起全历史） | `python history/legacy_code/intake_shares.py …`（**一次性脚本在本地 `history/legacy_code/`，gitignored 不入库**） | 约 20 秒 |
| 日常增量 | `python -m datahub.sync --only shares_history --force`（**`--force` 必须带**：否则会被 90 天频率判断跳过，且不报错） | 5,658 只 × ~0.4s **串行 ≈ 40 分钟** |

⚠️ **不能多线程**：akshare 的巨潮接口内部用 `py_mini_racer`（V8）算请求签名，那个引擎
**不是线程安全的**——8 线程实测直接 **native crash**（`mini_racer.dll` 栈溢出，进程挂掉，
不是可捕获的异常）。所以 `WORKERS = 1`，串行约 40 分钟；要加速只能换进程池
（每进程独立 JS 上下文），没做。

**限量验证**（不跑全市场）：

```bash
python -m datahub.sync --only shares_history --force --param max_codes=20
# --param 只影响本轮，不改 SOURCES 注册值；值都是字符串，源函数自己转类型
```

### 18.4.1 源的证券范围 = `company` 表（**这是个真限制**）

`share_change()` 抓取时遍历的是 `company` 表的代码（**5,580 只**）。
**不在 `company` 里的证券不会被抓**——主要是 **B 股（76 只）**和个别特殊代码。

2026-11-29 从本地全量 csv 回填时，这些 77 只的 **1,626 行**是补进去的；
但**源本身不覆盖它们**，重装 / 换机器后这批行会缺。

**是否扩展：暂定不做**——B 股不在 A 股股票池内，`company` 不该为它扩。
真需要时再改（改用全市场快照拿代码列表，而不是 `company`）。

### 18.4.2 `--only shares_history` **必须带 `--force`**

```bash
python -m datahub.sync --only shares_history --force     # ✓
python -m datahub.sync --only shares_history             # ✗ 静默跳过
```

不带 `--force` 会被 90 天频率判断跳过，输出 `汇总: 跳过 1`，**而且不报错**——
看起来像"跑完了"，实际一条都没抓。首次回填、重建、换机器都属"现在就要跑"，必须带。

**数据文件不进 git**（`data/` 是 gitignored，30 MB csv + 9.5 MB parquet）。
换机器要单独拷；`README.md` 在数据目录里写明字段口径。

**跳过的行必须喊出来**：87 行是**深 B 老代码段**（`201872` 一类），不在 A 股池里，
`to_prefixed` 返回 `None` → 不写库。`intake` 结束会打一行
`⚠️ 跳过 87 行：深 B 老代码段（201872 一类，共 87 个代码），不在 A 股池 → 不猜前缀、不写库`。
**不给 `201xxx` 补规则**：猜一个前缀写进库，将来做全市场统计会把 B 股算进去，
而且没人会想到要剔除——**静默跳过和静默写错一样危险，只是方向相反**。

**库里 `company` 没有的证券照写**（`shares_history` 是 long 表，按 `code + date` 取，
不依赖 `company`）：事件行涉及 5,657 只，其中 **77 只** `company` 里没有
（**76 只 B 股** + 1 只 `sh689009`，共 1,626 行）。过滤会让"这只股票有过股本变动"
这个事实丢失；以后补 `company` 时这些行**直接就位**，不用重导。

### 18.5 连带影响：`dividend_yield` 的权重

权重从"当前股本快照"改成**该年末时点的股本**（`_asof_shares()`），
早年股息率因此被修正——**2016 年偏低 25.7%、2020 年 12.8%**，逐年收敛到 0。
逐年的新旧对照表属**变更证据**，已迁到 `history/archive/events/`。

存储实现集中在 `core/`，独立加载 SQLite 和表结构。DataPort 的读方法使用自身绑定库。日更、回填和文件导入分别拥有提交事务。

检查入口位于 `check/`，派生注册位于 `derive.py`，通过 core 连接读取数值。获取重试在 `sources/retry.py`。

`sources/manual/monthly.py` 声明两个标准导入数据集。股票融资接受月初和月末，内部人净增持接受月末。
数据与 metadata 同事务提交，差异比较按日期，覆盖时不删除未提供的历史；不推进日更同步或整轮状态。
`Dataset` 的输入契约独立于抓取来源。文件入口按数据集查询，WGC 旧命令标识是数据集别名。
