# 多智能体框架、编排与隔离研究

> 研究日期：2026-12-18。本文把外部证据与 nanopi-workbench v0 建议分开；“未验证”表示仅查到文档入口/概念，未在本机运行该产品。与本项目边界对应的设计基线见 `nanopi/docs/design/dual-flywheel.md` §3--§9。

## 1. 结论先行

**建议：v0 用 task-centric、server-relayed、结构化 artifact 的事件账本；V/E/runner 各自按需启动容器。** 不复制任一框架的自由群聊。V 冻结 acceptance（含私有 holdout），E 只读公开视图并提交 content-addressed candidate，独立 runner 运行并写不可候选修改的 evidence，V 绑定哈希后 verdict，human 独立采纳。共享网络只用于受 ACL 保护的 relay/ledger API，不意味着共享秘密或任意横向访问。

## 2. A：框架与失败模式的可迁移规则

| 来源/机制 | 可采用的规则 | 对双飞轮的含义 |
|---|---|---|
| MetaGPT, arXiv:2308.00352（2023-08-01） | SOP/角色分工、发布订阅 message pool、结构化中间产物减少自由对话漂移；产物必须有 schema 与 owner。 | 用 typed `proposal/acceptance/candidate/evidence/verdict` 事件替代群聊；relay 只转发事件，不接受“聊天文本即事实”。 |
| ChatDev, arXiv:2307.07924（2023-07-15） | 角色化软件团队与显式 communication protocols 能组织协作，但多角色沟通本身会增加成本和错误传播。 | 只保留必要的 V/E/runner 边界；每轮有 `max_candidates`、token/wall-clock cap，失败写 attempts 而不是无界讨论。 |
| AutoGen/AG2 GroupChat 文档（未验证当前实现） | `SelectorGroupChat` 让参与者轮流广播，speaker selection 可由规则/模型决定；这是灵活探索机制，不是独立判定机制。 | 不让 speaker selector 决定验收真值；状态转换由 ledger 的 compare-and-commit 与 owner/前置状态校验决定。Microsoft Agent Framework 已提供 AutoGen migration 文档，但本文未验证其 API 是否已完全 supersede AutoGen。 |
| CrewAI 文档（访问 2026-12-18，未验证运行） | 以 agents、tasks、crew/process 编排角色与任务；delegation、顺序/层级 process 便于表达工作流，但 manager/agent 的自由委派仍可能引入循环和责任不清。 | 把 delegation 限制在 ledger 定义的允许边和 schema payload；每个 task 有 owner、预算、最大重试，不能由 manager 改写冻结 acceptance 或证据。 |
| LangGraph interrupts/persistence（文档访问 2026-12-18） | `interrupt()` 暂停并以 `Command` 恢复；checkpointer 按 `thread_id` 保存精确状态，适合 durable human-in-loop。 | 采用同一语义：`needs_human` 是持久状态，不是进程内 callback；重启从 event log/artifact 恢复。v0 可自建最小实现。 |
| OpenAI Agents SDK handoffs（文档访问 2026-12-18） | handoff 是控制权/责任转移；工具与上下文边界要显式定义。 | handoff payload 只含 schema、版本、哈希和允许读集合；V 不接收 E 的自述作为证据。 |
| Claude Code subagents（文档访问 2026-12-18） | subagent 有独立 context、system prompt、工具/权限；同 session 仍共享使用限制；agent teams 是另一种协调形态。 | “独立上下文”不自动等于安全独立性，仍须容器、UID、mount、网络策略和 secrets policy；不能把模型提示当隔离。 |

**失败模式与 judge 规则。** MAST（arXiv:2503.13657，submitted 2025-03-17，v3 2025-10-26）从 7 个框架、1600+ traces 建数据集，基于 150 traces、专家标注 κ=0.88 得到 14 种失败模式，分为 system design、inter-agent misalignment、task verification 三类。可操作规则是：每个转移有单一权威提交点；消息/产物 schema 版本化；所有权与读集合可审计；验证失败、缺证据、runner crash 分别表示 fail/inconclusive/retry，不能把“没有证据”当 pass；限制循环、重复通知和预算。

