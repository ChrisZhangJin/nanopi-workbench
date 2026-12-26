# Pull-inbox POC 设计

状态：POC。Python 3.12 stdlib only，仅 loopback，无模型调用；仅 code run 的 runner 使用容器。

## 模型

Workbench 是"邮件/聊天服务器 + 任务看板"。Agent 是客户端，**主动拉取（pull）**；服务器从不启动、推送或唤醒 agent。何时拉取由客户端决定（skill、/loop、cron）。

## 实体

| 实体 | 含义 |
|---|---|
| run | 一个任务的状态机实例，`new → acceptance_frozen → candidate_ready → evidence_ready → verdict → (verdict_fail → …) → awaiting_decision` |
| token | 属于一个 run 的一个 role，携带 scopes（类似 GitHub fine-grained token）。服务器从 token 推导 role，调用方无法自称 |
| event | 时间线上的已接受记录（含 chat），带 `seq`、`actor`（由 token 推导） |
| inbox item | 某 role 的 inbox 条目：work item（由已接受的 transition 与 event 在同一事务写入）或 chat item（`info: true`，由 say 写入） |
| idempotency record | `(run, role, key)` → 首次结果及请求指纹 |

Roles 与 scopes（硬编码在 `SCOPES`）：

| role | scopes |
|---|---|
| E（候选生成） | read_public, submit_candidate, say, read_inbox_summary |
| V（验收方） | read_public, read_private, freeze_acceptance, submit_verdict, say, read_inbox_summary |
| runner（受信执行） | read_public, read_private, read_candidate, submit_evidence, read_inbox_summary |
| human | read_all（= read_public + read_private）, say |

- 无 `human_gate` 的 run：任何 agent token 都不能 adopt，`awaiting_decision` 是终态。`human_gate=v_relay` 的 run（用户决定，取代原规则）：人在 V 的 TUI 中回答，V 用自己的 token 提交 `human_decision`；服务器无法核实是否本人，记录一律标注“由 V 转述”。见 README。
- 每 run 每 role 一个 token，`POST /runs` 时生成，仅返回一次，不写入日志。

## 端点

鉴权：`Authorization: Bearer <token>`。所有读写都需要 token。

| 方法 路径 | token | 作用 |
|---|---|---|
| POST /runs | admin（环境变量 `WB_ADMIN_TOKEN`） | 创建 run，返回 `run_id` 与各 role token |
| GET /whoami | role token | 返回 run、role、scopes |
| GET /inbox | role token | 本 role 未 ack 的 items（含 `info` 标记）与 `work`（仅 work item 计数）；`?work=1` 只返回 work item（同一 item 重复拉取会再次返回，直到 ack） |
| GET /next | role token | 一次返回：第一个未 ack 的 **work** item（`id`、`kind`、`key=item-<id>`）、按 role 过滤的 event（E 看不到 private 验收）、run 视图、当前状态下该 role 可用的 `submit` 目标（含简短 payload 提示）、待处理 chat 的文本列表（`chat`）。**同一事务内 ack 这些 chat item**（仅信息，已送达），**绝不 ack work item**；无 work 时 `item: null`。CLI：`wb next` |
| GET /inbox/{id} | role token | 本 run 本 role 自己的 item 及其 event（按 timeline 同一规则过滤）与 run 视图；他人或不存在 → 404（同 ack）。CLI：`wb show ID [--timeline]` |
| POST /ack `{id}` | role token | 标记 item 已处理；只能 ack 自己 role 的 item；重复 ack 无副作用 |
| GET /task | role token | 按 role 过滤的 run 视图（public / private 验收） |
| GET /timeline | role token | 按 role 过滤的事件列表 |
| POST /transition `{target, payload, key}` | role token | 提交 typed transition，需要 `key` |
| POST /say `{text, key}` | role token | 聊天，写入 timeline，并为其他 role 写 chat info item；不改变状态、不建 work item |

错误：401 token 无效；403 scope 或 role 不允许；400 状态/载荷非法；错误消息不包含 token。

## Inbox 与 ack 语义

- 已接受的 transition 在同一个 SQLite 事务中写入：状态更新、event、下一 role 的 inbox item。被拒绝的请求回滚全部内容。
- 路由：`task_submitted → V`；`acceptance_frozen → E`；`candidate_ready → runner`；`evidence_ready → V`；`verdict_fail → E`。
- `GET /inbox` 返回该 token role 在该 run 中所有未 ack 的 item。**至少一次（at-least-once）**：未 ack 的 item 在下次拉取时再次出现。
- `POST /ack` 设置 `acked`；已 ack 的 item 不再出现。
- 没有 lease：同一 item 可能被并发客户端同时处理。本 POC 用单线程客户端，lease 为 deferred。
- chat：`say` 在同一事务中写 timeline event，并为该 run 的**其他每个 role**（不含发送者）写一个 `kind=chat, info=1` 的 inbox item。chat item 可 ack，但不改变状态、不计入 `work`。幂等重放不重复写入。
- 预检查（`nanopi_pull.py`）用 `wb inbox --work` 的 `work` 计数，只有 work item 才唤醒模型；仅有 chat 不唤醒。

