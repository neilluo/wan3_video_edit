# 架构与接手地图

本项目是源码运行的本地 CLI Skill。编辑请求默认经看清对象、确认要求、编译中文 Prompt、生成到交付；只有明确只看 Prompt / 不生成时停在 Prompt。没有 Web 服务、数据库或通用 Agent 框架。
开发与目录规范从 [根 AGENTS](../../AGENTS.md) 和 [源码 AGENTS](../../scripts/AGENTS.md) 按需加载，不在这里重复。

现行实现采用原生高清多图输入，并包含方案推荐与多对象 Prompt 编译改进；生产仍保持六阶段，独立源观察仅限仓外开发 PoC。原生像素、多图在线技术检查和三组真实 Prompt-only 已完成；用户三组成片手测反馈整体效果明显改善，尚不构成逐帧视觉验收或通用效果保证，文本复核仍有失败与歧义。Prompt-only 测试不调用 Wan、不上传素材到 Wan、不检查生成凭据；正式生成仍沿既有授权与冻结规则。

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
| 参考图理解 / Prompt 语义 | [节点约定](../../references/agent-prompts.md) → [understanding_stage](../../scripts/video_object_edit/stages/understanding_stage.py) 的理解输入 → [contracts](../../scripts/video_object_edit/contracts.py) 的合同 / 编译 | 能区分模型指令、合同和纯渲染；只有发布绑定受影响才继续读 controller，不先读 Wan 与全部存储 |
| 音频开关 / 交付 | [运行参考](../../references/runtime.md) 的音频语义 → [configuration](../../scripts/video_object_edit/engine/configuration.py) 的派生字段 → [delivery_stage](../../scripts/video_object_edit/stages/delivery_stage.py) 的两个分支；改供应商参数时再读 Wan.compile_request | 能说明请求端 audio、交付回执兼容、原音轨流复制与技术校验，不需要读理解流程 |
| 已提交任务恢复 | 下文状态权威 → application.video_pipeline 的恢复 → confirmed_plan → controller 的冻结来源复核 → generation_stage → Wan 的等待 / 对账 | 能用实际记录区分已冻结未提交、已提交等待、已下载、DELIVERED 与 UNKNOWN，并明确下一步副作用；只在底层错误时继续读 engine / state |

## 代码位置与所有者

| 位置 | 内容 | 不负责什么 |
|---|---|---|
| `scripts/video_pipeline.sh` | 薄统一路由，解析真实 Skill 根、工作根与锁定解释器，直接执行业务 CLI 的六个子命令 | 不实现业务阶段或另设模式 |
| `scripts/video_pipeline.py` | 调用 application CLI 的正式脚本入口 | 不承载阶段或重导出内部 API |
| `scripts/video_edit.py` | 调用 engine CLI 的正式脚本入口 | 不替代宿主业务入口授权 |
| `scripts/video_object_edit/contracts.py` | 语义合同、Plan、错误、纯校验与 Prompt 渲染；源状态用于核对，目标状态和允许改动用于编译 | 不执行网络、存储或阶段编排 |
| `application/` | CLI 装配、作业生命周期、固定顺序、来源快照，以及复用分析/同作业恢复的三组 Prompt-only 自主作答测试执行 | 不自行理解物体或改写已确认 Prompt |
| `scripts/video_object_edit_poc/`（生产包之外） | 开发专属两臂对照、隔离 worker 与 Plugin 白名单装配，入口为 `scripts/video_poc.py` | 不作为生产依赖，不改变六阶段或拥有 Wan 生成出口 |
| `stages/` | 六个具体业务阶段 | 不发展通用可插拔 Stage 框架 |
| `storage/` | 文件原语、作业与产物绑定、Plan 发布、冻结配置 / 修订读取、冻结问答 | 不推断语义正确或再次提交许可 |
| `adapters/` | 公开单次模型协议与只读预检、纯身份核验、百炼聊天/视频通信与 DashScope 配置规则、引擎子进程、Wan 冻结与对账 | 不替用户选择编辑对象 |
| `media/` | 媒体探测、真实帧、证据图、音视频处理 | 不自动修复像素或重选编辑目标 |
| `engine/` | `video_edit` 命令适配；`configuration` 安全读取、源哈希、create-only 冻结与统一配置，百炼专属规则委托 adapters/bailian；`runtime` 延迟模块加载、错误与路径边界 | 不重跑业务意图与视觉理解 |
| `observability/` | 事件 / 耗时与安全的业务 Prompt 留痕 | 不修改历史事件或作为语义验收 |

