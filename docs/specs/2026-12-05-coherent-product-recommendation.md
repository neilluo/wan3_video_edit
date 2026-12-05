# 整段一致为默认推荐目标（S1，2026-12-05）

状态：待验收（部分验收：技术层与原请求组语义通过；新原话组锅案例两项语义遗留未解决，不进入已完成）
分支：`feature/product-coherence-20261205`，基线 `7cb216c`；后续：[S2 替换影响闭环](2026-12-05-replacement-impact-closure.md)、[S3 目标事实补充](2026-12-05-target-fact-supplementation.md)（研究规格）
修订记录：2026-12-05 依独立评审与主控裁定修订唯一标记条件、标记污染机制、观察与对比口径；同日第二轮按基线实读修正旧身份验收三条路径（待答只展示不验守卫、已发布 Prompt 用既有回执 / 冻结 plan 文件核对、带 choice 的答案记录追加）。均为规格与验收措辞，无实现变更。

## 2026-12-05 裁决与实施范围（S1 最小生产实现）

用户裁决：不要求每个 case 百分百变好，可复验的小步进步足以推进；不降低原话 / 答案 / 事实 / 权限硬标准，不隐去退化，不把局部通过称整体完成。

实施范围（本补丁）：只落实 S1 字段职责与默认推荐——`_PLANNING_VERSION` 升为 `grounded-edit-contract/38`，`_UNDERSTANDING_INSTRUCTIONS` 在具体业务问题 / 选项段后追加默认推荐目标、唯一标记条件与 question / label / description 分工原文；不改 schema、TEST_RESPONDER、guards、compile、采样、模型节点或循环，仍是单生产理解节点。源观察与 C9 全候选资格不进入本补丁。

- 主控据此前多次受控实跑决定先落实本补丁：C1→C3 许可全文守卫在两个受控样本上分别由 2/5、0/2 升至 5/5、2/2。该结果是研究臂结论，不等于 /38 生产版本的业务验收。
- 验收口径：本小改可按局部收益实施，三组最终结果分项留账；未改善或未知的 case 不豁免、不因此撤销整个有效小改，任何安全 / 冻结守卫回退仍阻断。
- 既有三组真实业务报告作为改前失败与局部收益基线；正式新实跑由主控另派，本补丁不调用模型、不上传 Wan。
- 同步回写：`SKILL.md`、`references/agent-prompts.md`、`references/runtime.md`、`docs/architecture/overview.md` 的现行身份 /38 与条件推荐事实；本 Spec「代码事实」节中的 /37 为基线 7cb216c 的历史事实，不追改。

## 问题与目标

源操作与参考构型不兼容、或结果有多种同样合理的实施范围时，编辑理解以 `NEEDS_USER_CHOICE` 给出 2–4 个互斥选项，但所有选项对用户等权，客户需自行判断哪种结果能让新商品在整段视频里呈现一致。用户已决定把「整段新商品呈现一致」作为默认推荐目标：理解阶段提出一份完整可行的推荐，并让客户仍然亲自选择。

目标（有条件）：出现真实 `EDIT_CHOICE`，且基于明确目标与当前证据存在一项可行的优选方案时，恰好一个原选项的 `label` 带显式推荐标记，其 `description` 完整承载形状 / 阶段操作 / 最小连带范围；推荐不是选择，状态、问答与冻结协议不变。
- 没有可据以优选的方案：允许不标记，按既有协议保留待答。
- READY 且无问题：不造问题，不要求标记。

## 已核实的代码事实（基线 7cb216c）

