# 运行细节

现行实现采用原生高清多图输入，并包含方案推荐与多对象 Prompt 编译改进；生产仍保持六阶段，独立源观察仅限仓外开发 PoC。原生像素、多图在线技术检查和三组真实 Prompt-only 已完成；用户三组成片手测反馈整体效果明显改善，尚不构成逐帧视觉验收或通用效果保证，文本复核仍有失败与歧义。Prompt-only 测试不调用 Wan、不上传素材到 Wan、不检查生成凭据；正式生成仍沿既有授权与冻结规则。

统一调用脚本为 `scripts/video_pipeline.sh`，直接执行业务 CLI `scripts/video_pipeline.py`，实现位于 `scripts/video_object_edit/application/video_pipeline.py`。本地引擎命令见 engine-runtime.md。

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

[日常宿主入口](../SKILL.md) 是 `scripts/video_pipeline.sh`。脚本从自身安装位置解析真实 Skill 根，按显式工作根（`--project` 在子命令前）或默认兄弟目录 `.video-object-edit-v2-work` 选择 `.video-edit/.venv/bin/python`。Python CLI 将 `source/product` 普通相对路径按调用目录转为绝对路径，再按既有规则校验；含 `.`、`..` 组件或符号链接的路径仍拒绝，不通过路径归一化绕过检查。有素材的新请求在意图外发前验证 source/product 路径与字段。直接 Python CLI 的 `--project` 仍为必填。依赖只按本包 pyproject/uv.lock 建立，另需 PATH 中的 FFmpeg/FFprobe 及按下述约定显式配置的百炼环境；缺项停止，不自动安装、不借用其他项目环境、不打印凭据或改全局配置。

脚本仅路由 `run/analyze/resume/generate/status/prompt-tests`。完整编辑请求走默认 `GENERATE` 的 `run`，客户作答后沿原作业继续到交付，不额外等待「生成视频吧」。明确只看 Prompt / 不生成才走 `analyze`，默认 `PLAN_ONLY`、到 `PLANNED` 停止；`resume` 沿原冻结模式恢复。

所有路径用真实绝对路径，参数以数组传给子进程，不把原话或素材路径拼进 Shell 命令。百炼返回本地 `MISSING_API_KEY` 且尚未开始网络请求时，CLI 最多用 `/bin/zsh` 或 `/bin/bash` 登录 Shell 执行一次 `exec`，重新启动同一 Python 入口并保留原参数和作业标识；防循环标记仅在本次进程环境中传递。Key 随环境继承，不从 Shell 文件提取、不打印或复制、不改全局配置；仍缺失则返回原错误，不重试模型或生成。函数式调用不自动切换进程。stdout 是单个结构化 JSON，回执不裁剪，保留 `project`、`request_ref`、`task_id` 及原有问答、Prompt、生成或交付字段。分析返回的 `request_ref` 是 `resume --request-ref` 和后来明确要求生成时 `generate --analysis-id` 使用的分析标识；`task_id` 是底层媒体任务标识，不能替代分析标识。生成返回自己的 `request_ref`，提交后恢复使用这一生成标识。

## 百炼分析配置与只读恢复

新在线分析使用 `<PROJECT>/.video-edit/llm.toml`，非秘密模板为 `config/llm.example.toml`。显式填写 `schema_version=video-edit-llm/1`、`model=qwen4-max`、`region=cn-beijing|ap-southeast-1`、实际 `workspace_id` 和 `api_key_env`；当前解析器只接受这一模型，不支持任意换模。端点只由声明生成 `https://<workspace_id>.<region>.maas.aliyuncs.com/compatible-mode/v1`，不接受用户自定义 URL 或空空间。模板不是默认配置，不修改真实客户配置，Key 只由运行环境注入。聊天配置规则（模型、区域、workspace/端点、环境变量名与三角色参数）归 `adapters/bailian.normalize_bailian_config`；`engine/configuration` 只做安全读取、源哈希、create-only 冻结与指纹复核。`precheck-model --project` 只读核对同一份配置、本地依赖与 `api_key_env` 是否存在，不联网、不输出或持久化 Key 值、不建作业；真实 `call` 也先走同一预检守卫，发送前复核 Key。`resolve_llm_config` 是同一安全读取的非写入入口。

三个角色使用同一作业冻结配置，temperature=0、enable_thinking=false，参数由 `configuration.llm_parameters` 派生，不接受 CLI 覆盖。编辑理解与 TEST_RESPONDER 带图时按同一有序原生 PNG 列表发送，Qwen4-Max 默认 `detail=high`；意图仍为纯文本。模型、thinking、temperature、输出上限、总时限及数值采样规则不变：

| 角色 | 总时限 | 输出上限 | 请求格式 |
|---|---|---|---|
| `edit_intent` | 90 秒 | 512 tokens | strict JSON Schema |
| `edit_understanding` | 120 秒 | 4096 tokens | strict JSON Schema |
| `TEST_RESPONDER` | 120 秒 | 2048 tokens | strict JSON Schema（有图、无图一致） |