LLM-as-judge 不是独立 oracle：同模型/同上下文容易 position、verbosity、self-preference 与 shared-bug bias；“judge 同意生成者”不能证明正确。MT-Bench/Chatbot Arena 的 judge 研究（Zheng et al., arXiv:2306.05685，2023-06-09，v4 2023-12-24）是相关实证入口。故 V 不看 E 的 chain-of-thought/自评来判定；runner 从冻结 acceptance 计算真实退出码、输出哈希和测试结果；holdout 原文只给 V/runner；关键 pass 在 P0 由人复核，正式指标用未泄漏 holdout 和人工抽检校准。

## 3. B：唤醒、重试与编排

推荐事件流：外部 webhook/queue 或 ledger event `task_created -> acceptance_frozen -> spawn(E) -> candidate_ready -> spawn(runner) -> evidence_ready -> spawn(V) -> verdict -> human_gate`。webhook 只写入已鉴权的 durable queue/ledger，scheduler 再领取，不在 webhook handler 内直接运行 Docker；队列投递与消费都带 idempotency key。relay 写入 durable `events` 后按 `task_id, round_id, artifact_hash` 去重；worker 启动前取得 lease，周期 heartbeat，lease expiry 后由 scheduler 恢复；容器重复启动不能重复计数或覆盖 evidence。每个 job 设 start deadline、runtime timeout、turn/token/$ cap、最大候选数、指数退避上限；失败分类为 retryable / candidate-fail / inconclusive / needs-human。连续 crash、schema/hash 不匹配、预算耗尽、隔离检查失败均升级 human，而不是自动循环。

**凭据与 secrets。** 默认不把 gateway key、SSH key 或云凭据放进 candidate；确需访问受控服务时由 scheduler 按 role/task 短时注入、限定 scope 的 secret（例如 Docker secrets 或外部 secret manager 的一次性 token），runner 代替候选执行需要凭据的检查，并禁止 secret 出现在日志/evidence。secret 发放、撤销和访问都写审计事件。

**引擎取舍。** Temporal 提供 workflow/activity/worker、timeout 和 retry（官方文档，访问 2026-12-18）；Restate、Inngest 也提供 durable execution/step retry（具体语义与部署要求未验证）。它们适合跨机器、长等待、并发、可靠 timer 和运维可观测性。v0 规模下用 SQLite/Postgres `tasks/events/leases` + 一个 scheduler + Docker API 足够：提交采用唯一约束/事务，artifact 先 fsync+rename 再 event，scheduler 重启重放未完成 lease。不要声称 exactly-once：外部 shell/build 副作用只能做到 at-least-once orchestration，因此 runner 必须隔离且 evidence 以 immutable hash 认定。迁移 durable engine 时保留同样 event/schema/idempotency contract。

## 4. C：容器与 shared network

每个 role 使用独立 container、非 root user、临时 HOME/workspace；candidate container：E worktree 可写，`acceptance/public` 只读，V home/holdout、runner evidence、human decision root 不挂载；runner 才读取 holdout 并把 evidence 写入独立 volume/API。Docker bind mount 支持 `readonly`/`ro`（Docker bind-mount 文档，访问 2026-12-18）；本机 Docker 只读检查成功：`docker version` 和 `docker info` 均 exit 0，Engine 29.10.1/API 1.57，rootful `runc`，bridge plugin 可用。rootless/隶属 UID 方案尚未在本机启用或验证。

“shared network”只表示可在同一网络寻址，不提供 secrecy：candidate 若能访问 ledger、DNS、metadata、runner 端点，可能探测服务、发送 holdout 猜测或外传源码。故 server 端按 role/task 做 ACL（candidate 只能提交 candidate artifact、读公开 acceptance；V 读 verdict/evidence summary；runner 读 holdout、写 evidence），短期 role-scoped token 且 token 不进 candidate；网络用 internal relay、默认 deny egress、仅 allowlist runner/registry/relay，禁 host network/privileged/docker socket；服务端拒绝 candidate 写 evidence/acceptance 并记录审计。网络 ACL 是纵深防御，不替代不挂载和不同 UID/user namespace；不可信代码需要 seccomp/capability drop、资源限制、超时和无 secrets。holdout 不由候选可达的 API 返回原文，必要时 runner 只回传最小摘要。

