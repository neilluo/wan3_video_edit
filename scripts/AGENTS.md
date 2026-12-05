# Python 源码组织规范

先读 `../AGENTS.md`。本目录保持源码运行，不修改 `tool.uv.package = false`，不注入 sys.path、不增加旧模块名兼容层。

## 固定职责

`video_pipeline.py`、`video_edit.py` 是两个生产 Python CLI 入口；真正实现放在 `video_object_edit/`，入口不重导出内部 API。`video_pipeline.sh` 是薄统一路由，只解析真实 Skill 根、工作根与锁定解释器，直接执行 `video_pipeline.py` 的 `run/analyze/resume/generate/status/prompt-tests`，不实现业务阶段。开发专属 `video_poc.py` 提供两臂 Prompt-only 对照、独立 worker 与 Plugin 装配；开发实现隔离在相邻的 `video_object_edit_poc/` 包，分别由 `prompt_contrast.py` 和 `plugin_package.py` 负责，不放入生产 `video_object_edit/`，不进入生产统一路由，不拥有 Wan 出口。开发包可以复用生产接口，生产代码不得反向导入开发包；局部约束见 [video_object_edit_poc/AGENTS.md](video_object_edit_poc/AGENTS.md)。

| 位置 | 职责与现有模块 |
|---|---|
| `video_object_edit/contracts.py` | 合同、Plan、错误类型与纯粹的语义校验 / Prompt 渲染 |
| `video_object_edit/application/` | `video_pipeline` 入口装配与作业生命周期；`pipeline_controller` 固定顺序；`pipeline_state` 作业参数；`confirmed_plan` 已确认来源快照 |
| `video_object_edit/stages/` | 六个具体业务阶段，各自只处理其输入、输出与停止条件 |
| `video_object_edit/storage/` | `state` 文件原语；`job_store` 作业上下文、Plan 发布、产物绑定与冻结配置 / 修订读取；`decision_session` 冻结问题、答案与重放 |
| `video_object_edit/adapters/` | `model_client` 单次调用与只读预检契约；`model_identity` 新旧冻结身份纯校验；`bailian` 聊天通信、DashScope 配置规则与预检；`pipeline_vision` 证据与附图准备；`bailian_video` 视频 HTTP/OSS；`wan` 冻结、一次提交与对账；`engine_client` 引擎子进程 |
| `video_object_edit/media/` | `media` 媒体探测 / 音视频处理；`pipeline_evidence` 真实帧、证据图与附图选择 |
| `video_object_edit/engine/` | `video_edit` 底层 CLI 命令；`configuration` 统一配置；`runtime` 延迟模块加载、错误与绝对路径边界 |
| `video_object_edit/observability/` | `pipeline_log` 事件与耗时；`prompt_log` 安全文本追加；`prompt_journal` 业务事件留痕 |

不得把新代码塞进与职责不符的模块，也不为行数或对称性建空层；确有新的职责时先说明所有者与依赖。
模块名保持业务含义；不再使用 `skills/video-edit/scripts/` 或新建 `utils/common/core` 收纳杂项。

## 新功能与修改落点

