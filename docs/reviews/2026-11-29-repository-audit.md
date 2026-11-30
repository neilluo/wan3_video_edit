# Git 历史、架构演变与接手成本审计

日期：2026-11-29。基线：`92d44b7`。范围：video-object-edit-v2 仓库；两路独立 qodercli 分别调查历史与认知成本，主控复核 Git / PR、快照数量、源码规模和关键调用顺序。
本轮采用用户确认的“分层整理，保持源码运行”：目录 / 导入 / 正式脚本入口整理与规范落盘，不改变业务、生成、恢复或历史记录行为。

## 1. Git 历史的真实边界

- `git log --all`、refs 与 reflog 只有一个初始化提交 `92d44b7`，不是完整的功能演进记录。主干、原文档分支与本轮工作分支的起点相同。
- 通过 GitHub API 查询现有 PR 列表，结果为空。没有关键 PR、review 讨论或合并记录可供分析，不能编造“某次 PR 的设计动机”。
- Git 之前的变化由外部 `stage-oo-20261129` 源码快照与当时 contract / FINAL 等任务记录补充。快照字节可证明某段代码出现或消失；任务记录能说明当时意图，但不是 Git / PR 证据。
- 快照名称和 mtime 只表明保存的版本 / 采集时间，不证明设计决定的发生时间。不能由现有单提交恢复所有早期分支、争论或事故因果。
- 本轮不把外部私有报告、客户 Prompt、素材、任务日志或备份复制进仓库。

## 2. 可以核实的演变

| 版本证据 | 已核实变化 | 结论 |
|---|---|---|
| baseline | 11 个 Python 文件，video_pipeline 1781 行，含 `_Runner` | 原业务、状态与恢复集中在大 Runner |
| review-snapshot | 22 个 Python 文件，video_pipeline 697 行，无 `_Runner`，无 confirmed_plan | 六个具体阶段和支撑组件已拆出；不是完整来源快照版本 |
| final-review-snapshot | 23 个 Python 文件，video_pipeline 794 行，出现 confirmed_plan | 生成来源从分析活目录改为生成侧不可变快照 |
| 初始化提交基线 | 23 个 Python 文件，约 1 万物理行；generation_stage 不再含 wan.example.toml 回退 | 配置修复继续增大 CLI / 引擎模块，但移除了空模板默认生成路径 |

主控实际复数为 11 → 22 → 23；历史 worker 将中间快照报为 23，未采用该数字。快照 final 的 generation_stage 存在示例模板回退，初始化基线中已消失，这一删除有真实源码差异支持。
预算门禁取消有当前源码与历史 Spec 的明确说明；当前代码没有 require_generation_ready / BUDGET_ENFORCEMENT_REQUIRED 等活动阻断路径。现有 Git 不足以还原每次预算逻辑引入或删除的具体时点。

## 3. 有意设计、事故适配与失效包袱

| 设计 | 分类与依据 | 是否移除 |
|---|---|---|
| 六阶段、三个累计分析停点 | 用户要求各流程独立观察与恢复；`contract.txt` 的阶段目标、现有 stages / controller 均对应 | 保留；Prompt 阶段很小是纯编译职责，不是为了凑类应删除的空壳 |
| 确定性中文 Prompt 编译 | 合同负责语义，程序负责渲染；[prompt_stage](../../scripts/video_object_edit/stages/prompt_stage.py) 调用合同编译器 | 保留，不增加第三个理解模型 |
| 生成侧 ConfirmedPlan | 解决恢复依赖原分析目录的问题；[confirmed_plan](../../scripts/video_object_edit/application/confirmed_plan.py) 核验原 Plan / 素材再保存自己的快照 | 安全不变量，不能为减少文件而删除 |
| 持久提交意图、UNKNOWN 原标识对账 | [generation_stage](../../scripts/video_object_edit/stages/generation_stage.py) 与 [Wan](../../scripts/video_object_edit/adapters/wan.py) 的提交保护 | 保留，不把外层错误或缺文件当重发依据 |
| 统一配置选择、显式迁移、预检早于绑定 | [历史 Spec](../specs/2026-11-29-config-and-understanding.md) 记录空模板被绑定的事故；引擎与新入口消费同一有效快照 | 保留；不恢复静默示例回退 |
| repair-config 的一次追加修订 | 针对已绑定错误配置、确认未冻结 / 未提交的事故作业 | 有期限的事故适配；尚未证明所有相关旧作业已处理，不能立即删除 |
| 旧作业只读恢复、BLOCKED / budget hash 反序列化 | 为保留冻结记录与已有提交的恢复读取 | 不是活动预算功能；保留读取兼容，不重写旧记录或重新准入 |
| 登录 shell 恢复引擎凭据环境 | 独立恢复进程的环境不保证含配置声明的变量；EngineCLI 有明确恢复分支 | 当前仍有实际用途，不按“兜底很多”盲删 |
| `skills/video-edit/scripts/` 的双重 Skill 外壳 | 仓库根本身已有唯一 SKILL；中间目录无独立技能内容 | 迁到根 scripts 并按职责分组；不保留旧路径 shim |
| “双视觉角色”、图中的“授权 / 预算” | 与一个纯文本意图节点、一个视觉理解节点及预算已取消的现状不符 | 删除现行失效表述；事故历史仍保留 |