## 5. v0 架构草图（推荐，不是外部证据）

组件：`API/relay`（鉴权+事件追加）、`ledger`（SQLite/Postgres，append-only transitions + derived state）、`scheduler`（poll/events、lease/heartbeat/timeout/idempotency）、`container runner`（Docker adapter）、artifact store（公开 acceptance、candidate、evidence、verdict 分区）、`human gate`（独立写入 decision）、只读 UI。实体：`Task`、`Round`、`Acceptance{public_hash,holdout_hash}`、`Attempt`、`Candidate{sha,base,acceptance_hash}`、`Run{lease,container_id}`、`Evidence{sha,runner_version}`、`Verdict{binding_hashes}`、`Transition`、`HumanDecision`、`AuditEvent`；均带 `schema_version`、owner、timestamps 和 idempotency key。

唤醒循环：事务追加事件 -> scheduler claim lease -> 生成最小 role token/挂载清单 -> `docker run`（ro/无 secrets/资源与网络限制）-> heartbeat/日志 -> artifact 校验并原子提交 -> 追加下一事件；崩溃时 lease expiry 重试，已有完整 hash artifact 则接续，不重复计数。状态机沿用 `dual-flywheel.md`：`proposed -> acceptance_frozen -> building -> candidate_ready -> verifying -> verdict_ready -> human_review -> adopted/rejected/deferred`，缺证据只能 inconclusive。

v0 明确延后：跨机器调度、自动 merge/release、常驻多租户服务、动态群聊/模型 speaker selection、Temporal/Restate/Inngest 迁移、强安全 sandbox 的完整证明。进入 P1 前必须实现容器隔离测试、ACL/egress 测试、崩溃恢复与并发提交测试；正式效果评估只纳入非-weak isolation 轮次。

## 6. 参考资料

1. MetaGPT: https://arxiv.org/abs/2308.00352（2023-08-01）。
2. ChatDev: https://arxiv.org/abs/2307.07924（2023-07-15）。
3. MAST / Why Do Multi-Agent LLM Systems Fail?: https://arxiv.org/abs/2503.13657（2025-03-17; v3 2025-10-26）。
4. Zheng et al., Judging LLM-as-a-Judge: https://arxiv.org/abs/2306.05685（2023-06-09; v4 2023-12-24）。
5. Microsoft Agent Framework 与 AutoGen migration: https://learn.microsoft.com/en-us/agent-framework/ 、https://learn.microsoft.com/en-us/agent-framework/migration-guide/from-autogen/（访问 2026-12-18）。
6. AutoGen SelectorGroupChat: https://microsoft.github.io/autogen/stable/user-guide/agentchat-user-guide/selector-group-chat.html（访问 2026-12-18，未验证运行）。
7. LangGraph interrupts/persistence: https://docs.langchain.com/oss/python/langgraph/interrupts 、https://docs.langchain.com/oss/python/langgraph/persistence（访问 2026-12-18）。
8. OpenAI Agents SDK handoffs: https://openai.github.io/openai-agents-python/handoffs/；Claude Code subagents: https://docs.anthropic.com/en/docs/claude-code/sub-agents（访问 2026-12-18）。
9. CrewAI: https://docs.crewai.com/（访问 2026-12-18，未验证运行）。
10. Temporal: https://docs.temporal.io/；Restate: https://docs.restate.dev/；Inngest: https://www.inngest.com/docs（访问 2026-12-18）。
11. Docker bind mounts: https://docs.docker.com/engine/storage/bind-mounts/；rootless security: https://docs.docker.com/engine/security/rootless/（访问 2026-12-18）。