表中短目录均相对 `scripts/video_object_edit/`。代码保留常规包导入和源码调用，不要求安装本项目，也不增加 sys.path 注入或旧路径转发。
资源目录仍为仓库 `config/`；真实运行数据在外部工作项目的 `.video-edit/`。发布配置与任务配置不是同一目录。

## 业务入口与只读预检

- `precheck-model`：只读核对百炼聊天配置、本地依赖与 `api_key_env` 存在性；不联网、不输出或持久化 Key 值、不建作业、不运行 doctor(generate)。CLI 仅在百炼本地凭据缺失回执后用登录 Shell `exec` 同一 Python 入口一次，继承环境并保留参数与标识；不重复已发出的模型请求。
- `analyze`：明确只看 Prompt / 不生成时使用，固定 `PLAN_ONLY`，默认 `--until prompt` 返回 `PLANNED`；可按 `--until` 累计停止。意图停点不需要素材；分析不读取生成配置，不向 Wan 上传或提交，但在线模型仍向百炼发送原话及证据 PNG，并产生模型用量。
- `run`：完整编辑请求默认 `GENERATE`，客户作答后沿原作业继续到交付，不额外等待「生成视频吧」。新生成作业先对同一生成配置做本地预检，再建立作业并执行意图与后续阶段；到生成阶段消费已绑定快照。配置预检不是网络提交，也不是业务确认。
- `generate --analysis-id`：只看 Prompt 后又明确要求生成时，用原分析 `request_ref` 核实结果，先完成配置预检，再保存生成关联与来源快照；复用原 Plan / Prompt，不重新调用意图、理解或编译阶段。
- `resume` 沿用冻结模式与原标识。`analyze` 恢复只推进到分析停点；`run` 作业接受当前编辑问题的答案后按冻结模式继续，默认 `GENERATE` 继续生成与交付。`generate` 创建的关联作业不再接受编辑答案，只读取自身来源与配置快照恢复，不依赖原分析目录仍然存在。

统一脚本路由 `run/analyze/resume/generate/status/prompt-tests`；诊断仍用 Python CLI。回执不裁剪，保留 `project/request_ref/task_id` 及原业务字段。`run/analyze/resume` 的 `NEEDS_USER_CHOICE` 正常退出 0；三组 `prompt-tests` 总报告有待答时退出 3，无待答且未全部完成时退出 2。正式调用参数与标识派生见 [运行参考](../../references/runtime.md)。

## 六阶段

| 阶段 | 模块 / 主要输出 | 外部副作用 |
|---|---|---|
| 意图 | `intent_stage.IntentClassifier`；意图分类 | 百炼进程内纯文本单次调用 |
| 素材 | `material_stage.MaterialPreparation`；原件 / 工作素材绑定、已校验 metadata 与参考图帧 | 本地原件留存、格式适配、完整参考图帧登记与来源绑定 |
| 理解 | `understanding_stage.EditUnderstandingService`；EditContract 或待答 | 全量 RGB 统计、按需源帧登记、一次百炼编辑理解，必要时补证 / 冻结问题 |
| Prompt | `prompt_stage.PromptCompilationStage`；中文 Prompt 与 Plan | 编译本身是纯函数；发布与绑定由编排处理 |
| 生成 | `generation_stage.GenerationService`；供应商任务 / 下载视频 | 现有授权、同快照冻结、至多一次提交、等待下载 |
| 交付 | `delivery_stage.DeliveryService`；技术交付回执 | 音频封装与本地技术校验 |

素材准备先保存 `source_input` / `reference_input` 原件，再制作 `source` / `reference` 工作素材。normalizer 严格校验后输出 metadata，prepare 直接复用，不再次 probe；兼容原生视频复用同次输入探测事实完成 source 域严格校验，转码 / 重封装后的输出仍独立 probe，不把原始输入接受条件当作工作素材条件。内部域仍为 MP4/H.264 与不透明 JPEG/PNG；本地 source 域为1–45秒、16–60fps与既有尺寸、旋转、SAR、色彩要求；生成前按模型检查，Wan3仍为1–15秒/16–60fps，HappyWan为2–45秒/24–60fps。源完整真实 PTS 索引保留在 metadata，prepare 只先登记完整参考图帧，不每秒预抽源 PNG，不写旧 `pending_frame_batches` / `initial_batch_limit`；后续理解或 inspect 按需登记源帧。

