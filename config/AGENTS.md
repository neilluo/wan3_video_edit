# 发布配置规范

本目录仅保存非秘密的发布输入，开发约束继承 `../AGENTS.md`。

- `wan.example.toml` 只提供初始化示例和字段默认值，不是可生成的默认配置。
- `llm.example.toml` 是百炼聊天的非秘密模板，区域与业务空间必须显式填写；新在线配置只接受 `qwen4-max`，历史 DeepSeek 冻结快照仅供只读校验，不作为可在线调用的默认配置。
- `model-capabilities.json` 是唯一 Wan 供应商能力与端点证据目录；聊天端点由 `adapters/bailian.normalize_bailian_config` 按已校验的业务空间与区域构造，`engine/configuration.py` 负责安全读取和冻结。修改必须注明可信来源和已核实范围，不推测域名或地域能力。
- 实际运行配置位于外部工作项目的 `.video-edit/config.toml`（Wan）与 `.video-edit/llm.toml`（聊天），不在这里保存或复制。作业分别冻结生成配置与 `llm-config.json`，不把聊天参数塞入 Wan 模板或改变其能力指纹。
- 密钥只通过配置声明的环境变量名引用；禁止把 API key、签名 URL、授权文件或客户数据放进配置模板。
- 显式配置无效即停，不回退示例；旧 wan.toml 必须走显式初始化 / 迁移，不增加静默兼容入口。
- 修改能力目录会影响冻结指纹与既有快照核验，不作为普通格式清理处理，也不覆写历史快照。
- 预算已取消；旧迁移报告与 ConfigReadiness 兼容字段不是活动配置规范，不恢复金额限制。
- 配置解析与验证事实由引擎实现，业务阶段只消费同一有效快照；变更需同步运行参考，不发展第二套解析器。
- `video-plugin.json` 只声明两 Skill 的发布身份与版本，不声明运行环境、生成许可或新供应商能力；开发装配器将其输出为 Plugin manifest，不安装或启用。
