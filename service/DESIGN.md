# service 设计文档

> **更新日期：2026-11-29**　｜　使用说明见 [`README.md`](README.md)　｜　项目总览见 [`../README.md`](../README.md)

---

## 1. 定位

服务层做两件事：

1. **装配与框架**：把各模块的页面挂上来、把模块能力收成端口、提供鉴权与错误处理。
2. **运维**：状态机保证"抓数 → 检查 → 出卡"这条链路每天走完，并把结果摊在网页上。

它**不含业务逻辑**——因果计算在 `causual`，取数在 `datahub`。

抓取状态先调用 DataPort 的只读查漏阶段，再交还 DataPort 执行 Service 给出的逐源显式窗口；
重试重新查当前库，不另建持久状态、结果队列或迁移。缺口计划随 Fetch 日志/运维
消息可审计，无法确认不阻塞其他来源。已声明按周期回补的源不依赖旧窗口；
保留旧游标只给仍按源自身策略运行的来源。抓取后的 Validate 契约不变。

自动调度用独立的服务器 systemd timer（北京 21:00，错过时不补触发），
经已鉴权的本机 Web 路径启动。共用手动运行、重试及确认的单进程锁；
活动运行和待确认事项都拒绝自动运行，不重置、不自动确认。巡检不使用第二个 Manager 进程。

---

## 2. 模块模型（重要）

一个模块 = **核心代码 + `web/` + `port.py`**：

```
datahub/        web/(数据页)   port.py(DataPort)      fin/
state_layer/    web/(/state)   port.py(StatePort)     model/ state_assets/ profile.py
causual/        web/(卡片·拟合) port.py(CausalPort)    causual_core/ causual_assets/
service/        app.py registry.py ops/(状态机) templates/(共享骨架)
```

四个模块都遵循同一个模型：**核心代码 + `web/` + `port.py`**。
`shared/` 是跨模块纯工具，不算模块。

**注册即共享**：模块在 `register()` 时声明 `service_port_factory`，service 启动时会把它
收进 `ServiceBag`。此后任何模块都能通过框架拿到它——不需要互相 import。

### 取用规则

| 场景 | 允许的方式 |
|---|---|
| **service 内部**（状态机、app、路由） | 必须走 `service_port_factory`：`ctx.services["datahub"]`、`request.app.state.services["causual"]` |
| **模块内部**（causual 想用 datahub） | 可以直接 `from datahub.port import get_port` |
| **任何地方** | ❌ 不许 import 别的模块的内部实现（`datahub.core.read` 之类） |

命令行入口是例外中的例外：`causual/causual_core/cli.py` 可以直接用 `datahub.port`，
因为它不在 service 里跑，没有 `Context`。

**唯一的跨层约定**：模块把 `<module>/port.py` 当作自己对外的全部脸面；
port 里没有的东西，别人就不该用。

---

## 3. 进程模型

**单进程、单 uvicorn**。模块在 import 时注册，`app.py` 负责挂载。

```
uvicorn service.app:app
   │
   ├── import 时：_load_modules() → registry.load() → 各模块 register_module()
   ├── 启动时：_startup_recover()  ← 把上次崩在 running 的状态折算成 blocked
   └── 请求时：各路由
```

状态机跑在**后台线程**（`/task/run` 立刻返回），否则一次 fetch 几分钟，HTTP 请求会一直挂着。
`RUN_LOCK` 保证同一时刻只有一个"会改状态"的操作。

### 3.1 运行时装配：服务集合与面板读取

`ServiceBag` 里有两类东西：

| 键 | 是什么 | 谁提供 |
|---|---|---|
| `datahub` / `state` / `causual` | 模块端口（"别人能做什么"） | `registry.ports()`，各模块 `register()` 时声明 |
| **`panels`** | 面板读取能力 + **面板缓存**（"从哪取 DataFrame + 新鲜度"） | `service/panels.py::PanelService`，由 `service/assembly.py` 绑定 adapter 与同一库 |

