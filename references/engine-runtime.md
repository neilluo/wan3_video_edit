# 本地引擎调用

引擎入口为 `scripts/video_edit.py`，命令适配位于 `scripts/video_object_edit/engine/video_edit.py`。共享配置选路、解析与绑定核验位于 `engine/configuration.py`，Plan 持久化发布位于 `storage/job_store.py`。业务入口是 `scripts/video_pipeline.py`，由 `application/pipeline_controller.py` 编排六个阶段；子进程调用由 `adapters/engine_client.py` 的 TaskEngine / EngineCLI 封装，不绕过业务选择与授权。

## 环境与调用

使用工作根 `.video-edit/.venv/bin/python`（Python 3.12）、本包 pyproject/uv.lock 和 PATH 中的 FFmpeg/FFprobe。缺项停止，不自动安装、不复制其他项目的环境或凭据。

所有路径用真实绝对路径，参数以数组传给子进程，不把原话和素材路径拼进 Shell 命令。stdout 返回单个结构化 JSON；退出码或 status 成功都不是视觉验收。

生成配置只含 `schema_version`、`wan`、`audio` 与公开的非秘密引用/版本字段（`credential_ref`、`capability_version`）。API key 只通过配置声明的环境变量引用，不进聊天、源码、argv 或分享包。能力目录只有 `config/model-capabilities.json`。

## 命令

| 命令 | 参数 | 作用 |
|---|---|---|
| doctor | --project --mode offline\|generate [--config 或 --validated-config 或 --config-snapshot] | offline 不读取生成配置/密钥；generate 检查同一快照的凭据存在性及本地依赖；config-snapshot 供已冻结任务恢复使用 |
| prepare | --project --source --product --target --mode PLAN_ONLY\|GENERATE（必填，无默认值） | 登记源视频、参考图、元数据与真实帧，抽源帧与参考图帧；两类素材都用离线探测，不写生成配置快照，`plan.context.json` 写入同一 mode |
| config-check | [--project] [--config 或 --validated-config] [--task] | 仅校验配置来源、字段、端点/能力和凭据；流水线传已绑定 ValidatedConfig，任务锁内 create-only 写同一 `config.snapshot.json` 和 `generation-config.json`；合法时新的 ConfigReadiness 返回 `status=READY`、`reason_code=null`，不表示生成授权 |
| schema | Plan | 导出 Plan schema（`video-edit/2.1`），合同类型含在定义中 |
| plan-check | --task --plan | 校验并冻结 Plan |
| freeze-request | --task | 冻结 request.json 与 request-binding.json，不读凭据、不探测、不上传、不联网；幂等，已提交时拒绝 |
| submit | --task | 校验冻结绑定、上传素材并至多提交一次生成 POST |
| wait | --task [--request-ref] [--batch-id] [--timeout] | 查询同一供应商任务并下载视频 |
| inspect | --task [--frames-only] [--asset] [--pts ...] [--sample-fps] | 追加实际登记帧 |
| status | --task | 读取已有事实 |
| resume | --task [--request-ref] [--batch-id] [--timeout] | 恢复同一供应商任务的等待下载 |
| resume | --task --provider-task-id --reconcile-evidence | 用明确证据对账未知提交，不自动再次生成 |

不提供导入生成视频、repair、verify、export 或任务脚本入口。doctor 的 offline 只是不要求生成凭据的自检模式。

doctor 不允许覆盖已选择配置；改变非秘密参数须准备明确配置文件并用 configure 初始化。已提交任务不接受换账号、模型、素材、入口或配置。

## 模式门槛

`plan.context.json` 的 `mode` 是唯一权威，CLI 参数和可改的 manifest 都不能升级它。文件或键缺失（升级前的旧任务）视为没有模式。

- `config-check --task`：任务模式必须是 GENERATE，否则 `MODE_NOT_GENERATE`（退出码 3）。快照已存在且相同视为成功，不同报 `CONFIG_SNAPSHOT_MISMATCH`（退出码 3），成功时返回 `artifacts.snapshot` 路径。
- `freeze-request` / `submit`：在锁内第一步检查模式，不是 GENERATE（含缺模式的旧任务）一律 `MODE_NOT_GENERATE`（退出码 3）。
- `wait` 与引擎 `resume`：任何写入前检查模式，`PLAN_ONLY` 报 `PLAN_ONLY_TASK`（退出码 3）；缺模式的旧任务照常允许恢复。
- `plan-check` 只看语义合同、源引用与 revision，不读生成配置快照。