授权校验绑定工作素材 hash；原件与工作素材字节不同时，按 `input_provenance` 核对冻结的准备记录及两端实际文件，不要求转换前后 hash 相等。生成授权与视觉外发共用这一来源校验，仍分别保留各自的许可边界。

理解仍全量解码统计 RGB 分组，不因源 PNG 按需登记而免看原视频。≤6 个 distinct RGB 组可用代表帧，其余按数值变化段选择简单源通常 7 张、复杂源最多 16 张源帧，加完整参考图；全作业一次补证后最多 17 张源帧。数值分段不是硬镜头锁，也不是语义穷举。证据版本为 `v2-evidence/3`，规划身份为 `grounded-edit-contract/42`；`_SAMPLING` 新增 `image_transport='native_png_list/1'`，数值采样规则不变。指令 hash 与有序图身份随之绑定，旧缓存不得混用。候选优选先满足原话限制、参考完整外观设计、原功能演示目的与进程及连续支撑，再最小化连带变化。有可表达的相容改造时保留作用目标、连续内容物流与落点，调整必要动作，不优选取消或把完整演示缩成只开盖；参考静图未出液不等于不能出液，不推隐藏泵、喷嘴或物性，不留下无来源积液。候选按可见支撑/接触变化区分同场景相邻的无手接触静置与后续手接触/提起；相容无接触静置优选保持，不因新构型主动加手接触。新握持从实际接触开始或明确新许可起，READY 不倒灌此前静置；原有静态手接触仍承接，必要操作支撑不以源手数为先决，先考虑各手同时任务与转移。直接参与商品识别或演示、与新方案不相容或占用必要支撑的分离道具，在证据允许时将明确处置与动作组合为完整优选，另给保持道具的保守互斥备选；擦除须写明对象、填补范围及阶段，身份未知如实说明，不默删未决目标或背景，不推荐原话禁止的变化。多握持点不证明必需双手，容器色不证明真实液色；确需新内容物示意配色且无用户指定、无可见真实颜色依据时，优选协调参考替换主体的主要可见外观主色，辅助印图/标签色居后、不猜商品调性；question 标明示意非真实物性，description 固定具体结果、不留可选子分支，用户指定配色优先，未改变内容物保持源样，相关物件取舍不扩散到无关背景或未决目标。唯一优选 label 带「（推荐）」，description 只写固定结果、适用阶段与保持，无可行优选不标记；推荐不是许可、不替客户选择，不新增模型节点或校验。

前置 `_panels` 不再先缩放至 960；每个实际采样源帧与完整参考图按工作素材原生尺寸分别无损编码为有序 `native_images` PNG。`images_sha256` 绑定整个有序列表；每张图的独立索引、字节 hash、尺寸与原生坐标对应绑定，源图还绑定真实 FrameID/PTS/时间元数据，静态参考图没有视频时间或 FrameID。原拼图 `image_path` 及其 hash 保留给用户预览，不再送模型，也不能代替有序图与逐图 checkpoint 绑定。原生仅指当前工作素材的解码像素，不是图像增强，不恢复已丢失像素，也不保证服务端零缩放。

编辑理解由 百炼 qwen4-max 一次读取完整原话、实际答案及有序原生源图/参考图，带图默认 `detail=high`，关闭推理；TEST_RESPONDER 带图时使用该轮同一原生图列表与对应的精简身份/区域/映射元数据，不称与理解元数据完全相同。模型、thinking、输出上限与数值采样规则不变，没有源观察或独立审核生产节点。模型回复与有序附图、请求及实际模型身份冻结绑定；像素解释不是许可来源，许可只来自原话和实际答案；未决的外观/构型、操作许可与可见实体范围先做真实业务澄清，不让客户认证物理身份；未选实体保持，已确定的目标部件不排除，已答范围不重复问。执行已选范围所必需的缺失像素仍补证或停止，不为无关身份考证阻断。补证保留原证据并追加真实视图，旧冻结不迁移。