`wan.example.toml` 仍被 configure 读取作为字段默认值 / 初始化示例，不是死配置。PromptJournal 负责业务事件，prompt_log 负责安全追加，不是重复日志应任选一个删除。

## 4. 接手认知成本

### 规模与复杂重心

初始化提交的 23 个 Python 文件按 `str.splitlines()` 计为 9968 物理行；该口径包含空行与注释，不是有效代码行。六阶段合计约 1218 行，业务模块仅占约 12%。
最大文件是 video_edit 1339 行、video_pipeline 1046 行、wan 973 行；三者合计 3358 行。首次接手若直接从大 CLI / 引擎读起，会先接触配置、冻结、恢复和事故适配，而不是业务意图。
本轮没有真人接手计时实验，不伪称“需要几天”或“认知成本降低多少百分比”。

### 主要障碍与最小简化

| 障碍 | 真实位置 / 原因 | 最小方案与本轮裁决 |
|---|---|---|
| 一个源码目录混放所有职责 | 原 23 模块平铺在三层旧外壳内，配置 / 文档又有不同归属规则 | 按 application、stages、storage、adapters、media、engine、observability 分组；根与目录 AGENTS 导航，不再凭习惯落文件 |
| 三个入口的失败 / finally 收尾重复 | application.video_pipeline 的 `_run_job`、`_run_analysis`、`_run_generate`；读者须逐段比较 UNKNOWN / 日志语义 | 后续可先抽纯失败结果构造，保持控制流；本轮不改收费 / 恢复收尾 |
| 同物多名、同名多义 | product 对应 manifest.reference；CLI target 是原话，合同 target_description 是识别对象 | 源码规范与架构表给出术语映射；本轮不改 CLI、JSON 键或 hash 输入 |
| 状态事实分散 | checkpoint.phase、任务 state、供应商 status 与可变 JobStore.state 同时存在 | 写清每种判断的权威来源；不虚构一个统一状态替代多种事实 |
| 跨层私有调用与循环依赖 | generation_stage 延迟调用 application.video_pipeline._load_generation_config；CLI / 阶段 / Wan 调用引擎配置函数 | 目录分组后仍登记为债务；后续将配置绑定放到明确的配置职责模块，不只改私有函数名字或添加 __all__ |
| JobStore.read / write 不对称 | read 要完整相对路径，write 自动加 `v2/`；PromptJournal 调用必须知道前缀差异 | 显式记录该事实；修正须连同调用与已持久化定位单独验证，本轮保留 |
| 同名 `_fail` / `_read` 和路径 / JSON 原语多份 | 有些逐字相同，有些签名、安全边界不同 | 不机械合并；同名同义可按后续实际修改收敛，不为几行重复创建通用工具层 |
| 历史设计与当前行为混写 | 原根 spec.md 同时含配置已实施状态、理解修复方案和事故调查；原图还有已取消约束 | Spec 原字节归档，当前架构 / 运行手册 / 审计分开；新接手者不必先读全部事故上下文 |

## 5. 清理裁决

### 可以直接做的低风险整理

- 更新失效产品描述、移除当前图里的预算门禁表述；修正图中 run 预检与生成冻结的先后层次。
- 移走根部图与含混的 spec.md；Spec 原文 SHA256 前后均为 `4d9721ee2d37db66b5c0bf19236edc298ef0d5cb32fd31357f3b9fd9c440d2c6`，只变位置。
- 迁移旧目录外壳、同步包导入与资源定位，保留全部业务实现；旧路径不做兼容 re-export。
- 四个未使用的导入绑定：generation_stage 的 non_secret / validate，video_pipeline 的 validate / _StopForUser。主控 AST 复核无 Name.Load，同来源模块仍被其他导入加载；本轮已移除这些绑定，未删除业务函数或协议字段。

### 只列候选，不按静态零引用直接删

