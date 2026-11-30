---
name: video-object-edit-v2
description: 用户提供原视频、参考图和目标描述，要求替换可见对象、组件或对象组合并保留其余场景、动作和遮挡时使用；也用于只要中文 Wan3 Prompt 草稿、不生成视频的场景。
---

# video-object-edit-v2

看清客户要改哪个可见对象、怎么改、哪些不变，产出中文 Wan3 Prompt。语义不明确就停下来问客户，不替客户猜目标。
本包提供编辑理解、Prompt 编译、新生成、等待下载、音频交付和已有提交恢复，不提供导入已有视频与像素修复。

## 业务阶段

整个流水线由六个具体阶段组成，按固定顺序串联，可在阶段边界暂停与恢复：

| 阶段 | 实现模块 | 输入 | 输出 |
|---|---|---|---|
| 意图识别 | `intent_stage.IntentClassifier` | 客户原话（纯文本） | `VIDEO_EDIT` / `NOT_VIDEO_EDIT` / `UNCLEAR` 分类响应（含模型身份、原话 hash） |
| 素材准备 | `material_stage.MaterialPreparation` | 原视频、参考图 | 素材登记（字节 hash、真实 PTS、FrameID、尺寸）、抽帧证据 |
| 编辑理解 | `understanding_stage.EditUnderstandingService` | 原话 + 素材 + 证据 + 客户回答 | 已校验的编辑合同（EditContract）或待答问题或失败 |
| Prompt 编译 | `prompt_stage.PromptCompilationStage` | 编辑合同 | 中文编辑简述 + 中文 Wan3 Prompt + Plan，由编排器保存绑定 |
| 生成 | `generation_stage.GenerationService` | 冻结 Plan + 生成配置 + 授权 | Wan 提交、等待、下载 |
| 交付 | `delivery_stage.DeliveryService` | 下载视频 + 源音轨 | 音频封装、技术校验、交付 |

支撑组件：`job_store.JobStore`（不可变记录、hash 绑定、进度/缓存）、`decision_session.DecisionSession`（待答问题/答案/重放）、`engine_client.TaskEngine`（底层引擎调用）、`prompt_journal.PromptJournal`（提示词日志）。编排器 `pipeline_controller.PipelineController` 负责阶段顺序、停点和跨阶段产物交接；语义理解、Prompt 编译、生成与交付由各阶段模块承担。

所有阶段实现位于 `scripts/video_object_edit/stages/` 下同名模块中；编排实现位于 `application/`，底层引擎位于 `engine/`。两个 `scripts/` 入口仅负责调用对应的 CLI 实现。

## 路径

- `<V2>`：本文件所在目录的真实绝对路径。
- `<PROJECT>`：默认为 `<V2>` 父目录下的 `.video-object-edit-v2-work`。
- `<PY>`：`<PROJECT>/.video-edit/.venv/bin/python`，本包锁定的 Python 3.12 环境。
- `<PIPELINE>`：`<V2>/scripts/video_pipeline.py`。

运行需要锁定依赖、FFmpeg/FFprobe 和可用且已登录的 qodercli；缺少任一项即停止，不自动安装、不复制凭据、不改全局配置。同目录 `video_edit.py` 是本地引擎，只用于诊断与登记；不要用它 plan-check/submit 走生成，那会绕过意图识别、客户选择和提示词日志。

## 命令

