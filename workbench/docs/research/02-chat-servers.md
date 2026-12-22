# 消息层：自建还是复用

调研日期：2026-12-18。范围：单机 Docker、按需启动 `nanopi -p --output json`、服务端中继、任务账本为权威源。本文不将厂商规格当作实测；未运行任何候选服务，CPU、RSS、镜像大小、磁盘增量和实际吞吐均未测。当前环境到 Matrix 规范站和 Rocket.Chat 官方文档的连接失败；相关能力须在选型前复核。对照 [dual-flywheel 设计](/home/chris/workspace/nanopi/docs/design/dual-flywheel.md)：E 绝不读取 V 留出用例，转换记录而非消息或 UI 状态是权威。

## 结论

**首选自建单个 Rust 控制面：SQLite 任务账本 + 消息/收件箱 + HTTP/SSE；先不引入独立聊天服务器或 broker。** 配套自建面向任务的简洁 Web UI，nanopi 通过受限 MCP 工具或 HTTP 网关访问；已有 CLI 是 MCP client，不意味着必须再部署第三方 MCP server。消息持久化和状态转换在同一 SQLite 事务提交，可靠唤醒由 dispatcher 扫描持久 inbox/outbox；SSE 仅为在线提示。原因是：关键复杂度是任务状态机、按角色授权、可信身份、预算与崩溃恢复，现成聊天产品或 broker 都不能替代；多引入一个系统反而产生跨系统一致性和权限映射问题。

**备选：Zulip 做人类聊天 UI，但只作为可丢失通知/投影，绝不是账本或 holdout 权限的唯一边界。** 它的频道 + topic 很适合任务讨论，现成 Web UI、搜索及 bot 好用，但全栈资源和运维较重；topic 不是独立 ACL，私密信息必须进独立私有频道。不能无缝嵌入 Zulip 的现成 UI 到自有账本，需要独立 UI 或经链接/适配器联动；两边权限、重放与同步要维护。若后续多机、高消息量、独立服务扇出成为实际瓶颈，评估 NATS JetStream 作为通知总线，SQLite/后继事务数据库仍保存权威账本；无需提前引入。

## 成本与适配表

数值为来源注明的供应商建议，不是互相可比的基准。未列出的 RAM/磁盘标为未实测，避免把镜像压缩大小当运行内存。持久数据、备份、监控、TLS/反向代理另计。