**统一装配函数**：`service/assembly.py::build_services()` = `ports()` + `panels`，**无参**。
替换依赖只有一条路——`ServiceBag.with_override(name, obj)`；装配函数本身不接受测试钩子。
三个生产入口都走它，保证同一个进程里 Web 与运维看到**同一份**服务集合：

```
app.state.services = build_services()      # Web
Manager(services=None)  → build_services()  # 运维默认构造
run_cli()               → build_services()  # 运维 CLI 进程
app._manager()          → 复用 app.state.services（不再自建）
```

**注入接缝**：

- Web 路由：`request.app.state.services["panels"]` / `["state"]`
- 运维状态：`ctx.panels`（与 `ctx.data` 对称）

**`PanelService` 只转发**，不自己选列、不推 `lag_days`、不截窗——那些口径都在 `shared/adapter`。
所以测试替换 `panels` 就能控制"面板与新鲜度从哪来"，无需 monkeypatch adapter。

**不在本轮范围**：`shared/adapter` 内部仍自行 `datahub.port.get_port()`，
即替换 `services["datahub"]` 不会改变 adapter 内部的读库对象。要连底层 `DataPort` 一起注入，
是另一轮（会动 adapter 的公开签名）。

---

### 3.2 面板缓存与跨进程失效（`service/panels.py`）

缓存归**运行时取数服务**，不归 adapter。adapter 只负责"把库里的行拼成 DataFrame"
（选列 / `lag_days` 推后 / 预热 / 派生量 / 截窗），进程级缓存已从中移除。

| 维度 | 这一版的规则 |
|---|---|
| 键 | `(panel, start, end)`——一个 `PanelService` 实例只绑定**一个库文件**，键里不用带库 |
| 容量 | `DEFAULT_MAX_ENTRIES = 4`（日/月频 × 2 资产），满时淘汰最久未用 |
| 版本 | `(连接代次, PRAGMA data_version)`，一个**只读它的独立连接**（`check_same_thread=False` + 锁） |
| 连接失效 | 自动重连 = **代次 +1 且清空缓存**；新旧连接的 `data_version` 可能恰好相同，只重连不清缓存会让旧值一直"看起来有效" |
| 失效边界 | 观察连接看到 `data_version` 变化 → **清空本实例全部面板**（全库失效，不按表） |
| 命中返回 | 副本（调用方改返回值不影响缓存） |
| `fresh=True` | 跳过命中检查，仍做构建前后的版本核对 |

**为什么用 `data_version`**：它随**别的连接/进程的提交**递增，回滚不变；
本进程的写入走的是另一个连接（`datahub.core.read` 的连接），所以同样能被观察到。
实测：第二个连接看到 `2 → 3 → 4`；`BEGIN/INSERT/ROLLBACK` 后版本不变。

**读取流程**（构建在锁外，发布前复核版本）：

```
锁内：读版本 →（变了就清空）→ 查缓存 → 命中则返回副本
锁外：构建面板
锁内：再读版本 → 相同才发布；不同则丢弃本次、重试一次；再冲突就报错
```

这样**慢请求不会把旧面板放回缓存**（旧结果即使更晚完成也会被版本号否掉），
重连前开始的构建同样无法按旧代次发布。

**生命周期**：`PanelService.close()` 释放观察连接。Web 在应用退出时关（`app.py` 的
`shutdown` 钩子，Web 创建的每个 `Manager` 共用同一份 bag，所以关闭责任在应用层）；
运维 CLI 在 `run_cli()` 的 `finally` 里关**它自己建的**那份（它显式把 bag 传给 Manager，
所以 `Manager.close()` 对它是 no-op——两条关闭路径不能只留 Manager 那条）；
`Manager(services=None)` 自建的那份由 `Manager.close()` 关，外部传入的 bag 不归它管。

重连失败时：**先**推进代次、清空缓存、重置基线，**再**尝试建连；连接失败就保持
`_con = None`，下一次请求惰性重连。否则一次失败的重连会让旧缓存继续"看起来有效"。