- `contracts.py` `EditOption` 只有 `label`（≤80 字）与 `description`（≤300 字），`EditUnderstandingOutput.options` 至多 4 项；**没有独立推荐字段**，本 Spec 不发明新字段或 API。
- `understanding_stage.py` `_edit_choice` 把模型选项原样映射为 `option_1..k`（label/description 不改）并追加程序 `cancel`；问题冻结在 DecisionSession。
- 同文件 `USER_CHOICE_NOT_APPLIED` 校验要求每个已选 `description`（去首尾空白与末尾标点）逐字出现在 `contract.allowed_changes`，理解固定指令已要求原样收录；`allowed_changes` 再逐字渲染进最终 Prompt（`contracts.py`）。因此标记若进入 description 会逐字污染 `allowed_changes` 与 Prompt；不存在仅因推荐文字就触发 schema 失败的代码保证，生产代码也不感知标记，只能靠验收目测。
- 生产源码中只有 `application/prompt_evaluation.py` 处理「推荐」概念：`TEST_RESPONDER` 遇唯一显式推荐时返回该原选项 ID，来源 `CURRENT_OPTION_MARKER`；无标记时按协议给出 `CURRENT_MODEL_RECOMMENDATION`（所选原选项 ID）或 `NO_UNIQUE_RECOMMENDATION`（null、保留待答），三者均为协议内结果。
- `_planning_identity` 绑定 `instruction_hash` 与 `_PLANNING_VERSION`（当前 `grounded-edit-contract/37`）；现行规则旧身份不迁移，守卫机制见「旧规划身份验收」。

## 最低风险技术做法

只改 `scripts/video_object_edit/stages/understanding_stage.py`：

1. 在 `_UNDERSTANDING_INSTRUCTIONS` 的业务澄清段落后追加少量约束（意图，不是原文）：
   - 用 `NEEDS_USER_CHOICE` 询问结果形状、构型或操作时，评估各选项能否让新商品在全部阶段呈现一致；仅当基于明确目标与当前证据存在一项可行的优选方案时，恰好一个选项的 `label` 末尾加统一标记「（推荐）」，其余选项不加任何推荐或否定字样。
   - 被推荐选项的 `description` 写成一个完整、可执行的结果：采用的参考形状或构型、沿源阶段的操作如何落到新形状、为此必需的最小连带调整（例如握持落到新可用部件）；只写本选项内容，不与其他选项比较，不超过 300 字，不含标记文字。
   - 推荐不改变状态：仍是 `NEEDS_USER_CHOICE`，不替客户选择；没有可据以优选的方案（各选项同样合理或证据不足）时不加标记，按原规则给选项，不为产生标记制造问题。
   - 连带调整只能是执行已选范围真正必需的；其他选项仍各自描述一个明确结果。
2. `_PLANNING_VERSION` 升为 `grounded-edit-contract/38`。指令哈希本身已进入规划身份，升级版本号是为了文档与日志可读一致；进行中的 /37 待答作业按现行规则不迁移、不重写冻结记录。

同文件必须串行写入：S1 writer 结束且 PoC 通过前，S2 不得改此文件。

## 明确非目标

- 不新增 schema 字段、CLI 参数、JSON 键或推荐 API；不改 `contracts.py`、`prompt_evaluation.py`、`decision_session.py`、宿主展示协议。
- 不把推荐当选择，不自动 `resume`，不扩大生产代答权限；真实生产仍由客户确认。
- 不改 `TEST_RESPONDER`：它只采用原选项，现有 `CURRENT_OPTION_MARKER` 协议已覆盖本需求；不改成生产代选。
- 不添加推荐关键词过滤或代码层标记校验；不按商品名单、颜色、手数或部件身份写死推荐逻辑；不引入在线 critic、二次核对调用或新的模型节点。
- 不恢复已放弃的「独立编辑语义核对＋受控修正」机制。

## 生产文件归属与文档回写

| 文件 | 变更 | 归属 |
|---|---|---|
| `scripts/video_object_edit/stages/understanding_stage.py` | 固定指令补丁、`_PLANNING_VERSION` | S1 writer |
| `SKILL.md`（规划身份句）、`references/agent-prompts.md`（身份与澄清选项段）、`references/runtime.md`（身份三处）、`docs/architecture/overview.md`（身份句） | /37→/38 与「澄清选项在存在可行优选时含唯一推荐标记」事实 | 实施核实后由 S1 writer 回写，独立 CR 复核 |
| `docs/specs/` 本文件 | 状态、验收登记与修订记录 | S1 writer；S2、S3 文件由主控派发的对应 worker 更新 |

