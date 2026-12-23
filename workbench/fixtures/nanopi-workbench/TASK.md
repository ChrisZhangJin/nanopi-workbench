# 任务（第 4 轮）：条件采纳与人工审核

## 背景

现在每个候选都停在 `awaiting_decision`：开启 `human_gate="v_relay"` 的运行由人决定、V 转述；未开启的到此终止。本轮让**可信创建者**可以在建运行时冻结一份条件采纳策略，低风险且证据齐全时由服务端记录采纳；其余一律交给人。同时支持人暂缓、恢复、要求补充验证，并能只读审计。

**本轮（R4）自身仍由人决定**：本次运行不带策略，实现中的任何默认值都不得使它被自动采纳。

「采纳」只是账本里的决定。任何路径都**永不自动应用、合并、提交或推送**。

相关现有代码：`workbench.py` 的 `Ledger.create`、`transition`、`_decide`；`wb`；`runner_code.evaluate`、`verdict`。

## 要求

### 1. 默认行为与兼容

- `Ledger.create(…, human_gate=None, adopt_policy=None)`；`POST /runs` 接受同名字段。缺省或 `null` 即人工模式。
- 人工模式下，不带 `human_gate` 和带 `v_relay` 的运行行为不变：状态、事件字段、`/next`、看板既有接口的键和取值都不变。新增的暂缓、补充验证只在人实际使用后才出现。
- 旧账本打开后自动补 `runs.adopt_policy TEXT`（`NULL`），旧运行一律人工。

### 2. 策略（创建时冻结）

```json
{"mode": "conditional",
 "allow": ["workbench/README.md", "workbench/docs/"],
 "regression": ["workbench/test_dashboard.py"],
 "manual_checks": []}
```

- 键固定为以上四个；`manual_checks` 可省略（视为 `[]`），其余必填。
- `allow`：非空；每项是仓库相对的文件路径，或以 `/` 结尾的目录前缀；不支持通配符、绝对路径和 `..`。
- `regression`：非空；每项是基线快照中存在的 `test_*.py`，且位于 fixture 的某个 `python_path` 目录下。
- `manual_checks`：字符串数组（最多 20 项，每项最多 200 字节）。非空表示永远需要人。
- 只允许 `kind="code"`、`workflow="flywheel-v2"`、`human_gate="v_relay"` 的运行。
- 保存规范化结果（数组去重排序）及其 `sha256`（`json.dumps(sort_keys=True, ensure_ascii=False)` 的 UTF-8 哈希）。没有任何接口可以事后修改。
- 只有管理员 token 能设置。`resident_setup.py` 增加 `--adopt-policy <文件>`。不得从 `fixture.json`、任务正文、环境变量或任何角色 token 的请求读取策略。
- 条件运行中，任何角色提交的 transition payload 含顶层键 `adopt_policy` 或 `policy` 时拒绝（人工运行照旧，且这两个键不起任何作用）。E、V 没有开启、放宽或覆盖策略的途径。
- V 可以在 `verdict` payload 中附 `manual_checks`（同上限制）要求人工核对；只能收紧。

受保护路径（服务端常量 `PROTECTED_PATHS`，优先于 `allow`）：

```
workbench/workbench.py  workbench/codetask.py  workbench/runner_code.py  workbench/worker.py
workbench/resident_setup.py  workbench/wb  workbench/wb-start.sh  workbench/dashboard.html
workbench/nanopi_e.py  workbench/nanopi_pull.py  workbench/nanopi_roles.py
workbench/workflow/  workbench/runner_image/  workbench/fixtures/  workbench/skill/
workbench/testdata/  workbench/tests_ui/
```

另外，`workbench/` 顶层的所有 `*.py`（在服务端导入路径上，含新增文件，如 `render.py`）、任何测试路径（`codetask._is_test_path`）和任意目录下的 `conftest.py`、`.gitignore` 也受保护。`allow` 中任一项等于、位于或包含受保护路径时，创建失败（所以 `workbench/` 不能写进 `allow`）。

### 3. 回归证据

- 条件模式下冻结验收时，服务端在基线上收集 `regression` 的测试数并记入公开验收（`regression: {files, collected}`）。收集失败或为 0 时同现有规则拒绝冻结；没有 docker 时同现有规则记为静态模式，静态模式永远不能自动采纳。
- Runner 对条件运行多跑一个套件 `regression`：在打过补丁的仓库中、与其他套件相同的隔离设置下执行 `python -m unittest <模块名…>`。Runner 应提交 `public`、`holdout`、`regression` 三个套件。条件运行的 `evidence_ready.suites` 缺 `regression` 时仍接收，判定时按 `regression_missing` 交给人；其他缺失或多余的套件名照现有规则拒绝。人工运行仍恰为前两个。
- `runner_code.verdict` 的规则不变（所有套件都须通过）。E 看到的 `regression` 与 `public` 同等过滤。