**已知边界**：

- 运行中**整库替换**（部署时换 `.sqlite` 文件）后，观察连接仍指向旧文件 →
  需重启服务。这是运维操作约定，不是 bug。
- 不做按表失效、TTL、mtime 校验、请求合并——等有性能数据再说。
- 观察连接重建（如库文件被换、连接异常）→ 代次 +1、缓存清空；正在进行的构建会被代次否掉。
- `freshness()` 直接转发，不进缓存（本身是一次轻查询）。
- 模块自己的 CLI 仍可直接调 adapter（CLI 是另一个装配点）；`service` 的
  `panels.get_data(..., fresh=True)` 保留。

---

## 4. 文件职责

### 4.1 顶层

| 文件 | 职责 |
|---|---|
| `app.py` | FastAPI 实例；鉴权/日志/错误中间件；`/ops`、`/task/*`、`/health`；挂载各模块路由 |
| `registry.py` | `Module` 数据类、`register()`、`load()`、`ports()`、模板路径、导航项 |
| `templates/base.html` | 全站骨架（所有模块共用） |
| `templates/ops.html` | 运维页 |
| `templates/error.html` | 错误页 |

### 4.2 `ops/` —— 状态机

| 文件 | 职责 |
|---|---|
| `messages.py` | `MessageLevel` / `StateStatus` / `PASSABLE` / `Message` / `StateResult` / 确认动作 |
| `context.py` | `ServiceBag` 与状态运行上下文 |
| `states/base_state.py` | 抽象状态与生命周期契约 |
| `store.py` | 运维库初始化、旧库状态迁移与状态机事务 |
| `manager.py` | 编排：`run()`、`ack()`、`reset/reset_all()`、静音判定、运行日志 |
| `states/data.py` | `FetchState` / `ValidateState`（手工表 + 缺口，已合并） |
| `states/causal.py` | `GenerateCardsState` / `GenerateMacroState` |
| `states/__init__.py` | `STATES` 列表——**加状态只改这一个文件** |

---

Web 和运维 CLI 共用 `service/ops.sqlite`。可通过 `SERVICE_OPS_DB` 指定运行时路径。
首次建库时，service 通过只读连接附加旧 datahub 库，在同一个事务中建表并复制
`ops_state`、`ops_messages`、`ops_run_log` 和 `ops_snooze`。已有运维库继续使用自身状态。
升级时先停止旧版本的 Web 与运维任务，再启动新版本。核对状态、消息、静音和运行记录后，
用 `python -m service.ops.manager --status` 确认 CLI 读取同一个库。
回滚前若新版本产生了运维记录，需先核对并同步这段增量。

## 4.3 新鲜度判定：只消费数据层，不再自带阈值

service **不再定义**"多久算过期"：`FRESH_DAYS` / `EXPECTED_BY_FREQ` / `EXPECTED_DAYS`
已删除。两个数据状态都读 `ctx.data.data_health()`（每表一行，带 `level` / `category` / `text`）。

| 状态 | 取哪些行 | 怎么用 |
|---|---|---|
| `fetch` | `category=="auto"` 且 `level=="alarm"` | 更新失败 + 有 alarm → 是否阻塞看 `report.all_transient` |
| `validate` | **除 frozen/static/eav 外的所有** `level=="alarm"` | 每表一条 WARNING；`key=表名`、`period=actual`，静音粒度不变；已被缺口告警点名的表跳过（不重复） |

**级别、阻塞策略、告警 key、静音 period 仍在 service**——数据层只回答"这表该不该报"，
不回答"报几级、要不要挡住流水线"。

`UpdateReport.ok/failed` 按**源**计数（一个源可能写多张表），`details` 每源一条，带 `tables` / `triggered_by` / `partial`；状态仍是 `ok` / `跳过` / `失败` / `dry`，新增 `无新增`（源明确确认没有新数据）。`success`、`all_transient` 的判据未变。

