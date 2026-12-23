# 任务（第 2 轮）：明确两个飞轮的共享区（任务记录、实验记录、问题单）

## 背景

总目标是让 Workbench 自我迭代。第 1 轮已为各阶段提供模板（flywheel-v2）。本轮规定 E、V 两个飞轮之间的共享区：有哪些记录、谁可读写、哪些内容不能给 E 看。

现状：任务、方案、候选、证据、判定都在 `events` 表里，但没有统一的记录结构；问题只能写在聊天里，没有状态，也没有归属。

设计原则：

- 任务记录和实验记录从现有 `runs`、`events` 推导，不另存副本。
- 只有问题单需要新的存储，且只追加。
- 问题单属于单次运行（run），不跨运行共享。`wb-start.sh` 每次启动都使用新账本，所以本轮的问题单**不会**自动带到下一轮；跨账本的导出和导入留给第 4 轮，本轮不做。

## 要求

### 1. 读写权限

| 角色 token | 任务记录、实验记录 | 问题单：读 | 问题单：写 |
|---|---|---|---|
| E | 可读 | 仅 `shared` | 可新建、可更新 |
| V | 可读 | 全部 | 可新建、可更新 |
| human | 可读 | 全部 | 可新建、可更新 |
| runner | 可读 | 全部 | 403 |
| observer、watch | 403 | 403 | 403 |

- 在 `SCOPES` 中为 E、V、human 增加 `write_ticket`；runner 不加。能否读 `v_only` 问题单，由现有的 `read_private` 判断。
- 任务记录和实验记录没有写接口，只能随现有状态转移产生。
- token 只能访问自己所属的运行。

### 2. 任务记录

`Ledger.task_record(token)`，路由 `GET /records/task`，命令 `wb record task`。所有可读角色得到相同内容：

```json
{"task": {"run_id": "ab12cd34ef56", "kind": "code", "task": "任务全文", "state": "plan_ready",
  "fixture": "textstats", "base_sha256": "…", "workflow": "flywheel-v2", "human_gate": "v_relay",
  "candidates": 0, "max_candidates": 3, "created_at": 1.0, "updated_at": 3.0,
  "history": [{"seq": 1, "kind": "task_submitted", "actor": "human", "at": 1.0}]}}
```

- `workflow` 是工作流 id 字符串；`fixture`、`base_sha256`、`workflow`、`human_gate` 没有值时为 `null`。
- `history` 按 `seq` 升序列出本运行除 `chat` 外的全部事件，每项只有 `seq`、`kind`、`actor`、`at`，不含 payload。
- `created_at` 取 `runs.created`，`updated_at` 取 `history` 最后一项的 `at`。

### 3. 实验记录

`Ledger.experiment_records(token)`，路由 `GET /records/experiments`，命令 `wb record experiments`。每次尝试一条，按 `attempt` 升序，所有可读角色得到相同内容：

```json
{"experiments": [{"attempt": 1,
  "plan": {"hypothesis": "…", "approach": "…", "verification": "…"},
  "change": {"seq": 4, "sha256": "…", "paths": ["textstats/core.py"], "bytes": 512},
  "evidence": {"seq": 5, "status": "ok",
    "public": {"exit_code": 0, "run": 3, "failures": 0, "errors": 0},
    "holdout": {"passed": false, "run": 4, "failed": 1}},
  "verdict": {"seq": 6, "verdict": "fail", "summary": "公开的判定摘要"},
  "decision": null}]}
```

- `plan` 对应假设，`change` 对应改动，`evidence` 对应证据，`verdict` 与 `decision` 对应结论。
- 从 `plan_ready` 被接受起就有该次尝试的记录；尚未发生的部分为 `null`。没有尝试时返回空数组。
- 没有工作流的 code 运行从 `candidate_ready` 起有记录：`plan` 取候选中的 `plan`，没有则为 `null`；`verdict.summary` 没有时为 `null`。
- `change.bytes` 是补丁的 UTF-8 字节数。记录不含补丁正文。
- `evidence.public` 固定为以上四个键，证据中缺少的值为 `null`；`evidence.holdout` 固定为以上三个键，算法与现有 `_suite_for_e` 相同。
- `decision` 来自 `adopted`、`rejected`、`decision_rejected` 事件，形如 `{"seq": 7, "outcome": "adopted", "reason": ""}`，`outcome` 为事件名。
- 不得包含 V 的 `reasons`、人的原话 `human_reply`、套件输出、输出哈希或任何 holdout 名称。
- toy 运行返回空数组。

