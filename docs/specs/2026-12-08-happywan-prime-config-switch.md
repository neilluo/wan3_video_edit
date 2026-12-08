# HappyWan Prime 配置切换与模型时长域

- 日期：2026-12-08
- 状态：待验收
- 分支：feat/happywan-prime-config-switch
- 基线：70aec4c

## 目标与授权

用户批准按独立复核后的方案实施：保留 wan3.0-video / wan3.0-video-prime，通过同一项目 config.toml 的 wan.model 切换到 happywan / happywan-prime；缺省模型为 happywan-prime，reference_task_type 固定 auto。用户进一步批准本次放宽 HappyWan 源视频到 2–45 秒、24–60fps；Wan3 仍为 1–15 秒、16–60fps。用户已授权一次真实 HappyWan 生成，实际素材和业务答案仍须明确，不能把测试角色答案冒充客户确认。

官方契约来源：https://docs.bailian.console.aliyun.com/zh/model-studio/happywan-video-generation-api-reference.md 。模型开通、实际上传策略和成片效果必须通过实际回执验证，不由文档推断。

## 设计与边界

1. 项目配置是新作业选路来源，可以正常编辑。初始化迁移报告原样留存，但不再是新作业的活体门禁。旧作业内冻结的报告仍核验自身结构、项目归属、字节与内部指纹关系。
2. 新作业从同一安全读取结果预检，紧邻首次作业绑定复核源字节；变更即停，不重新选择配置。绑定后只读自身快照，项目配置文件不再是恢复的活依赖。素材、policy、Plan、问答与已绑定文件的哈希保护不放宽。
3. 冻结快照校验不按新目录版本重新派生字段或套用新缺省值。生成前仍校验当前可信能力与端点；已提交恢复只核验冻结记录、凭据与当前可信端点，查询原任务。未知提交不重发。
4. Wan3 与 HappyWan 在现有 wan 适配器中采用两套具体请求参数规则，不引入供应商框架。HappyWan 不发送 seed / prompt_extend，发送 reference_task_type=auto；保持 MP4 输出。Wan3 原七个参数保持不变。Prompt 编译、视频1/图1编号与生产六阶段职责不变。
5. 新作业配置保留能力目录来源哈希；冻结请求仍保留完整目录规范哈希保护。目录升级可能使旧未提交冻结请求停止，不改写或重新冻结这些请求，不承诺它们跨版本自动恢复。已提交等待不得因目录版本变化而停止。
6. 分析不读取生成配置：本地分析/归一化域扩大至 1–45 秒、16–60fps，Wan3 与 HappyWan 在生成前按各自能力校验。HappyWan 显式输出 duration 为 -1 或 2–45，不套用 Wan3 的输入加输出上限。Wan3 显式 duration 保持现有配置域与输入加输出不超过 30 秒的规则。
7. 保留 CFR、真实 PTS、源原点、单主流、格式/尺寸、100MiB 视频与 20MiB 图像的现有资源边界，不裁剪、不补帧。下载与输出探测允许 45 秒。采样数量与补证/待答规则不增加；技术可处理长素材不证明长素材语义充分。
8. 音频开关保持现行语义。原音轨恢复的一帧时长容差及完整音视频包一致性不放宽；HappyWan 编辑可能短约 0.2 秒，因此恢复原音轨可能明确停止，不使用 shortest 或截尾掩盖。

## 实施顺序与所有权

- 配置 worker：contracts.py、engine/configuration.py、config/model-capabilities.json、config/wan.example.toml。交付 validate_frozen_generation_snapshot(snapshot) 纯快照类型/内部一致性校验；validated_config_from_dict 不读取当前配置源或依赖当前目录版本；新配置 resolve 仍验证当前能力。保持既有持久化字段。
- 主控：adapters/wan.py 的两类参数与输入/输出限制；engine/video_edit.py 的提交后 doctor；application/video_pipeline.py 与阶段的首次绑定/恢复检查；media/media.py 的本地/输出45秒域。
- 文档：仅同步受影响现行 SKILL、运行参考和架构说明；不重写历史 Spec、旧报告或客户记录。
- 稳定源码后独立复核并运行源码编译/导入、CLI 检查、三组真实 Prompt-only；配置/请求诊断与三组测试入口分离。真实生成单独执行，不让 prompt-tests 获得 Wan 出口。

## 验收

- 同一有效配置仅切 model，新作业走对应参数实现；未知模型/非法端点仍停止。
- 合法旧项目迁移报告不阻止新模型；冻结的历史报告被改仍拒绝。
- 预检与首次绑定间变更配置不混绑；绑定后改配置不改变原作业模型。
- 既有已提交恢复不要求目录版本一致；未知提交始终原标识对账，无第二次推理 POST。
- Wan3 超过15秒、HappyWan不足2秒或低于24fps在上传前停止；HappyWan本地源/输出45秒技术域可用。不假造长视频作为真实业务验收。
- 鞋盒、香水、锅三组本轮到 Prompt，完整记录实际测试作答来源、Prompt、待答或失败及无Wan提交证据。
- 一次真实 HappyWan 生成需实际 provider_task_id、结果下载与技术回执；视觉验收独立，未验证不得称完成。