```bash
# 独立意图分类（不需要素材、不需要 Wan 配置/密钥）
"<PY>" "<PIPELINE>" classify-intent --target "<完整原始请求>"

# 累计分析：意图 → [素材 → 理解] → [Prompt]，默认到 prompt
"<PY>" "<PIPELINE>" analyze --project "<PROJECT>" --target "<完整原话>" \
  [--source "<原视频>" --product "<参考图>"] \
  [--until intent|understanding|prompt] [--request-ref "<标识>"]

# 恢复分析作业：复用已完成产物，可推进到更高阶段
"<PY>" "<PIPELINE>" resume --project "<PROJECT>" --request-ref "<同一标识>" \
  [--until intent|understanding|prompt] [--choice "<单个选项id>"] \
  [--source "<原视频>" --product "<参考图>"]

# 初始化正式生成配置；旧 repair 字段的移除须经用户批准
"<PY>" "<PIPELINE>" configure --project "<PROJECT>" --from-config "<配置文件>" \
  [--approve-legacy-repair]

# 仅修正有可信配置失败证据的未冻结生成作业；不生成视频
"<PY>" "<PIPELINE>" repair-config --project "<PROJECT>" --request-ref "<原生成标识>" \
  --config "<有效配置文件>"

# 显式生成：复用已查看/冻结的同一 Prompt，不重新理解、不重新编译
"<PY>" "<PIPELINE>" generate --project "<PROJECT>" --analysis-id "<分析作业标识>" \
  [--config "<配置文件>"] [--policy "<授权JSON>"] [--request-ref "<标识>"]

# 全流程：一次执行至交付（生成模式）
"<PY>" "<PIPELINE>" run --project "<PROJECT>" --source "<原视频>" --product "<参考图>" \
  --target "<完整原话>" [--plan-only] [--config "<配置文件>"] [--policy "<授权JSON>"] [--request-ref "<标识>"]

# 只读查看 checkpoint
"<PY>" "<PIPELINE>" status --project "<PROJECT>" --request-ref "<同一标识>"
```

- `analyze` 的 `--until` 默认 `prompt`。`--until intent` 只需原话，不需素材；`--until understanding` 需要素材但不编译 Prompt；`--until prompt` 编译 Prompt 但不生成。
- `resume` 对分析作业：不带 `--until` 时沿用上次停点，不自动推进；指定更高 `--until` 时复用已有产物继续。`--choice` 回答待答问题。
- `generate` 是显式生成授权指令，复用分析作业已发布的 Plan/Prompt，不调用模型、不重新编译。分析作业保持 `PLAN_ONLY` 不可变；`generate` 创建关联的 `GENERATE` 作业。
- `run` 不带 `--plan-only` 是生成模式（GENERATE），一次执行至交付；带 `--plan-only` 同样在 Prompt 阶段停止，但沿用 `run` 的作业标识规则。需要分阶段推进时使用 `analyze` 与 `resume --until`。
- 退出码：0 完成；3 等待客户选择（`NEEDS_USER_CHOICE`）；2 停止或失败。
- `batch`、`timings` 见 [runtime.md](references/runtime.md)。

## 阶段边界与暂停

每个阶段边界是安全的暂停点。到达 `--until` 指定的阶段后，流水线正常返回 `completed=true` 和明确的 `stage` 字段，不继续下游。这不是任意指令的无损 kill——是在阶段边界的安全停止。

- `until=intent`：返回意图分类结果，`phase=INTENT_ACCEPTED`。
- `until=understanding`：返回编辑合同，`phase=UNDERSTOOD`，`prompt_draft=null`。不暗调用编译器。
- `until=prompt`：返回编辑简述和中文 Prompt，`phase=PLANNED`。不上传、不提交、不生成视频。

`completed=true` 只表示到达指定阶段，不等于客户验收。验收始终为 `PENDING`。

## 素材绑定

素材在首次准备阶段绑定（`analysis-materials.json`，create-only），绑定后不可变。后续 `resume` 不需要重复传素材路径；如果传了，必须与已绑定路径一致。意图阶段不需要素材；之后补齐素材时在首次准备阶段绑定，而非重建或重复分类。

## 待答与继续

当编辑理解需要客户澄清时，返回 `NEEDS_USER_CHOICE`（退出码 3），包含问题原文、选项列表和证据图路径。此时：