`check()`（历史缺口 / 结构错误）仍是独立一件事，不并入 `data_health`；两者同时命中一张表时
Validate 只把数据层返回的已到期近期缺口作为待确认警告，仍保留原始缺口用于诊断。缺口按表建消息和静音键，期标签取最后一个缺失期；同表不重复报鲜度。普通发布滞后不挡后续状态，结构性检查失败仍是 ERROR。

## 5. 状态机

```
fetch → validate → generate_cards → generate_macro
```

```python
class XxxState(BaseState):
    name = "xxx"
    prefix = ("fetch",)             # 前置状态全部 passable 才跑
    label = "显示名"
    default_snooze = "days:7"

    def run(self, ctx) -> StateResult:
        data = ctx.data                          # = ctx.services["datahub"]
        cards = ctx.services["causual"]
        ...
```

| 情况 | 状态 | 消息 |
|---|---|---|
| 数据源不可用但仍在保鲜期 | `waiting_ack` | WARNING（可跳过） |
| 结构性错误 | `blocked` | ERROR（只能重跑） |
| 进程崩溃留下 `running` | `blocked` | ERROR `UNEXPECTED_INTERRUPT`，**不自动重跑** |
| 告警在静音期 | `snoozed` | 正常执行，只是不打断 |

---

## 6. 数据怎么流到 causual

**service 不把端口塞给模块**：装配点在 service 里取好 `DataFrame`，连同"状态"与"新鲜度"一起传给模块的方法。
模块核心不知道数据从哪来——CLI 传库里的数据，service 传端口读出的数据，测试传假 DataFrame。

### 6.1 当前实现（`ops/states/causal.py::GenerateCardsState.run`）

```python
cards = ctx.services["causual"]      # CausalPort
st    = ctx.services["state"]        # StatePort
data  = ctx.data                     # DataPort（只用于 metadata()）

panel = _load_panel(cards, asset)    # ← 唯一取数点：shared.adapter.get_data(cards.panel_kind(asset))
date  = cards.last_data_date(asset, panel)      # 卡片日 = 面板最后一个真实交易日

view  = st.state_view(asset, panel)             # 状态标签 + line + label_name
view["profile"] = st.profile(asset, panel)      # 画像要按面板现算 → 由装配点放入
rows  = _freshness(cards, asset, date=date)     # 新鲜度按**卡片日**算，不是今天

cards.generate(asset, panel, date=date, state=view, freshness=rows)
```

要点：

| 点 | 规则 |
|---|---|
| 取数位置 | **只在** `_load_panel()` 里调 `shared.adapter.get_data`；模块核心（pipeline/port）只收 DataFrame |
| 状态 | 由 `StatePort.state_view()` 给；**没有单独的"外推"步骤**，当前标签与外推都在里面 |
| 画像 | `StatePort.profile(asset, panel)`——v2 spec 不带画像，由装配点补进 `state["profile"]` |
| 新鲜度 | 按**卡片日**判（`date=`），不是按今天——重跑历史 `--asof` 不会凭空多出告警 |
| 幂等 | `cards.exists(asset, date)` 为真就跳过；单资产失败 WARNING，全失败 ERROR |

### 6.2 计划中（**未实施**）：面板改由 Context 注入

现状是 ops 状态里直接 `from shared.adapter import get_data`——service 里允许（装配层），但
**状态机把"怎么取数"写死在业务状态里**，换数据源或加缓存要改每个状态。

计划：由 `Context` 提供 `ctx.panel(asset)`（内部仍走 adapter），状态只拿面板、不 import adapter。
届时 `_load_panel()` 退化成一行调用。**这是改造项，不是现状**；在那之前，
新加的状态请照 `_load_panel()` 的写法走，不要自己再 import 一次 adapter。

---

## 7. HTTP 接口