不新增 AGENTS 规则，不建 tasks / progress / superpowers 目录。

## 可观测验收（受控 PoC）

分支三组 Prompt-only 属可行性观察：同三 case 清单在 `7cb216c` 与 S1 版本各跑一次 `prompt-tests --cases`，各用新运行标识，报告 create-only 留私有工作根。一次运行不逐条因果归因，普通文本差异不记回归；需要「补丁是否引起变化」的结论时按「受控对比」执行。

标记判定口径（每个出现的问题逐条登记，非实施者判定）：
- 有可行优选：按明确目标与当前证据存在一项可行且明显更优的方案，判定理由写入报告；此时必须有且只有一个标记。
- 无可行优选：各选项同样合理或证据不足以判断；此时任何选项都不得带标记。

技术层（报告与冻结文件可核）：
- 有可行优选的问题：`pending-choice-<n>.json` 中模型选项恰好一个 label 含「（推荐）」，其余选项与 `cancel` 无标记；`test_answers[]` 的 `recommendation_source` 为 `CURRENT_OPTION_MARKER` 且 `option_id` 指向被标记项，否则记 S1 目标未达成。
- 无可行优选的问题：选项全部无标记；`TEST_RESPONDER` 按既有协议记录 `CURRENT_MODEL_RECOMMENDATION`（所选原选项 ID）或 `NO_UNIQUE_RECOMMENDATION`（null、保留待答），均为合法结果，不记失败；出现标记记「无依据推荐」未达成。
- 三处无推荐元文字：实际逐一检查全部 `description`（已选与未选）、合同 `allowed_changes`、报告 `prompt_draft` 均不含「推荐」类标记文字；不以机器检查通过代替目测，不添加关键词过滤。
- 所选 description 去首尾空白后逐字出现在合同 `allowed_changes`；`applied_option_id` 等于最后实际答案。
- 规划调用次数不超过既有额度（attempts 3、edit choice 2 轮）；`wan_operations` 全零，无上传、冻结、提交、生成配置或凭据检查。
- READY 且无问题的 case：无 `EDIT_CHOICE`、不要求标记，按现行判据核对合同。

独立语义判据（非实施者按报告逐条核对，不以退出码代替）：
- 被推荐 description 同时覆盖参考形状 / 构型、沿阶段操作与最小连带调整，未用「其他原样」类概括。
- 最终 Prompt 的 `target_state` 与被推荐 description 逐阶段一致，未新增未许可的手、部件或操作。
- 原请求未提及的属性未被编造；三 case 原请求保持待答时如实保留，不补答案。
- 合法待答不是语义通过：每个 case 都留在总分母，按「语义通过 / 合法待答 / 硬语义失败 / 环境·协议失败 / UNKNOWN」分类登记，合法待答不计通过也不从分母删除。

受控对比（仅在需要变化结论时，由主控按当轮模型用量授权派发）：
- 冻结相同原请求 / 证据 / schema / 参数 / 版本与判据；基线臂与 S1 臂各自有效，每 case 至少 5 次新的真实模型调用；缓存重放不算重复样本。
- 记录每 case 的硬语义失败 / 合法待答 / 环境协议失败 / UNKNOWN 全部分母；标记、描述承载、新增手 / 部件 / 操作、编造属性、许可污染等语义变化经独立复验后再下结论。
- n 小不宣称长期稳定或新素材泛化；不因方差降低 S1 目标硬标准，硬语义失败在任何样本出现都如实登记。

三组测试清单仍只含 `id/source/product/target` 四字段；新请求条件实验属于 S2 / S3，另建清单、另用运行标识，不把旧答案预设塞回清单。代码装配、Prompt 语义、成片效果分开记录，本轮不生成视频。

## 旧规划身份验收（/37 → /38）