## 复核修正与接入修订

- 首轮独立复核无P1，发现两P2：外部未绑定的预检记录首次写任务快照缺源复核；旧空模板事故修订按新模板重算失配。主控修正：只有路径属于本项目作业、task一致且checkpoint绑定原record哈希与内容时，首次任务快照视为已绑定作业；其他预检记录在任务锁内复核源。历史事故仅接受基线70aec4c与2026-11-25目录对应的明确空模板指纹，保留所有未提交证据检查。
- 再复核发现首次绑定子进程通过带锁read_json读取父进程持锁的checkpoint，导致TASK_BUSY；本地跨进程诊断已复现。改用安全no-follow、不另取作业锁的state._read_json，保留任务锁、checkpoint归属和record哈希核验；相同父进程持锁首次config-check诊断返回ok=true、原记录不变、零网络。
- 用户批准复用现有分析配置明确的北京业务空间，在同一外部config.toml迁移workspace/profile/推理入口；上传入口与Key环境变量名不变。官方地域说明 https://docs.bailian.console.aliyun.com/zh/model-studio/regions.md 写明旧DashScope域自2026-09-30起不支持新特性，HappyWanAPI仅列workspace入口；新Happy生成不接受legacy，旧Wan提交恢复仍按原冻结端点查询。

## 验收记录

- 锁定Python3.12编译/导入38个生产模块通过，analyze/resume/generate/config-check CLI参数检查通过。
- 同一正式配置model切HappyWan Prime后config-check返回READY；本地四模型参数路由核对，无上传/提交。
- 一个真实旧Wan3 generation-config记录在项目配置及目录版本改变后可只读恢复，原记录逐字段一致；内存中篡改model但不改原fingerprint被VALIDATED_CONFIG_INVALID拒绝。仅诊断，不启动旧云任务。
- 本地合成45秒/24fps/256x256视频归一化直通成功，Happy输入校验接受、Wan3拒绝；这是技术边界诊断，不是真实长视频理解或成片验收。
- 锁冲突一行修正独立静态窄复核通过，未发现阻断；最终源码38模块编译导入再次通过。文档链接核验与生成回执分别记录，不以审查通过替代收费业务结果。
- 三组真实Prompt-only首轮因非登录环境未注入Key而停止，无模型/媒体操作；既有登录Shell只读检查确认环境存在后，新一轮三组均达到PLANNED，退出0。各有一次当前EDIT_CHOICE，TEST_RESPONDER均按本轮唯一推荐作答，来源CURRENT_OPTION_MARKER；无旧答案预设，视频上传/提交/等待/请求冻结均为0。全部原话、编辑简述、Prompt和作答留私有报告，不入库。
- 本轮文本复核发现香水候选仍用旋盖瓶口下压出液，且左右承接落点与保护范围有冲突；锅候选允许握持改造但目标状态仍保留原扶壁。它们属于现有理解语义缺口，本轮不扩展修改；技术到Prompt不代表语义通过，不直接生成这些候选。
- 用户在本轮明确选择鞋盒完整方案，使用原视频及参考图，将原请求、选中方案全文与覆盖说明构成新完整target，新建独立GENERATE作业；不把TEST_RESPONDER答案改写成真人历史，不复用测试作业生成。
- 真实HappyWan Prime作业happywan-shoebox-20261208-r1已完成：冻结请求model=happywan-prime、reference_task_type=auto、resolution=720P、adaptive/-1、audio=true、output_format=mp4，不含seed/prompt_extend。供应商task_id为5c39107e-6498-47bb-b6bc-f45f66aef3f5，状态SUCCEEDED；一次下载成功，无刷新，交付DELIVERED/CHECKS_PASSED，视觉NOT_REVIEWED、客户验收PENDING。技术metadata为720×1278、24fps、10.041666666666666秒并有音轨；供应商usage输入/输出各10秒、总计20秒，实际账单UNKNOWN，不据此猜费用。真实上传、单次提交、查询、结果白名单与下载出口获得实证，长视频语义和原音轨恢复仍未验收。
- 保留原音轨一帧容差及100MiB/20MiB资源边界；45秒只有本地技术边界实证，不宣称已有45秒真实成片验收。
- 已删除/简化：项目迁移报告活体门禁、冻结后配置源回读、按新目录版本/新默认值重新规范化冻结快照的路径。必须保留：素材/Plan/policy与作业记录哈希、冻结请求完整目录哈希、永久提交意图、未知提交原标识对账、可信端点与下载上限。未因本轮删除通用业务保护。
- 分支未提交、未推送、未合入；原有.idea未改动。独立复核修正项已通过，真实生成结果已核对；客户视觉验收与真实长视频验收仍未完成，因此保持待验收，不提前关闭。