- 先按 [开发流程](../docs/AGENTS.md#完整开发流程)明确需求与 Spec；按上表定位功能所有者，优先修改现有职责模块。
- 跨模块功能分别落入对应模块；在实施计划中写清生产者、消费者、输入输出与依赖，不能把整个功能塞进 CLI 或共享存储上下文。
- 新增模块前说明现有模块为何不能承担、边界与依赖方向；不为功能名称、文件大小或对称性另建一层。
- 涉及 CLI、JSON 字段、hash 输入、路径或冻结 / 恢复语义的变更，先在 Spec 中明确影响和处理方式，不借命名整理静默迁移。
- 修改完成按 Spec 或已明确的小范围要求逐项复核、验收并同步受影响的现行说明；Spec 的状态与关闭规则只维护在文档规范中。

## 依赖与实现

- 包内使用包限定导入，如 `from video_object_edit.storage import state`；函数内延迟导入也必须限定到真实实现模块。
- `contracts` 不依赖编排、阶段、网络与存储。Prompt 阶段保持确定性，不增加模型调用或文件副作用。
- 编排负责顺序、停点与产物交接；阶段和测试角色负责业务指令；聊天/视频通信与运行时凭据使用留在 `bailian` / `bailian_video`，`wan` 保留冻结、一次提交与对账，媒体事实留在媒体模块。
- 冻结配置与修订读取归 `storage/job_store`；共享安全读取、源哈希与 create-only 冻结归 `engine/configuration`，DashScope 专属规则归 `adapters/bailian`；Plan 发布归存储；阶段、作业与适配器不借用 `engine/video_edit` 的命令实现。配置与 Wan 的具体能力 / 绑定核验保持函数内加载；不同安全时点不因去重而合并，不宣称供应商已可替换。
- 不为了去重把不同安全边界的路径 / JSON / 错误处理合并；先核实签名、默认值与调用时机，再决定是否提取。
- 保持引擎 doctor 的延迟依赖加载；依赖缺失应能诊断，不把所有第三方库提前导入引擎入口。
- EngineCLI 固定调用 `scripts/video_edit.py`，沿用同一解释器与现有登录 shell 机制，不拼接用户文本为 shell 命令。
- 资源位置以真实源码路径为依据；移动后必须核实引擎 PLUGIN 与 Wan CONFIG_DIR 都指向仓库 config，不靠深度猜测。

## 命名与持久化

- `target` CLI 参数是完整原话；编辑合同的 `target_description` 是已识别的可见对象，两者不能互换。
- `product` CLI 参数与 `product_hash` 表示参考图；manifest / Wan 对应 `reference`，不要误当成另一素材。
- checkpoint 的 phase 是流水线进度；任务状态与供应商 status 是独立事实，不用可修改的显示状态推断可否再提交。
- 新局部变量采用业务名称；既有 CLI 参数、JSON 键、hash 输入和缓存身份不得随命名整理静默变更。
- JobStore 写入根显式：`write(name)` 写任务目录 `v2/name`，`write_job(name)` 写作业目录 `job.root/name`；无旧布尔参数或 `read` 兼容 shim。已持久化路径、JSON 键与 hash 输入不可随接口整理静默迁移，修正须单独验证。
- 确认来源、问题 / 答案、Plan、配置与提交记录保持不可变；旧兼容字段不是活动授权或金额限制。
- 新代码默认不加注释；只解释无法从名称推断的边界差异，不用注释代替明确接口。

## 本地检查

不添加通用单元、集成、回归测试目录或 CI 流水线。用户明确要求的三组 Prompt-only 真实业务测试集为例外，由正式 CLI 调用已有 analyze 流程；素材来自参数或外部清单，不随 Skill 发布私人路径或客户素材，不检查生成配置/凭据、不上传到 Wan、不提交 Wan3。
允许通过锁定解释器做源码编译、导入、CLI help 与非收费诊断（含 `precheck-model` 只读预检）；分支完成后必须实跑三组 Prompt-only 集合。外部清单使用 `prompt-tests/3`，每例只接受 `id/source/product/target`，不含旧确认摘要或商品答案预设。百炼测试角色与意图、理解共享作业冻结配置，当前模型为 `qwen4-max`，以 `source=TEST_RESPONDER`，仅依据当前原请求、证据、原问题与原选项推荐；唯一显式推荐优先，无标记时形成本轮唯一推荐，不按编号、商品类别、旧答案或隐藏期望选择。无法唯一推荐保留待答，不自动取消；实际推荐取消可走原取消流程。沿同一作业恢复，记录推荐来源；只有所选原选项进入理解，测试 reason 仅供报告。技术 retry/cancel 仅作原额度内的技术恢复，不反复问真人；生产新歧义仍需客户确认。交付报告新问题与旧逻辑取舍，完整协议见 [开发流程](../docs/AGENTS.md#分支结束的-prompt-only-测试集)。技术到 Prompt 不等于语义通过，Prompt 通过也不等于成片验收。

```bash
(cd "$V2/scripts" && "$PY" -B -c 'from pathlib import Path; import importlib; files = sorted(Path("video_object_edit").rglob("*.py")); [(compile(p.read_text(), str(p), "exec"), importlib.import_module(".".join(p.with_suffix("").parts[:-1] if p.name == "__init__.py" else p.with_suffix("").parts))) for p in files]; print("SOURCE_COMPILE_IMPORT_OK", len(files))')
"$PY" -B "$V2/scripts/video_pipeline.py" analyze --help
"$PY" -B "$V2/scripts/video_pipeline.py" precheck-model --help
"$PY" -B "$V2/scripts/video_pipeline.py" resume --help
"$PY" -B "$V2/scripts/video_pipeline.py" generate --help
"$PY" -B "$V2/scripts/video_edit.py" config-check --help
```

目录迁移还需核对旧模块与新模块的函数 / 类内容、动态导入、两个入口和资源目录；不只看文件数或退出码。
运行素材分析或生成前另看 SKILL 的阶段与授权边界；本地检查不得悄悄执行模型、上传或 Wan 生成。