### 4. 判定时的检查

条件运行收到 `verdict` 且将进入 `awaiting_decision` 时，服务端在**同一事务**内独立检查，不信任 V 的结论。结果写在 `awaiting_decision` 事件的 `policy` 键：`{"sha256", "outcome": "adopted" 或 "manual", "checks": [失败码…]}`，只由服务端生成。全部通过（`checks` 为空）才采纳；列出所有失败项，按下表顺序：

| 失败码 | 条件 |
|---|---|
| `verdict_not_pass` | V 的 `verdict` 不是 `pass` |
| `evidence_mismatch` | 最新证据不是当前候选之后由 runner 提交的，或 `candidate_sha256`、`attempt`、`base_sha256`、`acceptance_sha256.public/holdout` 任一与当前值不同 |
| `evidence_not_ok` | 证据 `status` 不是 `ok`，或发现阶段不是 `docker` |
| `public_failed` / `holdout_failed` | 该套件缺失、`status` 非 `ok`、`exit_code`/`failures`/`errors` 非 0、`run` 为 0 或不等于冻结的 `collected` |
| `regression_missing` / `regression_failed` | 没有 `regression` 套件 / 同上判定不通过 |
| `skipped_tests` | 任一套件 `skipped` 非 0 或缺失 |
| `timed_out` | 任一套件超时或缺少 `timed_out` |
| `open_severe_issue` | 本运行有 `severity` 为 `high` 或 `critical` 且状态不是 `closed` 的问题单（含 `v_only`） |
| `protected_path` | 补丁触及受保护路径（改名、复制的两端都算） |
| `path_not_allowed` | 任一触及路径不在 `allow` 内 |
| `unsafe_change` | 删除、改名、复制、模式变化或新增可执行文件 |
| `manual_check_required` | 策略或本次 `verdict` 的 `manual_checks` 非空 |
| `prior_human_action` | 本运行此前已有任何 `human_decision` 产生的事件 |
| `policy_error` | 检查中缺字段、类型错误或抛异常（不得返回 500，不得采纳） |

- 路径由服务端从补丁重新解析，不用证据或调用者给出的列表。
- `fail` 且还有候选次数时照常进入 `verdict_fail`，不做检查。

### 5. 状态切换

自动采纳：在同一事务内先写 `awaiting_decision` 事件（actor `V`），再写 `adopted` 事件（actor `policy`），运行状态为 `adopted`，`transition` 返回 `"state": "adopted"`。任一步失败整体回滚；同一 `key` 重放返回原结果，不产生第二次采纳。

`adopted` 的 payload 固定为：

```json
{"decision": "adopt", "decided_by": "policy", "policy_sha256": "…", "candidate_sha256": "…",
 "attempt": 1, "evidence_seq": 5, "label": "策略自动记录的采纳（无人审核；未应用、未合并、未推送）"}
```

- 不得含 `human_reply`、`relayed_by`、`human_verified`，任何界面不得写成人或 V 的决定。`/records/experiments` 中该决定多一个 `"decided_by": "policy"`。
- 自动采纳不建 V 的决定工作项，不写 `handoff_outbox`。
- 结果为 `manual` 时与今天完全一样：进入 `awaiting_decision`，建工作项和通知。之后**不会**再自动评估。

人工路径仍用 `human_decision`（只有 `v_relay` 运行的 V，`wb submit human_decision`）。payload 允许 `decision`、`reason`、`human_reply`、`candidate_sha256`，`supplement` 时另允许 `mode`。`human_reply` 一律是人的原话。

| 当前状态 | `decision` | 事件 | 新状态 |
|---|---|---|---|
| `awaiting_decision` | `adopt` / `reject` | 同现有 | 同现有 |
| `awaiting_decision` | `defer`（`reason` 必填） | `decision_deferred` | `decision_deferred` |
| `decision_deferred` | `resume` | `decision_resumed` | `awaiting_decision` |
| `awaiting_decision` | `supplement`，`mode="rerun"` | `supplement_requested` | `supplement_running` |
| `awaiting_decision` | `supplement`，`mode="note"`（`reason` 必填，为人工核对结果） | `supplement_ready` | `awaiting_decision` |
| `decision_deferred`、`supplement_running` | `reject` | 同现有 | `decision_rejected` 或 `rejected` |
| `supplement_running` | 由 runner 提交 `supplement_evidence` | `supplement_ready` | `awaiting_decision` |

