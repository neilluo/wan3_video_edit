# 运行细节

业务入口为 `scripts/video_pipeline.py`，实现位于 `scripts/video_object_edit/application/video_pipeline.py`。本地引擎命令见 engine-runtime.md。

## 阶段与模块

流水线由六个具体阶段组成，由 `pipeline_controller.PipelineController` 薄编排器按固定顺序串联：

| 阶段 | 模块 | 类 |
|---|---|---|
| 意图识别 | `intent_stage.py` | `IntentClassifier` |
| 素材准备 | `material_stage.py` | `MaterialPreparation` |
| 编辑理解 | `understanding_stage.py` | `EditUnderstandingService` |
| Prompt 编译 | `prompt_stage.py` | `PromptCompilationStage` |
| 生成 | `generation_stage.py` | `GenerationService` |
| 交付 | `delivery_stage.py` | `DeliveryService` |

阶段模块位于 `scripts/video_object_edit/stages/`。支撑组件按职责归入 `storage/`（JobStore、DecisionSession）、`adapters/`（TaskEngine / EngineCLI）和 `observability/`（PromptJournal）；完整代码导航见 [架构概览](../docs/architecture/overview.md)。

## 运行环境

[日常宿主入口](../SKILL.md#日常入口只到-prompt) 是 `scripts/prompt_preview.sh`。脚本从自身安装位置解析真实 Skill 根，按显式工作根（`--project` 在子命令前）或默认兄弟目录 `.video-object-edit-v2-work` 选择 `.video-edit/.venv/bin/python`。相对素材以调用目录为基准，仍由既有 CLI 校验实际输入。直接 Python CLI 的 `--project` 仍为必填。依赖只按本包 pyproject/uv.lock 建立，另需 PATH 中的 FFmpeg/FFprobe 与已登录的 qodercli；缺项停止，不自动安装、不借用其他项目环境、不打印凭据或改全局配置。

宿主预览只支持 `analyze` 和 `resume` 至 Prompt。未指定标识的新分析分配新 `request_ref`，恢复仅查指定分析作业；`NEEDS_USER_CHOICE` 和 `PLANNED` 都是正常回执（退出码 0），`STOPPED` 为失败。回执直接携带 `project`、`request_ref` 以及问答或 Prompt 所需字段，不带底层任务 UUID。下文直接 CLI 的退码、默认标识派生与生成能力不变。

所有路径用真实绝对路径，参数以数组传给子进程，不把原话或素材路径拼进 Shell 命令。stdout 是单个结构化 JSON。分析返回的 `request_ref` 是 `resume --request-ref` 和未来明确授权的 `generate --analysis-id` 使用的分析标识；`task_id` 是底层媒体任务标识，不能替代分析标识。生成返回自己的 `request_ref`，提交后恢复使用这一生成标识。

## 命令

```bash
# 独立意图分类
"<PY>" "<PIPELINE>" classify-intent --target "<完整原文>"

# 累计分析（默认 --until prompt）
"<PY>" "<PIPELINE>" analyze --project "<PROJECT>" --target "<完整原话>" \
  [--source "<SOURCE>" --product "<REFERENCE>"] \
  [--until intent|understanding|prompt] [--request-ref "<REF>"]

# 三组 Prompt-only 业务测试；清单与输出不进入发布目录
"<PY>" "<PIPELINE>" prompt-tests --project "<PROJECT>" --cases "<外部清单JSON>" \
  [--run-id "<本次唯一标识>"]

# 恢复分析作业
"<PY>" "<PIPELINE>" resume --project "<PROJECT>" --request-ref "<REF>" \
  [--until intent|understanding|prompt] [--choice "<单个选项id>"] \
  [--source "<SOURCE>" --product "<REFERENCE>"]

# 正式配置初始化/迁移；旧 repair 字段须明确批准后移除
"<PY>" "<PIPELINE>" configure --project "<PROJECT>" --from-config "<CONFIG>" \
  [--approve-legacy-repair]

# 未冻结、确定未提交作业的本地配置修订；原标识和历史不改写
"<PY>" "<PIPELINE>" repair-config --project "<PROJECT>" --request-ref "<原GEN>" \
  --config "<CONFIG>"

# 显式生成（复用已查看的 Prompt）
"<PY>" "<PIPELINE>" generate --project "<PROJECT>" --analysis-id "<分析作业标识>" \
  [--config "<CONFIG>"] [--policy "<POLICY JSON>"] [--request-ref "<REF>"]

# 全流程（一次执行至交付）
"<PY>" "<PIPELINE>" run --project "<PROJECT>" --source "<SOURCE>" --product "<REFERENCE>" \
  --target "<完整原话>" [--plan-only] [--config "<CONFIG>"] [--policy "<POLICY JSON>"] [--request-ref "<REF>"]

# 只读查看
"<PY>" "<PIPELINE>" status --project "<PROJECT>" --request-ref "<REF>"

# 批量与耗时
"<PY>" "<PIPELINE>" batch --jobs "<作业JSON数组文件>" --workers 2 --vision-workers 2
"<PY>" "<PIPELINE>" timings --log "<作业目录>/events.jsonl"
```

- `classify-intent`：只做纯文本意图判断，不读视频与参考图、不生成视频；`UNCLEAR` 返回待确认问题（退出码 3）。
- `analyze`：`--project`、`--target` 必填。`--until` 默认 `prompt`。`--until intent` 不需素材；`--until understanding` 需要 `--source` 和 `--product`；`--until prompt` 编译 Prompt 但不生成。不需 Wan 密钥/配置。
- `prompt-tests`：本轮清单契约为 `prompt-tests/3`，恰好三组唯一 `id` 为 `shoebox/perfume/pot`，每例只接受 `id/source/product/target` 四字段。调用方只提供当前素材与初始原请求，不提供旧确认摘要或商品答案预设。清单仍须为不超过 2 MiB 的普通 JSON 文件，非阻塞读取并拒绝 FIFO、设备和符号链接；相对素材路径以清单父目录解析。模板为 `config/prompt-tests.example.json`，不是素材或答案默认值。
  - 三组可并行调用 `run_analysis`。Qwen4-Max 测试角色以 `source=TEST_RESPONDER`，仅依据当前原请求、证据、原问题与原选项推荐；有唯一显式推荐优先，无标记时形成本轮唯一模型推荐。不得按编号、商品类别、旧答案或隐藏期望选择。模型推荐输出 `option_id`（当前原选项 ID 或 null）、`reason`（仅供报告）与 `recommendation_source`，来源为 `CURRENT_OPTION_MARKER`、`CURRENT_MODEL_RECOMMENDATION` 或 `NO_UNIQUE_RECOMMENDATION`。
  - 无法唯一推荐保留待答，记录 null 和未完成原因，不自动 cancel；实际唯一推荐原 cancel 可执行原取消流程。技术 retry/cancel 仍仅技术恢复，来源 `TECHNICAL_RECOVERY`；意图 edit 仅依据当前编辑请求，来源 `CURRENT_EDIT_REQUEST`。原轮次/问题/补证额度不增，不借新身份、环境或新许可绕过冻结约束；无进展、缺素材或依赖缺失如实失败。
  - 推荐选择沿同一作业及原输入传入 choice 恢复，不修改已冻结请求、不反复问真人；只有所选原选项进入理解，测试 reason 不传入，不替选项补分支或收窄、扩张许可。真实生产新业务歧义仍由客户确认，测试角色不是生产自动确认，也不是生成授权。
  - 引擎守卫仍只允许离线 doctor、PLAN_ONLY prepare 与本地分析命令，禁止配置/凭据预检、Wan 上传、冻结、提交与等待。每轮使用新运行标识；每例结束在私有工作根 `.video-edit/prompt-tests/<run-id>/<case-id>.json` 保存结果，整组结束再保存 `report.json`，均 create-only；中断保留已完成单例，旧记录不迁移覆写。报告记录原请求、素材哈希、作业与停点、简述和Prompt、实际模型调用、原问题/选项、ID或null、reason、source与recommendation_source、恢复阶段、失败/待答原因和无Wan提交证据。技术到Prompt不证明语义通过，独立语义通过也不证明成片验收。
- `resume`：沿用作业冻结的模式与输入。对分析作业，不带 `--until` 时沿用上次停点；指定更高 `--until` 时复用已有产物继续。处于待答状态时，不带 `--choice` 只重新展示当前问题，不调模型；`--choice` 只接受一个选项 id。生成作业则按原生成标识恢复对账、等待和交付，不能提供分析停点或编辑选择参数。
- `generate`：显式生成授权。`--project`、`--analysis-id` 必填。复用分析作业已发布的 Plan/Prompt，不调用模型、不重新编译。`--config` 只在生成点使用，`--policy` 是显式授权文件。
- `run`：`--project`、`--target` 必填；生成需要 `--source`、`--product`。不带 `--plan-only` 是 GENERATE 模式；带 `--plan-only` 同样停在 Prompt，但沿用 `run` 的作业标识。分阶段推进使用 `analyze` 和 `resume --until`。
- `status`：只读输出 checkpoint（phase、已绑定产物哈希），不推进作业。
- `batch`：作业数组每项是一个 run 参数对象（`project, source, product, target, config, policy, request_ref, mode`），缺 `mode` 时按 GENERATE 处理；`--workers` 控作业并发，`--vision-workers` 控模型调用并发。
- `timings`：汇总事件日志的阶段耗时与 token，区间取并集，`first_event` 不是纯 TTFT；按需诊断，不在正常调用后自动重复查询。

### 性能取证口径

- 宿主命令开始/结束与模型调用使用各自的实际记录；现有日志不覆盖首条流水线日志前的全部活动，也不计真人作答时间，不能用一个 Python 顶层计时推算这些区间。
- `planning_calls` 的 `cached=true` 表示重放，保留的 `wall_ms` 是原调用耗时，不能累加为本次模型等待；本次调用对照结合实际模型事件及子进程记录。
- 已回答恢复复用已绑定的意图、RGB 目录与登记帧；已有帧不会再次通过 `inspect` 登记，但同轮仍可能重新解码原视频并重建证据拼图。将这部分本地处理与模型等待分开记录，不称零成本，不为此新增缓存。
- `engine_end.elapsed_seconds` 仅表示该命令区间；`wait` 可能同时含云轮询和下载，无法分离时标为组合耗时。总跨度不减去真人或云等待后冒称宿主浪费，收益只归因于同口径下减少的实际调用和宿主额外操作。

退出码：0 完成（含只看 Prompt 的 `PLANNED`）；3 待客户选择；2 停止或失败。

## 阶段边界与暂停

每个阶段边界是安全的暂停点。到达 `--until` 指定的阶段后，流水线正常返回 `completed=true` 和明确的 `stage` 字段，不继续下游。这是阶段边界的安全停止，不是任意指令的无损 kill。

| 停点 | phase | 产物 |
|---|---|---|
| `until=intent` | `INTENT_ACCEPTED` | 意图分类响应（含模型身份、原话 hash） |
| `until=understanding` | `UNDERSTOOD` | 编辑合同（含证据、模型身份、回答绑定），`prompt_draft=null` |
| `until=prompt` | `PLANNED` | 编辑简述 + 中文 Prompt + 冻结 Plan |

`completed=true` 只表示到达指定阶段，不等于客户验收。验收始终为 `PENDING`。

## 素材绑定

素材在首次准备阶段绑定（`analysis-materials.json`，create-only），绑定后不可变。后续 `resume` 不需要重复传素材路径；如果传了，必须与已绑定路径一致。意图阶段不需要素材；之后补齐素材时在首次准备阶段绑定，而非重建或重复分类。

## 生成：复用已查看的 Prompt

`generate --analysis-id` 复用分析作业已发布的 Plan 和中文 Prompt：

1. 通过 `confirmed_plan.load_confirmed_analysis` 核验分析任务已绑定的 Plan、素材和回答，构造已确认输入。新的生成作业将这份输入保存为 `confirmed-plan.json`；恢复时读取生成作业自己的快照，不依赖原分析目录。
2. 分析作业必须已到 `PLANNED` 阶段；未到返回 `PROMPT_REQUIRED`。
3. 分析作业保持 `PLAN_ONLY` 不可变。`generate` 创建新的关联 `GENERATE` 作业。
4. 确定性 `request_ref` 派生：`gen- + fingerprint({project, analysis_id, plan_hash})[:24]`。同一分析 + 同一 Plan hash 永远派生同一 ref。
5. 配置预检仅校验配置来源、字段、端点/能力和凭据，在保存新作业身份前完成；预检失败不绑定 spec/关联、不准备任务、不上传。关联记录 `generate-association.json` 与 `generation-config.json`（create-only）共同绑定分析 ID、Plan/Prompt hash、素材 hash、同一有效配置及策略指纹。
6. 重复同一指令幂等恢复；不同配置指纹不匹配时硬停。
7. 已提交或 `SUBMISSION_UNKNOWN` 不换身份重发，只用原 ref 对账。
8. 新 GENERATE 任务安全 prepare 并登记分析合同引用的全部 FrameID（缺帧补抽同一真实 PTS 并校验 hash，不伪造 metadata、不修改旧 manifest）。
9. 通过 `storage.job_store.publish_frozen_plan` 发布原 Prompt 的 Plan，不调用 Qwen/DeepSeek。

普通分析 `resume` 不会提交生成。`run`（不带 `--plan-only`）保留全流程能力，复用同一组阶段实现。

## 生成配置与本地修正

- 正式路径是 `<PROJECT>/.video-edit/config.toml`。显式 `--config` 优先，无效即停；正式配置不存在但有 `wan.toml` 报 `CONFIG_MIGRATION_REQUIRED`，均不存在报 `CONFIG_REQUIRED`。示例模板仅供初始化，不作为运行默认。
- `configure --from-config` 本地校验后创建正式配置及 `configuration-report.json`（0600、create-only）；内容/来源/报告冲突即停，原文件不改。旧 `repair` 仅支持已知字段且须 `--approve-legacy-repair`；用户已取消 27 元预算，新的正式配置不含 `budget`。旧不可变迁移报告中的 `budget` 及来源哈希仅保留为已取消字段的历史证据，不重写、不作为活动限制；未知字段仍报配置错误。
- `ValidatedConfig` 固定来源文件哈希、能力目录哈希、有效快照和本地 `ConfigReadiness` 诊断。预检、关联与 task 快照用同一个 fingerprint；冻结前来源变动即停，不静默重算。
- 配置来源、字段、端点/能力和凭据校验通过时，新的评估返回 `status=READY`、`reason_code=null`；不因任何金额、预算授权或执行证据拒绝生成，不新增费用审批或计费限制。`READY` 仅表示本地配置已校验，不构成收费生成授权；仍沿用现有显式生成指令和现有 policy。已提交的等待/下载不受新配置影响。
- 旧绑定中的 readiness 仅保留为历史诊断，不决定当前是否可生成。当前使用同一有效快照的新评估，旧绑定及历史哈希不改写；冻结一致性、日志留痕、一次提交与未知提交原标识对账仍须满足。
- `repair-config` 只为有完整 config-check 失败和未冻结证据的生成作业追加一次 `generation-config-revision-1.json`，原 spec/关联/Plan/Prompt/素材/标识和历史哈希全部保留。缺文件本身不是未提交证据；冻结/提交、证据不足或未绑定修订均停止。原事故作业的修订需另获批准。
- 修订后用原标识普通 `resume`，不要把新 `--config` 塞进原生成 spec。配置修订不上传、不调用模型、不收费，也不构成生成授权；继续生成仍须现有显式指令和现有 policy。

## 提交后停止不等于取消

提交 Wan 生成后，停止本地等待进程不会取消云端任务。`SUBMISSION_UNKNOWN` 状态保留原提交意图，只能用原 `request_ref` 对账，不自动重发、不换账号或模型。

## 模式与作业标识

- `mode` 取 `PLAN_ONLY` 或 `GENERATE`，写入 JobSpec、`spec.json`、自动标识和核心任务 `plan.context.json`，四处必须一致，否则 `MODE_MISMATCH`。
- 分析作业（`analyze` 创建）始终为 `PLAN_ONLY`，不可变。`generate` 创建关联的 `GENERATE` 作业，不修改原分析记录。
- 自动标识：`binding = {project, target, configuration, policy, inputs, mode}`，`request_ref = 'edit-' + fingerprint(binding)[:24]`；`inputs` 是 source/product 的文件哈希，GENERATE 的 `configuration` 来自已验证有效快照，PLAN_ONLY 为 null 且不读取 Wan 配置。同参数重复调用恢复同一作业。
- 生成关联标识：`gen- + fingerprint({project, analysis_id, plan_hash})[:24]`。同一分析 + 同一 Plan hash 永远派生同一 ref，幂等。
- 同一 `request_ref` 换模式硬停 `MODE_MISMATCH`；`PLAN_ONLY` 作业永不转生成，要生成须显式发起 `generate` 或新的 GENERATE 请求。
- 旧标识检查：仅 GENERATE 且自动派生标识时，用去掉 `mode` 的旧算法算出旧标识，若 `<PROJECT>/.video-edit/pipelines/<旧标识>/checkpoint.json` 存在则抛 `LEGACY_JOB_EXISTS`（details 带 `legacy_request_ref`），必须用原标识恢复，不能借新标识把旧提交当成新订单。`PLAN_ONLY` 不做此检查。
- 升级前创建的作业 `mode` 为 None，只按下文只读恢复，不补造默认值。

## 输入与帧

素材按字节哈希登记。FrameID 是素材 SHA256 与真实 PTS 的组合，时间为 `(pts - origin_pts) * time_base`；静态参考图没有视频时间。prepare 先保存 `source_input` / `reference_input` 原件，再自动制作并登记 `source` / `reference` 工作素材；不覆写或静默裁剪原片。原始绑定与工作素材哈希分别保留在 analysis-materials 和 input_provenance 中；Plan/FrameID 使用实际工作素材与其解码 PTS，来源记录保留原始时间基准。

normalizer 严格校验工作素材后输出 `metadata`，prepare 直接复用，不再次 probe。内部域仍为实际 MP4/H.264 视频与不透明 JPEG/PNG 图片；源工作视频按 source 域的 1–15 秒、16–60fps 及既有大小、尺寸、旋转、SAR 与色彩要求校验。输入格式适配不取消这些内部约束。

源视频完整真实 PTS 索引保留在 metadata。prepare 不再每秒预抽源帧，只先登记完整参考图帧，不再写旧 `pending_frame_batches` / `initial_batch_limit`。源 PNG 由后续编辑理解或 inspect 按需抽取并登记；这不等于不看原视频，理解阶段仍全量解码统计 RGB 分组，再选择源帧供模型阅读。RGB 相等只证明对应解码像素相等，不证明所有语义、动作或真实镜头已被理解。

`--target` 保留调用者传入的完整文本与空白，不自动读取整段聊天，不改写原话。

## 规划状态机

分析作业（`analyze`）和全流程作业（`run`）共享同一组阶段实现，但停点不同：

**分析作业停点：**
1. `until=intent`：只做意图分类，返回 `INTENT_ACCEPTED`。不需素材。
2. `until=understanding`：意图 → 素材准备 → 编辑理解，返回 `UNDERSTOOD`。不编译 Prompt。
3. `until=prompt`：意图 → 素材准备 → 编辑理解 → Prompt 编译，返回 `PLANNED`。不生成。

**全流程作业（`run`）：**
1. 新作业：`doctor --mode offline` → `prepare --mode <mode>` → 绑定 `plan.context.json`。规划阶段不跑 doctor(generate)、不跑 config-check、不读生成配置快照。
2. 已有待答问题：重新展示或保持取消，不调模型。
3. 编辑理解保留全量解码 RGB 分组；≤6 个 distinct RGB 组可用代表帧，其余按数值变化段选择简单源通常7张、复杂源最多16张源帧，另加完整参考图。Qwen4-Max 一次读取原话、源帧、参考图与实际答案，关闭推理，输出三状态编辑理解结果；没有额外观察、审核或内部纠错节点。数值采样不证明穷举全部镜头或动作。
4. `NEEDS_EVIDENCE`：全作业最多补证一次，保留上次全部源帧，加一个真实时间点或原生裁剪及参考图，最多17张源帧。没有增量、额度已用或补证后仍看不清，以 `EVIDENCE_INSUFFICIENT` 停止，记录 `NO_PROGRESS`、`FOLLOWUP_USED` 或 `STILL_UNCLEAR` 及缺失事实，不扩大额度。
5. `NEEDS_USER_CHOICE`：冻结具体业务问题和2–4个互斥选项，返回退出码3。每个选项明确一个结果，操作变化不扩散到未改变的静态持握阶段；非READY的 applied_option_id 为null。回答后在同一证据上读取截至当前问题的答案前缀，READY的应用ID须匹配最后实际答案。每轮最多两个业务问题，仍不明确以 `TARGET_UNRESOLVED` 停止。
6. 技术失败转 `PLANNING_FAILED` 的重新分析/取消，同作业最多三轮；首调用保留前轮已确认答案与其证据，同轮重放仍按答案前缀，提问计数随轮次重来，补证额度不重置。
7. READY有多个候选且原话未指定、当前答案未被应用时，程序转为原实体选择问题，不因答案非空跳过；通过合同、实际帧引用、答案应用与冻结绑定校验后直接保存理解结果，再确定性编译新 `video-edit/2.2` Plan与Prompt，不增加模型审核。结构合法不等于语义通过，测试和成片验收另行核对。
8. `PLAN_ONLY` 到Prompt返回；`GENERATE` 继续原生成与交付流程。

无补问或补证时通常两次生产模型调用（意图 + 编辑理解），Prompt编译不调用模型。证据版本 `v2-evidence/2`，规划身份 `grounded-edit-contract/37`。旧未完成规划不能混用新身份，原计划、问题与答案不迁移或覆写。

`plan.json` 已存在且已绑定时直接校验后返回，不重复调模型；已进入生成承诺的作业只恢复冻结计划。每次模型调用（含缓存重放）都把 `{key, model, input_tokens, output_tokens, wall_ms, cached}` 记入结果的 `planning_calls`。

## 问题与回答

- 问题冻结在任务 `v2/pending-choice-<n>.json`：kind `EDIT_CHOICE`、reason_code `TARGET_AMBIGUOUS`、question（模型原文或程序固定文字）、程序编号的 `option_1..option_k` 加「取消」、模型看过的证据图路径与哈希、planning_attempt、request_ref、task_id。
- 程序生成的同类实体问题：question 固定为「原话可能指画面中的多个物体，系统不能替你决定。请选择要修改的对象。」；每个实体一项，label 取实体描述，description 为「只修改这一个，其余保持不变」；实体为 2–3 个时追加一项，label「以上全部一起修改」，description「同时修改上面列出的全部对象」。冻结、编号、回答与每轮 2 问上限与模型自己提的问题完全相同；已有答案先重放原问题，再在同一证据上携带截至当前问题的冻结答案前缀做受约束理解。只有当前 `applied` 已核对执行答案（READY 的 `applied_option_id` 与当前最后回答一致）才不重复补问同一选择，不能仅因 `user_answers` 非空就免问。
- 回答冻结在 `v2/user-choice-<n>.json`（版本 `video-edit-user-choice/2`，含问题文件哈希），绑定 checkpoint。只能选择一个选项 ID；允许选择明确列出的组合选项（包括已列出的「以上全部一起修改」），仍不支持多个 ID 或隐式全选。
- 相同回答幂等；不同回答 `CHOICE_CONFLICT`；不在选项内 `CHOICE_INVALID`；没有待答问题 `CHOICE_NOT_PENDING`。三者都硬停且不写文件。
- 重放必须得到与已冻结问题完全相同的内容，否则 `CHECKPOINT_MISMATCH`。写问题失败是硬停，不会改问另一个问题；进程中断留下的未绑定问题文件只能由内容完全相同的重放补绑。
- 意图问题与回答单独冻结在作业目录 `intent-question.json` / `intent-answer.json`，选项为 `edit` / `cancel`。

## 缓存与冻结文件

作业目录 `<PROJECT>/.video-edit/pipelines/<request_ref>`，核心任务目录 `<PROJECT>/.video-edit/tasks/<task_id>`。checkpoint 逐项绑定产物哈希，`spec.json` 冻结输入与参数。

| 文件 | 内容 |
|---|---|
| `analysis-request.json` | 分析作业标记（create-only），含 project、target、request_ref、mode=PLAN_ONLY |
| `analysis-materials.json` | 分析素材绑定（create-only），含 source/product 路径与 hash |
| `analysis-progress.json` | 分析进度（含 until 停点） |
| `edit-intent.json` | 意图分类结果，绑定原文、模型与指令哈希 |
| `confirmed-plan.json` | 已确认 Plan 快照（generate 时由 `confirmed_plan.load_confirmed_analysis` 核验生成） |
| `generate-association.json` | 生成关联记录（create-only），绑定分析 ID、Plan/Prompt hash、配置/策略指纹 |
| `v2/planning-context.json` | 编辑理解身份：版本 `grounded-edit-contract/37`、role、model、model_verification、max_output_tokens、instruction_hash、evidence_sampling |
| `v2/<key>.json` | 单次理解调用的响应与证据，重放核对角色、payload 哈希、证据哈希、模型身份、附图未变 |
| `v2/planning-followup.json` | create-only 的补证额度占用记录，重新分析不重置 |
| `v2/pending-choice-<n>.json` / `v2/user-choice-<n>.json` | 问题与回答 |
| `v2/plan-r1.json` / `v2/edit-plan-binding-r1.json` | 规划结果与绑定（Plan 哈希、证据图哈希、身份哈希、回答、是否补证、模型身份） |
| 任务 `plan.context.json` | create-only，含 `mode` 与原话，是低层命令的模式权威 |
| 任务 `plan.json` / `plans/vN.json` | 新计划为 `video-edit/2.2`；旧 `video-edit/2.1` 只读冻结校验，不重编 |
| 任务 `config.snapshot.json` | create-only 生成配置快照，只在生成点由 `config-check --task` 写入并绑定 |
| 任务 `request.json` / `request-binding.json` | 冻结的 Wan 请求与输入绑定 |
| 任务 `generation-intent.json` / `submission.json` | 永久提交意图与供应商回执 |
| `v2/submit-intent-<n>.json` / `v2/submit-preflight-failure-<n>.json` | 外层提交尝试与确定未提交的本地预检关闭记录 |

模型或指令变化不得静默复用旧意见：身份不一致报 `PLANNING_CACHE_MISMATCH`。缓存或已冻结文件被改动是 `EVIDENCE_BINDING_MISMATCH` / `ARTIFACT_MISMATCH` 硬停；模型输出本身不合法只是技术失败。独立实验用新的 project/request-ref，保留旧目录不覆盖。

## 授权与凭据时机

- 规划阶段不需要生成授权。给了 `--policy` 时只校验其中的看图许可与项目、素材哈希绑定（不要求生成授权与配置）；没给 `--policy` 时不需要任何授权文件。
- 自动授权只在生成点、语义明确之后创建一次并冻结，绑定项目、素材、模型/地域/画质。显式 policy 不与自动策略合并，需带时区的时间戳与明确的看图、上传、单次生成声明。
- 本地脚本与色彩假设许可默认 false，本包不执行任务脚本或像素修复。
- 每个真正生成或等待下载的进程执行一次非收费 doctor(generate)，按配置的 `api_key_env` 检查环境变量，必要时复用已验证的登录 Shell；不解析启动文件提取 Key、不打印变量、不改全局配置。同一实例首轮通过后不重复检查，独立 `resume` 进程必须重新建立环境。
- 重新展示问题与取消不检查凭据、不消耗授权。等待客户回答期间不检查也不延长授权；授权已过期时以 `POLICY_EXPIRED` 停止，需要用新请求重新运行。

## 生成与提交保护

顺序：统一选配置（显式 `--config` 优先，否则正式 `<PROJECT>/.video-edit/config.toml`；缺失时按配置规则报错，不回退空模板）→ 对同一快照完成字段、端点/能力与凭据本地预检 → doctor(generate) 使用同一 ValidatedConfig → `config-check --validated-config <快照文件> --task <task>` 写并绑定生成配置快照 → 校验或创建现有授权 → 认领授权 → `freeze-request` → 绑定请求 → 写 SUBMITTING 提示词日志（写失败就不提交）→ 写提交意图 → checkpoint `SUBMITTING` → `submit` → `wait` → 交付。合法配置的 READY 不构成收费生成授权，仍需现有显式生成指令和现有 policy，无预算门禁。

生成 POST 前持久化核心提交意图，每作业至多一次 POST。上传在提交内部完成。`SUBMISSION_UNKNOWN` 保留意图并对账，不自动重发、不删除意图、不换账号或模型。外层提交意图与 SUBMITTING 日志只说明准备提交，不能证明已 POST。Wan 请求只含原视频、参考图、编译后的中文 Prompt 与生成参数。

明确未 POST 的本地预检失败：只有核心预检标记、引擎正常退出且 `exit=3`/`MISSING_API_KEY`、任务锁空闲、没有核心提交意图与回执、冻结输入与绑定全部一致时，才记 `SUBMIT_PREFLIGHT_FAILED` 并追加 NOT_SUBMITTED 日志，保留真实错误，之后用同标识 `resume` 继续。超时、未知错误、上传失败、已有核心意图或回执、忙锁一律不能按未提交处理。

## 旧作业只读恢复

`mode` 为 None 的作业：

- 未进入生成承诺（含 PREPARED、PLANNED、只有外层意图与回执的本地预检失败）：`LEGACY_RESTORE_ONLY`，用新请求重新运行，不补提交。
- 已有供应商任务标识：doctor(generate) → wait → 交付；已下载供应商视频的直接交付；已交付的只做交付复核。
- 有提交意图但无供应商任务标识：checkpoint `RECONCILE`，`SUBMISSION_UNKNOWN`，不 POST。

旧作业不重跑意图与规划，不用新 Plan 模型校验旧计划，完整性靠 checkpoint 已绑定的文件哈希，不改写旧记录。

## 音频与交付

`[audio] use_wan_audio=true` 请求 Wan 音频并直接交付下载视频；false 请求无音频视频，下载后用 FFmpeg copy 源音轨、视频不重编码，再核对音视频数据包。音轨缺失、时长超差、封装失败或哈希不一致均停止。

技术、视觉、验收三个状态独立：技术通过为 `DELIVERED/CHECKS_PASSED`，视觉仍 `NOT_REVIEWED`，验收仍 `PENDING`。没有自动后置模型复核或修复循环。

## 日志

事件日志 `events.jsonl` 记录阶段、计数、单调时钟耗时、真实 token、配置与返回模型、哈希；不记录凭据、Prompt 原文、base64 与签名 URL。日志写入失败即停止后续收费操作。

提示词日志由 prompt_log 逐字写入 `<PROJECT>/.video-edit/prompt-log.jsonl` 并在作业目录留副本：0600、O_NOFOLLOW、只追加、按 event_id 去重、历史行不改写。写入前拒绝（不脱敏）环境中的凭据值、Bearer、签名或带凭据的 URL、data URI、128 位以上连续 base64 串、AccessKey/JWT/私钥格式，只写文字字段。

- 事件：`REJECTED`、`NEEDS_USER_CHOICE`、`CANCELLED`、`PLANNED`、`STOPPED`、`SUBMITTING`、`SUBMITTED`、`SUBMISSION_UNKNOWN`、`NOT_SUBMITTED`、`FINAL`。`FINAL` 是本次运行的结束状态，之后恢复得到新状态会追加新行，以最后一行为准。
- 字段：`original_prompt`（逐字，上限 32000 字）、`mode`、`edit_brief`（8000）、`prompt_draft`（20000）、`wan_prompt`（20000）、`prompts_identical`、`planning_mode`、`grounding`、`user_choice`、`choice_kind`、`intent`、`request_ref`、`task_id`、`wan_model`、`wan_resolution`、`request_sha256`、`provider_task_id`、`recorded_at`。
- `wan_prompt` 只取已冻结并通过 request_hash 校验的 request.json 中的 `input.prompt`，不重新编译；`PLAN_ONLY` 永远为 null。
- 无法记录的原话在任何模型规划前就以 `PROMPT_LOG_INVALID` 停止。SUBMITTING 行写失败则不提交；提交后的行尽力写入，失败时结果带 `prompt_log_error`。已提交作业恢复不重复、不改写已有行。

私有证据目录与提示词日志含原话和模型判断，不能放进分享包。

## 错误码

规划与模式：

| 码 | 含义 | 处理 |
|---|---|---|
| `MODE_MISMATCH` | 同一作业换了模式，或任务记录的模式与作业不一致 | 硬停 |
| `MODE_NOT_GENERATE` | 只看 Prompt 或旧任务不能冻结、提交、写生成快照 | 硬停 |
| `PLAN_ONLY_TASK` | 只看 Prompt 的任务不能等待下载 | 硬停 |
| `LEGACY_JOB_EXISTS` | 生成模式自动标识对应的旧作业已存在 | 用原标识恢复 |
| `LEGACY_RESTORE_ONLY` | 升级前的未提交作业不再继续 | 用新请求重新运行 |
| `CONFIG_SNAPSHOT_MISMATCH` | 任务里已有不同的生成配置快照 | 硬停 |
| `EDIT_UNDERSTANDING_INVALID` | 编辑理解输出不合法或引用了未附源帧 | 技术失败，可重新分析 |
| `EVIDENCE_INSUFFICIENT` | 补证后画面仍不足以判断，details 带 `evidence_reason`（`NO_PROGRESS`/`FOLLOWUP_USED`/`STILL_UNCLEAR`）与 `missing_evidence` | 硬停，说明缺什么 |
| `TARGET_UNRESOLVED` | 本轮两次提问后目标仍不明确 | 硬停 |
| `USER_CHOICE_NOT_APPLIED` | 受约束理解没有按客户选择返回 READY | 技术失败，可重新分析 |
| `PLANNING_CACHE_MISMATCH` | 规划身份、模型或指令哈希与冻结记录不一致 | 硬停，用新作业 |
| `EVIDENCE_BINDING_MISMATCH` / `ARTIFACT_MISMATCH` | 缓存、证据或已冻结产物被改动 | 硬停 |
| `CHECKPOINT_MISMATCH` / `CHECKPOINT_INVALID` | 重放内容与已冻结问题不一致，或 checkpoint 不合法 | 硬停 |
| `CHOICE_INVALID` / `CHOICE_CONFLICT` / `CHOICE_NOT_PENDING` | 回答不在选项内、与已记录回答冲突、没有待答问题 | 硬停，不写文件 |
| `VISION_MODEL_MISMATCH` | CLI 声明或任一非预热实际回复模型与请求模型不一致 | 丢弃新鲜输出后提问；冻结缓存身份失效为硬停 |
| `VISION_TIMEOUT` / `VISION_PROTOCOL_ERROR` / `VISION_UNAVAILABLE` | 模型调用超时、输出协议失败、服务不可用 | 技术失败，可重新分析 |
| `INTENT_PROTOCOL_ERROR` / `INTENT_BINDING_MISMATCH` | 意图分类协议失败或绑定不一致 | 硬停，不默认放行 |
| `SCHEMA_INVALID` | 流水线内合同或 Plan 组装不符合 schema | 技术失败，可重新分析 |
| `PLAN_INVALID` | 引擎 plan-check/freeze 校验计划不合法 | 硬停 |
| `PROMPT_LOG_INVALID` | 原话无法安全写入提示词日志 | 硬停，规划前结束 |

素材、授权与提交：

| 码 | 含义 |
|---|---|
| `ASSET_HASH_MISMATCH` / `ASSET_CHANGED` / `FRAME_NOT_REGISTERED` | 素材字节或帧登记与冻结事实不一致 |
| `ASSET_INVALID` / `RESOURCE_LIMIT` | 素材格式、尺寸、时长或帧率超出实际限制 |
| `CONFIG_REQUIRED` / `CONFIG_INVALID` / `ENDPOINT_INVALID` | 生成配置缺失、字段不合法或入口不合法 |
| `MISSING_API_KEY` | 当前进程未取得配置的 `api_key_env` 变量 |
| `POLICY_INVALID` / `POLICY_BINDING_MISMATCH` / `POLICY_EXPIRED` | 授权文件不合法、绑定不符或已过期 |
| `VISION_APPROVAL_REQUIRED` / `GENERATION_APPROVAL_REQUIRED` | 缺少明确的看图许可或生成许可 |
| `REQUEST_CHANGED` / `GENERATION_FROZEN` / `ALREADY_SUBMITTED` | 请求与冻结不一致，或已冻结/已提交不允许再次生成 |
| `SUBMISSION_UNKNOWN` | 提交状态未知，保留原意图，只能用原标识对账 |
| `TASK_BUSY` / `PIPELINE_BUSY` | 任务或作业锁被占用 |
| `AUDIO_MISSING` / `AUDIO_DURATION_MISMATCH` / `AUDIO_MUX_FAILED` | 源音轨缺失、时长超差或封装失败 |
| `CHECKS_FAILED` | 交付技术校验未通过 |
| `ENGINE_TIMEOUT` / `ENGINE_INVALID_JSON` / `ENGINE_EXIT_MISMATCH` | 本地引擎超时、输出不是单个 JSON 或退出码不符 |
| `NOT_FOUND` / `INVALID_DATA` / `UNSAFE_PATH` | 作业不存在、参数数据不合法或路径不安全 |
| `PROMPT_REQUIRED` | 分析作业未到 PLANNED 阶段，无已查看的 Prompt 可用于生成 |
| `CONFIRMED_PLAN_REQUIRED` | 旧 generate 作业无 confirmed-plan 快照，不自动迁移 |
| `PREPARE_RECONCILIATION_REQUIRED` | generate 作业 PREPARING 阶段无 task，保守停止 |