### 4. 问题单的字段

| 字段 | 取值 |
|---|---|
| `id` | 服务端生成的随机字符串，不得是递增编号（否则 E 可推断出隐藏问题单的存在） |
| `run_id` | 所属运行，由 token 决定 |
| `title` | 非空字符串，最多 200 个 UTF-8 字节 |
| `body` | 非空字符串，最多 8192 个 UTF-8 字节 |
| `source` | `task`、`experiment`、`review`、`human`、`other` |
| `severity` | `low`、`medium`、`high`、`critical` |
| `owner` | 归属环：`E` 或 `V` |
| `visibility` | `shared`（E 可见）或 `v_only`（E 不可见） |
| `attempt` | 关联的尝试编号，或 `null` |
| `status` | `open`、`in_progress`、`resolved`、`closed`；新建时为 `open` |
| `created_by` | 新建者角色 |
| `created_at`、`updated_at` | 首条、末条历史的时间 |

- 「非空」指去掉首尾空白后仍有内容；保存时保留原文。
- 除 `status` 外，字段新建后都不可修改。写错时关闭原单，另建新单。

### 5. 新建问题单

`Ledger.create_ticket(token, fields, key)`，路由 `POST /tickets`，请求体为 `fields` 各字段加 `key`：

```json
{"title": "空输入时报错", "body": "复现步骤…", "source": "experiment", "severity": "high",
 "owner": "E", "visibility": "shared", "attempt": 1, "key": "t-1"}
```

返回 `{"ok": true, "id": "…", "status": "open"}`。

- `title`、`body`、`source`、`severity`、`owner` 必填；`visibility`、`attempt` 可省略。其他字段返回 400。
- `visibility` 省略时，E 新建的为 `shared`，V 和 human 新建的为 `v_only`。E 传 `v_only` 返回 403。
- `owner` 为 `E` 且 `visibility` 为 `v_only` 时返回 400（E 看不到归自己处理的问题单）。
- `attempt` 须为整数（布尔值不算），且在实验记录中已存在，否则返回 400。省略或传 `null` 表示不关联。

### 6. 读取问题单

- `Ledger.tickets(token, status=None)`，路由 `GET /tickets` 或 `GET /tickets?status=open`，返回 `{"tickets": [问题单, …]}`，按新建先后排列，每项含第 4 节全部字段，不含 `history`。`status` 不在四个取值内时返回 400。
- `Ledger.ticket(token, ticket_id)`，路由 `GET /tickets/<id>`，返回 `{"ticket": {第 4 节全部字段, "history": […]}}`。

`GET /tickets` 的返回示例（`GET /tickets/<id>` 的 `ticket` 在此基础上多一个 `history`）：

```json
{"tickets": [{"id": "9f3c0a7be1d2", "run_id": "ab12cd34ef56", "title": "空输入时报错", "body": "复现步骤…",
  "source": "experiment", "severity": "high", "owner": "E", "visibility": "shared", "attempt": 1,
  "status": "in_progress", "created_by": "V", "created_at": 1.0, "updated_at": 2.0}]}
```

`history` 按时间升序，每项的键固定如下，新建项的 `note` 为 `null`：

```json
[{"op": "create", "actor": "V", "at": 1.0, "status": "open", "note": null},
 {"op": "update", "actor": "E", "at": 2.0, "status": "in_progress", "note": "开始处理"}]
```

`status` 是该项写入之后的状态。

### 7. 更新问题单

`Ledger.update_ticket(token, ticket_id, fields, key)`，路由 `POST /tickets/<id>`，请求体如 `{"status": "resolved", "note": "已处理空输入", "key": "t-2"}`，返回 `{"ok": true, "id": "…", "status": "resolved"}`。

- `status` 与 `note` 至少给一个；其他字段返回 400。只给 `note` 表示评论，状态不变。
- `note` 为非空字符串，最多 4096 个 UTF-8 字节。改为 `resolved` 或 `closed` 时必填。
- E、V、human 可以评论自己可见的任何未关闭问题单。