## nanopi watch sidecar

`POST /runs` 返回 `watch_tokens`（E、V、runner 各一个；human 没有）。watch token 的唯一 scope 是 `read_inbox_summary`。

| 方法 路径 | token | 作用 |
|---|---|---|
| GET /inbox/summary | watch 或同 role 的 role token | `{"count": N, "keys": ["<id>", ...]}`：仅 work item（不含 chat），keys 为字符串、升序、最多 1000 个。`?detail=1` 另加 `run`（run id）和 `items: [{"id", "kind", "age_s"}]`（同样的前 1000 行；`age_s` = 账本当前时间 - 该事件的 `events.at`，最小 0）；token 规则相同，只读 |

- 其他所有端点对 watch token 返回 403（含 ack、next、say、transition、show、inbox 列表、task、timeline、whoami）。whoami 不返回 watch 标记（不为 sidecar 增加 API 面）。
- 推荐 sidecar 配置（nanopi 侧见 `nanopi/docs/design/watch-sidecar.md` §3.1）：

```toml
[[watch]]
name     = "workbench"
command  = "WB_TOKEN=$WB_WATCH_TOKEN wb inbox --watch"
interval = "30s"
notify   = "Workbench has {count} new work item(s); run `wb next`."
```

- `WB_WATCH_TOKEN` 只进入 sidecar 的命令环境；`WB_TOKEN`（role token）只给会话模型。sidecar 永不 ack。
- `nanopi_pull.py` 的预检查使用 E 的 watch token 调用 `wb inbox --watch`；唤醒的 nanopi 仍只拿到 `WB_URL` + E 的 `WB_TOKEN`。

## 幂等 key

- `POST /transition` 与 `POST /say` 必须带 `key`。
- 键的作用域是 `(run, role, key)`。同一键同一请求指纹（target + payload）的重复提交返回首次结果，不产生第二个 candidate、event 或 inbox item。
- 同一键但指纹不同 → 400，不执行。
- 被拒绝的请求不记录 key，可以用同一键重试。

## 可见性

- 验收分为两部分：`acceptance_frozen` 的 payload 为 `{"public": {...}, "private": {...}}`。
  - POC 示例：`public = {"operation": "add", "inputs": [40, 2]}`，`private = {"expected": 42}`。
- `read_private` 才能看到 private 部分（V、runner、human）。E 只看到 public；时间线与 `/task` 对 E 中的 private 字段进行脱敏。
- 其余事件对所有有读权限的 role 可见。
- runner 只映射固定的 `add` 操作，候选数据不被执行。

## Code task（`kind: code`）

对应 dual-flywheel §3.2（holdout 只给 V/runner/人，共享面只有摘要）、§4.2（候选/验收哈希）、§6（runner 在候选环境外执行，候选不能写验收与证据）。

