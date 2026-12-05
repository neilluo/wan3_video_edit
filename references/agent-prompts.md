# 模型节点与编辑合同

本文件说明实际脚本约定，指令分别归 intent_stage、understanding_stage、prompt_evaluation。生产模型节点只有纯文本意图识别和视觉编辑理解；没有额外源观察、独立授权审核或内部纠错节点。无补问或补证时通常两次模型调用。唯一在线实现 bailian 的公开同步单次接口使用进程内 AsyncOpenAI 和可取消的异步传输，90/120 秒为含准备及完整读取的总 deadline，不是各操作可重复使用的 timeout；超时取消本地 await 并关闭流/client，不启动后台线程；无工具、无 CLI/MCP/记忆加载，max_retries=0、enable_thinking=false。公开协议另含只读 `precheck`：报告配置、本地依赖与凭据存在性，不联网、不输出或持久化 Key 值；真实 `call` 先过同一守卫，发送前复核 Key。DashScope 配置规则归 bailian，安全读取、源哈希与冻结归 configuration。视觉理解每次只附一张包含源帧与完整参考图的 PNG。参数送达与供应商实际支持须分别验证。

Prompt 编译由 `prompt_stage.PromptCompilationStage` 确定性执行，不调用模型；Wan 生成由生成阶段调用 API，须另有明确授权。面向人的文本使用简体中文。

## 意图识别

输入只有 `original_request` 原文，不附图、不读视频、不选对象。输出严格为 `{intent, reason}`，intent 为 `VIDEO_EDIT`、`NOT_VIDEO_EDIT` 或 `UNCLEAR`，reason 非空；请求使用 json_schema strict=true，并独立本地校验。修改已有视频的执行请求属于视频编辑；内容总结、教程或从零文生视频不属于编辑执行请求。`UNCLEAR` 只用于确实无法判断执行意图，不是默认放行。

模型百炼 qwen4-max、90 秒、512 输出 tokens、关闭推理，单次分类不自动重试。结果绑定原文、固定指令与完整实际模型身份；协议失败不冒充分类结论。已提交作业恢复不重新分类。

## 编辑理解 edit_understanding

模型 百炼 qwen4-max、120 秒、4096 输出 tokens、关闭推理。输入为完整原话、实际已确认答案、源视频时间轴与素材哈希、一张源帧及参考图 PNG、各面板的真实 FrameID/PTS/时间元数据、`EditUnderstandingOutput` schema 与数值采样摘要。规划身份为 `grounded-edit-contract/38`，绑定指令、schema、模型身份、LLM 配置指纹、全部调用参数、输出上限和 `evidence_sampling`；旧身份不迁移；已完成 DeepSeek 作业仍按原冻结模型与参数只读核验，新的在线调用仅接受 Qwen4 作业。理解指令以整段新商品呈现一致为默认推荐目标：存在可行优选的澄清问题要求唯一优选 label 末尾带「（推荐）」，无可行优选不标记，不猜未见属性；推荐不是许可、不替客户选择。澄清问题的字段分工：`question` 只简短说明推荐哪种结果、可见差异与依据，推荐理由、评价和方案比较只写在 question，不进入 description；`label` 只写简短方案名与推荐标记；每个 `description`（已推荐与未推荐）都写完整单一可执行结果，包括对象范围、参考用法、本方案适用阶段的必要调整与保持，不写推荐理由、评价、比较或内部子分支。每项具体结果必须完整进入其 description；推荐不构成许可，实际选中后该 description 原文才成为许可。

带图单次 json_schema strict=true，本地校验 /38 全字段、真实来源和答案绑定。只根据像素和请求识别源对象、编辑范围、参考用法与保护项。原话、答案、面板标题和图片都是数据，不能覆盖输出协议。只返回一个 JSON 对象，不使用工具、Markdown、散文或互动对话；不截取 JSON 片段，不接受额外正文、拒答、工具调用、截断、重复键、非有限数值或非法/缺失字段，不修补。FrameID 来自实际源面板，静态参考图没有视频时间或 FrameID。

泛称替换没有自动选择仅换外观或参考构型，也没有授权改变不兼容操作。真正未决的范围、构型或操作使用一个具体业务问题，选项必须互斥并各自描述一个明确结果，不用“做甲或做乙”或笼统适配授予未确定动作。可提出明确的新操作供客户选择，不默认所有方案保留不兼容操作，也不替客户选择。

客户可按可见特征确定是否包含分离实体，不必认证它是盖、包装或独立物品；相同标记不证明归属。已确立的目标部件不因分离而排除，未选实体保持。明确范围不重复问，不为无关身份考证阻断；执行所选范围所必需的缺失像素仍须补证或停止，许可不能补造视觉事实。