首次 API 前冻结作业 `llm-config.json`：来源路径、源字节哈希、有效配置、三个角色影响输出的参数及指纹。续跑只用冻结记录；已完成的百炼作业按其冻结模型与参数校验后只读恢复，既有 DeepSeek 快照不按当前 Qwen4 参数重验。仍需新模型调用的旧 DeepSeek 作业以 `LLM_CONFIG_CHANGED` 停止，须新建 Qwen4 分析；不修改旧快照。改模型、参数、指令/schema 或证据不能误命中缓存，需要新分析。凭据只冻结环境变量名，不冻结 Key 值或 Key 哈希。历史 `assistant-model-exact/2` 仅纯只读核验；旧完成理解、Plan/Prompt 与提交事实无需新 LLM 配置、Key、SDK 或网络；旧作业仍需 Qoder 推理时以 `LEGACY_INFERENCE_UNSUPPORTED` 停止。展示原待答问题或取消仍零模型调用。仅在实际新聊天外发前要求显式许可的 recipient 为 `bailian`，旧 qoder-only 看图许可不能用于百炼聊天。TEST_RESPONDER 实际调用前也从 checkpoint 绑定的 spec 取得显式 policy，核对原 policy 文件的冻结 hash、作业及素材绑定，再验证收件人；不读取未绑定的 automatic-policy 作为聊天许可，不写回、改名或重冻旧 policy。显式 policy=None 的新测试作业保留原测试授权约束。纯读取和 Wan 授权校验不因收件人 qoder 而拒绝；模式已明确为 GENERATE 且证据确定未提交的旧预检恢复，仍按原 Wan 上传/单次许可和原 policy hash 执行，不改名、写回或重冻旧 policy。mode=None 的旧恢复限制不变。

意图、带图理解与 TEST_RESPONDER 均用 strict JSON Schema；编辑理解另加 /42 本地合同、证据与答案校验，TEST_RESPONDER 独立校验当前推荐；测试推荐、原问题与证据复核、同题答案消费及恢复推进在同一可重入作业锁内完成，不能把旧问题的选项 ID 串用到新问题。不接受数组包裹或补齐缺失字段。请求无工具、SDK/HTTP 重试为零、显式关闭思考，不追加修正调用。公开同步单次接口内部用 AsyncOpenAI 和异步 HTTP 传输，绝对总 deadline 从请求准备开始，覆盖 DNS、连接、上传、等待和完整响应读取；DNS 使用 pycares 公共 Channel 接口（event_thread=false、tries=1），仅替换本次独占事件循环的 getaddrinfo，并在 finally 恢复、取消查询、移除读写监听/定时器及关闭 channel，不走 asyncio 的阻塞 DNS 线程池；TLS 握手前的已连接流由当前传输明确持有；start_tls 的 BaseException（含取消）先关闭底层流再抛原异常，尚无 response 时也会清理。此处仅对所拥有的 HTTPX/httpcore 锁定版本连接池做必要窄适配，不改依赖源码或全局 backend；verify、原 URL/Host/SNI、禁 redirect 和零重试保持。每次传输操作及分块读取收紧到剩余预算，耗尽时取消当前 await、关闭本地流/client，无后台线程继续请求，不接受迟到响应。90/120 秒总额度及原 token 上限不变。有限 JSON/哈希/Base64 同步准备和解析不能由 Python 异步取消抢占，但计入总时限并在网络前/结果接受前检查，超时不外发或接受结果。pycares 的库内部延迟资源释放线程只释放已取消的 channel，不继续 DNS/HTTP 查询，也不阻塞本次事件循环退出；不宣称进程完全没有库内部线程。取消本地等待不保证供应商撤销已收到的请求。HTTP 400/429/5xx 的 APIStatusError 只提取已知且过滤后的 request ID，缺失为 null；不记录异常 body 或 headers 整体。当前北京业务空间的 Qwen4 strict JSON Schema 已在真实意图、理解与测试推荐调用中验证；原生多图在线接收另有技术验证；请求不显式传 `detail`，`high` 为官方默认，不据此保证服务端像素处理或视觉效果。其他区域的供应商支持和成片效果不据此保证。响应模型、usage 与视觉语义仍分别核对，未知用量保持 null。PipelineLogger 记录真实 HTTP 耗时、请求/响应 ID 和 input/output/total/cache/thinking tokens，未知为 null；缓存重放不追加 API 计费事件，不记录请求头、Base64 或 SDK 整对象。三日志职责不变。

Wan 冻结、永久意图、锁/状态、至多一次视频 POST 与 UNKNOWN 原标识对账仍归 wan；上传策略/OSS、异步视频 POST、查询和下载的真实 HTTP 在 bailian_video。聊天格式或重试不用于视频；新作业按 config.toml 的模型选择 Wan3 或 HappyWan 参数；作业配置快照和一次提交保护不变，已提交恢复不以新目录版本重验旧快照。不声称 provider exactly-once。

## Prompt-only 外发与取消

只到 Prompt 不检查 Wan 配置/凭据，不向 Wan 上传原视频或参考图，不冻结请求、不提交或生成视频；百炼意图调用发送原话，理解与测试推荐还会发送证据 PNG，均可能产生模型用量，不等于免费或无外发。取消仅阻止后续业务，不撤销已完成调用或其费用。冻结选项中的旧“不上传、不扣费”文案仅指不新增 Wan 生成操作，不能据此承诺退还百炼用量；原选项与历史答案不改写。

## 命令

`<ENTRY>` 为 `scripts/video_pipeline.sh`，`<PIPELINE>` 为 `scripts/video_pipeline.py`，`<PY>` 为工作根的锁定解释器；均使用绝对路径。统一脚本的 `--project` 放在子命令之前。