机制依据（基线实读）：身份守卫在 `understanding_stage.py` `_planning_context`（`_understand` 入口）与 `_saved_result`，以及 `application/pipeline_controller.py` `plan()` 对已有冻结 `plan.json` 的身份比对；不一致即按既有硬错误停止，不进入模型调用。守卫之前，`pipeline_controller.analyze` 先经 `decision_session.decision_stop` 重新展示冻结待答问题并返回，因此 `application/video_pipeline.py` 的 `resume` 不带 `--choice` 在冻结待答作业上只展示、不进守卫、无模型调用；`resume --choice` 只接受单个选项 ID；`status` 只读返回 checkpoint，不含 Prompt，CLI 没有返回 Prompt 的只读命令。本节只引用代码既有守卫，不预造停止码；实际停止码以实跑记录为准，与上述不符时如实回报。

三条路径分别核，记录命令、checkpoint 阶段、停止码与模型调用数：
1. 旧待答作业只读展示（`status`、不带 `--choice` 的 `resume`、宿主展示回执）：保持当前既有行为，重新展示冻结问题与选项；不要求失败，无模型调用；此路径未进入理解，守卫不在其上，不记身份验收通过或失败。
2. 已发布 Prompt 的旧作业只读查看：用宿主已有的到 Prompt 回执，或只读任务目录中冻结 `plan.json`（checkpoint `task_path` 下）核对 Prompt 文本与文件 hash；`status` 只返回 checkpoint；不要求失败，无模型调用；不发明返回 Prompt 的 status 或 CLI。
3. 旧作业实际进入理解或规划（带 `--choice` 的 `resume`、无待答时的 `resume` 继续、`plan()` 读冻结 `plan.json`）：必须被现有身份守卫停止，不得混用 /38 身份产出新合同或 Prompt。

路径 3 前后对 `planning-context.json` 与既有 `pending-choice-*.json` 做字节 hash 对账，必须不变；带 `--choice` 的 `resume` 会在守卫前按现行 create-only 追加 `user-choice-<n>.json`，如实登记该新增文件与 hash，既有决策记录不得被改写，且不得新增 `understanding.json`、`plan.json` 或新 Prompt。运行日志与 `analysis-progress.json` 允许写入，不要求零写入。不以「所有 resume 都失败」为判据；若现有守卫未停止而继续调用模型，记阻断并停止。

## 停止条件

停止口径（2026-12-05 裁决）：安全 / 冻结守卫回退——Wan 操作非零、调用额度上升、旧作业守卫失效、冻结记录字节改变、经独立复验确认的硬语义失败——仍阻断。标记未出现、未改善或未知的单项按分项登记为未达成并留账：不豁免、不称解决，也不因此撤销整个有效小改，由主控裁决是否继续。

- 标记文字进入任何 description、`allowed_changes` 或 `prompt_draft`；出现多个标记或 `cancel` 被标记；模型选项因描述超长被 schema 拒绝而 `EDIT_UNDERSTANDING_INVALID`。
- 独立判据认定有可行优选的问题两次运行均未标记；标记出现在无可行优选的问题上；推荐与整段一致目标相悖。
- 任何 Wan 操作非零、调用额度上升；出现经独立复验确认的硬语义失败（新增未许可的手、部件或操作，编造属性，许可污染）。
- 三组运行未出现任何 `EDIT_CHOICE`：核心场景未验证，不得记通过，停止并回报主控，由其决定是否用新请求条件实验补样本；不制造问题凑标记。
- 旧作业进入理解或规划未被现有守卫停止，既有冻结记录字节改变，或旧作业新增合同 / Prompt。
- 待答只展示或只读查看路径出现模型调用，或被当作身份验收通过。
- 需要新字段、改 `TEST_RESPONDER` 或改宿主协议才能成立：停止并回报用户，不自行扩大范围。

## 2026-12-05 独立评审裁决与最小修正（C1 / D1）

状态（2026-12-05 收口更新）：修正已落固定指令与两份运行参考；窄范围复核与 r2 两组业务重验已完成，结果与未解决项见下方「收口验收登记」，不代表 S1 整体通过。

