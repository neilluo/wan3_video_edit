---
name: video-object-edit-v2
description: 用户提供原视频、参考图和目标描述，要求替换可见对象、组件或对象组合并保留其余场景、动作和遮挡时使用；也用于只要中文 Wan3 Prompt 草稿、不生成视频的场景。
---

# video-object-edit-v2

## 日常入口：默认全流程

**原视频、参考图和完整编辑原话已明确时，加载本 Skill 后的首个工具调用就是统一脚本。** 直接使用宿主提供的附件路径；普通相对路径以命令的当前目录为准，含 `.`、`..` 路径组件或符号链接的输入仍拒绝，其他目录素材传规范绝对路径。不知道用户指的是哪个文件就一次问清；不列目录找候选、不读参考图、不查记忆或历史作业，也不查工作根、Key、配置或运行 `--help` 预检。参数须独立引用，不把原话拼成 Shell 代码。

默认将明确的视频编辑执行请求按全流程处理，调用前告知会上传素材并生成视频；不另加一次生成确认。只有用户明确只看 Prompt、先验证到 Prompt 或不要生成视频时，才使用 `analyze`。两种模式都必须由真人回答真实编辑歧义，不代选。

```bash
# 默认全流程；回答真实歧义后自动继续到生成和交付。
sh "<已安装Skill目录>/scripts/video_pipeline.sh" [--project "<工作根>"] \
  run --source "<原视频>" --product "<参考图>" --target "<完整原话>" \
  [--request-ref "<本次作业标识>"]

# 仅在用户明确要求只看 Prompt 或不生成时使用。
sh "<已安装Skill目录>/scripts/video_pipeline.sh" [--project "<工作根>"] \
  analyze --source "<原视频>" --product "<参考图>" --target "<完整原话>" \
  [--request-ref "<本次分析标识>"]
```

未提供标识时，`analyze` / `run` 每次调用都新建作业并分配新的 `request_ref`，不按输入派生，也不复用旧作业的问答或结果；后续只用回执中的 `project` 和 `request_ref` 继续（`resume` / `status` / `generate`），不使用底层 `task_id` 代替。没有真实歧义时按回执直接继续或交付，不为继续而强行提问。从本次命令的单个 JSON 回执直接交接，不另读日志或查源码：

- `NEEDS_USER_CHOICE`：展示 `image_path`（若有）、`question` 和原样选项。用户作答后立即执行 `sh "<已安装Skill目录>/scripts/video_pipeline.sh" --project "<回执project>" resume --request-ref "<回执request_ref>" --choice "<用户选择的选项ID>"`，不是只回复“已确认”便结束。恢复沿原冻结模式：全流程继续到交付，只看 Prompt 继续到 Prompt；遇到新真实问题再问。
- `PLANNED`：只看 Prompt 的正常停点，交付 `edit_brief` 和 `prompt_draft` 原文并结束；不因模式默认值改变而提交旧分析。用户后来明确说“生成视频吧”时，直接执行下面的 `generate`，不先试预览命令、不重新理解或编译。
- `DELIVERED`：交付实际视频路径、技术状态和验收状态；不把技术交付当作视觉验收。
- `CANCELLED`：告知已取消，不作为工具故障重试；取消不撤销已完成的百炼调用或已提交的云端任务。
- `REJECTED`、`STOPPED` 或调用失败：返回实际原因，不换身份重跑；未知提交只沿原生成标识对账。后台进程启动只称“已启动”，有真实供应商回执才称“已提交”，结束通知后读取实际回执并交付。

```bash
# 用户已查看 Prompt，并明确授权生成。
sh "<已安装Skill目录>/scripts/video_pipeline.sh" --project "<回执project>" \
  generate --analysis-id "<分析回执request_ref>"

# 已启动生成的恢复；仅用生成回执的标识，不重复创建。
sh "<已安装Skill目录>/scripts/video_pipeline.sh" --project "<生成回执project>" \
  resume --request-ref "<生成回执request_ref>"
```

