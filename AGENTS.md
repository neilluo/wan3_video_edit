# 项目身份

video-object-edit-v2 是源码直接运行的 Python CLI Skill，不是 Web 服务，也不是需要安装的 Python 分发包。
目标是看清要改的可见对象、替换要求与保护范围，产出准确的中文 Wan3 Prompt；目标不明确就问用户。
根文件是导航，不是全量手册。先读本文件，再按任务加载下表中的局部规范与证据，不全量注入历史资料。

## 技术栈

- Python 3.12；依赖与版本由 `pyproject.toml`、`uv.lock` 管理，保持 `tool.uv.package = false`。
- 本地媒体处理：FFmpeg / FFprobe、PyAV、OpenCV；存储为本地不可变记录和 checkpoint。
- 意图识别、视觉理解与测试推荐通过进程内百炼 Chat Completions，当前模型为 `qwen4-max`；配置与调用参数冻结在作业中，生产运行不依赖 qodercli。Prompt 编译为确定性程序，Wan 保留独立异步视频 HTTP 契约；环境与恢复见 [运行参考](references/runtime.md#百炼分析配置与只读恢复)。

## 常用命令

从仓库真实根目录执行；缺解释器、依赖或外部工具时如实停止，不自动安装或借用其他环境。

```bash
V2="$(pwd -P)"
PROJECT="$(dirname "$V2")/.video-object-edit-v2-work"
PY="$PROJECT/.video-edit/.venv/bin/python"
"$PY" -B "$V2/scripts/video_pipeline.py" --help
"$PY" -B "$V2/scripts/video_edit.py" doctor --help
```

源码编译、模块导入和 CLI 参数检查见 [scripts/AGENTS.md](scripts/AGENTS.md)。真实业务调用见 [SKILL.md](SKILL.md)，不能把 `--help` 检查当业务验收。

## 目录与按需导航

| 任务 / 内容 | 固定位置 | 加载规则 |
|---|---|---|
| 宿主如何调用、何时提问或停止 | [SKILL.md](SKILL.md) | 执行技能时读，不拿开发报告代替 |
| 修改源码、入口、导入与职责边界 | [scripts/AGENTS.md](scripts/AGENTS.md) | 修改任一 Python 文件前读 |
| 视频 Skill 开发 PoC、两臂对照与 Plugin 装配 | [开发工具规范](scripts/video_object_edit_poc/AGENTS.md) | 先读项目 PoC Skill；开发代码不进入生产六阶段 |
| 需求、Spec、实施、复核、验收与关闭 | [docs/AGENTS.md](docs/AGENTS.md#完整开发流程) | 开发变更时读流程，再只读当前需求的 Spec |
| 修改运行手册或模型节点说明 | [references/AGENTS.md](references/AGENTS.md) | 仅加载相关运行手册 |
| 修改配置模板与能力目录 | [config/AGENTS.md](config/AGENTS.md) | 涉及生成配置或供应商能力时读 |
| 理解架构、状态权威与接手顺序 | [docs/architecture/overview.md](docs/architecture/overview.md) | 首次接手或跨模块修改时读 |
| 写设计、历史分析或审计结论 | [docs/AGENTS.md](docs/AGENTS.md) | 只读相关设计 / 审计，不把历史当现行规则 |
| 历史与认知成本评审 | [docs/reviews/2026-11-29-repository-audit.md](docs/reviews/2026-11-29-repository-audit.md) | 追溯动机与简化依据时读 |

根目录只放 `AGENTS.md`、`SKILL.md`、`pyproject.toml`、`uv.lock` 和必要的仓库配置文件。
源码归 `scripts/`；生产实现归 `scripts/video_object_edit/`，开发 PoC 与 Plugin 装配隔离在 `scripts/video_object_edit_poc/`，生产不得反向依赖开发包。运行参考归 `references/`；可发布配置归 `config/`；架构、设计与审计归 `docs/`。
任务、证据、Prompt 日志、客户素材、视频、临时报告和缓存不进入这些发布目录；默认工作根位于仓库父目录的 `.video-object-edit-v2-work`。
新增文件先确定职责与归属，优先修改已有文件；不创建没有实际用途的目录或 `utils/common/core` 杂物层。

## 关键约束

1. `master` 是主干。每项新任务修改任何项目内容前，先从 `master` 创建并切换到新的工作分支；同一任务的 worker 使用已创建的工作分支，不自行切分支。不得直接修改 `master`。
2. 开发阶段暂不添加、维护或运行通用单元、集成与回归测试；明确例外是鞋盒、香水、锅三组 Prompt-only 真实业务测试集。每个分支完成后必须实跑三组到 Prompt，不调用 Wan3、不上传素材到 Wan、不检查生成凭据；测试素材与初始原请求由参数或外部清单提供，不写死文件名或私人路径，不提供旧确认摘要或商品答案预设。测试角色仅依据当前原请求、证据、原问题与原选项作唯一推荐，按本轮实际推荐沿同一作业到 Prompt；无法唯一推荐保留待答，不自动取消。明确记录测试作答来源，不反复问真人；不扩大真实生产的代答权限。规则与命令见 [分支结束验证](docs/AGENTS.md#分支结束的-prompt-only-测试集)。源码编译、导入、CLI 检查仍保留。
3. 用户要求只观察 Prompt 时，不向 Wan 上传素材、不提交 Wan、不生成视频；百炼意图与理解仍按当轮授权发送文字/证据图并产生模型用量。真实业务的语义确认不能用额外边界校验或代选取代；上述三组测试按测试角色作答约定执行。
4. 六阶段保持具体业务职责；目录整理不引入通用 Stage 框架、安装流程或供应商替换抽象，不顺手改变业务行为。
5. 原话、素材、答案、Plan / Prompt、生成配置与提交事实的冻结绑定不可覆写。未知提交只能用原标识对账，不自动重发。
6. 预算限制已取消，不恢复金额门禁或替代费用审批；旧记录中的预算字段只作为历史兼容证据，配置 READY 不等于生成授权。
7. 不读取、复制或打印凭据，不改全局配置；不把私有工作目录、客户材料或运行日志复制进仓库。移动文件必须同步导入、资源路径与文档引用。
8. 执行速度重要，优先多个 qodercli / subagent 并发承担独立任务，不默认全串行；共享写入与真实前后依赖保持必要顺序，细则见 [开发流程](docs/AGENTS.md#并发执行与速度)。主控核实真实变更与验证输出后收口；未经当轮明确要求，不提交、推送、发布或清理仓库外文件。
9. 合入 `master` 前按最终 diff 核对代码与现行文档，更新受影响文档并独立复核；无文档影响时说明依据。代码与文档一起合入，合入后核验版本一致，仍需明确的合并授权；细则见 [合入 master 的文档一致性](docs/AGENTS.md#合入-master-的文档一致性)。