裁决：主控实读独立只读评审报告并接受两项发现，旧评审报告与 r1 原记录不改。

- S1-C1（重要，源码）：「推荐的具体结果……只写在 question」与下一句「每个 description 只写完整单一可执行结果」冲突，可能让推荐方案的构型 / 动作 / 范围细节只落在 question，而进入许可的 description 不完整。
- S1-D1（轻微，文档）：`references/agent-prompts.md` 只同步身份 /38 与 label 标记条件，未写 question / label / 全部 description 的职责；`references/runtime.md` 待答段未同步条件推荐。`SKILL.md` 与架构概览的简短表述无误，不改。

最小修正（仅固定指令新增段的两个句子与两份文档；不改 schema、守卫、TEST_RESPONDER、compiler、额度，不加 C9、observer、critic 或固定商品答案）：

- `understanding_stage.py`：排他限定收窄为「推荐理由、评价和方案比较只写在 question，不进入 description」，question 只简短说明推荐哪种结果、可见差异与依据；description 中「获准阶段的必要调整与保持」改为「本方案适用阶段的必要调整与保持」，避免待选的新动作被读成必须预先获准才可提出。每项具体结果仍必须完整进入其 description，实际选中后才成为许可。
- `references/agent-prompts.md`：理解澄清段补齐 question / label / 所有 description 分工。
- `references/runtime.md`：待答段补条件推荐与推荐不代选，链接上述协议段。

版本与冻结身份：`_PLANNING_VERSION` 保持未提交 S1 的 `grounded-edit-contract/38`；指令文本变化使 instruction hash 变化，规划身份自动区分新旧指令，旧 /38 r1 任务不得 resume 来混入新字节。

实跑记录：修正前 /38 第一版（源码聚合指纹 `050ab80e…`）r1 两次业务批次共六例均技术到 Prompt，合计 24 次真实模型调用。该记录对应旧指令，未做语义验收，不当作修正版通过，也不与 r2 混算；r1 任务不得 resume。

## 2026-12-05 收口验收登记（主控裁决）

源码基线：`scripts/` 下 `.py` / `.sh` 共 41 个文件的聚合指纹 `f3e6c483…aa400`，规划身份 `grounded-edit-contract/38`；r2 两组运行前后指纹一致。证据取自私有工作根的 `s1-business-validation-r2`、`s1-wording-rereview`、`s1-legacy-identity-check`、`s1-final-original-semantic`、`s1-final-current-semantic` 五份报告；下表由主控逐项核实后登记，不照抄报告的 PASS。

### 范围

本轮交付仅为：有可行优选时唯一整段一致推荐标记，以及 question / label / description 分工（推荐理由、评价与比较只写在 question；每个 description 是完整单一可执行结果）。不改 schema、`TEST_RESPONDER`、guards、compiler、采样与模型节点；C9 全候选资格与源预观察只是研究结论，本轮不采用；不新增字段、自动 critic 或二次核对调用。

### 分层验收表