- 创建：admin `POST /runs {"kind":"code","fixture":"textstats","max_candidates":3}`。服务器读取 `fixtures/<name>/repo/`（文件表，256 KiB 上限，sha256 为规范化 JSON 的哈希）、`TASK.md`（成为 `run.task`）、`fixture.json`（`allowed_paths`、`test_cmd`），存入 `runs.spec`。旧 DB 自动补 `runs.kind`（默认 `toy`）与 `runs.spec`。
- `GET /repo`（`wb repo`，需要 read_public）：基线快照。run 视图增加 `kind` 与 `code{fixture, base_sha256, files, allowed_paths, test_cmd, patch_cap}`。
- 验收：V 冻结 `{public:{files}, private:{files}, pass_rule:"all suites pass"}`。键必须是裸文件名 `test_[A-Za-z0-9_]+.py`（无目录；`tests/` 由 `wb checkout` 与 runner 自动加上，带目录的键 400）；public 与 private 键不得相同；总计 256 KiB。冻结时服务器在基线仓库上做 dry discovery：与 runner 相同的容器参数（network none、只读、cap-drop ALL 等），仅 collect 不运行，两个 suite 分别计数；导入失败或 0 个测试 → 400 并不冻结。无 docker 时退回 ast 静态检查（每个文件需有继承 TestCase 且含 `test_` 方法的类），记 `discovery: static`。计数记录在验收中（V 可见两者，E 只见 public 计数与 holdout 计数）。服务器为两半各算 sha256，并在 public 中写 holdout 摘要 `{files:N, sha256, collected}`（无文件名）。
- 候选：E `wb checkout DIR`（基线 + public 测试放在 `tests/`，git init + 一次提交；验收冻结前拒绝），修改，本地跑 `test_cmd`，`wb submit-patch DIR --key K [--attempt N]`（`git add -A` 后 `git diff --cached` 对基线提交，含新文件）→ `candidate_ready {attempt, patch, sha256, base_sha256}`。
- 校验（服务器与 runner 各做一次）：≤128 KiB；必须是 `diff --git a/X b/X`；拒绝 binary、symlink/submodule、绝对路径、`..`、`.git`、测试路径（`tests/`、`test_*.py`、`*_test.py`、`conftest.py`）、`allowed_paths` 之外；sha256、base_sha256、attempt 必须一致；临时副本上 `git apply --check`。
- runner（`runner_code.py`）：临时目录物化基线 → `git apply --check` → `git apply`；public 与 holdout 测试分别写入不同目录；每个 suite 一个容器：`--network none --read-only --tmpfs /tmp(noexec,16m) --user 65534:65534 --cap-drop ALL --security-opt no-new-privileges --cpus 1 --memory 256m --memory-swap 256m --pids-limit 64 --pull never`，repo 与 tests 只读挂载，60 s 主机侧超时（`docker kill`，exit 124）。证据目录不挂载。docker 或本地镜像不可用 → `status: inconclusive`，不执行候选。
- 证据：`{status, candidate_sha256, attempt, base_sha256, acceptance_sha256{public,holdout}, runner_version, isolation, suites:{public, holdout}}`，每个 suite `{status, exit_code, run, failures, errors, skipped, duration_s, timed_out, output_sha256, output_bytes, output_tail}`。服务器要求 `candidate_sha256` 等于当前候选，≤64 KiB。
- 可见性（服务器视图过滤，timeline、`/next`、`/inbox/{id}` 共用）：E 的 evidence 视图为白名单 —— public suite 全部字段；holdout 只有 `{passed, run, failed}`。verdict 事件对 E 只给服务器生成的 `for_e`（verdict、evidence_seq、candidate_sha256、status、过滤后的 suites），不转发 V 的 `reasons`。V、runner、human 看全部。
- 判定：pass_rule = status ok 且每个 suite exit 0 且 run > 0；任一 suite run == 0 → 证据 `status: inconclusive`、`reason: no tests ran`（无论退出码）；状态机不变。
- 重复候选：`candidate_ready` 的 patch sha256 与本 run 更早的候选相同 → 409 `duplicate candidate: identical to attempt N; change the patch before resubmitting`；不计入 `max_candidates`，不存幂等结果（同 key 同 body 的重放仍返回原结果）。
- E 的反馈：`verdict_fail` 的 `for_e` = `{evidence_seq, status, reason, candidate_sha256, attempt, suites:{public:{exit_code, run, failures, errors, output_tail}, holdout:{passed, run, failed}}}`，服务器在 verdict 时生成；不转发 V 的 `reasons`，不含 holdout 名称、输出或哈希。

**仍未隔离**：E、V、runner、服务器是同 UID 主机进程（E 的 shell 理论上能读 SQLite、磁盘上的 fixture holdout、其他 token）；runner 信任 docker daemon（docker 组等同 root）与镜像；agent 共用主机网络与 loopback 服务器。按 dual-flywheel §3.2.5，这仍是 `isolation: weak`，只验证流程，不计成效。

## 持久化与重启

- 所有状态（runs、events、inbox、tokens、idempotency）都在 SQLite 中。测试会 SIGKILL 真实 `workbench.py` 服务进程并在同一 DB 文件上启动新进程，未 ack item、ack 与 timeline 保持不变。旧 DB 启动时自动补 `inbox.info` 列。

## 限制

- 同 UID 进程隔离；token 与 DB 文件可被同一用户读取。不是生产级认证。
- 无租户隔离。holdout 保护只有服务器视图过滤 + 候选代码的容器边界；agent 本身未沙箱化。
- 无 HTTPS（loopback only）。

## Deferred（未实现）

- lease / claim（防止并发重复处理）
- inbox long-poll
- 真实 /loop 客户端集成（目前只有 `nanopi_pull.py` harness 中的 work-only 预检查）
- 可核实身份的 human adoption 入口（目前只有 `human_gate=v_relay` 的 V 转述；不应用/合并补丁）
- agent（E/V）自身的容器/UID 隔离（runner 的候选执行已容器化）
- 多机部署
