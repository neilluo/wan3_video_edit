# Prompt-only 两臂对照合同

## 输入与执行

开发入口是同包业务源码中的 scripts/video_poc.py compare，不是生产 run/generate，也不是通用 manifest 检查器。必填 project、cases、candidate-instructions 均为显式绝对路径，拒绝符号链接；project 在源码及 Plugin 安装目录之外。cases 遵循正式 prompt-tests/3，仅三例 id/source/product/target，不带旧答案。候选文件是完整 UTF-8 理解指令，不是待拼入原请求的建议或历史 Plan。

baseline 使用当前真实理解指令，candidate 使用候选完整指令。两臂只有理解指令不同；第一版不支持模型、token、thinking、schema、证据或编译器覆盖。每个独立 worker 启动时设置本进程指令，再走真实意图、素材、理解、当前测试推荐及确定性编译；正常生产进程和旧作业不变。

默认 repetitions=1、timeout-seconds=1200，可由当轮显式参数声明。计划样本数为两臂 × 三例 × repetitions；样本数不是模型请求数。每个已声明槽只运行一次，不因失败重发。worker 超时终止本次本地进程组并保留已发布的单例记录，不能撤回已发生的百炼请求；后续未启动槽保留计划分母。

## 私有冻结记录

每轮在显式工作根的 .video-edit/poc/<run-id> 创建唯一目录。旧标识拒绝，不覆盖或迁移。

- manifest.json：poc-run-manifest/1，冻结两臂指令、源码文件 hash、原清单 hash、规范化清单 hash、实际素材 hash、百炼配置指纹、参数、分母与时限。
- cases.json 与 instructions/：仅该轮规范化输入和完整指令，均为 create-only。
- captures/<arm>-<repetition>.json：进程终态、受控 JSON 回执、时限与耗时；stderr 不保存、不回显。
- results/<arm>-<repetition>.json：实际测试报告的不可变副本，含原问题、选项、所选 ID、reason、source、recommendation_source 和模型绑定。
- report.json：video-prompt-contrast/1，保留计划分母、每槽实际状态及两臂 Prompt 原文。

原始作业与正式 prompt-tests 报告仍由既有系统保存在该私有工作根，副本记录其 run_id、report_path 和 request_ref；不重写原记录或把其复制进发布包。

## 回执与裁决

compare 的 stdout 是小 JSON，提供 report_path、manifest_path、planned_sample_count、completed_sample_count、complete_pair_count、same_answer_pair_count 和 wan_operations。不将原始 stderr 或供应商未通过输出门禁的正文混入回执。

完整 Prompt 与编辑简述位于 report.json 的 pairs[*].baseline/candidate；对应 test_answers 保留当前作答来源。both_planned 只证明两边技术到 Prompt，answer_contract_equal 比较实际 question、choice_kind、所选原 label 与 description，避免不同实体共用 description 时被误判为同一合同；不证明语义正确。

semantic_acceptance 保持 PENDING，video_acceptance 为 NOT_RUN；需要独立逐阶段核对才能给出语义结论。没有相同答案合同或缺少完整配对时不得宣称整体判优；报错、截断、待答不能从分母剔除。

wan_operations 来源于实际受限引擎分派，必须保持上传、提交、等待、请求冻结、生成配置检查和生成凭据预检为零。这不是网络抓包证明。

## 停止条件

POC_NO_INTERVENTION 表示候选与基线相同，尚未创建实验；POC_SOURCE_CHANGED、POC_INPUT_CHANGED、LLM_CONFIG_CHANGED 保留已有冻结记录并停止。POC_WORKER_TIMEOUT、无效回执、依赖或 I/O 失败保留已启动与未启动槽，不自动换环境、身份、源码或模型重试。技术恢复仅由原三例测试流程沿原作业权限执行，不新增生成授权。