- 这些动作都不改变 `candidates`，不需要新候选，也不需要 E 做任何事。暂缓没有期限。
- `decision_deferred` 时给 V 留一个同名工作项（保留到恢复或驳回）；`wb next` 带现有的 `decision` 摘要。V 结束回合，等人开口，不得自行恢复。`decision_resumed` 和 `supplement_ready` 后建新的 `awaiting_decision` 工作项。进入下一状态时关闭上一个工作项。
- `supplement_running` 给 runner 一个 `supplement_requested` 工作项。`supplement_evidence` 是新 transition（仅 runner），payload 与 `evidence_ready` 同结构，用冻结的验收对同一候选重跑；脚本 runner（`worker.py`）须能处理。每个候选最多 3 次 `rerun`。
- `note` 型和 `rerun` 型结果都记在 `supplement_ready`（`mode` 区分）。`note` 不算测试证据。
- 补充验证不改写原证据和原判定，也不能把 `fail` 变成 `pass`。最近一次 `rerun` 未全部通过时不能采纳。
- `decision_resumed`、`supplement_ready` 的事件种类与状态名不同：状态记为 `awaiting_decision`（看板的切换记录同样处理）。这些人工动作和补充验证不写 `handoff_outbox`。脚本客户端 `worker.py` 把 `decision_deferred` 与 `awaiting_decision` 一样留给人。
- 历史只追加：不更新、不删除任何既有事件。
- 现有读取最新 `awaiting_decision` 事件取判定的代码须继续取到原判定。`/next` 的提交提示和 `wb --help` 写明新取值；不改 `workflow/`。

### 6. 权限与错误码

| 动作 | 允许 | 其他 |
|---|---|---|
| 设置 `adopt_policy` | 管理员 token | 401 |
| `human_decision`（含 defer、resume、supplement） | `v_relay` 运行的 V | 403 |
| `supplement_evidence` | runner | 403 |
| `GET /ui/runs/<id>/audit` | 管理员；observer 限本运行 | 无效 token 401；角色、watch 403；他人或不存在 404 |

新错误的 `error` 文字以下列码加 `:` 开头。`decision_deferred`、`supplement_pending` 须在通用的「状态不允许」之前判断。

| HTTP | 码 | 场合 |
|---|---|---|
| 400 | `policy_invalid` | 策略结构、取值或 `regression` 文件不合格 |
| 400 | `policy_unsupported_run` | 运行类型、工作流或门禁不符 |
| 400 | `policy_allows_protected` | `allow` 覆盖受保护路径 |
| 400 | `policy_field_forbidden` | transition payload 带策略字段 |
| 409 | `decision_deferred` | 暂缓中采纳 |
| 409 | `supplement_pending` | 补充验证进行中采纳 |
| 409 | `supplement_failed` | 最近一次重跑未通过时采纳 |
| 400 | `supplement_limit` | 第 4 次 `rerun` |

其他沿用现有错误（候选哈希不符 409、状态不允许 400、未开门禁 403、observer 写入 403）。被拒绝的请求不写任何数据。

### 7. 隐私与只读审计

- `policy.checks`、`manual_checks`、暂缓和补充验证的 `reason`、`human_reply` 不进 E 的任何视图（`/next`、`/timeline`、`/records/*`、问题单）。E 经 `/records/task` 的历史只看到事件种类和时间。
- holdout 的名称、输出、哈希不进入审计响应。
- `Ledger.dashboard_audit(token, run_id, reveal)`：

```json
{"run_id": "…", "reveal": false,
 "policy": {"mode": "conditional", "sha256": "…", "allow": [], "regression": [], "manual_checks_count": 0},
 "evaluation": {"seq": 6, "outcome": "manual", "checks": []},
 "actions": [{"seq": 7, "kind": "decision_deferred", "at": 100.0, "actor": "V", "decided_by": "human_relayed"}]}
```