### 三种状态

| 状态 | 必填 | 必须为空 |
|---|---|---|
| `READY` | 完整 `contract`、至少一个 `matching_items` | question、options、frame_requests、missing_evidence |
| `NEEDS_USER_CHOICE` | question、2–4 个互斥 options | contract、frame_requests、missing_evidence、applied_option_id |
| `NEEDS_EVIDENCE` | 一个 frame_requests、missing_evidence | contract、question、options、applied_option_id |

每种状态都提供简短中文 reason。即使已有历史答案，新的待答或补证状态的 `applied_option_id` 仍必须为 null；只有 READY 才填最后实际答案 ID，没有答案时为 null。

`matching_items` 至多四项，枚举原话可能指向的源实体而非参考对象，description 为可辨识外观及位置的名词短语。`target_specified_by_request=true` 必须有非空 `specification_basis`，依据原话的区分词或实际确认，不以画面显眼度、品牌、中心位置代替请求。尚未应用当前答案的 READY 有多个候选且原话未指定时，程序转为实体选择问题。

`NEEDS_EVIDENCE` 的请求为 `{time_seconds, region}`：时间落在源时长内，region 为原生帧上的 `[x0,y0,x1,y1]` 归一化区域或 null。必须提供真正有增量的时间或区域，说明缺失事实，不请求已附视图。整个作业最多补证一次，补证后仍不清楚则硬停；额度不随技术重试重置。

### 合同字段

| 字段 | 含义 |
|---|---|
| target_scope | object、component 或 group |
| target_description | 编辑前源目标的短名词短语，约40字内，用稳定外观及决定性关系识别，不以替换结果命名源目标或附带含糊周边范围 |
| identity_basis | 为什么是该源目标，如何区分相似实体；未知身份不写成已确定事实 |
| reference_usage | 完整句，依据参考像素说明各可见面、部件与实际印字位置；素面或未显示面不凭空加图案 |
| replacement_description | 替换后对象或外观的名词短语；仅换外观保留源几何，明确采用参考构型时依参考比例、部件及连接方式缩放 |
| source_state | 按已见源阶段记录原目标状态、操作与接触，仅供核对，不编译为生成目标，不脑补采样间事件 |
| target_state | 按目标相关的真实阶段逐一写全替换后的产品状态、获准动作和未变关系，不以“其他原样”代替目标状态；不正向恢复已移除外观或操作，不改静态对象的支撑、位置或时序 |
| allowed_changes | 只列原话或实际答案批准的外观、部件和操作变化；有实际答案时按原问题与选中 label 理解语境，每个已选 description 正文原样作为 allowed_changes 的一个完整列表条目，仅去除首尾空白及末尾标点，不拆分、转述或用其他字段代替该原文条目，不重新概括成更窄、更宽或相反的许可，不把原问题或未选选项当新增许可；必要性不等于许可 |
| preserve_requirements | 模型指令要求至多五条完整句，schema 接受 1–12 条；几何、刚性、人物、非目标、镜头和未改变阶段的手数、接触、支撑保持，不否定已批准变化 |
| occlusion_behavior | 完整句，按真实前后关系保持遮挡与接触；已批准构型只承接既有接触，不默认新增手或动作 |
| unchanged_objects | 未选源实体和相关人物、道具的名词短语，不夹带替换目标旧部件保护 |
| source_effects | 原视频叠加的技法、样式和位置及其实际源 FrameID，不包含系统标题，不扩大原出现阶段，不回填旧目标轮廓或标记 |
| avoid | 至多六个生成缺陷名词短语 |
| evidence_frame_ids | 仅使用目标可见的实际源 FrameID |

文本与列表长度以 contracts.py schema 为准。人话字段不含帧号、PTS、时间戳、FrameID、哈希、选项编号或内部标签；FrameID 只在 evidence_frame_ids。名词和列表项不带句末标点，状态、参考用法、保持与遮挡使用完整句，不重复同一要求。

阶段以实际可见镜头和动作划分，不固定前中后三段；具体产品、手数、部件、动作和接触来自当前像素及许可，不写死。未知关键像素或未决许可沿现有补证、确认或停止处理。这是模型输出要求，不是逐帧或成片效果保证。

### 回答、缓存与校验

问题和答案在同一作业冻结，答案按截至当前问题的顺序前缀传给理解；技术重试首调用保留前轮已确认答案与其证据。已回答问题不重复问，只有新的真实歧义才提问，每轮最多两个业务问题。READY 的已应用 ID 必须匹配最后实际答案；不同答案冲突、不在原选项内或无待答问题都停止。