编辑理解只使用 READY、NEEDS_USER_CHOICE 和 NEEDS_EVIDENCE 三状态。真实歧义先冻结问题，按同作业答案前缀继续；READY 后校验合同、真实帧引用和最后应用答案，再直接保存，不追加审核或内部纠错。确认的是方案，不是完整 WanPrompt 字符串；执行只细化原话与实际所选 description，已选正文原文全条进入 allowed_changes，不扩张、撤销或混淆操作。description 以实际动作变化明确连续阶段，不用“前后段”省去中间接触；READY 不用 question/label 扩大正文阶段，不新增全片统一手数。description 事先明确新操作开始所需部件状态、各手接手/支撑、取下部件去向及结束恢复，与操作范围一并确认；READY 只落实，不新决定开启/闭合。可用已有切镜对应的准备/结束状态表达，不要求展示所有机械动作，不增加镜头/特写或时长，不造画外手、第三支撑或未授权道具；真实准备未决才具体澄清，不一律取消演示，许可与保护不相容仍沿原 NEEDS_USER_CHOICE，不强行 READY。源数量与承托逐实际阶段记录，不概括为全片；全部候选与READY图文按参考真实部件/表面分配，局部换外观也不跨部件迁字，未知内壁/底面不由外壁推定，未获细节按源证据保护。完整设计不等于全部像素可见，不为显露图案移除未选承托物；其余相容接触、数量与自然遮挡保持，未知源事实不编造。group 列全获准改变源对象，replacement_description 只命名真实参考替换外观，允许改动与目标状态分别明确各对象操作；纯编译开场不再统一替换整组。新 Plan 仍为 `video-edit/2.2` 并逐字核对当前渲染；旧 2.1/2.2 使用现有冻结上下文只读核验，不改旧 Plan/Prompt/hash、不重编。旧未完成任务按身份守卫停止，不清缓存绕过，不承诺跨版本重规划。结构或 hash 一致不证明自然语言语义，独立业务测试和成片验收另行核对。无补问或补证时通常两次生产模型调用，Prompt 编译仍为纯函数。

## 状态权威

| 要判断的事实 | 权威来源 | 不能拿来替代的东西 |
|---|---|---|
| 客户完整请求、作业输入与模式 | `analysis-request.json` / `spec.json`，任务侧 `plan.context.json` | 可变 manifest、命令显示文本 |
| 素材身份与已完成产物 | 原件 / 工作素材各自的字节 hash、input_provenance、登记 manifest、checkpoint 的 artifacts 绑定 | 路径相同或文件存在 |
| 模型读取的图片内容与顺序 | 有序 `native_images`、`images_sha256`、逐图索引/原生坐标/源 FrameID/PTS/hash 及 checkpoint 的逐图 artifacts 绑定 | 用户预览拼图的 hash、路径相同或仅文件存在 |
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
| 任务 `v2/plan-r1.json` / `edit-plan-binding-r1.json` | 编译产物与理解来源绑定，create-only；理解来源纳入整个有序原生图 `images_sha256`，每张 PNG 另由 checkpoint 绑定，预览拼图 hash 不足以替代；controller 校验并绑定，不等同于供应商请求 |
| 任务 `plan.json` / `plans/vN.json` | 当前发布索引与不可覆盖修订；新 Plan 为 `video-edit/2.2`，旧 2.1 仅由冻结 schema 只读兼容，不重跑理解或编译；存储发布维护索引，Wan 沿任务 state.plan_ref 读取原修订与 Prompt；提交后不能换 Plan |
| 作业 `llm-config.json` | 聊天有效配置与源字节 hash、参数和指纹，create-only 并绑定 checkpoint；续跑不重新按项目配置换模，与生成配置分开 |
| 作业 `confirmed-plan.json` | 生成侧独立来源快照；新百炼分析的 LLM 配置指纹与响应身份在来源中核验，旧已发布 Plan 不补新配置；恢复读取它，不依赖原分析目录，不重新编译 Prompt |
| 项目 `config.toml` / 作业 `generation-config.json` | 前者可编辑，作为新作业模型选路来源；后者冻结同一 ValidatedConfig，绑定后不回读项目配置源，已提交恢复不按新目录版本重新派生旧快照 |
| 任务 `config.snapshot.json` / `request-binding.json` | 任务有效配置与请求、素材、Plan、能力绑定；冻结和提交前各自复核，不合并安全时点 |

