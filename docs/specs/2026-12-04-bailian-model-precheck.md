# 百炼模型预检接缝（2026-12-04）

状态：实施中（实现与本地预检已完成，待独立复核与验收）

## 范围

只修供应商预检接缝，不改变视觉语义、生成路径或业务确认。用户已明确选择「薄预检，聊天配置独立」：不合并 Wan 连接配置，不新增 provider 注册框架、抽象基类模板或 fallback。

## 根因

`engine/configuration.py` 的 `_llm_snapshot` 严格校验 workspace/region，但 `llm.toml` 缺失时只在首次意图调用才报 `LLM_CONFIG_REQUIRED`；`ModelClient` 只有 `call`，`BailianClient.call` 到发送前才查 Key，`doctor` 仅覆盖 offline/generate，没有独立的分析供应商预检。

## 实现边界

- `adapters/model_client.py`：`ModelClient` 协议增加 `precheck(self) -> dict`；`ModelRequest`、`ModelResult` 与 `call` 契约不变。
- `adapters/bailian.py`：新增纯函数 `normalize_bailian_config(data)`，拥有模型、区域、workspace、凭据环境变量名、端点和三角色调用参数规则；快照键/值与 `video-edit-llm/1`、`video-edit-frozen-llm/1` 的字节语义及旧指纹不变。`BailianClient.precheck` 只读报告配置状态、`api_key_env` 是否存在（布尔）、`openai/httpx/pycares` 与 Python 可导入性，只报告凭据存在性，不输出或持久化 Key 值、不联网。`call` 先走同一预检守卫，真实发送前仍复核 Key；90/120 秒额度、严格响应、身份与零重试不变。
- `engine/configuration.py`：安全读取、schema/源 hash、create-only 冻结与指纹复核保留；`_llm_snapshot` 仅委托百炼纯规则。新增 `resolve_llm_config(project)` 只读构造与冻结记录同构的有效记录，不写 `llm-config.json`、作业或日志；缺文件明确报 DashScope/百炼配置与必填字段。既有冻结缓存读取不新增凭据/SDK 要求。
- `application/video_pipeline.py`：新增 `precheck-model --project`，输出 `provider/configuration_status/credential_present/dependencies/network_checked=false` 及 `error_code/missing`；不要求 target/素材/policy，不建作业、写 llm-config 或运行 doctor(generate)。

## 配置

工作根 `.video-edit/llm.toml` 仅填五个非秘密字段：`schema_version=video-edit-llm/1`、`model=deepseek-v4.1-flash-1017`、`region=cn-beijing`（沿用本项目 Wan 已确认区域）、`workspace_id=<外部工作根显式值，未入库>`、`api_key_env=DASHSCOPE_API_KEY`。未改 `config.toml`、`wan.toml`、凭据、全局环境或旧冻结。

## 本地验证

- 源码编译/导入 38 个模块通过；`precheck-model --help` 正常。
- 缺 `llm.toml` 时返回 `LLM_CONFIG_REQUIRED`，`missing=[llm.toml, workspace_id, region, api_key_env]`；`prompt-log.jsonl` 与 `pipelines/` 计数未变，零作业写入。
- 填写后纯配置解析通过：model/region/workspace/base_url 与指纹 `d595a02c2707ba6f9b207e76598331c03b873101db6966d743c5703c93cc7347`。
- 完整预检 `NOT_READY`：`MISSING_API_KEY`，缺 `openai`、`pycares`、`DASHSCOPE_API_KEY`；仍零作业写入。

## 未验证

上述预检阶段未调用真实模型、DNS/HTTP、三组业务分析或 Wan；旧已冻结 Plan/生成的只读恢复未实跑，仅核对代码路径未新增凭据/SDK 依赖。技术预检通过不等于业务或成片验收。

## 启动环境继承（2026-12-04）

用户授权按最小方案补齐主 Python 进程环境，并让原鞋盒任务只验证到 Prompt。手测环境已按锁文件补齐缺少的依赖；不新增模型节点、供应商框架或凭据读取流程。

CLI 仅在百炼本地预检返回 `MISSING_API_KEY` 且 `network_checked=false` 时，通过既有允许的登录 Shell `exec` 同一 Python 入口一次，保留原参数和作业标识，以进程环境标记防循环。凭据随环境继承，不提取、打印或持久化 Key，不改全局配置；配置缺失、网络失败、旧冻结读取与模型回复不触发重启。函数式调用仍使用调用方已准备的环境。

实际预检：修改前仅缺运行环境 Key；用户授权按锁文件补齐八个缺少的包后，SDK 与 DNS 库导入均正常。启动继承修正后同一 CLI 返回 `READY`、`credential_present=true`、依赖全通过、`network_checked=false`；显式防循环标记下仍缺 Key 时直接返回 `MISSING_API_KEY`，不再次重启。源码编译与导入通过。

原鞋盒任务已按本轮授权沿原分析标识重验。原失败尚无 checkpoint，使用同标识、原请求和原素材的 analyze 等价路径；未新建分析身份或代答。实际到达 `PLANNED`，意图与理解共两次真实百炼调用均成功，声明模型与请求模型一致；十六项绑定产物哈希核验无差异，正式 Prompt 为 558 字。未写 Wan 请求、生成配置快照、提交意图或供应商回执，未生成视频、提交、合并或推送。

这证明原环境卡点解除与当次技术到 Prompt，不证明语义全部通过：简述按 `target_scope=object` 写单个对象，目标状态却写两个对象均替换，范围表述不一致仍保留，未改冻结合同或 Prompt。启动继承的窄范围独立复核未发现确定性阻断；登录 Shell 启动文件若向 stdout 输出仍可能污染单 JSON，本机实际预检与鞋盒回执未见该问题，其他启动环境未验证。