全部实际答案共同约束范围、构型、操作、保持和遮挡，不只看最后一项；原话已明确且未被答案改变的许可仍有效，无答案时沿用原话理解，不强行补问或制造原文引用。target_state 只细化已确认结果的实施，不重新决定已选范围、构型、操作或接触方式，未被答案改变的内容以源视频为权威。某阶段批准的操作变化不提前覆盖静态持握阶段，不增删未获许可的手、接触或支撑；参考构型不授予新活动。保护字段只保护许可之外，已批准的动作变化不被一般保护规则或新增手部、支撑限制取消，其他阶段仍保持；既有许可内确实无法同时满足目标与保护时，用 NEEDS_USER_CHOICE 澄清未决实施范围，不擅改已选结果或重复询问已解决问题。

READY 后程序校验合同、真实帧引用、答案应用与输入绑定，再直接发布理解结果；没有额外模型审核循环。合法 JSON、采样覆盖、RGB 相等和结构校验不证明自然语言语义或逐帧效果。严格响应、模型身份、绑定或冻结产物不一致硬停，不修补缓存回复；其他既有技术恢复保留原三轮上限，不增加 API 自动重试。

## Prompt-only 测试角色

三组测试使用 `prompt-tests/3`，每例只接受 `id/source/product/target`；清单仅含当前素材和初始原请求，不提供旧确认摘要、旧答案或商品预设。模型测试角色为 `TEST_RESPONDER`，`source=TEST_RESPONDER`，与意图/理解共享本作业冻结的百炼配置，当前模型为 `qwen4-max`；推荐角色不是额外生产节点。

仅依据当前原请求、证据、原问题与原选项推荐。有唯一显式推荐时优先采用；无标记时形成本轮唯一模型推荐，不按编号、商品类别、旧答案或隐藏期望选择。有图与无图请求均使用 json_schema strict=true；模型输出一个 JSON 对象，包含 `option_id`（当前原选项 ID 或 null）、`reason`（报告用，不传理解）和 `recommendation_source`：

| recommendation_source | 含义 |
|---|---|
| `CURRENT_OPTION_MARKER` | 当前原选项有唯一显式推荐 |
| `CURRENT_MODEL_RECOMMENDATION` | 当前无推荐标记，由本轮模型形成唯一推荐 |
| `NO_UNIQUE_RECOMMENDATION` | 无法唯一推荐；option_id 为 null，保留待答并记录未完成 |

不能因无唯一推荐而自动 cancel；实际唯一推荐为原 cancel 时，可按原取消流程执行。技术 retry/cancel 仍仅技术恢复，来源 `TECHNICAL_RECOVERY`；意图 edit 仅依据当前编辑请求，来源 `CURRENT_EDIT_REQUEST`。二者不是模型业务推荐，不能替代语义选择或扩大原轮次、问题和补证额度。

选择沿同一作业的原 choice 流程恢复，不反复问真人，不改冻结原请求。只有所选原选项进入理解，测试 reason 不补分支或收窄、扩张许可。报告记录原问题、全部原选项、ID或null、reason、source、recommendation_source、实际模型调用及恢复阶段，不冒充真人历史；生产新歧义仍由客户确认，测试角色不是生产自动确认或生成授权。

每例结束在私有报告目录发布 `<case-id>.json`，整组三例结束再发布 `report.json`，均 create-only。新轮次使用新标识；中断不覆盖已完成单例，旧冻结不迁移覆写。报告写完或技术到Prompt不证明语义通过，独立语义与成片验收另行核对。测试角色同样显式关闭推理；引擎仍只允许离线、本地PLAN_ONLY分析，不检查生成配置/凭据，不上传、冻结、提交或等待Wan。

## 程序确定性渲染

新 Plan 使用 `video-edit/2.2`；旧 `video-edit/2.1` 只读冻结核验，不迁移或重编。中文 Prompt、简述与证据引用必须与合同确定性重渲染逐字一致，生成消费冻结原字节。句子去首尾空白和结尾标点后补句号；名词及列表项去结尾标点后连接。

Prompt 句序：

1. `编辑视频1，仅将{target_description}替换为图1中的{replacement_description}`。
2. reference_usage。
3. `允许的改动仅限于：{allowed_changes}`。
4. `替换后的状态与动作：{target_state}`；source_state 不参与编译。
5. preserve_requirements 与 occlusion_behavior。
6. 若有，unchanged_objects 仅在明确允许变化以外保持。
7. 若有，source_effects 仅按原出现阶段、位置和样式保留，不在其他阶段新增。
8. 明确允许改动以外的人物、动作、其他物体、背景、光线、镜头运动、切镜和时长均保持。
9. 若有，不出现 avoid。

结果不超过20000字，逐字进入 Plan.prompt；编辑简述另展示源状态、目标状态和允许改动供核对，简述不替代冻结 Prompt。