```bash
# 默认全流程；客户作答后继续到交付
sh "<ENTRY>" --project "<PROJECT>" run --source "<SOURCE>" --product "<REFERENCE>" \
  --target "<完整原话>" [--config "<CONFIG>"] [--policy "<POLICY JSON>"] [--request-ref "<REF>"]

# 明确只看 Prompt / 不生成：累计分析（默认 --until prompt）
sh "<ENTRY>" --project "<PROJECT>" analyze --target "<完整原话>" \
  [--source "<SOURCE>" --product "<REFERENCE>"] \
  [--until intent|understanding|prompt] [--request-ref "<REF>"]

# 沿原冻结模式恢复；分析作业才可指定 until 或补齐素材
sh "<ENTRY>" --project "<PROJECT>" resume --request-ref "<REF>" \
  [--until intent|understanding|prompt] [--choice "<单个选项id>"] \
  [--source "<SOURCE>" --product "<REFERENCE>"]

# 只看 Prompt 后又明确「生成视频吧」：复用原分析 Prompt
sh "<ENTRY>" --project "<PROJECT>" generate --analysis-id "<原分析request_ref>" \
  [--config "<CONFIG>"] [--policy "<POLICY JSON>"] [--request-ref "<REF>"]

# 只读查看
sh "<ENTRY>" --project "<PROJECT>" status --request-ref "<REF>"

# 三组 Prompt-only 业务测试；清单与输出不进入发布目录
sh "<ENTRY>" --project "<PROJECT>" prompt-tests --cases "<外部清单JSON>" \
  [--run-id "<本次唯一标识>"]

# 独立意图分类
"<PY>" "<PIPELINE>" classify-intent --project "<PROJECT>" --target "<完整原文>"

# 只读百炼配置/依赖/凭据预检；不联网、不建作业
"<PY>" "<PIPELINE>" precheck-model --project "<PROJECT>"

# 正式配置初始化/迁移；旧 repair 字段须明确批准后移除
"<PY>" "<PIPELINE>" configure --project "<PROJECT>" --from-config "<CONFIG>" \
  [--approve-legacy-repair]

# 未冻结、确定未提交作业的本地配置修订；原标识和历史不改写
"<PY>" "<PIPELINE>" repair-config --project "<PROJECT>" --request-ref "<原GEN>" \
  --config "<CONFIG>"

# 批量与耗时
"<PY>" "<PIPELINE>" batch --jobs "<作业JSON数组文件>" --workers 2 --vision-workers 2
"<PY>" "<PIPELINE>" timings --log "<作业目录>/events.jsonl"
```

- `classify-intent`：只做纯文本意图判断，不读视频与参考图、不生成视频；`UNCLEAR` 返回待确认问题（退出码 3）。
- `precheck-model`：只读核对 `.video-edit/llm.toml` 的 DashScope/百炼 schema、模型、区域、workspace、端点、`openai/httpx/pycares` 可导入性及 `api_key_env` 是否存在；输出 `provider/configuration_status/credential_present/dependencies/network_checked=false` 与失败 `error_code/missing`。不联网、不输出或持久化 Key 值、不建作业、不写 llm-config，也不运行 doctor(generate)。
- `analyze`：`--project`、`--target` 必填。`--until` 默认 `prompt`。`--until intent` 不需素材；`--until understanding` 需要 `--source` 和 `--product`；`--until prompt` 编译 Prompt 但不生成。不需 Wan 密钥/配置。
- `prompt-tests`：本轮清单契约为 `prompt-tests/3`，恰好三组唯一 `id` 为 `shoebox/perfume/pot`，每例只接受 `id/source/product/target` 四字段。调用方只提供当前素材与初始原请求，不提供旧确认摘要或商品答案预设。清单仍须为不超过 2 MiB 的普通 JSON 文件，非阻塞读取并拒绝 FIFO、设备和符号链接；相对素材路径以清单父目录解析。模板为 `config/prompt-tests.example.json`，不是素材或答案默认值。
  - 三组可并行调用 `run_analysis`。百炼 qwen4-max 测试角色以 `source=TEST_RESPONDER`，有图时读取与该轮理解相同的有序原生 `native_images` 与元数据，默认 `detail=high`，不使用用户预览拼图，无图时仍不附图。仅依据当前原请求、证据、原问题与原选项推荐；有唯一显式推荐优先，无标记时形成本轮唯一模型推荐。不得按编号、商品类别、旧答案或隐藏期望选择。模型推荐输出 `option_id`（当前原选项 ID 或 null）、`reason`（仅供报告）与 `recommendation_source`，来源为 `CURRENT_OPTION_MARKER`、`CURRENT_MODEL_RECOMMENDATION` 或 `NO_UNIQUE_RECOMMENDATION`。
  - 无法唯一推荐保留待答，记录 null 和未完成原因，不自动 cancel；实际唯一推荐原 cancel 可执行原取消流程。技术 retry/cancel 仍仅技术恢复，来源 `TECHNICAL_RECOVERY`；意图 edit 仅依据当前编辑请求，来源 `CURRENT_EDIT_REQUEST`。原轮次/问题/补证额度不增，不借新身份、环境或新许可绕过冻结约束；无进展、缺素材或依赖缺失如实失败。
  - 推荐选择沿同一作业及原输入传入 choice 恢复，不修改已冻结请求、不反复问真人；只有所选原选项进入理解，测试 reason 不传入，不替选项补分支或收窄、扩张许可。真实生产新业务歧义仍由客户确认，测试角色不是生产自动确认，也不是生成授权。
  - 引擎守卫仍只允许离线 doctor、PLAN_ONLY prepare 与本地分析命令，禁止配置/凭据预检、Wan 上传、冻结、提交与等待。每轮使用新运行标识；每例结束在私有工作根 `.video-edit/prompt-tests/<run-id>/<case-id>.json` 保存结果，整组结束再保存 `report.json`，均 create-only；中断保留已完成单例，旧记录不迁移覆写。报告记录原请求、素材哈希、作业与停点、简述和Prompt、实际模型调用、原问题/选项、ID或null、reason、source与recommendation_source、恢复阶段、失败/待答原因和无Wan提交证据。技术到Prompt不证明语义通过，独立语义通过也不证明成片验收。