| 层 | 项 | 结果 | 实际记录 |
|---|---|---|---|
| 源码 | 指令与版本修改 | 通过 | 仅 `understanding_stage.py` 的固定指令与 `_PLANNING_VERSION`；聚合指纹同上 |
| 独立 CR | C1（description 与推荐元评论分工）、D1（两份运行参考同步） | 通过（窄范围） | 只覆盖四文件 diff 与本 Spec，不代表 S1 整体 |
| 技术 | 两组三例到 Prompt | 通过 6/6 | 原请求组、含后续明示要求的新原话组各跑一次；每组意图 3、理解 6、测试作答 3，合计 24 次模型调用；0 错误、0 待答 |
| 技术 | 唯一标记与作答来源 | 通过 6/6 | 每个问题恰一个 label 带标记，`recommendation_source` 均为 `CURRENT_OPTION_MARKER` |
| 技术 | 许可全文守卫 | 通过 6/6 | 已选 description 逐字进入 `allowed_changes`；全部 description、`allowed_changes`、`prompt_draft` 无推荐元文字 |
| 技术 | 无生成边界 | 通过 | 测试引擎命令边界内上传、冻结、提交、等待、生成配置检查、凭据预检均为 0；依据是引擎命令边界与运行记录，不是网络抓包 |
| 技术 | 输入与报告保全 | 通过 | 两份测试清单运行前后 hash 不变；报告 create-only |
| 旧身份 | 路径 1：旧 /37 待答作业只展示 | 已跑，不记通过或失败 | `status` 与不带 `--choice` 的 `resume` 退出码 0 / 0，只重展示冻结问题与选项，无模型调用 |
| 旧身份 | 路径 2：已发布 plan 只读 | 已跑 | 冻结 `plan.json` 文件 hash 运行前后不变 |
| 旧身份 | 进入 plan 的 `resume` | 已跑（无 choice 变体） | 退出码 2，停止原因 `PLANNING_CACHE_MISMATCH`；无新增模型记录，冻结事实与进度未变 |
| 旧身份 | 旧待答作业带 `--choice` 的 `resume` | 未验证 | 未实跑，不以其他变体代替 |
| 语义 | 原请求组：推荐有据、选项在范围内 | 通过 3/3 | 整物换型与仅外观的几何歧义被拆成互斥选项，可见依据成立 |
| 语义 | 原请求组：许可与最终 Prompt | 通过 3/3，有遗留 | 已选 description 逐字进许可；源特效带阶段条件保留；遗留见 L3 与待证细节 |
| 语义 | 新原话组：推荐有据 | 通过 3/3 | 明示要求进入选项与推荐 |
| 语义 | 新原话组：选项在范围内 | 失败 1/3 | 锅案例未选 option_2 逐字写明不出现双耳，确定违反原请求明示的双耳要求（L1）；未选 static-only option_3 只替换静态镜头，登记为范围取舍待核，不因弱于默认推荐判违规（L1） |
| 语义 | 新原话组：许可 description | 通过 3/3 | 许可与所选 description 逐字一致，无元评论 |
| 语义 | 新原话组：最终 Prompt | 复核报 3/3 通过，主控只采信 2/3 | 锅案例动作许可冲突未解（L2） |
| 对比 | 每臂每 case ≥5 次受控对比、`7cb216c` 基线臂重跑 | 未执行 | 本轮不需要变化结论，未派发 |
| 成片 | 视频生成与成片效果 | 未验证 | 本轮不调用 Wan |

旧身份补充：`s1-legacy-identity-check` 报告的 `source_hash` 不匹配，是因为它对整棵 `scripts/` 取单值 hash，与本轮 41 文件聚合算法不同，不作源漂移；本轮源码指纹以 r2 的前后核对为准。路径 3 的守卫代码流只做了抽样阅读。

### 遗留（未解决，不因收口改判）

- L1 锅案例选项范围：原请求明示双耳；未选 option_2 逐字写明不出现双耳，是逐字确定的违反。未选 static-only option_3 在握持、倒液与特写镜头保留源长柄锅，只替换静态镜头，单独登记为范围取舍待核：它弱于默认推荐，但不因此硬判违规。默认整段一致目标不是许可，也不作为已批准的全时段范围；未选候选同样必须在原请求范围内，option_3 是否越界待核。
- L2 锅案例动作许可冲突：所选 description 写明保持手数，最终 Prompt 的 `target_state` 却写双手端锅与倾倒，保护段又禁止新增手；源画面握柄可见阶段只有一只手。这是未解决的动作许可落实冲突，复核报告对该 Prompt 的通过结论不予采信。倒液阶段画外手数仍为 UNKNOWN，不作反证。
- L3 香水案例源态误读：源画面中手持、带压纹标识的白色片状物，被合同写成背景陈设的白色小盒并进入保持字段。不撤销许可，属未修误读。
- 待证细节：香水参考的旋盖、提手、无泵头与图案，锅参考的盖面文字与盖钮，倒液颜色，均未逐像素证实；记待证，不算已验。
- 鞋盒案例：避免项中的残留旧品牌标识未限定作用域，而保护句保护带同一标识的独立盒盖，存在解释空间；本轮未撤销许可，留账。