- 不带 `--choice` 的 `resume` 只重新展示问题，不调模型。
- 带 `--choice <选项id>` 的 `resume` 提交回答，在同一证据上做一次受约束理解。
- 相同回答幂等；不同回答 `CHOICE_CONFLICT`；不在选项内 `CHOICE_INVALID`；没有待答问题 `CHOICE_NOT_PENDING`。

## 生成：复用已查看的 Prompt

`generate --analysis-id` 是明确的生成授权。它复用分析作业已发布的 Plan 和中文 Prompt，不调用 IntentClassifier、EditUnderstandingService 或 PromptCompilationStage。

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

## 规划链路

1. 意图识别：纯文本，DeepSeek-Flash，thinking disabled。
2. 本地准备：登记原视频与参考图字节哈希、真实 PTS/FrameID、尺寸，抽取源帧。
3. 编辑理解：Qwen4-Max 一次同时看完整原话、源帧面板和参考图，thinking disabled，输出中文语义合同。
4. 必要时补证一次（本地补帧或局部放大，原证据保留）或问客户；客户回答后在同一证据上做一次受约束理解。
5. 程序从合同确定性渲染编辑简述并编译中文 Prompt，冻结 Plan。正常共 2 次模型调用（意图 + 编辑理解）。

## 停下来问客户

- 目标或范围有多个合理解释：`EDIT_CHOICE`（`reason_code=TARGET_AMBIGUOUS`）。question 用模型原文，选项是程序编号的 `option_1..option_k`（2–4 个互斥业务选项，用可见特征和位置描述）加「取消」。只能单选，不支持组合或全选。
- 编辑理解自报目标唯一，但枚举出的同类实体 ≥2、原话未唯一指明且本轮没有客户回答时，程序不接受该结论，自动生成同类实体问题。冻结、编号与回答规则同上，构造详见 runtime.md。
- 技术失败：`PLANNING_FAILED`，只有「重新分析」和「取消」，同一作业最多 3 轮。
- 返回 question、options（id/label/description）、image_path（模型看过的证据图）、request_ref、task_id、original_prompt、prompt_log。问题冻结在任务 `v2/pending-choice-<n>.json`，回答冻结在 `v2/user-choice-<n>.json`，都绑定 checkpoint 哈希。
- 每个规划轮次最多 2 个 `EDIT_CHOICE` 问题（含程序生成的），第 3 次仍不明确以 `TARGET_UNRESOLVED` 停止；重新分析后提问计数随轮次重来。

宿主收到待选择状态必须：展示 image_path 与 question 原文；用提问工具把 options 原样交给客户单选，不代选；按客户回答执行 `resume --choice <选项id>`；当前环境无法提问时保持待选状态并如实报告，不生成。

## 证据不足与技术失败

- 关键画面看不清、且再看一个时间点或局部就能解决时模型请求补证，整个作业最多一次。补证后仍看不清、请求的画面与已附相同、或额度已用：`EVIDENCE_INSUFFICIENT` 硬停，details 带 `evidence_reason`（`NO_PROGRESS`/`FOLLOWUP_USED`/`STILL_UNCLEAR`）与模型给出的 `missing_evidence` 中文说明。
- 技术失败（调用超时、协议或模型核验失败、输出不合法、客户选择未被执行）转 `PLANNING_FAILED` 提问，只有重新分析/取消，最多 3 轮；重新分析后提问计数重来，补证额度不重置。
- 素材、缓存或冻结文件被改动、模型身份不符、授权与凭据问题都是硬错误，直接停止，不变成提问。

## 只看 Prompt 与生成

`analyze --until prompt` 或 `run --plan-only` 成功返回 `phase=PLANNED`、`mode=PLAN_ONLY`、`edit_brief`（中文编辑简述）、`prompt_draft`（中文 Wan3 Prompt 草稿）、`user_answers`、`planning_calls`、`video=null`、`acceptance=PENDING`，退出码 0。全程不检查生成配置与密钥，不冻结请求、不上传、不提交、不生成视频。把 edit_brief 与 prompt_draft 原文交给用户，不要只回退出码或文件路径。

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
