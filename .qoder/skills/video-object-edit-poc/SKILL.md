---
name: video-object-edit-poc
description: Use when developing video-object-edit-v2 and the user requests a Prompt-only PoC, an understanding-instruction contrast, or evidence before adopting a candidate change. Not for ordinary video generation or unrelated projects.
---

# 视频 Skill 的开发 PoC

这是 video-object-edit-v2 的开发子流程，不是通用开发编排器，也不是新增视频生成入口。源码安装与可选 Plugin 发布统一使用 video-object-edit-poc 名称；与日常 video-object-edit-v2 复用同一份维护源码，直接软链接安装不需要打包。

## 先定义实验，而不是接受手段

1. 阅读当前实现，区分症状、原因与候选手段。写出可反驳假设、最小干预、可观察成功条件、负对照和退化风险。
2. 确认当轮输入与调用范围。百炼会发送原话和证据并产生模型用量；不将 PoC、配置 READY 或推荐当作生成授权。
3. 第一版只比较完整理解提示词。同一源码、配置、素材和原请求，只改变理解指令；不顺带改模型、thinking、schema、证据或编译器。
4. 使用外部 prompt-tests/3 三例清单与完整候选 UTF-8 指令文件。不复制旧确认摘要、Plan 或答案进新请求，不写死私人素材路径。

## 执行真实对照

先解析本 Skill 安装软链接，定位维护源码：真实目录位于视频仓库的 .qoder/skills/video-object-edit-poc，业务源码根就是该视频仓库，不从当前业务工作区猜根。可选 Plugin 发布物中使用同包兄弟 Skill video-object-edit-v2 的真实目录，不复制或猜测另一套客户端。显式外部工作根必须已配置其 .video-edit/.venv/bin/python 和百炼聊天环境；缺失即停止，不安装或借用环境。

```bash
"<外部工作根>/.video-edit/.venv/bin/python" -B \
  "<真实视频Skill根>/scripts/video_poc.py" compare \
  --project "<外部工作根>" --cases "<外部三例清单绝对路径>" \
  --candidate-instructions "<完整候选指令绝对路径>" \
  --repetitions 1 --timeout-seconds 1200
```

两臂在独立 worker 进程中调用既有真实 run_prompt_tests，使用受限 PromptTestEngine，仅到 Prompt。主进程不修改生产阶段；worker 的实际指令参与原有指令 hash、请求身份和冻结校验，不绕过模型输出或答案守卫。

本轮仅鞋盒、香水、锅三组按 TEST_RESPONDER 当前唯一推荐作答；该测试约定不扩大真实生产代答权限。每臂分别保留自己的原问题、选项、答案及来源，不把一个臂的 choice ID 移植给另一个臂。无法唯一推荐保留待答，不自动取消。

## 结果与下一步

- 回执提供 report_path、manifest_path、计划数、实际完成数、完整配对数与答案合同相同的配对数。读取该次报告，交付每例两臂 edit_brief 和 prompt_draft 原文。
- 计划分母不变：失败、截断、待答、超时和未启动全部保留；不重跑坏样本凑通过。不同指令的进一步实验须新建运行标识，旧结果不覆盖。
- 两臂虽都到 Prompt，但实际答案合同不同时，只能报告观察差异，不能当作同条件语义判优。即使合同相同，完成率也不是准确率。
- 原请求、实际素材、源码、指令和配置发生漂移时保留错误，不放宽守卫或修补旧冻结记录。
- 对每个阶段核对选定变化及许可外的手数、接触、支撑和遮挡，给出通过、失败或缺证；技术、语义、客户偏好与成片分开裁决。
- 结论送回本项目开发流程，用户确认后才采用；不自动修改生产、提交、合并或安装 Plugin。

## 生成边界与打包

PoC 绝不调用 Wan、检查生成配置或生成凭据，不上传素材到 Wan、不冻结生成请求、不提交或等待视频。不要以“需要复用”为由执行日常 run 或 generate。成片实验另获明确授权，不能借本入口升级权限。

```bash
"<外部工作根>/.video-edit/.venv/bin/python" -B \
  "<真实视频Skill根>/scripts/video_poc.py" package --output "<已有外部输出父目录>"
```

仅在对照和开发验证后打包；package 只装配源码与 ZIP，不安装或启用。发布物要求显式外部工作根，实验材料、日志、凭据和客户原话不进入安装包。

## 按需参考

- [对照回执与冻结记录](references/prompt-contrast.md)：真实执行入口、报告与失败处理。