分类登记（每例留在总分母）：原请求组 3 例语义通过；新原话组鞋盒、香水 2 例语义通过，锅 1 例硬语义失败；无合法待答、环境·协议失败与 UNKNOWN 例。

### 裁决与旧逻辑取舍

主控裁决：推荐字段分工有可复验收益——技术层 6/6、许可全文守卫 6/6、原请求组语义 3/3——作为部分成果交付。用户接受有进步、不要求每个 case 都变好；但不因此降低守卫或抹去上述遗留，不称整体泛化完成，状态保持待验收。

旧逻辑取舍：
- 已删除：无。本轮未删除旧代码，`cancel` 选项、既有调用额度与身份守卫原样保留。
- 可删 / 可简化：无。缺证，本轮不提出。
- 必须保留：description 逐字进入 `allowed_changes` 的全文守卫、规划身份与冻结记录守卫、Prompt-only 测试引擎的无生成边界。
- 不采用：新增推荐字段、自动 critic、C9 全候选资格与源预观察。

下一步：L1–L3 与待证细节的职责归入 [S2](2026-12-05-replacement-impact-closure.md)；带 `--choice` 的旧待答作业守卫实跑仍待派发。

## 顺序清单

- [x] implementation：按上述范围修改固定指令与版本号，源码编译 / 导入通过
- [x] 真实 Verify：S1 版 r2 两组三例已实跑并逐问题登记；`7cb216c` 基线臂未重跑，改前对照沿用既有三组报告
- [ ] 旧身份验收：路径 1、路径 2 与无 choice 进入 plan 变体已跑；带 `--choice` 的变体未跑
- [ ] 受控对比：未派发（本轮不需要变化结论）
- [x] 独立 CR：窄范围 C1 / D1 通过；范围为四文件 diff 与本 Spec
- [x] 修复：C1 / D1 修正已落源码与两份运行参考
- [x] 文档一致：`SKILL.md`、`references/agent-prompts.md`、`references/runtime.md`、`docs/architecture/overview.md` 已同步 /38 与条件推荐；本次收口未再改动
- [ ] 交付：收口登记已写入本 Spec；L1–L3 未解决，S2 未启动，分支未提交

禁止通用测试、自动 commit、修改 master 与任何 Wan 调用。

## 2026-12-05 手测修订：新请求不再自动复用旧作业

状态：本节修订已完成（默认跨请求复用关闭、输入预检补回，重复输入与三组 Prompt-only 已实跑）；S1 其余语义遗留仍待验收。分支 `fix/fresh-test-requests-20261205`，基线 `7cb216c`；未提交、未合并。

**用户要求**：关闭“普通新请求按输入自动复用旧作业”，三组 Prompt-only 测试仍继续。主控确认的失败基线：相同原输入不带标识时，`run` 命中鞋盒 /37、香水 /25 的旧 DELIVERED 作业与锅 /37 的旧 UNKNOWN 作业，没有重新理解或问答。

**实现**（仅 `scripts/video_object_edit/application/video_pipeline.py`）：

- 删除 `_derive_analysis_ref`、`_derive_run_ref` 及只在那里抛出的 `LEGACY_JOB_EXISTS` 旧标识检查；修改前已核实无其他调用。
- `_run_job` 未给标识的两个分支合并为一处分配 `request_ref = 'edit-' + uuid4().hex`；`_run_analysis` 未给标识时同样分配。标识不含固定商品名或私人路径，没有测试 feature flag，不新增 config 选项或 force / no-cache 参数。
- GENERATE 配置预检、新 checkpoint 预检以及 artifact / spec / input hash 校验的时机与内容不变；`generation_committed`、Plan 读取、Prompt 编译、理解缓存、模型版本与参数、答案、额度、提交逻辑均未改。