| 路径 | 方法 | 说明 |
|---|---|---|
| `/cards` | GET | 卡片列表（module: causual） |
| `/card/{asset}/{date}` | GET | 单张卡 |
| `/card/{asset}/{date}/regenerate` | POST | 重新生成 |
| `/fit` | GET / POST | 拟合页（module: causual） |
| `/data` | GET | 数据表清单 + 上传 + 单值录入（module: datahub） |
| `/data/upload`、`/data/manual` | POST | 文件导入与已开放标准输入的单表补录 |
| `/ops` | GET | 运维页（service 自己） |
| `/task/run` | POST | 触发一轮（后台线程） |
| `/task/confirm` | POST | 逐条确认、重跑此状态，或提交 scope=state 一次跳过该状态本轮全部待处理 WARNING；处理完最后一条再续跑 |
| `/health` | GET | `{ok, modules, ports, journal_mode, busy_timeout}` |

---

## 8. 关键约束

1. **模块不 import 别的模块的内部实现**；对外只用 `<module>/port.py`
2. **service 内部必须通过 `ServiceBag` 拿端口**，跨模块访问通过公开端口
3. **页面加载不写库**：`Manager.__init__` 只读快照，恢复只在启动和 `run()`
4. **长任务不上 HTTP 线程**：起后台线程，页面轮询 `ops_run_log`
5. **消息结构不动**：展示层可按 `(state, level)` 分组折叠，但 `Message` 仍是 `(key, period)` 粒度
6. **连接必须走 `core.conn.connect()`**：裸 `sqlite3.connect` 只有 5 秒超时

---

## 9. 类型检查

`pyrightconfig.json` 只检查**接口层**（app / registry / ops / port / web / write）。

```bash
pyright     # 当前 0 error
```

pandas 密集的数值代码不查——那里的报错 90% 是 stub 噪声，而真正的 bug 都出在
"签名改了、调用点没改"（已踩过三次）。把检查范围收在接口层，噪音小、收益高。

---

## 10. 扩展新模块

```python
# mymodule/web/routes.py
def register_module():
    from mymodule.port import get_port

    return register(Module(
        name="mymodule", label="显示名", router=router,
        template_dir=Path(__file__).parent / "templates",
        nav=[("入口", "/mymodule")],
        service_port_factory=get_port))     # 有对外能力就写，没有就省略

# service/registry.py 的 load()
from mymodule import web as my_web
my_web.register_module()
```

模板里 `{% extends "base.html" %}`，Jinja2 的 searchpath 已包含模块目录。

`python -m service.panel_health` 是部署数据的独立鲜度检查入口，通过公开 adapter 查询
各面板，使用 5 个自然日阈值并输出退出状态。固定输入的 adapter 日期测试负责代码回归。

### Fetch 请求窗口

常规 Fetch 在 Asia/Shanghai 取一次业务日期。使用上次已确认请求的结束日作为闭区间起点，首次从当天开始。首次未完成且没有确认终点时，下次从当时的业务日期开始。
Ops Store 使用 `ops_state.payload` 保存实际请求的 `run_id`、`mode`、`start`、`end`、完成结果及单调递增的 `confirmed_end`。
旧状态若没有窗口字段，从首次请求初始化。运行结束时间和状态机的告警、静音或完成状态不决定窗口推进。
DataHub 来源全部完成才确认窗口，计划跳过及明确无新增可完成，已调用但未确认的空响应、失败和覆盖不足留待重扫。
直接调用 DataHub 的 CLI、定向补抓、预演和历史回补不写此状态。

Source-owned period capability and notices are consumed without source-specific Service branches.

### Fetch 前的查漏状态

网页状态表先显示「查漏」，再显示 Fetch，最后仍由原 Validate 校验。查漏只读业务数据、不等待确认；Service 默认看最近三个自然月。确认有缺口时，抓取范围从最早缺期开始，到当次已发布的最后应到期为止，不超过运行日。确认无缺的周期源跳过；不确定的周期、快照及事件源维持原更新规则。抓取端只接收起止日期，不接收精确缺期。查漏中断在下次运行重建，不自动确认已有的 Fetch 或 Validate 告警。