LLM 源配置与冻结记录分别为项目 `.video-edit/llm.toml` 与作业 `llm-config.json`，由现有 configuration 安全读取与非写入预检，冻结模型、空间、端点、环境变量名、源字节 hash 和输出参数；聊天配置规则（模型、区域、workspace/端点、环境变量名与三角色参数）归 `adapters/bailian.normalize_bailian_config`。`precheck-model` 与真实 `call` 共用同一只读预检守卫，只报告配置、依赖与凭据存在性，不联网、不读 Key 值。Key 值与其 hash 不持久化。当前只接受 `qwen4-max`；意图、理解与测试推荐共享该作业配置，不提供任意换模或 CLI 参数覆盖。角色指令归具体阶段/测试所有者，组合调用 ModelClient（`call`/`precheck`）；唯一在线实现 bailian，历史身份核验归无 SDK/cv2/numpy 依赖的 model_identity。新身份 `bailian-response-exact/1` 绑定请求/响应模型、响应 ID、配置与完整请求指纹，不伪造旧 actual_models。旧未完成 Qoder 推理明确拒绝，旧已完成冻结事实仍离线读取。新外发收件人为 bailian，旧 qoder-only 许可不能换名复用。参数/格式支持和视觉语义仍待真实授权验证，开发模拟不替代验收。

Wan 的真实 HTTP/OSS 由 bailian_video 承担：各自校验上传、异步 POST、查询、结果下载的端点、响应和超时。wan 保留永久提交意图、任务锁、冻结与持久化对账，不将视频提交放进聊天 SDK 或重试链；同一 config.toml 的模型选择映射为 Wan3 / HappyWan 两类具体参数规则，默认 HappyWan Prime、auto 保持不变。新配置预检不受项目历史迁移报告门禁约束；冻结请求仍绑定完整能力目录哈希，目录升级可能阻断旧未提交冻结请求，不重冻旧记录。已提交等待只核验原快照、凭据和可信端点，不按新目录版本重验。

三个日志组件也不是可任选删除的重复层：

- PipelineLogger：脱敏 trace / span、耗时、线程与运行错误，支持配置失败取证。
- PromptJournal：组装业务事件，Wan Prompt 仅从冻结 request 读取。
- prompt_log：私有原文的字段 / 凭据检查、锁内追加、0600、fsync 与 event_id 去重；不能套用脱敏日志替代逐字留痕。

## 现有边界缺口

目录已按职责划分，但模块依赖并非完全单向，需区分已清与仍在：

- 已清：配置选路与校验移至 `engine/configuration`，作业 / 阶段 / Wan 不再反向调用 CLI 配置实现；冻结配置读取归 `storage/job_store`。Plan 发布也归存储，controller 不借用引擎命令实现；重复失败结果与 Prompt 留痕分别为 `_failure_result`、`log_prompt`，停点共用 `_UNTIL_ORDER`。
- 共享边界：CLI 与配置的相同错误 / 模块加载 / 绝对路径检查归 `engine/runtime` 一份实现；控制器共用具体 `_generate_and_deliver` 尾段。DeliveryService 仅消费 store，不注入未使用的引擎和 journal。
- 有意保留：configuration 与 Wan 的具体能力 / 冻结绑定核验按函数调用时机延迟加载；GenerationService 与 submit 各自完成只读冻结核验。`run/analyze/generate` 复用具体控制器装配、结果补字段和日志收尾函数，但 JobStore 创建 / 绑定、预检、锁、早停与 `finally` 仍由各入口保持原时机，legacy 恢复不合并。
- 不同安全时点的读取（首次冻结、提交前复核）保持独立校验，不为减少重复行数合并。

目录和职责收敛不等于完整的单向供应商抽象；冻结与提交仍绑定当前 Wan 的一次提交语义，不宣称后端已可替换。JobStore 的共享作业上下文和多个状态 / 索引仍需按上文权威范围理解，不能因同名合并。

## 图与验证边界

- [技术架构](technical-architecture.mmd)：当前组件与外部依赖。
- [业务流程](business-flow.mmd)：默认全流程、明确只看 Prompt 的停点、后续生成与提交后恢复；本地配置预检与生成冻结分开表示。
- 源码编译、导入、CLI 参数检查只说明工程装配；不证明视觉理解、收费生成或未知提交恢复通过业务验收。
- 稳定授权规则：开发阶段不运行自动化测试；理解模型调用、素材上传与 Wan 生成仅在当轮明确授权范围内执行；技术交付回执不等于视觉验收；历史任务、答案、Prompt 与冻结记录不可修改。