- `_UNTIL_STAGES`、AnalysisSpec.to_job_dict、TaskEngine.last_outcome：包内无明确消费者，但接口 / 导出边界未声明，需以真实调用范围确认后再删除。
- 旧模式恢复、配置迁移和一次配置修订：退出条件应是相关旧记录均已安全处理并确认不再承担恢复职责，不是“现在代码很长”。
- 不同安全边界的路径、严格 JSON 与 hash 实现：先逐项核实调用语义，不能把结构重复当行为等价。
- 外部原型、测试缓存与备份：不在本仓库范围，仓库内零引用不能证明其他工具不用；本轮不删除、不移动、不套用本仓库测试约定。

### 未实施缺口

历史 Spec 已记录视觉输出契约 / 重复确认问题，但顶部状态明确本轮历史修复仅覆盖配置。现有引擎与视觉 Popen 未显式隔离 stdin，历史事故记录不足以证明所有视觉异常已解决；本轮目录整理不夹带调用行为修复。
保持 source-only 是当前分发约束，不等于它永远优于安装包；若未来交付可安装 CLI，必须单独迁移打包和环境，而非只把目录改名为 src。

## 6. 规范与后续顺序

根 [AGENTS](../../AGENTS.md) 只保留身份、命令、目录与关键约束；源码、运行参考、配置、工程文档各有局部 AGENTS。按任务加载，不新增并行知识树或自动测试 / CI。

后续顺序：先配置绑定边界解环，再纯失败结果收敛，再明确 JobStore 的读写 API；术语字段改名与旧作业兼容退役最后单独迁移。任何一步都不能破坏原 Prompt、答案、配置与一次提交事实。
源码 / CLI 检查不构成收费生成、未知提交恢复或成片视觉验收；这些业务范围本轮均不执行。

## 7. 本轮工程检查证据

- 全部 23 个迁移模块逐一与初始化提交比较：仅转换包限定导入、引擎动态模块字符串、EngineCLI 正式入口路径及上述四个未用绑定，`UNEXPECTED_AST_DIFFERENCES=[]`。两处非必要导入重排已按原顺序恢复，未放宽比较范围。
- 31 个包文件（23 个实现 + 8 个空包初始化文件）全部源码编译 / 导入成功；另外两个正式入口通过实际调用检查。
- 从仓库外 `/tmp` 执行两个入口及各子命令，20 项 `--help` 均成功。引擎 help 保持原有单条 JSON、`ok=true`、`HELP_REQUESTED` 与退出码 0。
- 引擎 PLUGIN、Wan CONFIG_DIR 与 EngineCLI.cli 的实际路径均指向新的正确入口 / 发布资源；两个发布资源存在，配置模板、能力目录、uv.lock 与 .gitignore 相对初始化提交逐字节未变。
- 历史 Spec 与原提交逐字节一致；现行文档的本地链接检查无缺失，五份 AGENTS 各为 53 / 58 / 28 / 13 / 12 行。
- 迁移实现指纹为 `c45a668dfd621ddd905fde7e37d48104e5e8aa832327b5dbb659e29d1afdf096`：旧模块名排序，以新仓库相对路径、NUL、文件字节、NUL 逐项拼接后 SHA256，不含空初始化和新入口。
- 文档与源码独立终审均未发现本轮引入的有影响缺陷；终审后主控再核实现指纹无漂移，并重新完成 33 文件编译、31 包文件导入与 20 项 CLI help。独立审查另核 166 个静态绑定、36 个动态目标及引擎缺少第三方依赖时的 help；不将这些工程检查称为业务验收。
- 本轮未运行自动化测试或任何真实模型 / 上传 / Wan 生成，未提交或推送。

## 8. 最终交接

- 分支：`refactor/repository-organization`；HEAD：`92d44b751c2a1482ed1133fb1653896fcc99a08f`。master 仍指向相同初始化提交，没有新提交。
- 本轮全部变更留在未提交工作树：原源码 / 图 / Spec 的删除标记对应新位置的未跟踪文件；不是删除业务实现。新 scripts、docs 及局部 AGENTS 尚未纳入提交。
- 三路 qodercli 和两路独立审查均已结束；没有剩余 worker 或并发写入，本轮没有待修阻断项，主控停止修改，可接手当前工作树。
- 接手基线必须包含当前未提交变更与上述源码指纹；裸 HEAD 或从 HEAD 建出的干净 worktree 不含本轮迁移。不要用 reset / restore / clean 抹掉当前结果。
- 后续已登记债务：配置绑定逆向依赖、大入口重复收尾、JobStore 读写前缀、术语映射；历史理解 / 输出协议和 stdin 隔离问题仍未在本轮修复。
- 真实鞋盒全流程、旧作业恢复与成片视觉效果不在本轮验收内；后续监督会话的自测 / 深度简化由其按自身已获授权范围执行，本会话不发起生成或下一轮重构。

## 9. 2026-11-30 后续简化与自测边界