## 素材与帧

source 是受支持的实际 MP4/H.264，参考图是实际不透明 JPEG/PNG。登记用离线探测：16–60fps、时长 1–30 秒；路径、大小、尺寸、旋转、SAR 与色彩限制由 media.probe 检查，不自动归一化原片。生成阶段另有更严的输入时长限制（1 秒至 15 秒与能力目录上限的较小值），超限在冻结请求时报 `ASSET_INVALID`。

FrameID 是素材 SHA256 加真实 PTS，静态参考图没有视频时间。源素材字节与预览字节分别绑定，原生解码与预览缩放不是同一种证据。

编辑理解只输出语义合同，不写最终 Prompt。程序从合同确定性渲染编辑简述与中文 Prompt，再对照实际附图帧冻结成 Plan；`plan-check` 校验结构与引用一致性，不证明物体身份正确。

## 冻结与提交

`freeze-request` 用 `contracts.validate('Plan', plan)` 校验计划（不合法转 `PLAN_INVALID`），Prompt 逐字取 `plan['prompt']`，不另编译、不改写。参考图绑定与时长校验保持不变。

request-binding.json 绑定素材、Plan、配置与能力目录，键为 `assets`、`plan`、`config`、`capabilities_hash`、`request_hash`。配置快照保留 `capability_version` 与 `credential_ref`。逻辑请求使用本地资产引用，实际上传后的对象存储引用只在内存中替换。

`submit` 按同一冻结请求重新校验，不一致为 `REQUEST_CHANGED`；任务的 `generation-config.json` 必须匹配同一快照。配置预检仅校验来源、字段、端点/能力和凭据，合法时新的 `ConfigReadiness` 返回 `status=READY`、`reason_code=null`。用户已取消 27 元预算限制，冻结、上传和提交不以任何金额、预算授权或执行证据为门槛，不新增费用审批或计费限制。

`READY` 仅表示本地配置已校验，不构成收费生成授权；业务入口仍须现有显式生成指令和现有 policy。旧绑定中的 readiness 仅是历史诊断，不决定当前是否可生成；当前对同一有效快照重新评估，旧记录不改写。旧不可变迁移报告的 `budget` 仅是已取消字段的历史来源，不作为活动限制；新的正式 `config.toml` 不含 `budget`。冻结一致性、日志留痕和提交保护保持不变。

生成 POST 前持久化 `generation-intent.json` / `submission.json`；已有永久意图不允许重复生成；结果或持久化不确定为 `SUBMISSION_UNKNOWN`，保留事实并对账。上传失败不构成重发生成的授权。

冻结后 request.json 已存在，因此引擎级 `resume` 在没有供应商任务标识时保守报 `SUBMISSION_UNKNOWN`；流水线用 `wait` 恢复，不受影响。

## 凭据环境

`MISSING_API_KEY` 表示当前进程未取得配置的 `api_key_env` 变量，带 `details.submit_stage=preflight`，发生在客户端创建、上传与核心提交意图之前。每个真正生成或等待下载的独立流水线进程（含 resume）先执行 doctor，必要时用已验证的登录交互 Shell 启动同一私有解释器，并在当前实例沿用该环境。不解析启动文件提取 Key，不打印或复制变量，不改全局配置。展示问题与取消不执行 doctor。

只有核心预检标记、引擎正常退出证据、无核心意图与回执、绑定完整同时成立，流水线才按确定未提交处理；只看错误名或缺文件不能授权再次尝试。

## 输出与音频

等待成功只登记下载视频。流水线按公开 `[audio] use_wan_audio` 交付：true 使用供应商音频；false 复制源音轨且视频不重编码，再比较音视频数据包。

`completed` / `DELIVERED` 只表示技术交付，视觉状态仍 `NOT_REVIEWED`、验收仍 `PENDING`。不能由合法数据结构、帧数或哈希推断实际编辑质量。

业务状态与错误码见 runtime.md，模型节点输入输出见 agent-prompts.md。私有任务证据与运行数据不要放进分发包。