- `resume`：沿用作业冻结的模式与输入。对 `analyze` 作业，不带 `--until` 时沿用上次停点；指定更高 `--until` 时复用已有产物继续。`run` 作业在编辑待答时接受 `--choice`，回答后按原模式继续，只看 Prompt 停在 Prompt，默认全流程继续生成与交付。不带 `--choice` 只重新展示当前问题，不调模型；`--choice` 只接受一个选项 id。由 `generate` 创建的关联作业仅按原生成标识恢复对账、等待和交付，不能提供分析停点或编辑选择参数。
- `generate`：显式生成授权。`--project`、`--analysis-id` 必填。复用分析作业已发布的 Plan/Prompt，不调用模型、不重新编译。`--config` 只在生成点使用，`--policy` 是显式授权文件。
- `run`：`--project`、`--target` 必填；生成需要 `--source`、`--product`。不带 `--plan-only` 是 GENERATE 模式；带 `--plan-only` 同样停在 Prompt，但沿用 `run` 的作业标识。分阶段推进使用 `analyze` 和 `resume --until`。
- `status`：只读输出 checkpoint（phase、已绑定产物哈希），不推进作业。
- `batch`：作业数组每项是一个 run 参数对象（`project, source, product, target, config, policy, request_ref, mode`），缺 `mode` 时按 GENERATE 处理；`--workers` 控作业并发，`--vision-workers` 控模型调用并发。
- `timings`：汇总事件日志的阶段耗时与 token，区间取并集，`first_event` 不是纯 TTFT；按需诊断，不在正常调用后自动重复查询。

### 性能取证口径

- 宿主命令开始/结束与模型调用使用各自的实际记录；现有日志不覆盖首条流水线日志前的全部活动，也不计真人作答时间，不能用一个 Python 顶层计时推算这些区间。
- 新百炼记录的 `planning_calls.cached=true` 表示重放，`input_tokens`、`output_tokens` 与 `wall_ms` 均为 null；原响应中的 metrics 仅保留原调用证据，重放不追加 API 计费事件。旧记录即使含原耗时也不能累加为本次等待；本次调用结合 `model_start` / `model_end` 与本地引擎事件核对。
- 已回答恢复复用已绑定的意图、RGB 目录与登记帧；已有帧不会再次通过 `inspect` 登记，但同轮仍可能重新解码原视频、准备原生 PNG 列表并重建用户预览拼图。模型用图须核对有序 `images_sha256` 与逐图 checkpoint 绑定，不能仅凭预览 hash 复用响应。将这部分本地处理与模型等待分开记录，不称零成本或已改善，不为此新增缓存。
- `engine_end.elapsed_seconds` 仅表示该命令区间；`wait` 可能同时含云轮询和下载，无法分离时标为组合耗时。总跨度不减去真人或云等待后冒称宿主浪费，收益只归因于同口径下减少的实际调用和宿主额外操作。

退出码：0 正常完成（含 `PLANNED`），或 `run/analyze/resume` 返回 `NEEDS_USER_CHOICE`；3 为 `classify-intent` 待确认、`prompt-tests` 总报告返回 `NEEDS_USER_CHOICE`，以及既有配置待修状态；2 为停止或失败（含三组测试无待答且未全部完成）。配置待修码仍为 `CONFIG_REQUIRED/CONFIG_MIGRATION_REQUIRED/CONFIG_REPAIR_REQUIRED/LEGACY_REPAIR_APPROVAL_REQUIRED`，配置与硬错误退码不变。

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

`PLAN_ONLY` 分析作业的 `resume` 不会提交生成；默认 `GENERATE` 的 `run` 及其 `resume` 沿冻结模式继续到交付，复用同一组阶段实现。

## 生成配置与本地修正

