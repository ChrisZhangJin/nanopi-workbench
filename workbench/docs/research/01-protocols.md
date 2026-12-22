# Agent-to-Agent 协议研究

**核验日期：2026-12-18（UTC）。** 目标约束来自 [dual-flywheel.md](../design/dual-flywheel.md) §3-§6：server-relay、task-centric ledger、on-demand/offline agents、V/E/runner 隔离，以及 holdout 只对 V/runner 可见。

## 结论对比

| 协议 | 当前版本/成熟度（官方来源） | 关键模型与传输 | 对 nanopi-workbench 的适配 |
|---|---|---|---|
| **A2A** | 1.0.0 latest released；Linux Foundation/Agentic AI Foundation 治理；有 Python/Go/Java/JS/.NET/Rust SDK | Agent Card；Task（SUBMITTED/WORKING/COMPLETED/FAILED/CANCELED/INPUT_REQUIRED/AUTH_REQUIRED/REJECTED）；Message/Part/Artifact；JSON-RPC、gRPC、HTTP+JSON REST；SSE streaming；HTTP webhook push；TLS、API key/HTTP auth/OAuth2/OIDC/mTLS | **最佳 agent 协作对齐层**。Task、Artifact、异步、长任务与 webhook 直接适配 relay；offline agent 可由 server 持久化 task、agent 重连后 GetTask/ListTasks。Agent Card 可宣告 skill/interface，但不能自行解决 V 的 holdout ACL，须由 relay/容器授权实现。 |
| **MCP** | 官方 latest 页面当前显示 2026-07-28；稳定页面/变更记录有 2025-11-25；Tasks 标为 experimental | Host-client-server；tools/resources/prompts；stdio 与 Streamable HTTP；notifications/progress；elicitation；OAuth；Tasks 支持 durable handle、polling、deferred result、mid-flight input | **工具/数据面，不是 peer 协作面**。nanopi 已是 MCP client，继续用于 agent 调用 runner/tools、读取公开资源；不要用 MCP session 代替权威 ledger。MCP Tasks 生命周期仍在整合，版本锁定并做 adapter。 |
| **ACP (BeeAI/IBM)** | ACP 官方站已声明：ACP is now part of A2A under Linux Foundation；独立协议应视为迁移入口/历史实现 | HTTP/REST 风格，强调 stateful/stateless、online/offline discovery、long-running tasks | 不新增长期协议投资；吸收其 offline/long-running 需求到 A2A relay。 |
| **ANP** | 官方站显示 ANP 1.2 latest，1.1/1.0 archive；相对早期、生态与企业治理信号较弱 | Agent identity/discovery 与 agent communication meta-protocol，偏开放互联网/去中心化发现 | 研究其 Agent Description/identity 思路；当前不适合作为内部 ledger 或保密边界，P2P/公开发现与 holdout 最小权限方向相反。 |
| **AGNTCY / SLIM** | AGNTCY 官方文档仍在发展中；SLIM = Secure Low-Latency Interactive Messaging，旁有 OASF、Identity、SHADI、directory 等 | 低延迟消息、身份与目录组件，而非本项目现成 task/verdict 语义 | 可在未来作为 relay transport/identity 研究；不要让 SLIM 取代持久化 transitions 或 A2A task/artifact 合约。具体兼容版本本次未从官方 docs 核验，标记未核实。 |

## A2A 细节与证据

官方 [A2A 1.0.0 specification](https://a2a-protocol.org/latest/specification/)（核验 2026-12-18）明确：Agent Card 是身份、能力、skills、interfaces、securitySchemes 的自描述 manifest；协议采用 major.minor 协商。Task 有上述生命周期，并支持 `GetTask`、`ListTasks`、`CancelTask`、`SubscribeToTask`；Message 按 role/parts 传递，Artifact 是可增量更新的结果。`SendMessage` 可 blocking 或 `return_immediately`，适合长任务；streaming 使用 SSE，push 是 POST 到客户端注册的 webhook。JSON-RPC、gRPC 与 HTTP+JSON/REST 要求功能等价。生产通信要求 HTTPS/TLS，认证凭据按 Agent Card 声明并 out-of-band 获取。A2A 1.0 页面标注 Apache-2.0/Linux Foundation，并已加入 Agentic AI Foundation；其 SDK 导航列出 Rust 与 Python。

## MCP 细节与证据

官方 [MCP latest specification](https://modelcontextprotocol.io/specification/latest)（页面核验 2026-12-18）显示 2026-07-28；[2025-11-25 changelog](https://modelcontextprotocol.io/specification/2025-11-25/changelog) 明确 Tasks 是 experimental，提供异步执行、polling 与 deferred result retrieval；同一版本覆盖 elicitation、Streamable HTTP、notifications/progress 与 OAuth。官方 [roadmap](https://modelcontextprotocol.io/development/roadmap) 说明 Tasks、subscriptions/listen、progress 的生命周期、取消和事件面仍在整合，因此内部应隔离 MCP 版本差异。

## 其他协议与推荐

[ACP 官方入口](https://agentcommunicationprotocol.dev/introduction/welcome) 已明确并入 A2A；[ANP 官方站](https://agent-network-protocol.com/) 显示 1.2；[AGNTCY docs](https://docs.agntcy.org/) 列出 SLIM/OASF/Identity/SHADI。GitHub API/release 页面本次受网络限流，未用作版本证据。另有 OpenAI-compatible tool calling、WebSocket/自定义队列等实现，但没有必要再引入协议语义。

**推荐。** 现在以 A2A 的 `Task`/`Message`/`Artifact`/Agent Card 作为内部数据模型的互操作投影，但把 dual-flywheel 的 `transitions/<seq>.json`、hash binding、verdict 与 human decision 作为更强的本地权威：A2A Task state 只做派生/外部视图。relay 应实现 A2A JSON-RPC + SSE，webhook 作为 offline wake-up；gRPC/REST 后续按需要加。MCP 仅作为 tool/resource adapter，runner 能力通过 MCP 暴露，MCP Task 映射到内部子任务而非 round 状态。

角色可见性必须由 server-side ACL、独立身份、容器挂载和 artifact allowlist 强制：Agent Card/Message 不承载秘密；holdout 原文只给 V/runner，E 只收到摘要/hash。为未来迁移保留 `protocol`, `protocol_version`, `external_task_id`, `capability_snapshot` 和 opaque artifact refs；实现 A2A adapter、MCP adapter 与版本协商，不把具体 wire schema 直接写死到 ledger。