日期：2026-11-30；分支 `refactor/simplify-runtime-20261130`；基线为该分支的未提交迁移树，非裸 HEAD。证据限度：Git 仍只有初始化提交 `92d44b7`，PR 列表为空；上文 11 → 22 → 23 文件数是源码快照事实，不是可还原的 Git 因果。

### 实际简化范围

- 删除六项主控核查通过的历史残留：`_LEGACY_RESTORE_MESSAGE` 重复常数、controller 的 `contracts.validate` 未用绑定、`_UNTIL_STAGES`、`AnalysisSpec.to_job_dict`、`TaskEngine.last_outcome` 代理属性、引擎旧 `load_config` 入口；`--until` choices 与校验改为共用 `_UNTIL_ORDER`。
- 消除 `generation_stage → application.video_pipeline` 回边：冻结配置与修订读取（含失败日志证据）归 `storage/job_store` 模块级函数与 `JobStore.generation_config_binding`，生成阶段不再导入 CLI，懒读取时机不变。
- JobStore 写入根显式化：`write(name)` → 任务目录 `v2/name`、`write_job(name)` → 作业目录 `job.root/name`；删除旧 `read`、JobStore.request_ref 与 PipelineController.job 冗余接口，不留布尔参数或兼容 shim，持久化路径、JSON 键与 hash 输入未变，旧记录不可迁移。
- `Wan.verify_frozen_request` 为只读核验函数，阶段与 submit 路径同序核验；不同安全时点的校验保持独立。
- 纯失败结果 `_failure_result` 与 Prompt 留痕 `log_prompt` 各收敛为单一实现；logger 映射、close、None 兜底与 finally 仍在各入口原处。
- 保留的必要面：冻结绑定与旧作业恢复读取、登录 shell 凭据环境、预算取消后的旧兼容字段读取、repair-config 一次修订。

### 自测非敏感结论

- 最后独立实跑与主控复验均按原标识恢复三个生成作业，仍为 DELIVERED；48 个冻结产物哈希与绑定一致，原 Wan Prompt 逐字不变，未产生新提交。
- 原锅任务一次真实提交至 DELIVERED，技术链路 13.7 秒走完；视觉抽查发现耳柄拉伸与转场叠影，未达验收标准。
- 香水旧成片未达标；新分析存在真实的待选候选，未代选。
- 实际计费金额未查询，本节不写费用数字。
- 源码编译 / 导入 / CLI 检查仅证明工程装配，不等于视觉通过；本阶段未运行自动化测试，未提交、未推送。
- 同一 `str.splitlines()` 口径下，简化前后均为 33 个 Python 文件、45 个类；10 个源码文件有修改，总行数由 10024 降至 9957，净减 67 行，函数定义净减 3 个。未新增模块或通用框架。
- GLM-5.4 独立代码审查未发现阻断问题；唯一低危项为存储层调用引擎配置校验的依赖登记遗漏，已补入源码规范与架构概览。审查模型身份已从实际 init 记录核实。
- 最后独立验证与主控复验完成 33 文件编译、31 包文件导入；主控另从 `/tmp` 执行两入口及全部子命令的 23 项 help，退出码均为 0。主控在验证前后按排序的 scripts 相对路径、NUL、原字节、NUL 计算 SHA256，源码指纹均为 `79be640743b67c782b3c311c35badfc9de0c20c188e32da42b7245f0780efc01`。
- 一次无素材意图分析停在 INTENT_ACCEPTED，未建立媒体任务；一次锅分析停在 PLANNED / PLAN_ONLY，作业文件与任务 v2 文件位置正确，没有重复 v2 层级，未上传、未提交。
- 最终事实验证结论为 PARTIAL：工程与上述指定分析 / 恢复范围已验证，视觉验收仍未通过；音频未听，计费未知，配置修订、已关闭前置失败与 SUBMISSION_UNKNOWN 失败分支未在本次真实触发，不能称这些恢复场景已验收。
- 本轮巡检已在复核收口后禁用。素材原话、任务标识、签名 URL 与运行日志等证据仅保存在外部工作根，未复制进仓库。

## Sources

- [OpenAI Harness Engineering](https://openai.com/index/harness-engineering/)：AGENTS 是小地图、结构化文档是事实来源；采用其渐进式披露思想，不复制它的测试 / CI 模板。
- [AGENTS.md GitHub 项目](https://github.com/agentsmd/agents.md)：开放的项目级 Agent 指引格式，不把某个 issue 的提案当现行强制标准。
- [Python Packaging：src 与 flat layout](https://packaging.python.org/en/latest/discussions/src-layout-vs-flat-layout/)：src 方案通常增加安装步骤；本轮保持现有源码运行交付形态。
