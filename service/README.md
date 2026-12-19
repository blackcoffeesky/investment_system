# service —— 服务层

> **更新日期：2026-11-29**　｜　设计说明见 [`DESIGN.md`](DESIGN.md)　｜　协作约束见 [`../AGENTS.md`](../AGENTS.md)

运维与展示层。**单进程**：一个 uvicorn，import 时加载各模块并注册路由。

---

## 启动

```bash
# 本机
uvicorn service.app:app --host 127.0.0.1 --port 8000

# 带鉴权（手机访问时用）
set SERVICE_TOKEN=your-token
uvicorn service.app:app --host 0.0.0.0 --port 8000
# 浏览器访问 http://<ip>:8000/?token=your-token
```

`service/app.py` **没有 `__main__` 入口**，必须用 `uvicorn service.app:app`。
（写成 `python -m service.app` 只会 import 一遍然后退出，看起来"没报错"，实际没起服务。）

服务器上由 `systemd --user` 的 `quant.service` 托管：`systemctl --user restart quant`。

---

## 路由

service 自己的路由（其余路由来自各模块 `register_module()`）：

| 路径 | 用途 |
|---|---|
| `/` | 首页（模块导航） |
| `/ops` | 运维页：状态机 + 待确认消息 + 已静音清单 |
| `POST /task/confirm` | 确认消息（`action=retry\|skip`，可带 `remind_at`） |
| `POST /task/run` | 触发一轮（`mode=run\|rerun`）；**后台线程执行，立即返回** |
| `/health` | 自检：模块 + `journal_mode` + `busy_timeout` |

各模块页面：`/data`(datahub)、`/state`(state_layer)、`/cards` `/card/{asset}/{date}` `/fit`(causual)。

---

## 模块注册

模块把自己的路由、模板、导航项登记进 `service/registry.py`：

```python
# causual/web/routes.py
def register_module() -> Module:
    return register(Module(
        name="causual", label="卡片", router=router,
        template_dir=TEMPLATES, nav=[("卡片", "/cards")],
        service_port_factory=lambda ctx: get_port()))
```

服务层只负责 `app.include_router(mod.router)`，并把自己的模板目录放在
Jinja2 searchpath 的最前面——模块模板可以 `{% extends "base.html" %}`。

---

## 运维状态机

```
fetch（只读查漏 → 按源抓取） → validate → generate_cards → generate_macro
```

- `python -m service.ops.manager --run` 跑一遍
- `--status` 看状态，`--ack <id> --action retry|skip` 确认消息
- `--reset <state>` 强制某状态回 pending

`fetch` 的失败分级（**决定整轮是否阻塞**）：

| 情形 | 结果 |
|---|---|
| 有表更新失败 + 有关键表过期 + **存在结构性失败** | ERROR（阻塞） |
| 有表更新失败 + 有关键表过期 + **全部为网络类失败**（已重试 2 次） | WARNING（不阻塞） |
| 有表更新失败，但数据仍在保鲜期内 | WARNING（不阻塞） |

消息分级：

| 级别 | 行为 | 允许的操作 |
|---|---|---|
| ERROR | 阻塞 | 只能 RETRY（修好后重跑） |
| WARNING | 等确认 | RETRY / SKIP / ACK |
| INFO | 自动继续 | 仅 ACK（**不改状态**，且自动标记已读） |

`generate_cards`：数据层三状态全过后出卡。目标日期 = **真实数据最后一天**，
已存在则跳过（幂等）；单资产失败 WARNING（可静音），全失败 ERROR。

---

运维页把同状态消息汇总显示，但“仅确认此条”只处理当前警告，不会重跑该状态。
“跳过此状态全部警告”一次处理该状态本轮所有待确认警告；默认只跳过本轮，也可选静音期限。
最后一条处理完成后自动续跑下游，不会就地重新生成同一批告警。静音按消息记，ERROR 只能重跑，不能跳过。

### 每天自动运行

生产使用 `service/systemd/quant-daily.{service,timer}`。定时器按北京时间每天
21:00 调用本机已鉴权的 Web 启动入口，共用手动运行的并发锁。已有运行或待确认事项
时只跳过，不替用户确认。部署 timer 不会补触发过往日期。

```bash
install -m 0644 service/systemd/quant-daily.{service,timer} ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now quant-daily.timer
systemctl --user list-timers quant-daily.timer --all
journalctl --user -u quant-daily.service
```

启用了 `SERVICE_TOKEN` 时，让启动客户端通过 `~/.config/quant/scheduled.env`
读取同一令牌（文件仅用户可读，不提交 Git）。停用自动运行：
`systemctl --user disable --now quant-daily.timer`，不影响网页手动运行。

抓取默认检查最近三个月已应发布的历史缺口。运维页沿用最后一轮起始时间：
超过 24 小时提示未运行；超过三个自然月再提示手动核对并补充窗口之前的数据。

## 加一个模块 / 加一个状态

```
加模块：写 <module>/web/routes.py 的 register_module()，service 启动自动发现
加状态：在 service/ops/states/<module>.py 里写 BaseState 子类，
        再加进 service/ops/states/__init__.py 的 STATES（只改那一处）
```

新状态必须是**幂等**的：重跑不重复写、已经做完的情况直接返回 ok。

运维状态默认保存在 `service/ops.sqlite`。Web 和运维 CLI 可用同一个 `SERVICE_OPS_DB` 指定其他路径。升级时停止旧进程后再启动，首次建库会从原 datahub 库复制运维记录。详见 [运维持久化](DESIGN.md#42-ops--状态机)。

### 部署面板鲜度

服务器日更完成后或部署验收时，可运行 `python -m service.panel_health`。
命令读取实际数据，逐个打印 adapter 面板的最后日期。空面板、未来日期或落后超过
5 个自然日时退出码为 1。回查时可以传 `--today YYYY-MM-DD` 指定参考日。
代码回归由固定输入和参考日的 adapter 日期测试覆盖。

### Fetch 前的查漏状态

网页状态表先显示「查漏」，再显示 Fetch，最后仍由原 Validate 校验。查漏只读业务数据、不等待确认；Service 默认看最近三个自然月。确认有缺口时，抓取范围从最早缺期开始，到当次已发布的最后应到期为止，不超过运行日。确认无缺的周期源跳过；不确定的周期、快照及事件源维持原更新规则。抓取端只接收起止日期，不接收精确缺期。查漏中断在下次运行重建，不自动确认已有的 Fetch 或 Validate 告警。