脚本解析安装软链接；工作根未提供时使用真实 Skill 根的兄弟目录 `.video-object-edit-v2-work`，只使用其 `.video-edit/.venv/bin/python`。缺环境时停止，不自动安装或借用解释器。全流程和显式生成由既有生成路径预检、绑定配置并执行；只看 Prompt 不检查 Wan 配置或凭据、不上传或生成。百炼本地凭据缺失时，CLI 最多用已验证的登录 Shell 重新执行同一 Python 入口一次，继承环境，不提取或打印 Key、不改全局配置。意图、理解仍向百炼发送原话及证据 PNG，产生模型用量。

## 按需查阅

仅在指定停点、诊断、运行固定三组测试、明确授权生成，或按原生成标识恢复已提交作业时，才查[直接 CLI 命令](references/runtime.md#命令)。流程与模块对应见[架构概览](docs/architecture/overview.md)；`video_edit.py` 仅用于底层诊断和登记。

生成配置与登录环境恢复交给既有生成路径。`SUBMITTING` 不是提交成功，只有带 `provider_task_id` 的真实回执才称已提交；重复结束通知不触发新生成，未知提交只用原生成标识对账。

## 阶段边界与暂停

每个阶段边界是安全的暂停点。到达 `--until` 指定的阶段后，流水线正常返回 `completed=true` 和明确的 `stage` 字段，不继续下游。这不是任意指令的无损 kill——是在阶段边界的安全停止。

- `until=intent`：返回意图分类结果，`phase=INTENT_ACCEPTED`。
- `until=understanding`：返回编辑合同，`phase=UNDERSTOOD`，`prompt_draft=null`。不暗调用编译器。
- `until=prompt`：返回编辑简述和中文 Prompt，`phase=PLANNED`。不向 Wan 上传素材、不提交、不生成视频。

`completed=true` 只表示到达指定阶段，不等于客户验收。验收始终为 `PENDING`。

## 素材绑定

原始素材在首次准备阶段绑定（`analysis-materials.json`，create-only），绑定后不可变。新任务先保存 `source_input` / `reference_input` 原件，再自动制作并登记 `source` / `reference` 工作素材；`input_provenance` 记录原件哈希、转换方式和视频时间来源。已兼容素材不转码，H.264 容器优先只换封装；透明图自动白底展平。主流 MP4、MOV/M4V、MKV、WebM、AVI 和 JPEG、PNG、WebP、BMP、TIFF、静态 GIF、HEIC/HEIF 按本机既有解码能力处理，仅接受自包含的实际媒体容器；损坏、动图多帧、HDR、无法保留时序的 VFR、多主视频流或超出实际资源域时明确停止，不静默裁剪或安装依赖。正常格式适配不需要用户作工程选择。

工作素材仍限于实际 MP4/H.264 与不透明 JPEG/PNG；源工作视频必须满足 source 域 1–15 秒、16–60fps 及既有尺寸、旋转、SAR 与色彩要求。normalizer 严格校验后输出 metadata，prepare 直接复用，不再次 probe。prepare 保留源真实 PTS 索引，只先登记完整参考图帧，不每秒预抽源帧；源 PNG 由后续理解或 inspect 按需登记，不等于不看原视频。

后续 `resume` 不需重复传素材；传入时仍须与原始绑定一致。`ConfirmedPlan` 核验原件来源后冻结实际工作路径与哈希，生成复用工作素材而非重新转换原件。

## 待答与继续

当编辑理解需要客户澄清时，返回 `NEEDS_USER_CHOICE`，包含问题原文、选项列表和证据图路径。`run`、`analyze`、`resume` 将待答作为正常回执（退出码 0），不是执行失败；三组 `prompt-tests` 总报告有待答时退出 3，全部停止或失败时退出 2。此时：

- 不带 `--choice` 的 `resume` 只重新展示问题，不调模型。
- 带 `--choice <选项id>` 的 `resume` 提交回答，在同一证据上做一次受约束理解。
- 相同回答幂等；不同回答 `CHOICE_CONFLICT`；不在选项内 `CHOICE_INVALID`；没有待答问题 `CHOICE_NOT_PENDING`。

## 生成：复用已查看的 Prompt

统一入口的 `generate --analysis-id` 承接用户查看 Prompt 后的明确生成授权。它复用分析作业已发布的 Plan 和中文 Prompt，不调用 IntentClassifier、EditUnderstandingService 或 PromptCompilationStage。默认全流程的 `run` 已包含生成要求，回答编辑问题后无需再调用 `generate`。

- 分析作业必须已到 `PLANNED` 阶段（有已查看的 Prompt）。未到 Prompt 阶段返回 `PROMPT_REQUIRED`。
- 分析作业保持 `PLAN_ONLY` 不可变。`generate` 创建新的关联 `GENERATE` 作业，绑定分析 ID、Plan/Prompt hash、素材 hash 和生成配置。
- 重复同一 `generate` 指令（同一分析 ID + 同一 Plan hash）派生同一 `request_ref`，幂等恢复，不重复创建。
- 不同生成配置不会被静默接受——配置指纹不匹配时硬停。
- 已提交或 `SUBMISSION_UNKNOWN` 的作业不换身份重发，只用原 `request_ref` 对账。
- 普通分析 `resume` 不会提交生成。

## 提交后停止不等于取消

提交 Wan 生成后，停止本地等待进程不会取消云端任务。`SUBMISSION_UNKNOWN` 状态保留原提交意图，只能用原 `request_ref` 对账，不自动重发、不换账号或模型。

## 意图入口

显式调用不代表请求就是视频编辑。`run` 和 `analyze` 在准备素材和任何 Wan 操作前强制做一次纯文本意图识别，`--target` 原话不改写。

- `NOT_VIDEO_EDIT`：提示"该请求不是视频编辑任务，不能执行"并结束，不准备素材、不调用 Wan。
- `VIDEO_EDIT`：进入本地准备与编辑理解，不要求客户先给技术 Prompt。
- `UNCLEAR`：确实无法判断是否在要求修改已有视频时停下来问客户（`choice_kind=INTENT_UNCLEAR`，选项 `edit` / `cancel`），用 `resume --choice edit|cancel` 回答；无素材时先确认，客户确认后再带素材运行。
- 分类服务、协议或模型核验失败是技术失败，不能冒充 `NOT_VIDEO_EDIT` 或 `UNCLEAR`，也不默认放行。

## 百炼环境与历史恢复

新分析须预先由调用方配置外部项目 `.video-edit/llm.toml`（`config/llm.example.toml` 为非秘密模板，空间/区域须显式填写），凭据仅注入运行环境。配置、本地依赖与凭据可用 `precheck-model --project` 只读核对：不联网、不建作业，仅报告凭据存在性，不输出或持久化 Key 值，缺文件/依赖/凭据只报告缺项。首次在线调用前冻结配置和调用参数，续跑不改模型或参数、不切供应商、不回退 qodercli。历史已完成理解/Plan/Prompt及提交记录只读，无新 LLM 配置/Key/SDK 要求；旧作业还需 Qoder 推理时停止并提示新建分析，待答展示/取消不调用模型。详见 [配置与恢复](references/runtime.md#百炼分析配置与只读恢复)。Qwen4 的严格结构化输出已在当前北京业务空间实际调用验证；视觉语义与成片效果仍需分别验收，文档一致性或离线诊断不替代业务验收。

## 规划链路

1. 意图识别：纯文本，百炼 qwen4-max，thinking disabled。
2. 本地准备：保存原件，登记兼容工作素材的哈希与已校验 metadata，保留源完整真实 PTS 索引，只先登记完整参考图帧，不预抽源 PNG。
3. 编辑理解：全量解码统计 RGB 分组；≤6 个 distinct RGB 组可用代表帧，其余按数值视觉变化段选择代表帧及变化峰，简单源通常 7 张、复杂源最多 16 张源帧，加完整参考图组成一张 PNG。百炼 qwen4-max 同时看完整原话、源帧、参考图和实际已确认答案，关闭推理，输出中文编辑合同或具体澄清问题。没有额外源观察、独立审核或内部纠错模型节点；规划身份为 `grounded-edit-contract/38`。理解指令以整段新商品呈现一致为默认推荐目标：存在可行优选的澄清问题要求唯一优选 label 末尾带「（推荐）」，无可行优选不标记；推荐不是许可、不替客户选择，状态与冻结协议不变。数值分段不是硬镜头锁，也不等于逐帧语义穷举。
4. 泛称替换未确定外观/构型或操作许可时，先问具体互斥业务问题；客户可按可见特征选择编辑范围，不认证隐藏物理身份。已选范围不重复问，非目标保持，许可不扩散到未改变的静态持握阶段。仅执行所选范围所必需的缺失像素触发一次补证；原证据保留，补证后最多 17 张源帧，另加参考图。客户回答后在同一证据上按冻结答案前缀做受约束理解：已选答案的许可正文完整进入 allowed_changes，后继理解只细化实施，不重新概括已确认定义，也不以保护要求撤销答案。
5. READY 后严格校验合同、帧引用、最后已应用答案 ID 和输入绑定，再保存理解结果。结构校验不等于语义保证；测试与成片验收另行核对，不自动再调用审核模型。旧未完成规划不能混用新指令身份，已有冻结计划不重写。
6. 程序从合同确定性渲染编辑简述并编译中文 Prompt：`source_state` 仅供核对，`target_state` 写替换后的状态与动作，`allowed_changes` 限定保护例外；不把旧外观与旧操作故事写回生成目标。新 Plan 使用 `video-edit/2.2`，旧 `video-edit/2.1` 只读冻结兼容，不重编。无补问或补证时通常共 2 次模型调用（意图 + 编辑理解），不构成逐帧效果保证。

## 停下来问客户

- 目标或范围有多个合理解释：`EDIT_CHOICE`（`reason_code=TARGET_AMBIGUOUS`）。question 用模型原文，选项是程序编号的 `option_1..option_k`（2–4 个互斥业务选项，用可见特征和位置描述）加「取消」。只能选择一个选项 ID；可选择明确列出的组合选项，不支持多个 ID 或隐式全选。
- 编辑理解自报 READY，但当前候选尚未核对执行冻结答案、枚举出的同类实体 ≥2、原话未唯一指明时，程序不接受该结论，自动生成同类实体问题。恢复时先重放该决策，再用同一证据和截至当前问题的冻结答案前缀受约束理解；只有当前 `applied` 核对通过，才不重复问同一选择，不因答案非空跳过原问题。冻结、编号与回答规则同上，构造详见 runtime.md。
- 既有可恢复技术失败：`PLANNING_FAILED`，只有「重新分析」和「取消」，同一作业最多 3 轮。百炼严格响应、身份、配置、答案或冻结绑定失败直接硬停，不追加修正/规整调用。
- 返回 question、options（id/label/description）、image_path（模型看过的证据图）、request_ref、task_id、original_prompt、prompt_log。问题冻结在任务 `v2/pending-choice-<n>.json`，回答冻结在 `v2/user-choice-<n>.json`，都绑定 checkpoint 哈希。
- 每个规划轮次最多 2 个 `EDIT_CHOICE` 问题（含程序生成的），第 3 次仍不明确以 `TARGET_UNRESOLVED` 停止；重新分析后提问计数随轮次重来。

宿主收到待选择状态必须：展示 image_path 与 question 原文；用提问工具把 options 原样交给客户单选，不代选；按客户回答执行 `resume --choice <选项id>`；当前环境无法提问时保持待选状态并如实报告，不生成。

## 证据不足与技术失败

- 关键画面看不清、且再看一个时间点或局部就能解决时模型请求补证，整个作业最多一次。补证后仍看不清、请求的画面与已附相同、或额度已用：`EVIDENCE_INSUFFICIENT` 硬停，details 带 `evidence_reason`（`NO_PROGRESS`/`FOLLOWUP_USED`/`STILL_UNCLEAR`）与模型给出的 `missing_evidence` 中文说明。
- 百炼严格响应或身份失败（拒答、工具调用、截断、重复键、非有限值、额外正文）、非法理解输出及答案未执行直接 `STOPPED` 硬停，不生成 `PLANNING_FAILED` 或 pending 问题，不追加规整调用。已有冻结事实仍保留，不能重算覆盖。
- 理解阶段的总时限超时 `VISION_TIMEOUT` 及其他未列入硬停集合的可恢复技术异常，仍走既有 `PLANNING_FAILED` 重新分析/取消，最多 3 轮；提问计数按原轮次规则，补证额度不重置。意图/测试调用失败直接返回失败，不借此自动重试。
- 素材、缓存或冻结文件被改动、模型身份不符、授权与凭据问题都是硬错误，直接停止，不变成提问。

## 只看 Prompt 与生成

`analyze --until prompt` 或 `run --plan-only` 成功返回 `phase=PLANNED`、`mode=PLAN_ONLY`、`edit_brief`（中文编辑简述）、`prompt_draft`（中文 Wan3 Prompt 草稿）、`user_answers`、`planning_calls`、`video=null`、`acceptance=PENDING`，退出码 0。全程不检查 Wan 生成配置与密钥，不冻结请求、不向 Wan 上传素材、不提交、不生成视频；百炼调用仍有文字/证据图外发与模型用量。把 edit_brief 与 prompt_draft 原文交给用户，不要只回退出码或文件路径。

生成入口的配置预检仅校验配置来源、字段、端点、能力和同一快照的凭据存在性，通过后才绑定生成作业并准备素材。后续 `config-check --validated-config`、任务快照和冻结请求消费同一配置，不重新按项目路径选择。已有供应商提交只使用冻结配置等待/下载，不读取项目新配置。`SUBMISSION_UNKNOWN` 保留原意图，只能用原标识对账，不自动重发、不换账号或模型。

正式配置为 `<PROJECT>/.video-edit/config.toml`；显式 `--config` 优先，无效不回落。只有旧 `wan.toml` 时返回 `CONFIG_MIGRATION_REQUIRED`，均无配置时返回 `CONFIG_REQUIRED`；空模板不再作为可生成默认值。`configure` 创建正式配置与不可变迁移报告（0600），不覆盖、不改旧文件、不取密钥、不联网；已知旧 `repair` 字段须批准后移除。用户已取消 27 元预算限制，新的正式配置不含 `budget`；旧不可变迁移报告中的 `budget` 仅是已取消字段的历史来源，保留原始证据，不重写、不作为活动限制。

配置预检合法时，新的 `ConfigReadiness` 评估返回 `status=READY`、`reason_code=null`，不因任何金额、预算授权或执行证据阻断生成，也不新增费用审批或计费限制。`READY` 仅表示本地配置已校验，不构成收费生成授权；生成仍需现有显式生成指令和现有 policy。旧绑定中的 readiness 仅保留为历史诊断，不决定当前是否可生成；当前判断基于同一有效快照的新评估，原绑定不改写。冻结一致性、日志留痕、一次提交及未知提交原标识对账保护不变。

`repair-config` 仅为有完整配置失败记录、尚未冻结请求或写提交意图的作业追加一次绑定修订，原 spec、关联、素材、Prompt 和标识不改写；此入口本身不构成生成授权，执行原事故作业修订前另获批准。

## 旧作业只读恢复

升级前创建的作业没有模式标记：未提交的报 `LEGACY_RESTORE_ONLY`，请用新请求重新运行；已提交的只等待与交付；已下载供应商视频的只交付；提交状态未知的保持 `SUBMISSION_UNKNOWN` 对账。旧作业不重跑意图与规划，不用新模型校验旧计划，不改写旧记录。

## 提示词日志

逐字追加到 `<PROJECT>/.video-edit/prompt-log.jsonl`，作业目录留副本，0600、只追加、按 event_id 去重，历史行不改写。事件含 `PLANNED`（只看 Prompt 成功）、`STOPPED`（证据不足或目标始终不明确）、`NEEDS_USER_CHOICE`、`CANCELLED`、`REJECTED`、`SUBMITTING`、`SUBMITTED`、`SUBMISSION_UNKNOWN`、`NOT_SUBMITTED`、`FINAL`。字段含 mode、edit_brief、prompt_draft、user_choice、original_prompt；`wan_prompt` 只来自冻结的 request.json，只看 Prompt 时永远为 null。日志含原话与模型判断，属私有数据，不进分享包。

## 音频与交付

`[audio] use_wan_audio` 是唯一公开音频开关，默认 true：请求 Wan 音频并直接交付下载视频；false 请求无音频视频，下载后复制原音轨、视频不重编码并校验音视频包，缺音轨或时长、哈希、封装不符即停止。技术交付为 `DELIVERED/CHECKS_PASSED`，视觉状态仍 `NOT_REVIEWED`、验收仍 `PENDING`，技术完成不等于客户验收。

运行细节见 [runtime.md](references/runtime.md)，模型节点约定见 [agent-prompts.md](references/agent-prompts.md)，引擎命令见 [engine-runtime.md](references/engine-runtime.md)。