- 正式路径是 `<PROJECT>/.video-edit/config.toml`。显式 `--config` 优先，无效即停；正式配置不存在但有 `wan.toml` 报 `CONFIG_MIGRATION_REQUIRED`，均不存在报 `CONFIG_REQUIRED`。示例模板仅供初始化，不作为运行默认。
- `configure --from-config` 本地校验后创建正式配置及 `configuration-report.json`（0600、create-only）；内容/来源/报告冲突即停，原文件不改。旧 `repair` 仅支持已知字段且须 `--approve-legacy-repair`；用户已取消 27 元预算，新的正式配置不含 `budget`。旧不可变迁移报告中的 `budget` 及来源哈希仅保留为已取消字段的历史证据，不重写、不作为活动限制；未知字段仍报配置错误。
- HappyWan仅接受已核实的workspace推理入口；旧legacy配置需在同一文件迁移到用户明确的北京业务空间，上传入口保持。旧域名不支持新特性的依据为[官方地域说明](https://docs.bailian.console.aliyun.com/zh/model-studio/regions.md)，不能用旧Wan3成功推断HappyWan可用。
- 同一 config.toml 的 `[wan] model` 可直接切换 `wan3.0-video` / `wan3.0-video-prime` / `happywan` / `happywan-prime`，默认 HappyWan Prime；不需重新初始化，旧项目迁移报告不再约束新作业。HappyWan 使用专用参数规则，固定 `reference_task_type=auto` 与 MP4，不发送 `seed` / `prompt_extend`；Wan3仍发送原七参数。HappyWan `duration=-1` 或2–45秒，不套Wan3输入加输出不超过30秒的限制；编辑用途保留adaptive/-1，auto不保证服务端实际模式。
- `ValidatedConfig` 固定来源文件哈希、能力目录哈希、有效快照和本地 `ConfigReadiness` 诊断。预检、关联与 task 快照用同一个 fingerprint；紧邻首次作业绑定前来源变动即停，不静默重算；绑定后不回读项目配置源。冻结的旧迁移报告仍按其自身记录核验，不改写。
- 已提交恢复使用原快照、凭据与当前可信端点，不要求能力目录版本一致。冻结请求仍保留完整目录哈希，升级可能阻断旧未提交冻结请求，不重冻、不自动重发。
- 配置来源、字段、端点/能力和凭据校验通过时，新的评估返回 `status=READY`、`reason_code=null`；不因任何金额、预算授权或执行证据拒绝生成，不新增费用审批或计费限制。`READY` 仅表示本地配置已校验，不构成收费生成授权；仍沿用现有显式生成指令和现有 policy。已提交的等待/下载不受新配置影响。
- 旧绑定中的 readiness 仅保留为历史诊断，不决定当前是否可生成。当前使用同一有效快照的新评估，旧绑定及历史哈希不改写；冻结一致性、日志留痕、一次提交与未知提交原标识对账仍须满足。
- `repair-config` 只为有完整 config-check 失败和未冻结证据的生成作业追加一次 `generation-config-revision-1.json`，原 spec/关联/Plan/Prompt/素材/标识和历史哈希全部保留。缺文件本身不是未提交证据；冻结/提交、证据不足或未绑定修订均停止。原事故作业的修订需另获批准。
- 修订后用原标识普通 `resume`，不要把新 `--config` 塞进原生成 spec。配置修订不上传、不调用模型、不收费，也不构成生成授权；继续生成仍须现有显式指令和现有 policy。

## 提交后停止不等于取消

提交 Wan 生成后，停止本地等待进程不会取消云端任务。`SUBMISSION_UNKNOWN` 状态保留原提交意图，只能用原 `request_ref` 对账，不自动重发、不换账号或模型。

## 模式与作业标识

- `mode` 取 `PLAN_ONLY` 或 `GENERATE`，写入 JobSpec、`spec.json` 和核心任务 `plan.context.json`，三处必须一致，否则 `MODE_MISMATCH`。
- 分析作业（`analyze` 创建）始终为 `PLAN_ONLY`，不可变。`generate` 创建关联的 `GENERATE` 作业，不修改原分析记录。
- `analyze` 自动标识：未提供 `--request-ref` 时，每次调用新建作业并分配 `request_ref = 'edit-' + uuid4().hex`，不按 project、target 或素材哈希派生。相同参数重复调用得到不同作业，重新进行意图与理解并产生模型用量；要继续原作业，用回执中的 `request_ref` 执行 `resume`。
- `run` 自动标识：未提供 `--request-ref` 时同样每次分配新的 `edit-` 标识并新建作业；GENERATE 仍先完成生成配置预检，PLAN_ONLY 不读取 Wan 配置。新 `run` 是独立的新生成请求，可能产生新的费用，不是旧作业的缓存或续跑。
- 生成关联标识：`gen- + fingerprint({project, analysis_id, plan_hash})[:24]`。同一分析 + 同一 Plan hash 永远派生同一 ref，幂等。
- 同一 `request_ref` 换模式，或分析标识已关联其他作业，均硬停 `MODE_MISMATCH`；`PLAN_ONLY` 作业永不转生成，要生成须显式发起 `generate` 或新的 GENERATE 请求。
- 旧作业恢复：按输入派生的旧标识作业不再被新请求自动命中。继续、对账旧作业（含 `SUBMISSION_UNKNOWN`）或带答案恢复，一律用其原 `request_ref` 执行 `resume` / `status`，不换新标识重跑。
- 升级前创建的作业 `mode` 为 None，只按下文只读恢复，不补造默认值。

## 输入与帧

素材按字节哈希登记。FrameID 是素材 SHA256 与真实 PTS 的组合，时间为 `(pts - origin_pts) * time_base`；静态参考图没有视频时间。prepare 先保存 `source_input` / `reference_input` 原件，再自动制作并登记 `source` / `reference` 工作素材；不覆写或静默裁剪原片。原始绑定与工作素材哈希分别保留在 analysis-materials 和 input_provenance 中；Plan/FrameID 使用实际工作素材与其解码 PTS，来源记录保留原始时间基准。

normalizer 严格校验工作素材后输出 `metadata`，prepare 直接复用，不再次 probe。内部域仍为实际 MP4/H.264 视频与不透明 JPEG/PNG 图片；本地 source 域为1–45秒、16–60fps及既有大小、尺寸、旋转、SAR与色彩要求；生成前及提交实探按模型校验，Wan3为1–15秒/16–60fps，HappyWan为2–45秒/24–60fps。HappyWan输出探测允许45秒，Wan3下载输出仍限30秒；视频100MiB、图片20MiB限制保持，长视频采样技术支持不等于语义验收。输入格式适配不取消这些内部约束。

源视频完整真实 PTS 索引保留在 metadata。prepare 不再每秒预抽源帧，只先登记完整参考图帧，不再写旧 `pending_frame_batches` / `initial_batch_limit`。源 PNG 由后续编辑理解或 inspect 按需抽取并登记；这不等于不看原视频，理解阶段仍全量解码统计 RGB 分组，再选择源帧供模型阅读。RGB 相等只证明对应解码像素相等，不证明所有语义、动作或真实镜头已被理解。

前置 `_panels` 不再先缩放至 960；每个实际采样源帧与完整参考图各按已登记工作素材的原生尺寸无损编码为独立 PNG，组成有序 `native_images`。每张图的独立索引、PNG 字节 hash、尺寸与原生坐标对应绑定，源图同时绑定真实 FrameID/PTS/时间元数据；静态参考图没有视频时间或 FrameID。`images_sha256` 绑定整个有序列表，模型不再接收原拼图；`image_path` 及其 hash 保留供用户预览，预览坐标不代替原生坐标。原生仅指当前工作素材的解码像素，既有原件到工作素材的格式适配不变；本实现不是图像增强，不恢复已丢失像素，不保证服务端零缩放或 `detail=high` 已被实际采用。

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
3. 编辑理解保留全量解码 RGB 分组；≤6 个 distinct RGB 组可用代表帧，其余按数值变化段选择简单源通常7张、复杂源最多16张源帧，另加完整参考图。每个实际采样源帧与参考图分别无损编码为原生 PNG，以有序 `native_images` 发送，不送用户预览拼图。百炼 qwen4-max 一次读取原话、有序原生源图、参考图与实际答案，带图默认 `detail=high`，关闭推理，输出三状态编辑理解结果；没有额外观察、审核或内部纠错生产节点。模型、thinking、输出上限与数值采样规则不变；数值采样不证明穷举全部镜头或动作。
4. `NEEDS_EVIDENCE`：全作业最多补证一次，保留上次全部源帧，加一个真实时间点或原生裁剪及参考图，最多17张源帧。补证产生新的有序原生图列表与 `images_sha256`，新增图按原生坐标绑定，原证据和冻结记录保留，不重写旧图或旧 hash。没有增量、额度已用或补证后仍看不清，以 `EVIDENCE_INSUFFICIENT` 停止，记录 `NO_PROGRESS`、`FOLLOWUP_USED` 或 `STILL_UNCLEAR` 及缺失事实，不扩大额度。
5. `NEEDS_USER_CHOICE`：冻结具体业务问题和2–4个互斥选项，`run/analyze/resume` 正常返回退出码0。每个选项明确一个结果；基于原话限制与当前证据存在可行优选时恰好一个原选项 label 末尾带「（推荐）」，无可行优选不标记，推荐只供客户参考、不替客户选择，question / label / description 分工见 [agent-prompts.md](agent-prompts.md) 理解节点的模型协议段；操作变化不扩散到未改变的静态持握阶段；非READY的 applied_option_id 为null。回答后在同一证据上读取截至当前问题的答案前缀，READY的应用ID须匹配最后实际答案。每轮最多两个业务问题，仍不明确以 `TARGET_UNRESOLVED` 停止。
6. 百炼严格响应、身份、非法理解输出、答案未执行及冻结绑定失败直接 `STOPPED` 硬停，不写 pending 问题，不进入重新分析/取消。例如理解回复 `{"status":"READY","status":"READY"}` 返回 `VISION_PROTOCOL_ERROR`，一次理解后停止，choice_kind 为 null。理解阶段的 `VISION_TIMEOUT` 和其他未列入硬停集合的可恢复技术异常，才沿既有 `PLANNING_FAILED` 重新分析/取消，同作业最多三轮；原答案前缀、轮次与补证额度规则不变。意图/测试调用失败不进入理解技术恢复。
7. READY有多个候选且原话未指定、当前答案未被应用时，程序转为原实体选择问题，不因答案非空跳过；通过合同、实际帧引用、答案应用与冻结绑定校验后直接保存理解结果，再确定性编译新 `video-edit/2.2` Plan与Prompt，不增加模型审核。结构合法不等于语义通过，测试和成片验收另行核对。
8. `PLAN_ONLY` 到Prompt返回；`GENERATE` 继续原生成与交付流程。

无补问或补证时通常两次生产模型调用（意图 + 编辑理解），Prompt编译不调用模型。证据版本 `v2-evidence/3`，规划身份 `grounded-edit-contract/42`，`_SAMPLING` 新增 `image_transport='native_png_list/1'`，数值采样规则不变。旧未完成规划沿身份守卫拒绝混用；旧证据、计划、Prompt、问题、答案及 hash 不迁移或覆写，不清缓存绕过。

`plan.json` 已存在且已绑定时直接校验后返回，不重复调模型；已进入生成承诺的作业只恢复冻结计划。每次模型调用（含缓存重放）都把 `{key, model, input_tokens, output_tokens, wall_ms, cached}` 记入结果的 `planning_calls`。

## 问题与回答

- 问题冻结在任务 `v2/pending-choice-<n>.json`：kind `EDIT_CHOICE`、reason_code `TARGET_AMBIGUOUS`、question（模型原文或程序固定文字）、程序编号的 `option_1..option_k` 加「取消」、用户预览拼图路径与哈希、对应有序 `native_images` 及 `images_sha256` 的证据绑定、planning_attempt、request_ref、task_id。
- 程序生成的同类实体问题：question 固定为「原话可能指画面中的多个物体，系统不能替你决定。请选择要修改的对象。」；每个实体一项，label 取实体描述，description 为「只修改这一个，其余保持不变」；实体为 2–3 个时追加一项，label「以上全部一起修改」，description「同时修改上面列出的全部对象」。冻结、编号、回答与每轮 2 问上限与模型自己提的问题完全相同；已有答案先重放原问题，再在同一证据上携带截至当前问题的冻结答案前缀做受约束理解。只有当前 `applied` 已核对执行答案（READY 的 `applied_option_id` 与当前最后回答一致）才不重复补问同一选择，不能仅因 `user_answers` 非空就免问。
- 回答冻结在 `v2/user-choice-<n>.json`（版本 `video-edit-user-choice/2`，含问题文件哈希），绑定 checkpoint。只能选择一个选项 ID；允许选择明确列出的组合选项（包括已列出的「以上全部一起修改」），仍不支持多个 ID 或隐式全选。
- 相同回答幂等；不同回答 `CHOICE_CONFLICT`；不在选项内 `CHOICE_INVALID`；没有待答问题 `CHOICE_NOT_PENDING`。三者都硬停且不写文件。
- 重放必须得到与已冻结问题完全相同的内容，否则 `CHECKPOINT_MISMATCH`。写问题失败是硬停，不会改问另一个问题；进程中断留下的未绑定问题文件只能由内容完全相同的重放补绑。
- 意图问题与回答单独冻结在作业目录 `intent-question.json` / `intent-answer.json`，选项为 `edit` / `cancel`。

## 缓存与冻结文件

作业目录 `<PROJECT>/.video-edit/pipelines/<request_ref>`，核心任务目录 `<PROJECT>/.video-edit/tasks/<task_id>`。checkpoint 逐项绑定产物哈希，`spec.json` 冻结输入与参数。还绑定每张独立原生 PNG 的字节 hash，以及整个有序 `native_images` 列表的 `images_sha256`；逐图索引、来源、FrameID/PTS 与原生坐标纳入证据身份。重放须核对全部逐图 checkpoint 绑定、文件字节与列表顺序。原拼图路径/hash 只绑定用户预览，不能以预览 hash 相同代替模型用图完整性。

| 文件 | 内容 |
|---|---|
| `analysis-request.json` | 分析作业标记（create-only），含 project、target、request_ref、mode=PLAN_ONLY |
| `analysis-materials.json` | 分析素材绑定（create-only），含 source/product 路径与 hash |
| `analysis-progress.json` | 分析进度（含 until 停点） |
| `llm-config.json` | create-only 聊天配置快照，绑定源路径/字节 hash、有效配置、角色参数与指纹，属于作业 checkpoint |
| `edit-intent.json` | 意图分类结果，绑定原文、模型、指令、schema、调用参数及 LLM 配置指纹 |
| `confirmed-plan.json` | 已确认 Plan 快照（generate 时由 `confirmed_plan.load_confirmed_analysis` 核验生成） |
| `generate-association.json` | 生成关联记录（create-only），绑定分析 ID、Plan/Prompt hash、配置/策略指纹 |
| `v2/planning-context.json` | 编辑理解身份：版本 `grounded-edit-contract/42`、role、model、model_verification、config_fingerprint、parameters、max_output_tokens、schema_hash、instruction_hash、evidence_sampling；`_SAMPLING` 纳入 `image_transport='native_png_list/1'` |
| `v2/<key>.json` | 单次理解调用的响应、metrics、input_binding 与证据；证据含有序 `native_images` 及 `images_sha256`，重放核对角色、payload/指令/schema/参数/证据哈希、模型身份、图序、逐图元数据和每张 PNG 的 checkpoint 绑定与实际字节 |
| `v2/planning-followup.json` | create-only 的补证额度占用记录，重新分析不重置 |
| `v2/pending-choice-<n>.json` / `v2/user-choice-<n>.json` | 问题与回答；绑定对应有序原生图证据，拼图路径/hash 仅作用户预览 |
| `v2/plan-r1.json` / `v2/edit-plan-binding-r1.json` | 规划结果与绑定（Plan 哈希、整个有序原生图 `images_sha256`、用户预览拼图哈希、身份哈希、回答、是否补证、模型身份）；每张 PNG 另须有 checkpoint 绑定 |
| 任务 `plan.context.json` | create-only，含 `mode` 与原话，是低层命令的模式权威 |
| 任务 `plan.json` / `plans/vN.json` | 新计划为 `video-edit/2.2`；旧 `video-edit/2.1` 只读冻结校验，不重编 |
| 任务 `config.snapshot.json` | create-only 生成配置快照，只在生成点由 `config-check --task` 写入并绑定 |
| 任务 `request.json` / `request-binding.json` | 冻结的 Wan 请求与输入绑定 |
| 任务 `generation-intent.json` / `submission.json` | 永久提交意图与供应商回执 |
| `v2/submit-intent-<n>.json` / `v2/submit-preflight-failure-<n>.json` | 外层提交尝试与确定未提交的本地预检关闭记录 |

新 `bailian-response-exact/1` 模型身份包含 `config_fingerprint`、`requested_model`、`declared_model`、`response_id`、`request_binding` 与 `request_fingerprint`；请求绑定包含 role 及 payload、instruction、schema、parameters、evidence 的 SHA-256；evidence 身份纳入整个有序图列表的 `images_sha256` 与逐图索引/来源/原生坐标/源 FrameID/PTS/hash，不用用户预览拼图 hash 代替。请求/返回模型须精确一致，配置与请求指纹须匹配。旧 `assistant-model-exact/2` 按原 configured/declared/actual_models 与完整性标记纯只读核验，不补造新响应身份。

模型或指令变化不得静默复用旧意见：身份不一致报 `PLANNING_CACHE_MISMATCH`。缓存或已冻结文件被改动是 `EVIDENCE_BINDING_MISMATCH` / `ARTIFACT_MISMATCH` 硬停；新鲜百炼严格响应、理解输出或答案校验不通过也硬停，不追加修正调用或以 pending 问题替代。独立实验用新的 project/request-ref，保留旧目录不覆盖。

## 授权与凭据时机

- 规划阶段不需要生成授权。给了 `--policy` 时只校验其中的看图许可与项目、素材哈希绑定（不要求生成授权与配置）；没给 `--policy` 时不需要任何授权文件。
- 自动授权只在生成点、语义明确之后创建一次并冻结，绑定项目、工作素材哈希、模型/地域/画质。原件与工作素材哈希不同时，生成授权与看图许可均通过 `input_provenance`、冻结的 `plan.context.json` 原件/工作素材记录及两端实际文件核对来源；缺失或不一致仍停止，不要求转换前后字节相同。显式 policy 不与自动策略合并，需带时区的时间戳与明确的看图、上传、单次生成声明。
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
| `LEGACY_RESTORE_ONLY` | 升级前的未提交作业不再继续 | 用新请求重新运行 |
| `CONFIG_SNAPSHOT_MISMATCH` | 任务里已有不同的生成配置快照 | 硬停 |
| `LLM_CONFIG_REQUIRED` | 新在线分析缺少项目 llm.toml、作业冻结配置，或 `precheck-model` 找不到聊天配置 | 停止；显式准备新分析配置，不迁移旧作业 |
| `LLM_CONFIG_INVALID` | 聊天配置字段、版本、模型、区域、空间或凭据引用不合法 | 硬停，不回退模板 |
| `DEPENDENCY_UNAVAILABLE` | 百炼预检所需 Python/本地依赖不可导入，消息列出缺项 | 停止；不自动安装或借用其他解释器 |
| `LLM_CONFIG_CHANGED` | 冻结有效配置、调用参数、来源或指纹校验不一致 | 硬停，不改冻结记录；新分析使用新配置 |
| `LEGACY_INFERENCE_UNSUPPORTED` | 旧作业仍需 Qoder 推理，不能使用百炼继续 | 停止；原事实只读，由调用方发起新分析 |
| `EDIT_UNDERSTANDING_INVALID` | 编辑理解字段、合同或真实帧引用不合法 | 硬停，不转为重新分析问题 |
| `EVIDENCE_INSUFFICIENT` | 补证后画面仍不足以判断，details 带 `evidence_reason`（`NO_PROGRESS`/`FOLLOWUP_USED`/`STILL_UNCLEAR`）与 `missing_evidence` | 硬停，说明缺什么 |
| `TARGET_UNRESOLVED` | 本轮两次提问后目标仍不明确 | 硬停 |
| `USER_CHOICE_NOT_APPLIED` | READY 的应用答案 ID 或许可正文未保全实际答案 | 硬停，不重解释或重选答案 |
| `PLANNING_CACHE_MISMATCH` | 规划身份、模型或指令哈希与冻结记录不一致 | 硬停，用新作业 |
| `EVIDENCE_BINDING_MISMATCH` / `ARTIFACT_MISMATCH` | 缓存、证据或已冻结产物被改动 | 硬停 |
| `CHECKPOINT_MISMATCH` / `CHECKPOINT_INVALID` | 重放内容与已冻结问题不一致，或 checkpoint 不合法 | 硬停 |
| `CHOICE_INVALID` / `CHOICE_CONFLICT` / `CHOICE_NOT_PENDING` | 回答不在选项内、与已记录回答冲突、没有待答问题 | 硬停，不写文件 |
| `VISION_MODEL_MISMATCH` | 百炼响应声明模型与冻结请求模型不符，或新身份绑定失效；旧 assistant-model-exact/2 仅按原版本纯只读验证 | 硬停，新鲜与缓存输出均不改为提问 |
| `VISION_PROTOCOL_ERROR` / `VISION_OUTPUT_LIMIT` / `VISION_API_FAILED` | 百炼严格响应非法、输出超限或 API 调用失败 | 硬停，不规整、兜底或自动重试 |
| `VISION_INPUT_INVALID` / `VISION_INPUT_LIMIT` | 原生 PNG 无效、单图超过 8 MiB、像素或请求文字超限 | 理解阶段硬停，保留冻结记录；不通过重复分析缩图、删帧或提高上限 |
| `VISION_TIMEOUT` / `VISION_UNAVAILABLE` | 总调用时限耗尽或既有可恢复技术异常 | 理解阶段可走原 PLANNING_FAILED 三轮恢复；意图/测试调用直接失败 |
| `INTENT_PROTOCOL_ERROR` / `INTENT_BINDING_MISMATCH` | 意图分类协议失败或绑定不一致 | 硬停，不默认放行 |
| `SCHEMA_INVALID` | 流水线内合同或 Plan 组装不符合 schema | 理解内未列硬停的组装异常按原技术恢复；编译/发布异常直接停止，不据此改写冻结事实 |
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