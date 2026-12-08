# 本地引擎调用

引擎入口为 `scripts/video_edit.py`，命令适配位于 `scripts/video_object_edit/engine/video_edit.py`。共享配置选路、解析与绑定核验位于 `engine/configuration.py`，Plan 持久化发布位于 `storage/job_store.py`。业务入口是 `scripts/video_pipeline.py`，由 `application/pipeline_controller.py` 编排六个阶段；子进程调用由 `adapters/engine_client.py` 的 TaskEngine / EngineCLI 封装，不绕过业务选择与授权。

## 环境与调用

使用工作根 `.video-edit/.venv/bin/python`（Python 3.12）、本包 pyproject/uv.lock 和 PATH 中的 FFmpeg/FFprobe。缺项停止，不自动安装、不复制其他项目的环境或凭据。

所有路径用真实绝对路径，参数以数组传给子进程，不把原话和素材路径拼进 Shell 命令。stdout 返回单个结构化 JSON；退出码或 status 成功都不是视觉验收。

生成配置只含 `schema_version`、`wan`、`audio` 与公开的非秘密引用/版本字段（`credential_ref`、`capability_version`）。API key 只通过配置声明的环境变量引用，不进聊天、源码、argv 或分享包。Wan 能力目录只有 `config/model-capabilities.json`。聊天另用项目 `.video-edit/llm.toml` 与作业 `llm-config.json`，配置冻结由业务入口负责；doctor、prepare、plan-check 与旧生成恢复不预检聊天凭据，详见 [百炼分析配置](runtime.md#百炼分析配置与只读恢复)。

## 命令

| 命令 | 参数 | 作用 |
|---|---|---|
| doctor | --project --mode offline\|generate [--config 或 --validated-config 或 --config-snapshot] | offline 不读取生成配置/密钥；generate 检查同一快照的凭据存在性及本地依赖；config-snapshot 供已冻结任务恢复使用 |
| prepare | --project --source --product --target --mode PLAN_ONLY\|GENERATE（必填，无默认值） | 先保存原件，再登记工作素材并复用 normalizer 严格校验后输出的 metadata；保留源真实 PTS 索引，只先登记完整参考图帧，不预抽源 PNG、不写生成配置快照，`plan.context.json` 写入同一 mode |
| config-check | [--project] [--config 或 --validated-config] [--task] | 仅校验配置来源、字段、端点/能力和凭据；流水线传已绑定 ValidatedConfig，任务锁内 create-only 写同一 `config.snapshot.json` 和 `generation-config.json`；合法时新的 ConfigReadiness 返回 `status=READY`、`reason_code=null`，不表示生成授权 |
| schema | Plan | 导出新 Plan schema（`video-edit/2.2`），合同类型含在定义中；旧 2.1 仅只读冻结兼容 |
| plan-check | --task --plan | 校验并冻结 Plan |
| freeze-request | --task | 冻结 request.json 与 request-binding.json，不读凭据、不探测、不上传、不联网；幂等，已提交时拒绝 |
| submit | --task | 校验冻结绑定、上传素材并至多提交一次生成 POST |
| wait | --task [--request-ref] [--batch-id] [--timeout] | 查询同一供应商任务并下载视频 |
| inspect | --task [--frames-only] [--asset] [--pts ...] [--sample-fps] | 追加实际登记帧 |
| status | --task | 读取已有事实 |
| resume | --task [--request-ref] [--batch-id] [--timeout] | 恢复同一供应商任务的等待下载 |
| resume | --task --provider-task-id --reconcile-evidence | 用明确证据对账未知提交，不自动再次生成 |

不提供导入生成视频、repair、verify、export 或任务脚本入口。doctor 的 offline 只是不要求生成凭据的自检模式。

doctor 不允许覆盖已选择配置。configure 仅首次初始化，日常可直接编辑同一 config.toml 的 model 及非秘密参数，新作业预检并冻结新选择；项目历史迁移报告不决定当前选择。已绑定作业只核验自身配置快照，不回读配置源。已提交任务不接受换账号、模型、素材、入口或配置，doctor 的 config-snapshot 校验原快照内部一致性与当前可信端点，不要求当前能力目录版本一致。

## 模式门槛

`plan.context.json` 的 `mode` 是唯一权威，CLI 参数和可改的 manifest 都不能升级它。文件或键缺失（升级前的旧任务）视为没有模式。

- `config-check --task`：任务模式必须是 GENERATE，否则 `MODE_NOT_GENERATE`（退出码 3）。快照已存在且相同视为成功，不同报 `CONFIG_SNAPSHOT_MISMATCH`（退出码 3），成功时返回 `artifacts.snapshot` 路径。
- `freeze-request` / `submit`：在锁内第一步检查模式，不是 GENERATE（含缺模式的旧任务）一律 `MODE_NOT_GENERATE`（退出码 3）。
- `wait` 与引擎 `resume`：任何写入前检查模式，`PLAN_ONLY` 报 `PLAN_ONLY_TASK`（退出码 3）；缺模式的旧任务照常允许恢复。
- `plan-check` 只看语义合同、源引用与 revision，不读生成配置快照。

## 素材与帧

prepare 接受自包含的主流视频与静态图片，先保存 `source_input` / `reference_input` 原件，再自动制作 `source` / `reference` 工作素材；原件不覆写。工作视频为实际 MP4/H.264，工作图片为不透明 JPEG/PNG，透明图白底展平、兼容 H.264 容器优先无损换封装。`input_provenance` 保留原件哈希、转换方式与视频时间来源。

normalizer 严格校验工作素材后输出 `metadata`，prepare 直接复用，不再次 probe。源工作视频在准备阶段按本地 source 域 16–60fps、1–45 秒及既有大小、尺寸、旋转、SAR、色彩要求检查，内部 MP4/H.264 与不透明 JPEG/PNG 域不取消；未知解码器、HDR、无法保留时序的 VFR、多主视频流、多帧图像停止，不自动安装依赖或默取首帧。生成前和提交实探均核对模型能力：Wan3 为1–15秒、16–60fps，HappyWan为2–45秒、24–60fps，超限报 `ASSET_INVALID`，不裁剪或强制变更fps。输出探测允许45秒，视频100MiB与图像20MiB资源限制保持。

FrameID 是工作素材 SHA256 加真实 PTS，静态参考图没有视频时间。源完整真实 PTS 索引仍在 metadata；prepare 只先登记完整参考图帧，不再每秒预抽源 PNG，也不写旧 `pending_frame_batches` / `initial_batch_limit`。源 PNG 由后续理解或 inspect 按需登记，理解仍全量解码统计 RGB 分组，不等于不看原视频。源素材字节与预览字节分别绑定，原生解码与预览缩放不是同一种证据。

编辑理解只输出语义合同，不写最终 Prompt。程序从合同确定性渲染编辑简述与中文 Prompt，再对照实际附图帧冻结成 Plan；`plan-check` 校验结构与引用一致性，不证明物体身份正确。

`prepare` 的 `plan.context.json.target_description` 沿用旧键名保存完整 `--target` 原话，不是 EditContract 中的已识别目标。`target_reason=QODER_PLAN_REQUIRED` 及 unresolved 中的“Qoder 必须阅读真实帧并编写 Plan”是保留的兼容提示，不表示当前依赖 qodercli，也不表示宿主手写 Plan；实际由编辑理解产出合同、程序编译 Plan。原上下文与持久化字段不重写。

## 冻结与提交

`freeze-request` 用 `contracts.validate_frozen_plan(plan)` 只读核验已冻结 Plan（不合法转 `PLAN_INVALID`），Prompt 逐字取 `plan['prompt']`，不重跑理解、不另编译、不改写。旧 `video-edit/2.1` 通过旧冻结 schema 只读兼容，不走普通 `validate('Plan', ...)` 按现行 2.2 合同重新编译；原件 / 工作素材绑定、参考图绑定与时长校验保持不变。

request-binding.json 绑定素材、Plan、配置与能力目录，键为 `assets`、`plan`、`config`、`capabilities_hash`、`request_hash`。配置快照保留 `capability_version` 与 `credential_ref`。逻辑请求使用本地资产引用，实际上传后的对象存储引用只在内存中替换。`adapters/wan.py` 保留冻结、永久提交意图及对账，实际上传策略/OSS、视频 POST、查询与下载由 `adapters/bailian_video.py` 承担，不使用聊天 SDK 或聊天重试。

`submit` 按同一冻结请求重新校验，不一致为 `REQUEST_CHANGED`；任务的 `generation-config.json` 必须匹配同一快照。配置预检仅校验来源、字段、端点/能力和凭据，合法时新的 `ConfigReadiness` 返回 `status=READY`、`reason_code=null`。用户已取消 27 元预算限制，冻结、上传和提交不以任何金额、预算授权或执行证据为门槛，不新增费用审批或计费限制。

`READY` 仅表示本地配置已校验，不构成收费生成授权；业务入口仍须现有显式生成指令和现有 policy。旧绑定中的 readiness 仅是历史诊断，不决定当前是否可生成；当前对同一有效快照重新评估，旧记录不改写。旧不可变迁移报告的 `budget` 仅是已取消字段的历史来源，不作为活动限制；新的正式 `config.toml` 不含 `budget`。冻结一致性、日志留痕和提交保护保持不变。

生成 POST 前持久化 `generation-intent.json` / `submission.json`；已有永久意图不允许重复生成；结果或持久化不确定为 `SUBMISSION_UNKNOWN`，保留事实并对账。上传失败不构成重发生成的授权。

冻结后 request.json 已存在，因此引擎级 `resume` 在没有供应商任务标识时保守报 `SUBMISSION_UNKNOWN`；流水线用 `wait` 恢复，不受影响。

## 凭据环境

`MISSING_API_KEY` 表示当前进程未取得配置的 `api_key_env` 变量，带 `details.submit_stage=preflight`，发生在客户端创建、上传与核心提交意图之前。每个真正生成或等待下载的独立流水线进程（含 resume）先执行 doctor，必要时用已验证的登录交互 Shell 启动同一私有解释器，并在当前实例沿用该环境。不解析启动文件提取 Key，不打印或复制变量，不改全局配置。展示问题与取消不执行 doctor。

只有核心预检标记、引擎正常退出证据、无核心意图与回执、绑定完整同时成立，流水线才按确定未提交处理；只看错误名或缺文件不能授权再次尝试。

## 输出与音频

等待成功只登记下载视频。流水线按公开 `[audio] use_wan_audio` 交付：true 使用供应商音频；false 复制源音轨且视频不重编码，再比较音视频数据包。HappyWan可能较源短约0.2秒；仍以一帧为时长容差，超出停止，不截尾或使用 shortest 绕过全包一致性检查。

`completed` / `DELIVERED` 只表示技术交付，视觉状态仍 `NOT_REVIEWED`、验收仍 `PENDING`。不能由合法数据结构、帧数或哈希推断实际编辑质量。

业务状态与错误码见 runtime.md，模型节点输入输出见 agent-prompts.md。私有任务证据与运行数据不要放进分发包。