# AGENTS

本文件规定所有模块代理和 orchestrator 的工作边界与验收要求。

## 1. 职责与变更权限

| 角色 | 负责目录 | 职责 |
|---|---|---|
| datahub-agent | `datahub/` | 数据获取、存储、校验与数据页面 |
| state-layer-agent | `state_layer/` | 特征、模型、状态标签与状态页面 |
| causual-agent | `causual/` | 边模型、信号与卡片 |
| service-agent | `service/` | 注册表、状态机、共享模板与运行时装配 |
| ontology-agent | `ontology/` | 概念身份、分类图、版本与查询契约 |
| text-analysis-agent | `text_analysis/` | 文档解析、证据、研报索引与分析阅读 |
| orchestrator | 根目录和公共区 | 协调接口、验收与合并 |

模块代理只修改本模块。涉及其他模块或公共区（`shared/`、`tests/`、`AGENTS.md`）时，先向 orchestrator 说明文件、原因和调用影响。端口方法、参数和返回契约的变化必须先报告。

阻塞当前任务的问题只做最小修复并立即记录、汇报。其余发现只记录。无法判断是否属于当前任务时先确认。卡住超过 30 分钟时报告卡点，阶段完成时汇报改动、验证和遗留。

## 2. 架构与数据契约

- 模块端口以自身能力和消费者需求命名。跨模块只使用公开端口，禁止依赖其他模块内部实现。核心计算通过参数接收数据，跨模块面板统一用 DataFrame。
- CLI 可直接调用公开端口及 adapter。Web 路由从应用装配取得服务，运维状态从 Context 取得服务。运行时注入集中在 service 装配入口。路由和 CLI 只装配，业务计算归所属模块。
- shared 只放纯工具。对既有有状态或有 I/O 的共享适配代码，变更时遵循上述装配边界，禁止新增旁路或扩大其副作用。
- 数据结构、字段类型、常量及业务判定各有一个权威定义。抓取节奏、观测频率和发布滞后分别建模。数据层裁决抓取到期和新鲜度，service 消费判定结果。失败与重试单独记录，成功记录以已提交写入或明确确认无变更为依据。
- 原始读取默认保留原频率。聚合须声明规则、分组键、周期边界和可见日。派生比率按目标周期使用底层量重算。历史截止日约束所有输入和产物的可用时间，结果切片单独定义。
- 面板缓存由运行时取数服务持有，页面缓存由 HTTP 层持有。缓存设计须定义键、容量、版本和失效边界，并覆盖日更、回补、导入及跨进程写入。

## 3. 实现与验收

- 一个文件承担一项明确职责。优先使用纯函数。读写副作用须从入口和命名可辨。
- 改动前追踪正常入口及调用方，列明允许变化和须保持的契约。禁止通过吞异常、放宽校验、旁路取数或未经约定的缺失值降级取得通过结果。需要降级时定义触发条件、输出和告警。
- 按影响面验证正常流程、失败重跑、缺失输入、历史截止日、既有产物和并发写入。变更标识符前检查全仓字符串引用。重构前保存旧实现基线，同一输入快照上逐格验证新旧输出，保留索引、列、类型、单位与缺失掩码。
- 开发时运行 `python tests/run_tests.py --fast` 或对应模块组。提交前运行 `python tests/run_tests.py` 和 `pyright --project pyrightconfig_off.json`，要求全量通过且类型检查零错误。保留配置文件名。跨模块约束测试归 `tests/cross/`。

## 4. 文档与归档

目录、记录字段和复查流程以仓库根目录的 `DOCUMENTATION.md` 为准；尚未迁移文档的检出见[原归档规范](readme/DOCUMENTATION.md)。

- 改动前读所属模块的 DESIGN。行为变化更新 DESIGN，用法变化更新 README。新增文件同步登记职责。
- 代码注释与 docstring只描述当前调用、契约和实现等必要内容。历史、迁移、兼容依据与退出条件进入独立设计记录。迁移结束或兼容退出时归档对应记录。orchestrator 在阶段收尾复查并定期归档已结束的记录。
- 每个任务完成时填写 `task/<角色>.md`，记录任务、依据、文件路径和发现但未修改的问题及影响。需用户追认的决定追加至 `task/_decisions.md`，记录日期、角色、决定、依据、影响面和状态。
- orchestrator 收尾时把任务日志归档到 `history/archive/tasks/`，归档名带日期和摘要，清空工作日志并保留归档。

| 模块 | DESIGN | README |
|---|---|---|
| datahub | `datahub/DESIGN.md` | `datahub/README.md` |
| state_layer | `state_layer/DESIGN.md` | `state_layer/README.md` |
| causual | `causual/doc/DESIGN.md` | `causual/doc/readme.md` |
| service | `service/DESIGN.md` | `service/README.md` |
| ontology | `ontology/DESIGN.md` | `ontology/README.md` |
| text_analysis | `text_analysis/DESIGN.md`（分析契约另见 `text_analysis/ANALYSIS_DESIGN.md`） | `text_analysis/README.md` |

## 5. 提交与部署

- 提交前检查暂存路径，使用 `git commit -- <明确的路径>`。禁止全量暂存、全量提交和带入其他代理的文件。提交标题包含模块和改动摘要，正文交代原因及调用影响。
- 代码按本地修改、本地验证、推送、服务器拉取的顺序流转。服务器负责运行服务和更新数据。服务器上的数据更新所用代码同样遵循该流程。
- 文件清理前核对模型、快照及其他被忽略的产物。模型和快照随部署单独同步，变更主标签后重估依赖该标签的边快照。