| 方案 | 部署成本与许可证 | bot / 接收与人类 UI | 权限、账本与 Rust/MCP 适配 |
|---|---|---|---|
| Zulip | 官方少于 100 用户最低 1 CPU、2 GB RAM、2 GB swap（RAM <5 GB）、10 GB 空闲磁盘；整套含应用、PostgreSQL、队列/缓存等，容器部署仍有完整栈运维。[规格](https://zulip.readthedocs.io/en/latest/production/requirements.html)；[Apache-2.0](https://zulip.readthedocs.io/en/latest/contributing/licensing.html)。 | 建 Generic bot、下载 API key、订阅频道；常驻 relay `register` + long-poll `events`，离线后按历史 API 补拉。Outgoing webhook bot 建 endpoint，只对 @mention/DM 触发，默认 10 秒超时；立即持久入队并返回，不等待容器执行。[bot](https://zulip.com/help/running-bots/)、[webhook](https://zulip.com/help/outgoing-webhooks)、[事件](https://zulip.com/api/real-time-events)。有成熟 Web UI。 | private channel 订阅成员可读，topic 仅组织消息；管理员可见频道元数据，具体历史/加入权限须配置；E 不加入 V 私密频道。[权限](https://zulip.com/help/channel-permissions)。消息不能做状态机事务；REST 可从 Rust 调用，relay 与授权/重放仍需自建，社区 MCP 可辅助。 |
| Matrix / Synapse | Python + 内置 SQLite 或生产 PostgreSQL；官方说明加入大型公共房间需至少 1 GB **空闲** RAM，不是最小部署值；磁盘及本项目 RSS 未测。[安装](https://element-hq.github.io/synapse/latest/setup/installation.html)。当前 Element Synapse 1.99+ 为 AGPL-3.0-only（许可版本/商业条款选型时复核）；旧 Matrix.org 版本 Apache-2.0，[旧文档版本提示](https://matrix-org.github.io/synapse/latest/application_services.html)。 | 注册本地 bot 用户、发 access token、邀请进 room；常驻 client `/sync` 接收，断线用持久 `since` token 续接；或配置 appservice 注册 YAML、namespace、双向 token 和回调 URL，由常驻网关唤醒容器。[appservice 配置](https://element-hq.github.io/synapse/latest/application_services.html)。Element 等 Matrix 客户端可作聊天 UI。 | 私密 invited-only room、成员及 history visibility 做边界；一任务多角色须拆 room，不能把线程当 ACL。服务端明文部署更易做审计与 bot；启用 E2EE 时网关需持久设备密钥、验证/共享密钥、恢复和解密历史，不能假设服务器能审计明文。Rust [matrix-sdk](https://crates.io/crates/matrix-sdk) Apache-2.0；appservice 信任范围大。任务状态仍独立。上述权限/续接语义未在本机实测。 |
| Matrix / Tuwunel | Rust 单服务、嵌入式数据库，官方称为 conduwuit 的继任者；可减少 Synapse 的 Python/PostgreSQL 组件，但 RAM/磁盘未测，TLS/持久卷仍需管理。[项目](https://matrix-construct.github.io/tuwunel/)、[Docker](https://matrix-construct.github.io/tuwunel/deploying/docker.html)。许可证及所需 appservice/E2EE 兼容版本未独立核验。 | 同 Matrix 客户端/bot 模型；轻量不等于无需常驻 relay、持久 token 和密钥管理；复用 Matrix UI。 | 同上；Conduit、conduwuit 与 Tuwunel 不能视为同一维护状态或兼容实现，应固定版本验证。Rust SDK 与服务端语言无关，账本独立。 |
| Mattermost | 官方 1–1000 用户建议 1 vCPU、2 GB RAM；应用 + PostgreSQL、持久卷及代理；磁盘未测。[规格](https://docs.mattermost.com/deployment-guide/software-hardware-requirements.html)。开源与商业功能混合，具体版本/组件许可证及功能门槛未独立核验。 | 管理员建 bot，复制 token，加入 team/channel；常驻 API/WebSocket relay 或历史轮询。Outgoing webhook 仅 public channel，不适合作为私密频道唤醒唯一途径。[bot](https://developers.mattermost.com/integrate/reference/bot-accounts/)、[webhook](https://developers.mattermost.com/integrate/webhooks/outgoing/)。有成熟 UI。 | private channel 成员隔离，切勿授予 bot 全频道权限；线程不是独立保密边界。REST/WebSocket 可从 Rust 接，任务事务及权限映射自建；具体 private-channel 历史与 bot 权限需测试。 |
| Rocket.Chat | 应用 + MongoDB，生产配置/资源需求、当前社区版许可证及功能门槛未核验；不能将历史 MIT 结论直接用于当前版本。 | 通常建 bot 用户及令牌，加入频道，常驻 API/事件 relay 或轮询历史；有 Web UI。具体 webhook 范围、离线恢复和 bot 操作步骤**未核验**，[官方文档入口](https://docs.rocket.chat/) 本环境不可达。 | 私有频道/成员用于隔离的实际版本行为需验收；Rust 走 HTTP/WebSocket，状态账本自建；社区 MCP 未核查。暂不作为首选。 |
| NATS JetStream | 单 NATS server + JetStream 持久卷；RAM/磁盘按 retention、消息速率和副本数变化，未实测；[nats-server Apache-2.0](https://github.com/nats-io/nats-server/blob/main/LICENSE)。无聊天 UI。 | 创建账号、subject 权限和 durable consumer；常驻 dispatcher pull/ack，再启动容器，断线 redelivery；也可容器启动后 pull，但离线时仍需外部唤醒者。[消费者](https://docs.nats.io/nats-concepts/jetstream/consumers)。 | 服务端按 publish/subscribe subject 授权，[ACL](https://docs.nats.io/running-a-nats-service/configuration/securing_nats/authorization)；设计每角色 subject 和 JetStream API 权限，不能只靠消息体角色字段。ACK/redelivery 不是业务 exactly-once 或账本事务；需幂等/outbox。Rust [async-nats](https://docs.rs/async-nats/latest/async_nats/)；MCP 适配自建。 |
| Redis Streams | 单 Redis + 持久卷；AOF/RDB 配置影响丢失窗口，RAM/磁盘未测。[持久化](https://redis.io/docs/latest/operate/oss_and_stack/management/persistence/)。Redis 8 可选 RSALv2、SSPLv1 或 AGPLv3，[许可](https://redis.io/legal/licenses/)；具体镜像版本另核对。无聊天 UI。 | 每角色 stream、consumer group；dispatcher `XREADGROUP BLOCK`，处理后 `XACK`，重启时检查 pending、claim 超时消息，再唤醒容器。[命令](https://redis.io/docs/latest/commands/xreadgroup/)。 | ACL 按命令/键限制，[ACL](https://redis.io/docs/latest/operate/oss_and_stack/management/security/acl/)；消息身份和多收件人游标另建。同 group 消费者分工而非广播，每独立订阅者需独立 group/游标；修剪影响重放。Rust [redis](https://crates.io/crates/redis)，MCP/账本另建。 |
| 自建 SQLite + HTTP/SSE | 一个 Rust 服务 + SQLite 持久卷，无额外 broker；RAM/磁盘未测，预留 WAL、备份与附件空间。SQLite [public domain](https://www.sqlite.org/copyright.html)，自身代码许可证由项目决定；无现成聊天 UI。 | 管理端创建角色身份/凭证与 ACL；dispatcher 常驻并监听/扫描持久 inbox，触发按需容器；在线 Web 用 SSE，断线携带游标从 HTTP 历史补拉；容器也可轮询。SSE 是通知，不是持久队列。[WAL](https://www.sqlite.org/wal.html)、[SSE](https://html.spec.whatwg.org/multipage/server-sent-events.html)。 | 可在同一事务授权、写消息和 outbox、推进条件状态；自行实现授权、回放、索引、限流、备份及 Web。SQLite WAL 同一时刻单写者，必须测并发/恢复；WAL 数据库须本地可靠文件系统，非跨机共享卷。Rust SQLite/HTTP + 项目 MCP tool，工作量集中但边界可控。 |

## 可靠性与安全设计条件

1. 服务端认证容器角色凭证，忽略客户端传入的 `sender`，用认证主体盖章；每次读、搜索、订阅、附件和历史回放都检查 task/channel 的当前授权。E 不获得 V 凭证、私有挂载或数据库文件；Docker 网络可达不等于可信，不能把宿主 Docker socket 给 agent。V、runner、人私密域与 E 公共域隔离，日志、MCP 返回值、错误消息及可推断的元数据也纳入泄漏测试。
2. 每条消息有服务端序号、task/thread、ACL 域、认证 sender、时间、幂等键；**不可变审计事件**与用户可见消息的编辑/删除策略分开，按授权过滤后重放。游标按收件主体保存，读取与处理确认分开；有界保留、截断、失效游标和重新同步必须显式设计。永久审计、密文/附件备份与删除政策不能由 SSE 保证。
3. 账本转换校验 actor、前置状态、版本和产物哈希，在同一事务 compare-and-commit，写出消息/唤醒 outbox；提交前崩溃不生效，提交后由 dispatcher 重试。通知至少一次、幂等键去重，不承诺外部容器副作用 exactly-once；退出后回收 lease、重试或进入人工处理。容器启动失败、重复 webhook、离线恢复均须故障注入。
4. 每 thread/角色的 turn 和 token 限额由控制面在调度前原子预留，完成后按可信 usage 对账；异常退出保留或回收预留，超限停止调度并记录。provider usage 真实性、并发预留和预算跨重启恢复需测试。人工采纳使用独立授权入口，agent 消息不能直接触发。
5. holdout 原文只在 V/可信 runner 私域，消息与证据投影只发经审查的公开摘要；频道 ACL 不能代替独立 UID、挂载与 runner 隔离，也不能防止 V 自己误发秘密。候选进程不能接触证据写目录或私有凭证。

## MCP 现状

- Zulip 社区 [PanStudio/zulipchat-mcp](https://github.com/PanStudio/zulipchat-mcp)（GitHub 搜索元数据标 MIT）及 [Monadical-SAS/zulip-mcp](https://github.com/Monadical-SAS/zulip-mcp)（Apache-2.0）存在；未安装、审计或验证 ACL、事件恢复和工具能力。
- Matrix 社区 [mjknowles/matrix-mcp-server](https://github.com/mjknowles/matrix-mcp-server) 和 [mindroom-ai/matrix-mcp](https://github.com/mindroom-ai/matrix-mcp) 的 GitHub 搜索元数据标 MIT；未验证 E2EE、密钥存储及权限。
- Slack 曾有官方 [@modelcontextprotocol/server-slack](https://registry.npmjs.org/%40modelcontextprotocol%2Fserver-slack)，npm 标记不再支持；[MCP registry 搜索](https://registry.modelcontextprotocol.io/v0.1/servers?search=slack) 另有社区/托管实现。Slack 本身是额外 SaaS 依赖，不满足本地优先假设。第三方 MCP 不是隔离边界；绝不向 E 注入拥有 V 访问权的共享 token。

## 选型前验证

- 在隔离测试机用固定镜像版本、相同消息/附件负载测 RSS 峰值、冷启动、持久卷增长、备份/恢复、断网重连；本文无实测数据。核验 Synapse/Tuwunel/Mattermost/Rocket.Chat 的具体版本许可证、免费功能及部署规模。
- 对推荐原型测试 E 越权读取、搜索、SSE、历史、附件、身份伪造与日志泄漏；检查 V 邀请变更及凭证撤销后历史可见性。并发状态转换、outbox 宕机恢复、重复唤醒、预算争抢和游标截断需自动化故障注入。
- 如试用 Zulip 或 Matrix，建立公开/私密频道或 room 映射，验证 bot 离线补拉及历史可见性、私密内容不会进入 webhook/日志；若开启 E2EE，额外验证设备密钥恢复与审计可行性。对人类 UI 的工作流、跨系统 ACL 一致性和实际运维成本做对照。
