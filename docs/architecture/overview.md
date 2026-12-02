# 架构与接手地图

本项目是源码运行的本地 CLI Skill。主链是看清对象、确认要求、编译中文 Prompt，再按明确指令生成与交付；没有 Web 服务、数据库或通用 Agent 框架。
开发与目录规范从 [根 AGENTS](../../AGENTS.md) 和 [源码 AGENTS](../../scripts/AGENTS.md) 按需加载，不在这里重复。

## 从哪里开始

1. [SKILL](../../SKILL.md)：业务范围、命令、待答和只看 Prompt 的边界。
2. [阶段实现](../../scripts/video_object_edit/stages/)：按意图、素材、理解、Prompt、生成、交付顺序读；先理解输入输出，不先读大引擎文件。
3. [PipelineController](../../scripts/video_object_edit/application/pipeline_controller.py)：固定顺序、停点、恢复与产物交接。
4. [状态权威](#状态权威)：先弄清什么是事实、什么只是进度，再读存储与恢复。
5. 修改入口 / 生成恢复时才读 [video_pipeline](../../scripts/video_object_edit/application/video_pipeline.py) 和 [引擎](../../scripts/video_object_edit/engine/video_edit.py) 的对应函数。
6. 追溯设计选择才读 [历史与认知成本审计](../reviews/2026-11-29-repository-audit.md)；[历史 Spec](../specs/2026-11-29-config-and-understanding.md) 含未实施的理解修复方案，不能当作当前运行保证。

## 按改动定位阅读范围

没有真人接手计时；以下是按实际依赖划定的最小阅读路径，不承诺几小时读完，也不要求先读全仓。

| 要做的改动 | 按顺序阅读 | 何时足够开始 |
|---|---|---|
| 参考图理解 / Prompt 语义 | [节点约定](../../references/agent-prompts.md) → [pipeline_vision](../../scripts/video_object_edit/adapters/pipeline_vision.py) 的指令 → [understanding_stage](../../scripts/video_object_edit/stages/understanding_stage.py) 的理解输入 → [contracts](../../scripts/video_object_edit/contracts.py) 的合同 / 编译 | 能区分模型指令、合同和纯渲染；只有发布绑定受影响才继续读 controller，不先读 Wan 与全部存储 |
| 音频开关 / 交付 | [运行参考](../../references/runtime.md) 的音频语义 → [configuration](../../scripts/video_object_edit/engine/configuration.py) 的派生字段 → [delivery_stage](../../scripts/video_object_edit/stages/delivery_stage.py) 的两个分支；改供应商参数时再读 Wan.compile_request | 能说明请求端 audio、交付回执兼容、原音轨流复制与技术校验，不需要读理解流程 |
| 已提交任务恢复 | 下文状态权威 → application.video_pipeline 的恢复 → confirmed_plan → controller 的冻结来源复核 → generation_stage → Wan 的等待 / 对账 | 能用实际记录区分已冻结未提交、已提交等待、已下载、DELIVERED 与 UNKNOWN，并明确下一步副作用；只在底层错误时继续读 engine / state |

## 代码位置与所有者

| 位置 | 内容 | 不负责什么 |
|---|---|---|
| `scripts/prompt_preview.sh` | 日常宿主入口，解析安装位置和工作根，启动只分析的 CLI | 不读生成配置，不提交或恢复生成 |
| `scripts/video_pipeline.py` | 调用 application CLI 的正式脚本入口 | 不承载阶段或重导出内部 API |
| `scripts/video_edit.py` | 调用 engine CLI 的正式脚本入口 | 不替代宿主业务入口授权 |
| `scripts/video_object_edit/contracts.py` | 语义合同、Plan、错误、纯校验与 Prompt 渲染；源状态用于核对，目标状态和允许改动用于编译 | 不执行网络、存储或阶段编排 |
| `application/` | CLI 装配、作业生命周期、固定顺序、来源快照，以及复用分析/同作业恢复的三组 Prompt-only 自主作答测试执行 | 不自行理解物体或改写已确认 Prompt |
| `stages/` | 六个具体业务阶段 | 不发展通用可插拔 Stage 框架 |
| `storage/` | 文件原语、作业与产物绑定、Plan 发布、冻结配置 / 修订读取、冻结问答 | 不推断语义正确或再次提交许可 |
| `adapters/` | qodercli / 引擎子进程、Wan HTTP 与只读冻结核验 | 不替用户选择编辑对象 |
| `media/` | 媒体探测、真实帧、证据图、音视频处理 | 不自动修复像素或重选编辑目标 |
| `engine/` | `video_edit` 命令适配；`configuration` 统一配置；`runtime` 延迟模块加载、错误与路径边界 | 不重跑业务意图与视觉理解 |
| `observability/` | 事件 / 耗时与安全的业务 Prompt 留痕 | 不修改历史事件或作为语义验收 |

表中短目录均相对 `scripts/video_object_edit/`。代码保留常规包导入和源码调用，不要求安装本项目，也不增加 sys.path 注入或旧路径转发。
资源目录仍为仓库 `config/`；真实运行数据在外部工作项目的 `.video-edit/`。发布配置与任务配置不是同一目录。

## 三条业务入口

- `analyze`：意图 → 素材 → 理解 → Prompt，按 `--until` 累计停止。意图停点不需要素材；分析不读取生成配置，不上传、不提交。
- 新 `run` 生成模式：先对同一生成配置做本地预检，再建立作业并执行意图与后续阶段；到生成阶段消费已绑定快照。配置预检不是网络提交，也不是业务确认。
- `generate --analysis-id`：核实分析结果，先完成配置预检，再保存生成关联与来源快照；复用原 Plan / Prompt，不重新调用意图、理解或编译阶段。
- `resume` 沿用冻结模式与原标识。分析恢复只能推进到分析停点；生成恢复读取自己的来源与配置快照，不依赖原分析目录仍然存在。

正式调用参数见 [运行参考](../../references/runtime.md)。

## 六阶段

| 阶段 | 模块 / 主要输出 | 外部副作用 |
|---|---|---|
| 意图 | `intent_stage.IntentClassifier`；意图分类 | qodercli 纯文本模型调用 |
| 素材 | `material_stage.MaterialPreparation`；原件 / 工作素材绑定、已校验 metadata 与参考图帧 | 本地原件留存、格式适配、完整参考图帧登记与来源绑定 |
| 理解 | `understanding_stage.EditUnderstandingService`；EditContract 或待答 | 全量 RGB 统计、按需源帧登记、一次 qodercli 编辑理解，必要时补证 / 冻结问题 |
| Prompt | `prompt_stage.PromptCompilationStage`；中文 Prompt 与 Plan | 编译本身是纯函数；发布与绑定由编排处理 |
| 生成 | `generation_stage.GenerationService`；供应商任务 / 下载视频 | 现有授权、同快照冻结、至多一次提交、等待下载 |
| 交付 | `delivery_stage.DeliveryService`；技术交付回执 | 音频封装与本地技术校验 |

素材准备先保存 `source_input` / `reference_input` 原件，再制作 `source` / `reference` 工作素材。normalizer 严格校验后输出 metadata，prepare 直接复用，不再次 probe。内部域仍为 MP4/H.264 与不透明 JPEG/PNG；源工作视频满足 source 域 1–15 秒、16–60fps 与既有尺寸、旋转、SAR、色彩要求。源完整真实 PTS 索引保留在 metadata，prepare 只先登记完整参考图帧，不每秒预抽源 PNG，不写旧 `pending_frame_batches` / `initial_batch_limit`；后续理解或 inspect 按需登记源帧。

理解仍全量解码统计 RGB 分组，不因源 PNG 按需登记而免看原视频。≤6 个 distinct RGB 组可用代表帧，其余按数值变化段选择简单源通常 7 张、复杂源最多 16 张源帧，加完整参考图；全作业一次补证后最多 17 张源帧。数值分段不是硬镜头锁，也不是语义穷举。证据版本为 `v2-evidence/2`，规划身份为 `grounded-edit-contract/37`。

编辑理解由 Qwen4-Max 一次读取完整原话、实际答案及同张源帧/参考图，关闭推理，没有源观察或独立审核节点。模型回复与附图、请求及实际模型身份冻结绑定；像素解释不是许可来源，许可只来自原话和实际答案；未决的外观/构型、操作许可与可见实体范围先做真实业务澄清，不让客户认证物理身份；未选实体保持，已确定的目标部件不排除，已答范围不重复问。执行已选范围所必需的缺失像素仍补证或停止，不为无关身份考证阻断。补证保留原证据并追加真实视图，旧冻结不迁移。

编辑理解只使用 READY、NEEDS_USER_CHOICE 和 NEEDS_EVIDENCE 三状态。真实歧义先冻结问题，按同作业答案前缀继续；READY 后校验合同、真实帧引用和最后应用答案，再直接保存，不追加审核或内部纠错。指令要求只按实际许可改变操作，未改变阶段保留手数、接触与支撑，但结构校验不证明自然语言语义；独立业务测试和成片验收另行核对。无补问或补证时通常两次生产模型调用，Prompt 编译仍为纯函数。

## 状态权威

| 要判断的事实 | 权威来源 | 不能拿来替代的东西 |
|---|---|---|
| 客户完整请求、作业输入与模式 | `analysis-request.json` / `spec.json`，任务侧 `plan.context.json` | 可变 manifest、命令显示文本 |
| 素材身份与已完成产物 | 原件 / 工作素材各自的字节 hash、input_provenance、登记 manifest、checkpoint 的 artifacts 绑定 | 路径相同或文件存在 |
| 用户选择了哪个对象 | 冻结问题及其 hash、对应冻结答案 | 模型重新猜测或当前轮的临时缓存 |
| 生成必须复用哪份 Prompt | `confirmed-plan.json` 与原 Plan / Prompt / 素材 hash | 重新编译或回读可变分析目录 |
| 本次生成实际使用哪些配置 | 已验证配置绑定、任务配置快照、冻结 request-binding | 项目当前配置、旧 readiness 显示字段 |
| 供应商是否可能已经收到提交 | 永久 generation-intent、submission 回执与可信对账证据 | 外层 SUBMITTING 日志、缺文件或错误名 |
| 流程执行到哪里 | 流水线 checkpoint.phase；任务 state 与供应商 status 各表达自己的层级 | 单一状态标签推断所有事实 |
| 是否满足客户视觉要求 | 真实业务与成片检查 | 合法 JSON、编译成功或技术 DELIVERED |

JobStore.state 是 checkpoint 的可变上下文，不是另一份权威记录。JobStore 写入根显式：`write(name)` 落任务目录 `v2/`，`write_job(name)` 落作业目录 `job.root/`，无布尔开关或旧 `read` 兼容 shim；持久化路径、JSON 键与 hash 输入不因简化而变。
`SUBMISSION_UNKNOWN` 保留原提交意图，只能原标识对账；停止本地等待不会取消云端任务。

## 名词、记录与支撑职责

| 易混淆名称 | 实际边界 |
|---|---|
| CLI `target` / 合同 `target_description` | 前者是完整原话，后者是识别后的可见对象；不得互换 |
| CLI `product` / manifest `reference` | 同一参考图在不同边界的名称，不是两份输入；保留现有字段与 hash 身份 |
| FrameID / PTS / 供应商 URI | FrameID 绑定素材 hash 和原生整数 PTS，需结合 time_base 与 origin_pts；上传后的 OSS URI 只是线路副本，不是持久内容身份 |
| `JobStore` / `PipelineJob` | 前者是阶段使用的作业上下文与绑定存储入口，持有 spec、job、task、checkpoint、logger；后者管理作业根、锁与 checkpoint 持久化，不是两份状态权威 |

| Plan / 配置记录 | 可变性与真实消费者 |
|---|---|
| 任务 `v2/plan-r1.json` / `edit-plan-binding-r1.json` | 编译产物与理解来源绑定，create-only；controller 校验并绑定，不等同于供应商请求 |
| 任务 `plan.json` / `plans/vN.json` | 当前发布索引与不可覆盖修订；新 Plan 为 `video-edit/2.2`，旧 2.1 仅由冻结 schema 只读兼容，不重跑理解或编译；存储发布维护索引，Wan 沿任务 state.plan_ref 读取原修订与 Prompt；提交后不能换 Plan |
| 作业 `confirmed-plan.json` | 生成侧独立来源快照；恢复读取它，不依赖原分析目录，不重新编译 Prompt |
| 项目 `config.toml` / 作业 `generation-config.json` | 前者是新作业选路来源，后者冻结同一 ValidatedConfig；已提交恢复不改用项目当前配置 |
| 任务 `config.snapshot.json` / `request-binding.json` | 任务有效配置与请求、素材、Plan、能力绑定；冻结和提交前各自复核，不合并安全时点 |

三个日志组件也不是可任选删除的重复层：

- PipelineLogger：脱敏 trace / span、耗时、线程与运行错误，支持配置失败取证。
- PromptJournal：组装业务事件，Wan Prompt 仅从冻结 request 读取。
- prompt_log：私有原文的字段 / 凭据检查、锁内追加、0600、fsync 与 event_id 去重；不能套用脱敏日志替代逐字留痕。

## 现有边界缺口

目录已按职责划分，但模块依赖并非完全单向，需区分已清与仍在：

- 已清：配置选路与校验移至 `engine/configuration`，作业 / 阶段 / Wan 不再反向调用 CLI 配置实现；冻结配置读取归 `storage/job_store`。Plan 发布也归存储，controller 不借用引擎命令实现；重复失败结果与 Prompt 留痕分别为 `_failure_result`、`log_prompt`，停点共用 `_UNTIL_ORDER`。
- 共享边界：CLI 与配置的相同错误 / 模块加载 / 绝对路径检查归 `engine/runtime` 一份实现；控制器共用具体 `_generate_and_deliver` 尾段。DeliveryService 仅消费 store，不注入未使用的引擎和 journal。
- 有意保留：configuration 与 Wan 的具体能力 / 冻结绑定核验按函数调用时机延迟加载；GenerationService 与 submit 各自完成只读冻结核验，各入口 logger 关闭和 legacy 恢复保持自己的生命周期。
- 不同安全时点的读取（首次冻结、提交前复核）保持独立校验，不为减少重复行数合并。

目录和职责收敛不等于完整的单向供应商抽象；冻结与提交仍绑定当前 Wan 的一次提交语义，不宣称后端已可替换。JobStore 的共享作业上下文和多个状态 / 索引仍需按上文权威范围理解，不能因同名合并。

## 图与验证边界

- [技术架构](technical-architecture.mmd)：当前组件与外部依赖。
- [业务流程](business-flow.mmd)：分析停点、明确生成与提交后恢复；本地配置预检与生成冻结分开表示。
- 源码编译、导入、CLI 参数检查只说明工程装配；不证明视觉理解、收费生成或未知提交恢复通过业务验收。
- 稳定授权规则：开发阶段不运行自动化测试；理解模型调用、素材上传与 Wan 生成仅在当轮明确授权范围内执行；技术交付回执不等于视觉验收；历史任务、答案、Prompt 与冻结记录不可修改。