只允许以下状态转换，其余（包括转换到当前状态）返回 400：

| 从 | 到 | 谁可以 |
|---|---|---|
| `open` | `in_progress` | 归属环、human |
| `in_progress` | `open` | 归属环、human |
| `in_progress` | `resolved` | 归属环、human |
| `open` | `closed` | V、human |
| `resolved` | `closed` | V、human |
| `resolved` | `in_progress` | V、human |

- 转换合法但角色不符时返回 403。即 E 可以声明已解决，但只有 V 或 human 能确认关闭或退回。
- `closed` 是终态，之后的任何更新（包括评论）返回 400。

### 8. 存储与幂等

- 新表 `ticket_events`，列为 `seq`（自增主键）、`run_id`、`ticket_id`、`op`、`actor`、`payload`、`at`，用 `CREATE TABLE IF NOT EXISTS` 建立。问题单的当前状态由该表推导，不另存。
- 只追加：用 SQLite 触发器拒绝对该表的 `UPDATE` 和 `DELETE`（抛出 `sqlite3.IntegrityError`）。
- `key` 必填，沿用现有 `idem` 表：同一角色用同一 `key` 重发相同请求时，返回首次的结果且不新增历史，即使问题单此后已关闭；同一 `key` 用于不同请求时返回 400。
- 以 `item-` 开头的 `key` 返回 400，因为这类键会被现有逻辑当作工作项回执。
- 历史与幂等结果在同一次提交中写入；请求失败时两者都不写入。
- 问题单的读写与运行状态无关，运行结束后仍可使用。它不改变运行状态，不写 `events`、`inbox`、`activity`，也不改变 `wb next`、`/timeline` 和看板接口的结果。

### 9. 防止 holdout 泄露

`v_only` 问题单对 E 完全不可见：列表中不出现；按 id 读取或更新时返回 404，错误信息与 id 不存在时完全相同。

对 V、human 写入 `shared` 问题单的 `title`、`body`、`note`，服务端逐个字段检查，命中则返回 400，且什么都不写入。错误信息包含字段名和 `holdout`，不复述命中的内容。检查由以下函数完成：

`holdout_leak(text, public, private, evidence)`，位于 `workbench.py`，返回 `bool`。`public`、`private` 是冻结验收的两部分（形如 `{"files": {文件名: 内容}}`，未冻结时为 `None`），`evidence` 是本运行全部 `evidence_ready` 的完整 payload 列表。满足任一条即为 `True`：

1. **名称**：出现私有文件名、去掉 `.py` 的文件名、私有文件中 `def test_…` 的函数名，或名称含 `test`（不分大小写）的类名。不分大小写，按完整标识符匹配，前后不得紧邻 ASCII 字母、数字或下划线，因此紧邻中文时也要命中。公开文件中同样存在的名称不算。
2. **哈希**：出现连续 12 位以上的十六进制串，且它是以下任一 sha256 的子串（不分大小写）：`private` 的 `sha256`、每个私有文件内容的 sha256、证据中 holdout 套件的 `output_sha256`。
3. **原文**：包含私有文件内容或 holdout 套件 `output_tail` 中的某一行。该行去掉首尾空白后至少 20 个字符，且含字母或数字。公开文件内容或公开套件 `output_tail` 中同样存在的行不算。

例如私有文件为 `test_hidden.py`，内含 `def test_empty_input`：

- `"失败于test_empty_input用例"` 为 `True`
- `"空输入未处理"` 为 `False`
- `"test_empty_input_extra"` 为 `False`

`private` 缺少 `files` 或 `sha256`、证据缺少套件（如 toy 运行）时，跳过对应检查，不得抛出异常。

此外：

- E 读取时重新检查。V 或 human 写的字段若此时命中（例如问题单写于冻结之前），该字段替换为 `[已屏蔽]`，其余字段照常返回。库中原文不变，V 仍看到原文。
- E 自己写的内容不检查、不屏蔽，也不因此报错。否则 E 可以借报错试探隐藏测试的名称。
- 该检查只能拦截照抄，拦不住改写后的描述，所以 V 新建的问题单默认为 `v_only`，公开的内容由 V 负责。

### 10. 错误码

沿用 `WBError` 和 `{"error": "…"}`。按下列顺序检查，返回最先遇到的错误（请求体无法解析为 JSON 时，沿用现有行为，先于鉴权返回 400）：