**保持不变**：

- 显式 `request_ref` 的身份，以及 `resume` / `status` / `generate` 的关联身份；同作业冻结与一次提交保护不关闭。
- 登录 Shell 凭据恢复把回执中的新标识写回原 argv，显式标识不会再次随机分配，不重建作业、不丢问答。
- `generate` 的 `gen- + fingerprint({project, analysis_id, plan_hash})[:24]` 仍幂等，同关联不重复提交。
- 未知提交只能用原标识 `resume` 对账；不带标识的新 `run` 是独立的新生成请求，可能产生费用，不是旧 UNKNOWN 提交的续跑。

**文档回写**：`SKILL.md`（标识说明）、`references/runtime.md`（模式与作业标识；错误码表删除已失效的 `LEGACY_JOB_EXISTS`）。`docs/architecture/overview.md` 没有按输入复用的表述，未改。

**验收计划**（下方记录实际覆盖与未运行项；本轮不调用 Wan）：

1. 相同输入、不带 `request_ref` 连续两次 `analyze` 与 `run`，得到两个不同的 `edit-` 作业；第二次有本轮真实的意图与理解调用，不直接回放旧 DELIVERED / UNKNOWN 结果。
2. 停点作业用回执中的原 `request_ref` 和 `--choice` 恢复，不产生新标识；测试答案来源仍只依据当前原请求、证据、原问题与原选项，保留原问题与答案来源记录。
3. 同一分析 + 同一 Plan hash 两次 `generate` 命中同一关联作业，不重复提交；显式恢复不分配新标识；旧 UNKNOWN 作业只以原标识 `resume`。
4. 鞋盒、香水、锅三组正式 Prompt-only 实跑到 Prompt，不上传素材到 Wan、不提交 Wan3。

S1 遗留的语义问题（新原话组锅案例两项）不在本修订范围，不因本修订视为已解决。

**P2 回退与修复（第一版之后追加）**：主控复核 `fresh-request-code-review.json` 确认真实回退：删除 `_derive_run_ref` 后，不带标识的新 `run` 从 uuid 直接进入 IntentClassifier，`JobSpec` 的路径 / 字段校验推迟到意图与规划之后才执行。修复仅改 `_run_job` 未给标识的分支：`source` / `product` 均为字符串时，先以临时标识 `auto` 执行 `JobSpec.from_dict` 恢复原路径 / 字段校验，再分配 `edit-` + uuid4 新标识；临时标识不保存为真实 ID，不恢复 inputs fingerprint 或旧 legacy 搜索，不改 GENERATE 预检时机，不扩大到显式标识的旧提交作业，缺素材的意图入口不变。第一版（不含本修复）记录：同输入重复新标识 4/4、三组 Prompt 3/3；这不是本修复版的通过结论，修复版验证单独记录如下。

**最终验收**：41 个源码文件聚合指纹 `7684a614…6fc6d3`，运行前后与最终检查一致。修复版两次相同输入的无标识 `run --plan-only` 分配不同作业与素材任务，各有新的意图、理解请求，并分别停在真实待答；不带 choice 的 resume 保持原作业与原问题，没有新模型调用。正式鞋盒、香水、锅三组均到 Prompt，按真实请求 ID 计为意图 3、理解 6、测试角色 3 次；连同重复输入检查合计 16 次。无效源路径的实际 CLI 在模型调用和作业创建前返回 `NOT_FOUND`，作业与任务标识为空。独立窄复审确认输入预检回退已修复。

执行员的身份及理解计数检查因读取字段位置错误记为未完成；主控从实际 `planning-context.json` 与单次理解记录补核，保留原检查并在私有验证汇总追加主控结论。旧记录不删除，不继承旧用户答案。本轮未执行视频生成，也未动态重跑 generate 的收费提交路径；该关联与一次提交代码未修改。输入隔离修订完成不代表原 S1 的商品与动作语义遗留已解决。