- 人工模式 `policy`、`evaluation` 为 `null`。`actions` 是决定、暂缓、恢复和补充验证事件；`decided_by` 为 `policy`、`human_relayed` 或 `runner`。
- 不带 `reveal=1`：`checks` 为 `[]`，`actions` 不含自由文本。带 `reveal=1`：`evaluation.checks` 给出失败码，`actions` 项另有存在的 `mode`、`reason`、`human_reply`。
- 既有看板接口不返回 `policy.checks` 和 `manual_checks`；不带 `reveal=1` 时也不返回暂缓、补充验证的 `reason` 和 `human_reply`。
- 看板在 `panel-rounds` 内加 `id="board-audit"`（根元素带 `data-outcome`，每个失败码带 `data-check`），加入 `clearPrivate` 列表；沿用现有的只读、`textContent`、CSP 和自包含规则，不加标签页，不加任何写操作。
- 既有看板接口适配新状态：`decision_deferred`（「已暂缓」，`human`）当前节点 `H`；`supplement_running`（「补充验证中」，`runner`）当前节点 `V3`。新状态和新边只在本运行实际发生过时列出。策略采纳的边 `actor` 为 `policy`。策略采纳的 `review` 节点为「策略采纳」、owner `policy`，`completed` 不含 `H`。

## V 的验收用例

每例给出确定的输入和期望；不依赖 docker 的部分直接构造证据提交。「合格运行」指条件运行、补丁只改 `workbench/README.md`、发现模式为 docker、三套件全部通过、无问题单。

| 编号 | 场景 | 期望 |
|---|---|---|
| A01 | 不传策略的 `v_relay` 与无门禁运行，判 `pass` | `awaiting_decision`；事件无 `policy` 键 |
| A02 | 合格运行，V 判 `pass` | `adopted`；事件依次 `awaiting_decision`(V)、`adopted`(policy)；无 `human_reply`；无决定工作项和通知 |
| A03 | 同 key 重放 A02 | 原结果；事件数不变 |
| A04 | 受保护路径写进 `allow`；`allow=["workbench/"]` | 400 `policy_allows_protected`；不建运行 |
| A05 | toy、无门禁或 v1 运行带策略；缺 `regression` | 400 `policy_unsupported_run`；400 `policy_invalid` |
| A06 | E、V 的 payload 带 `policy` 或 `adopt_policy` | 400 `policy_field_forbidden`；状态不变 |
| A07 | 依次只破坏一项：`acceptance_sha256.holdout` 不符、holdout 失败、skip 1 个、超时、`run` 少 1；缺 `regression` 套件 | 均为 `manual`（`awaiting_decision`），`checks` 含对应码 |
| A08 | `high` 的 `v_only` 问题单处于 `open` 或 `resolved`；`closed` 后再建另一合格运行 | 前者 `open_severe_issue`；后者采纳 |
| A09 | 补丁改 `workbench/workbench.py`、`allow` 外文件、删除文件 | `protected_path`、`path_not_allowed`、`unsafe_change` |
| A10 | 策略或 verdict 带 `manual_checks`；证据缺字段 | `manual_check_required`；`policy_error` 或对应码，绝不 500 |
| A11 | `defer` 后直接 `adopt`；再 `resume`、`adopt` | 409 `decision_deferred`；随后 `adopted`，`candidates` 不变 |
| A12 | `rerun` 进行中采纳；重跑失败后采纳；第 4 次 `rerun` | 409 `supplement_pending`、409 `supplement_failed`、400 `supplement_limit` |
| A13 | 补充验证前后比较旧事件；`candidates` | 旧事件逐字不变；次数不变 |
| A14 | 驳回自动评估为 `manual` 的候选后再交合格候选 | `manual`，含 `prior_human_action` |
| A15 | E 读 `/next`、`/timeline`、`/records/*` | 无 `checks`、`human_reply`、暂缓原因 |
| A16 | audit 的权限、`reveal` 开关、调用前后各表 | 符合第 6、7 节；调用不写数据 |
| A17 | 任一路径结束后检查仓库与快照 | 没有应用、合并、提交、推送 |

## 兼容与通过标准

- 现有测试应继续通过；不得修改测试文件、`tests_ui/` 和 `workflow/`。只用标准库。
- 以上可由单元测试验证的要求全部通过。公开和隐藏测试只依据本文写明的名称、字段和错误码。
- `workbench/README.md` 简述策略、人工动作和审计接口。
- 看板改动沿用第 3 轮的浏览器自查做法（见 `rounds/R3-TASK.md`，只用合成数据）；做不到就如实说明。

## 约束

- 只能修改 `workbench/`；补丁不超过 128 KiB，最多 3 个候选。改动保持小：不重构无关代码。
- 测试沙箱为 Python 3.11、单 CPU、`/tmp` 不可执行，除回环外无网络，无 docker；测试用 `PYTHONPATH=workbench`。
- 本轮不做：自动应用、合并、回滚（R7），跨账本携带问题单和任务生成（R6），预算与停止规则（R8），第 3 轮遗留的体验问题（R5）。