1. 401：token 无效。
2. 403：角色不能使用该接口。
3. 400：字段缺失、多余、类型或取值不对，`key` 缺失或非法，请求体不是 JSON 对象。E 传 `v_only` 在此步返回 403。
4. 重复的 `key`：返回原结果，或因请求不同返回 400。
5. 404：问题单不存在、属于其他运行或对调用者不可见。
6. 400：已关闭或状态转换不合法。
7. 403：转换合法但角色不符。
8. 400：命中 holdout 检查。

示例（`error` 的文字仅供参考，另有写明的除外）：

| 请求 | 结果 |
|---|---|
| runner 调用 `POST /tickets` | 403 `{"error": "runner may not write tickets"}` |
| V 新建时 `severity` 为 `urgent` | 400 `{"error": "severity must be low, medium, high or critical"}` |
| E 读取 `v_only` 问题单或不存在的 id | 404 `{"error": "no such ticket"}` |
| E 把 `open` 改为 `resolved` | 400 `{"error": "invalid ticket transition open -> resolved"}` |
| E 把 `resolved` 改为 `closed` | 403 `{"error": "E may not move a ticket from resolved to closed"}` |
| V 的 `shared` 问题单 `body` 含隐藏测试名 | 400 `{"error": "body contains holdout content"}` |

### 11. `wb` 命令

```
wb record task
wb record experiments
wb ticket list [--status S]
wb ticket show ID
wb ticket new --title T --body T --source S --severity S --owner E|V [--visibility V] [--attempt N] --key K
wb ticket update ID [--status S] [--note T] --key K
```

示例：

```
$ wb ticket update 9f3c0a7be1d2 --status in_progress --key t-3
{
  "id": "9f3c0a7be1d2",
  "ok": true,
  "status": "in_progress"
}
$ wb ticket show nope        # stderr，退出码 1
wb: error: HTTP 404 on GET /tickets/nope: no such ticket
```

- 成功时在 stdout 输出对应路由返回的 JSON（沿用现有 `emit` 的缩进和键排序），退出码 0。
- 服务端拒绝时沿用现有格式：错误写到 stderr，stdout 为空，退出码 1。取值由服务端校验，`wb` 不用 `choices` 限制。
- 在 `wb` 文件开头的说明中补充这些命令。

### 12. 模板与文档

- 只可修改 `workflow/contracts/v2/` 下的 E1、E4、V4、V5 四份模板，`flywheel-v2.json` 不变：
  - E1、E4 写明用 `wb ticket list` 和 `wb record experiments` 查看问题单与实验记录；
  - V4、V5 写明用 `wb ticket new` 记录问题，涉及 holdout 的必须用 `v_only`。
- 模板仍须通过 `validate_contract`；V5 的 `implemented` 保持 false，不新增事件或状态。
- 新增 `workbench/docs/guides/shared-area.md`，用中文写明三类记录、权限表、状态转换表、holdout 规则，以及问题单不跨运行。

## 兼容

- 旧账本可直接打开，自动建立新表；其中的运行可读任务记录和实验记录，也可新建问题单。
- 没有工作流的运行、v1 运行和 toy 运行的现有行为不变。
- 不得改动 `workflow/flywheel-v1.json`，也不得改动 `workflow/contracts/` 下现有的五个文件。
- 修改 v2 模板会改变 v2 的 sha256，进行中的 v2 运行在取模板时会返回 409。这是预期行为，不要绕过；人工同步到运行目录前，须先确认没有进行中的 v2 运行。
- 现有测试应继续通过。
- 只用标准库。

## 通过标准

以上要求全部可由单元测试验证并通过。公开测试和隐藏测试只依据本文写明的名称、字段、规则和错误码；错误信息只检查本文写明的内容。

## 约束

- 只能修改 `workbench/`，不能修改测试文件；补丁不超过 128 KiB，最多 3 个候选。
- 沙箱为 Python 3.11、有 git、单 CPU、`/tmp` 不可执行；除本机回环外无网络，无 docker。测试需用 `PYTHONPATH=workbench` 直接导入模块；测试 `wb` 时用 `python3 workbench/wb` 启动。
- 本轮不改看板（第 3 轮），不做跨账本的导出和导入（第 4 轮）。
