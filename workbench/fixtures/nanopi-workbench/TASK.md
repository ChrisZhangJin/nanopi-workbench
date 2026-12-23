# 任务（第 3 轮）：看板展示任务、关键节点、状态切换与共享区

## 背景

总目标是让 Workbench 自我迭代。第 1 轮提供了阶段模板，第 2 轮建立了共享区。本轮让人在看板上看清：有哪些任务、每个任务走到了哪个关键节点、状态之间的关系和实际发生过的切换、共享区里有什么。

现有看板（`workbench/dashboard.html`，由 `GET /ui` 提供）已经有：

- 观察者或管理员 token 登录，运行下拉框，状态卡片，每 4 秒轮询，「显示私有内容」开关。
- 四个标签页：概览（飞轮节点图）、任务与验收、轮次记录、事件日志。
- 数据接口 `GET /ui/runs` 和 `GET /ui/runs/<id>?reveal=1`。

用户最关心三件事（本轮核心，原话）：

1. 「markdown 格式的内容，是否可以在html上转成可以显示的，比如是表格。」
2. 「我更关注双轮图，当前是那一步，要重点标注出来，可以适当增加一些动效。」
3. 「json格式 或者其他code格式，要在html中 通过代码格式渲染出来，现在不方便查看」

此外缺少的是：任务列表（下拉框只有 id 和状态）、按顺序排列并带时间和耗时的关键节点、运行状态机视图、共享区视图。

设计原则：

- 逻辑放在服务端数据接口，页面只负责显示。
- 全部内容由现有 `runs`、`events`、`ticket_events` 推导，不新增表，不写任何数据。
- 看板保持只读，没有审批、合并或问题单写入操作。

## 要求

### 1. 优先级与本轮不做

- 核心（不可删减）：Markdown 渲染（第 4、6 节）、双轮图当前步骤（第 7 节）、代码渲染（第 5、6 节）。
- 次要（仍须完成，实现从简）：任务列表、关键节点、状态切换记录、共享区视图。
- 本轮不做：状态机画成图形（用表格或列表显示状态、边和切换）；Markdown 子集以外的语法（斜体、删除线、任务列表、脚注、引用式链接、图片、内嵌 HTML、下划线式标题、分隔线）；JSON、Python、diff 以外语言的高亮；页面内搜索。

### 2. 接口总则

| 路由 | `Ledger` 方法 | 内容 |
|---|---|---|
| `GET /ui/tasks` | `dashboard_tasks(token)` | 任务列表 |
| `GET /ui/runs/<id>/board` | `dashboard_board(token, run_id)` | 状态机与关键节点 |
| `GET /ui/runs/<id>/shared` 或 `…/shared?reveal=1` | `dashboard_shared(token, run_id, reveal)` | 共享区 |
| `GET /ui/runs/<id>/content` 或 `…/content?reveal=1` | `dashboard_content(token, run_id, reveal)` | 渲染内容 |

权限（四个接口相同，按此顺序检查）：

| 调用者 | 结果 |
|---|---|
| 无 token 或 token 无效 | 401 |
| E、V、runner、human 角色 token，watch token | 403 |
| observer | 只能看自己的运行；`<id>` 是别的运行或不存在时 404 `{"error": "no such run"}` |
| 管理员 token | 全部运行；`<id>` 不存在时 404 `{"error": "no such run"}` |

- 错误沿用 `WBError` 和 `{"error": "…"}`，401、403 的文字不作要求。
- 只有 `GET`；对这四个路由发 `POST` 返回 404。
- 调用这些接口不得改变任何表的内容。
- `GET /ui/runs` 和 `GET /ui/runs/<id>` 的字段和取值保持不变，不得加入问题单或本轮的新字段。
- `/records/*` 和 `/tickets` 的权限不变：observer 仍是 403。`SCOPES` 和 `OBSERVER_SCOPES` 不变。

### 3. 通用定义

**切换**：本运行中除 `chat` 外的每个事件是一次状态切换，按 `seq` 升序。`task_submitted` 事件进入状态 `new`，其他事件进入与 `kind` 同名的状态。

**轮次**（`attempt`）：从 1 开始的序号。`plan_ready` 开始新的一轮；`candidate_ready` 在当前轮次还没有候选且已有本轮 `plan_ready` 时属于当前轮，否则开始新的一轮。之后的事件属于当前轮。`task_submitted`、`acceptance_frozen` 的轮次为 `null`。编号与第 2 轮实验记录一致，且 toy 运行也按此计算。

**时间**：时间戳是账本中的秒（浮点数）。耗时是两个时间戳之差，单位秒，不取整。响应中的 `now` 取生成响应时的 `time.time()`，所有「到现在」的耗时用它计算。

**任务摘要**：任务列表和 board 接口共用，键固定为：

| 键 | 取值 |
|---|---|
| `id`、`kind`、`state`、`candidates`、`max_candidates` | 来自 `runs` |
| `title` | 任务全文中第一个「去掉行首 `#` 和首尾空白后非空」的行（按此去除后的文字）；超过 80 个字符时取前 80 个字符再加 `…`；没有这样的行时为空字符串 |
| `state_label` | 第 8 节表中的中文名 |
| `owner` | 第 8 节表中该状态的责任方 |
| `workflow` | 工作流 id 字符串，没有时为 `null` |
| `human_gate` | `"v_relay"` 或 `null` |
| `created_at` | `runs.created` |
| `updated_at` | 最后一次切换的 `at`（`chat` 不算） |
| `state_since` | 进入当前状态的那次切换的 `at` |
| `elapsed_s` | `now - state_since`；当前状态是终态时为 `null` |

### 4. Markdown 解析（服务端）

新模块 `workbench/render.py`（纯标准库），提供 `render_markdown(text) -> {"blocks": [...], "fallback": null 或 "too_large" 或 "error"}`。页面只按此结构用 DOM 节点显示，不自行解析 Markdown。

- 任何 `str` 输入都不抛异常。超过 65536 个 UTF-8 字节返回 `{"blocks": [], "fallback": "too_large"}`；内部解析失败返回 `"error"`。65536 字节以内的任何输入须在 5 秒内返回。
- 先把 CRLF 和 CR 换成 LF。空行分隔块。

块（键固定）：

| `type` | 其他键 | 语法 |
|---|---|---|
| `heading` | `level`、`inline` | 行首 1 到 6 个 `#` 后接空格 |
| `paragraph` | `inline` | 连续的非空行，直到空行或其他块开始 |
| `list` | `ordered`、`start`、`items`（每项 `{"blocks": [...]}`） | 标记 `-`、`*`、`+`、`1.`、`1)` 后接空格 |
| `table` | `align`、`header`、`rows` | 表头行、分隔行、数据行 |
| `code` | `lang`、`text`、`lines` | 三个或更多反引号的围栏 |
| `quote` | `blocks` | 行首 `>` |

- 列表：缩进比上一项多 2 个及以上空格的项是其子列表；非列表行且缩进比所属项标记多 2 个及以上空格时并入该项的段落。空行或不缩进的普通行结束列表。`start` 是第一项的序号，无序列表为 1。项的第一个块是 `paragraph`，子列表是其后的 `list` 块。
- 表格：分隔行每格为 `-`（可在两端加 `:`）；表头格数须与分隔行相同，否则按段落处理。`align` 每列为 `"left"`、`"center"`、`"right"` 或 `null`。首尾竖线可省略，`\|` 表示字面竖线。数据行持续到空行或不含竖线的行；缺的格补空数组，多的丢弃。
- 围栏：结束行的反引号数不少于开始行；没有结束行则到文末。`lang` 是开始行的语言名（小写，没有时为空字符串），`text` 是内部各行用 `\n` 连接，内部不解析。`lines` 按第 5 节生成，`py` 视为 `python`。
- 引用：去掉 `>` 和其后一个空格后按同样规则解析。列表和引用最多嵌套 8 层，更深的内容作为段落文字。

行内节点（键固定）：`{"type": "text", "text": …}`、`{"type": "code", "text": …}`、`{"type": "bold", "inline": […]}`、`{"type": "link", "href": …, "inline": […]}`。

- 先识别行内代码：N 个反引号到下一个 N 个反引号；内部换行变为空格，不再解析。
- 粗体是成对的两个星号且内容非空，内部可含行内代码和链接。粗体和行内代码可以跨越同一段落内的多行。
- 链接是 `[文字](URL)`，URL 不含空格和圆括号，且以 `http://` 或 `https://` 开头（不分大小写）。其他协议和相对地址整段按原文显示。图片语法整段按原文显示。
- 反斜杠后接 ASCII 标点时输出该标点。不成对的标记按原文保留。
- 原始 HTML 没有特殊含义，按文字保留（不在服务端做实体转义）。
- 段落内的换行保留为文字中的 `\n`，各行去掉首尾空白。相邻的 `text` 节点合并，不产生空节点。

示例一，输入三行：`| 项 | 值 |`、`|:--|--:|`、`| a | **1** |`：

```json
{"blocks": [{"type": "table", "align": ["left", "right"],
  "header": [[{"type": "text", "text": "项"}], [{"type": "text", "text": "值"}]],
  "rows": [[[{"type": "text", "text": "a"}], [{"type": "bold", "inline": [{"type": "text", "text": "1"}]}]]]}],
 "fallback": null}
```

示例二，输入一行 `<img src=x onerror=a> [点我](javascript:alert(1))`：

```json
{"blocks": [{"type": "paragraph", "inline": [{"type": "text",
  "text": "<img src=x onerror=a> [点我](javascript:alert(1))"}]}], "fallback": null}
```

### 5. 代码分行与高亮（服务端）

`render.py` 提供 `highlight(text, format) -> lines`。`lines` 与 `text.split("\n")` 一一对应，每行是 `[类别, 片段]` 的数组，空行为 `[]`；同一行片段连接后等于原行。相邻同类片段合并。

| `format` | 类别 |
|---|---|
| `json` | `key`（后面紧接冒号的字符串，中间可有空白）、`string`、`number`、`literal`（`true`、`false`、`null`）、`plain` |
| `python` | `keyword`（`keyword.kwlist` 中的词）、`string`、`comment`、`number`、`plain` |
| `diff` | 整行一类，依次判断：`@@` 开头为 `hunk`；`diff `、`index `、`--- `、`+++ ` 开头为 `meta`；`+` 开头为 `add`；`-` 开头为 `del`；其他为 `plain` |
| 其他 | `plain` |

- 语法错误或超过 262144 个 UTF-8 字节时不抛异常，全部为 `plain`。跨行的字符串按行切分，各段仍为 `string`。

示例：`highlight('{"a": 1}', "json")` 返回：

```json
[[["plain", "{"], ["key", "\"a\""], ["plain", ": "], ["number", "1"], ["plain", "}"]]]
```

### 6. 内容接口（哪些字段按什么格式显示）

`GET /ui/runs/<id>/content` 或 `…/content?reveal=1`，方法 `dashboard_content(token, run_id, reveal)`，返回 `{"run_id": …, "reveal": …, "items": […]}`。**格式由服务端按下表声明，页面不得猜测。**

| `id` | 来源 | `format` | `view` |
|---|---|---|---|
| `task` | 任务全文 | `markdown` | `task` |
| `contract:<节点>:produce`、`contract:<节点>:done` | 阶段模板的「必须产出」「完成标准」 | `markdown` | `overview` |
| `acceptance:plan:strategy`、`acceptance:plan:criteria` | V 的测试策略与验收标准 | `markdown` | `task` |
| `acceptance:pass_rule` | 通过规则 | `text` | `task` |
| `acceptance:public:<文件名>` | 公开测试文件 | 按扩展名 | `task` |
| `acceptance:private:<文件名>` | 私有测试文件，仅 `reveal=1` | 按扩展名 | `task` |
| `acceptance:public`、`acceptance:private` | 验收部分没有 `files` 对象时（toy）的整个对象；`private` 仅 `reveal=1` | `json` | `task` |
| `attempt:<n>:plan:<字段>` | 方案的 `hypothesis`、`approach`、`verification`、`changes` | `markdown` | `rounds` |
| `attempt:<n>:patch` | 候选补丁 | `diff` | `rounds` |
| `attempt:<n>:evidence` | `/ui/runs/<id>` 中该轮的 `evidence` 项，去掉 `public.output_tail` | `json` | `rounds` |
| `attempt:<n>:output` | 公开测试的 `output_tail` | `text` | `rounds` |
| `attempt:<n>:verdict:summary` | 该轮 `verdicts[].summary` | `markdown` | `rounds` |
| `attempt:<n>:verdict:feedback` | 公开反馈，去掉 `output_tail` | `json` | `rounds` |
| `attempt:<n>:verdict:reason` | V 的理由，仅 `reveal=1` | 字符串为 `markdown`，其他为 `json` | `rounds` |
| `attempt:<n>:decision:reason` | 人工决定原因 | `markdown` | `rounds` |
| `attempt:<n>:decision:human_reply` | 人的原话 | `text` | `rounds` |
| `ticket:<问题单id>:body` | 问题单正文 | `markdown` | `rounds` |
| `ticket:<问题单id>:note:<i>` | 第 i 条历史（从 0 起）的备注 | `markdown` | `rounds` |
| `chat:<seq>` | 聊天消息 | `markdown` | `events` |

- `<n>` 和项的 `attempt` 按第 3 节的轮次定义计算；toy 和无工作流运行的事件可能没有 `attempt` 字段，不能依赖它。阶段模板的项 `view` 固定为 `overview`，`attempt` 为 `null`。
- 扩展名：`.py` 为 `python`，`.json` 为 `json`，`.diff`、`.patch` 为 `diff`，`.md` 为 `markdown`，其他为 `text`。
- 值为 `null`、空字符串或不存在时不产生该项。同一轮同一字段只出现一次。`items` 的 `id` 不重复。
- `items` 的顺序：按上表的行序；同一行内依次按轮次升序、节点 id 升序、文件名或字段名升序、问题单新建先后、历史序号或 `seq` 升序。同一节点 `produce` 在 `done` 之前，方案字段按上表列出的顺序。`attempt:<n>:…` 各行按行序排列（即先列完所有轮次的方案，再列补丁）。
- **先过滤后渲染**：除阶段模板外，内容只能取自同一调用者、同一 `reveal` 下的 `dashboard_detail` 和 `dashboard_shared` 结果。不带 `reveal=1` 时任何键（含 `doc`、`lines`）中都不得出现这两个来源没有的内容。
- 每项的键：`id`、`view`、`attempt`（与轮次无关时为 `null`）、`format`、`text`、`sha256`、`truncated`；`markdown` 项另有 `doc`（`render_markdown(text)` 的结果），其他项另有 `lines`（`highlight(text, format)` 的结果）。
- `text` 是供复制的原文。来自字符串的字段原样保留（文件不重新排版）；来自对象或数组的字段为 `json.dumps(值, ensure_ascii=False, indent=2, sort_keys=True)`。
- `text` 超过 262144 个 UTF-8 字节时在字符边界截断，`truncated` 为 `true`。`sha256` 是返回的 `text` 的 UTF-8 哈希。

```json
{"run_id": "ab12cd34ef56", "reveal": false, "items": [
  {"id": "attempt:1:patch", "view": "rounds", "attempt": 1, "format": "diff", "text": "@@ -1 +1 @@\n-x\n+y",
   "sha256": "…", "truncated": false,
   "lines": [[["hunk", "@@ -1 +1 @@"]], [["del", "-x"]], [["add", "+y"]]]}]}
```

### 7. 双轮图：当前步骤（概览页的主角）

`/board` 响应（第 9 节）的 `ring` 对象是高亮的唯一依据。节点 id 为 `E1` 到 `E5`、`V1` 到 `V5`、`H`（人工审核）、`X`（共享交换，页面现有的 `human`、`exchange` 节点对应 `H`、`X`）。

键固定为：`current`（节点或 `null`）、`ring`（`"E"`、`"V"`、`"H"` 或 `null`）、`role`（`"E"`、`"V"`、`"runner"`、`"human"` 或 `null`）、`waiting_for`、`since`（`state_since`）、`attempt`、`terminal`、`active_edge`（`{"from", "to"}` 或 `null`）、`completed`、`next`（均为节点数组）。

「有工作流」指 v1 或 v2；toy 和无工作流的 code 运行属于「无工作流」。记 `c` 为 `candidates`，`R` 为：有工作流时 `E2`，否则 `E3`。

| 状态（条件） | `current` / `ring` / `role` | `waiting_for` | `attempt` | `active_edge` | `next` |
|---|---|---|---|---|---|
| `new` | `V2` / `V` / `V` | `V 冻结验收` | `null` | `V1`→`V2` | `R` |
| `acceptance_frozen`（有工作流） | `E2` / `E` / `E` | `E 提交方案` | `c+1` | `V2`→`E1` | `E3` |
| `acceptance_frozen`（无工作流） | `E3` / `E` / `E` | `E 提交候选补丁` | `c+1` | `V2`→`E1` | `V3` |
| `plan_ready` | `E3` / `E` / `E` | `E 提交候选补丁` | `c+1` | `E2`→`E3` | `V3` |
| `candidate_ready` | `V3` / `V` / `runner` | `Runner 运行测试` | `c` | `E3`→`V3` | `V4` |
| `evidence_ready`（`c < max_candidates`） | `V4` / `V` / `V` | `V 判定` | `c` | `V3`→`V4` | `R`、`H` |
| `evidence_ready`（次数用完） | `V4` / `V` / `V` | `V 判定` | `c` | `V3`→`V4` | `H` |
| `verdict_fail`（有工作流） | `E2` / `E` / `E` | `E 提交方案` | `c+1` | `V4`→`E5` | `E3` |
| `verdict_fail`（无工作流） | `E3` / `E` / `E` | `E 提交候选补丁` | `c+1` | `V4`→`E5` | `V3` |
| `awaiting_decision`（有 `human_gate`，`c < max_candidates`） | `H` / `H` / `human` | `人在 V 的 TUI 中决定` | `c` | `V4`→`H` | `R` |
| `awaiting_decision`（有 `human_gate`，次数用完） | `H` / `H` / `human` | `人在 V 的 TUI 中决定` | `c` | `V4`→`H` | 空 |
| `awaiting_decision`（无 `human_gate`） | `H` / `H` / `human` | `人在 Workbench 之外决定` | `c` | `V4`→`H` | 空 |
| `decision_rejected`（有工作流） | `E2` / `E` / `E` | `E 提交方案` | `c+1` | `H`→`E5` | `E3` |
| `decision_rejected`（无工作流） | `E3` / `E` / `E` | `E 提交候选补丁` | `c+1` | `H`→`E5` | `V3` |
| `adopted`、`rejected` | `null` / `null` / `null` | `null` | `c` | `null` | 空 |

- `terminal` 按第 8 节的终态定义；无 `human_gate` 的 `awaiting_decision` 是终态，但仍有 `current`。
- `completed` 按 `E1`…`E5`、`V1`…`V5`、`H`、`X` 的顺序排列：冻结过验收则含 `V1`、`V2`；取第 `attempt` 轮，已有 `plan_ready`、`candidate_ready`、`evidence_ready`、判定事件、人工决定事件时分别含 `E2`、`E3`、`V3`、`V4`、`H`；第 `attempt-1` 轮以 `verdict_fail` 结束时另含 `V4`、`E4`、`E5`，以 `decision_rejected` 结束时另含 `H`、`E4`、`E5`。`E1`、`V5`、`X` 从不出现。不重复。

```json
{"current": "V3", "ring": "V", "role": "runner", "waiting_for": "Runner 运行测试", "since": 140.0, "attempt": 1,
 "terminal": false, "active_edge": {"from": "E3", "to": "V3"}, "completed": ["E2", "E3", "V1", "V2"], "next": ["V4"]}
```

页面要求：

- 双轮图是概览页第一屏的主体（在关键节点和状态记录之前）。当前节点旁用文字写出「当前」、等待事项、起始时间、轮次和责任方。
- 节点元素保留 `data-node`，并带 `data-ring-state`（`current`、`done`、`next` 或 `idle`；一个节点同时符合多项时按 `current`、`next`、`done` 的顺序取第一项）；活动边带 `data-active`。
- 动效适度：当前节点脉冲、活动边流动、状态变化时一次短过渡。`terminal` 为真时没有任何动效。`prefers-reduced-motion: reduce` 下全部关闭。
- 状态不得只靠颜色或动效区分：当前、已完成、下一步还须有文字或符号标记。
- 轮次选择框选到过去的轮次时不显示当前标记和动效。
- 轮询结果中状态和内容未变时，不得重建双轮图或重启动画；不得丢失滚动位置、已展开的折叠区、所选标签页和轮次。

### 8. 状态机

状态按下表顺序排列：

| 状态 | `label` | `owner` |
|---|---|---|
| `new` | 新建 | `V` |
| `acceptance_frozen` | 验收已冻结 | `E` |
| `plan_ready` | 方案已提交 | `E` |
| `candidate_ready` | 候选已就绪 | `runner` |
| `evidence_ready` | 证据已就绪 | `V` |
| `verdict_fail` | 裁决未通过 | `E` |
| `awaiting_decision` | 待人工决策 | `human` |
| `adopted` | 已采纳 | `null` |
| `rejected` | 已驳回 | `null` |
| `decision_rejected` | 人工驳回，E 重试 | `E` |

边按下表顺序排列。每个运行只返回适用于它的边；`actor` 是提交该切换的角色（人工决定由 `V` 转述）：

| `from` → `to` | `actor` | 适用于 |
|---|---|---|
| `new` → `acceptance_frozen` | `V` | 全部 |
| `acceptance_frozen` → `plan_ready` | `E` | 有工作流 |
| `plan_ready` → `candidate_ready` | `E` | 有工作流 |
| `acceptance_frozen` → `candidate_ready` | `E` | 无工作流 |
| `candidate_ready` → `evidence_ready` | `runner` | 全部 |
| `evidence_ready` → `verdict_fail` | `V` | 全部 |
| `evidence_ready` → `awaiting_decision` | `V` | 全部 |
| `verdict_fail` → `plan_ready` | `E` | 有工作流 |
| `verdict_fail` → `candidate_ready` | `E` | 无工作流 |
| `awaiting_decision` → `adopted` | `V` | 有 `human_gate` |
| `awaiting_decision` → `rejected` | `V` | 有 `human_gate` |
| `awaiting_decision` → `decision_rejected` | `V` | 有 `human_gate` |
| `decision_rejected` → `plan_ready` | `E` | 有 `human_gate` 且有工作流 |
| `decision_rejected` → `candidate_ready` | `E` | 有 `human_gate` 且无工作流 |

- 返回的状态是这些边两端出现过的状态。
- 终态是指在本运行返回的边中没有出边的状态：`adopted`、`rejected`，以及无 `human_gate` 时的 `awaiting_decision`。

### 9. board 接口

返回的顶层键为 `now`、`run`（任务摘要）、`states`、`edges`、`transitions`、`nodes`、`ring`（第 7 节）。内容不含任何自由文本（`run.title` 除外），带不带 `reveal=1` 结果相同。

`states` 每项：`id`、`label`、`owner`、`terminal`（布尔）、`current`（布尔）、`visits`（进入次数）、`first_at`、`last_at`（首次、最近一次进入时间，未进入为 `null`）、`total_s`（累计停留秒数；当前的非终态计到 `now`，终态不累计，未进入为 0）。

`edges` 每项：`from`、`to`、`actor`、`count`（发生次数）、`last_at`（最近一次，未发生为 `null`）。

`transitions` 每项：`seq`、`from`、`to`、`actor`（事件的实际 actor）、`at`、`attempt`、`after_s`（在 `from` 状态停留的秒数）。第一项的 `from` 和 `after_s` 为 `null`。

```json
{"states": [{"id": "new", "label": "新建", "owner": "V", "terminal": false, "current": false, "visits": 1,
   "first_at": 100.0, "last_at": 100.0, "total_s": 10.0}],
 "edges": [{"from": "new", "to": "acceptance_frozen", "actor": "V", "count": 1, "last_at": 110.0}],
 "transitions": [
   {"seq": 1, "from": null, "to": "new", "actor": "human", "at": 100.0, "attempt": null, "after_s": null},
   {"seq": 2, "from": "new", "to": "acceptance_frozen", "actor": "V", "at": 110.0, "attempt": null, "after_s": 10.0}]}
```

### 10. 关键节点

`nodes` 每项的键固定为 `key`、`label`、`owner`、`attempt`、`status`、`seq`、`at`、`duration_s`、`result`。

| `key` | `label` | `owner` | 完成它的事件 | `result` |
|---|---|---|---|---|
| `task` | 任务提交 | `V` | `task_submitted` | `null` |
| `acceptance` | 验收冻结 | `V` | `acceptance_frozen` | `null` |
| `plan` | 方案提交 | `E` | `plan_ready` | `null` |
| `candidate` | 候选提交 | `E` | `candidate_ready` | `null` |
| `evidence` | 测试证据 | `runner` | `evidence_ready` | 事件中的 `status`，没有时 `null` |
| `verdict` | 判定 | `V` | `verdict_fail` 或 `awaiting_decision` | 事件中的 `verdict`：`pass` 或 `fail` |
| `review` | 人工决定 | `human` | `adopted`、`rejected`、`decision_rejected` | 事件 `kind` |

列表顺序：

1. `task`、`acceptance`。
2. 按轮次升序，每轮依次为 `plan`（仅有工作流时）、`candidate`、`evidence`、`verdict`；该轮到达过 `awaiting_decision` 时再加一个 `review`。
3. 当状态为 `acceptance_frozen`、`verdict_fail` 或 `decision_rejected` 且 `candidates < max_candidates` 时，下一轮也按第 2 条列出（尚无 `review`）。
4. 状态不是 `awaiting_decision`、`adopted`、`rejected` 时，末尾加一个 `attempt` 为 `null` 的 `review`。

`status` 三选一：

- `done`：完成它的事件已发生。`seq`、`at` 取该事件，`duration_s` 等于该切换的 `after_s`（`task` 为 `null`）。
- `active`：当前状态正在等它。`seq`、`at`、`result` 为 `null`，`duration_s` 为 `now - state_since`，当前状态是终态时为 `null`。
- `pending`：其他情况。`seq`、`at`、`duration_s`、`result` 为 `null`。

每个状态对应的 `active` 节点：`new` 对应 `acceptance`；`acceptance_frozen`、`verdict_fail`、`decision_rejected` 对应下一轮的 `plan`（无工作流时为 `candidate`）；`plan_ready` 对应本轮 `candidate`；`candidate_ready` 对应 `evidence`；`evidence_ready` 对应 `verdict`；`awaiting_decision` 对应本轮 `review`；`adopted`、`rejected` 没有 `active` 节点。

```json
{"key": "candidate", "label": "候选提交", "owner": "E", "attempt": 1, "status": "done",
 "seq": 4, "at": 140.0, "duration_s": 15.0, "result": null}
```

### 11. 任务列表

`GET /ui/tasks` 返回 `{"scope": "admin" 或 "observer", "now": 秒, "tasks": […]}`。

- 列出本账本中调用者可见的运行，按 `created_at` 降序；相同时按 `id` 升序。
- 每项是任务摘要加两个键：`tickets`（四种状态各自的数量，只数 `shared` 问题单，四个键总是存在）和 `hidden_v_only`（本运行 `v_only` 问题单总数，不分状态）。
- 本接口忽略 `reveal`。

```json
{"scope": "observer", "now": 160.0, "tasks": [{"id": "ab12cd34ef56", "kind": "code", "title": "任务（第 3 轮）：…",
  "state": "candidate_ready", "state_label": "候选已就绪", "owner": "runner", "workflow": "flywheel-v2",
  "human_gate": "v_relay", "candidates": 1, "max_candidates": 3, "created_at": 100.0, "updated_at": 140.0,
  "state_since": 140.0, "elapsed_s": 20.0,
  "tickets": {"open": 1, "in_progress": 0, "resolved": 0, "closed": 0}, "hidden_v_only": 2}]}
```

### 12. 共享区接口与可见性

返回的顶层键为 `run_id`、`reveal`、`task`、`experiments`、`tickets`、`ticket_counts`、`hidden_v_only`。

- `task` 与角色 token 从 `GET /records/task` 得到的 `task` 对象完全相同。
- `experiments` 与 `GET /records/experiments` 的数组完全相同，`reveal` 不改变它。
- `tickets` 按新建先后排列，每项与 `GET /tickets/<id>` 的 `ticket` 对象相同（含 `history`）。
- `ticket_counts` 是返回的 `tickets` 中四种状态各自的数量，四个键总是存在。

observer 和管理员 token 适用同一规则：

| | 不带 `reveal=1` | 带 `reveal=1` |
|---|---|---|
| `shared` 问题单 | 返回内容与 E 读到的完全相同（含 `[已屏蔽]`） | 返回内容与 V 读到的完全相同 |
| `v_only` 问题单 | 不返回，任何字段都不出现 | 返回，与 V 读到的相同 |
| `hidden_v_only` | `v_only` 问题单总数 | 0 |

```json
{"run_id": "ab12cd34ef56", "reveal": false, "task": {"run_id": "ab12cd34ef56", "state": "candidate_ready"},
 "experiments": [], "tickets": [], "ticket_counts": {"open": 0, "in_progress": 0, "resolved": 0, "closed": 0},
 "hidden_v_only": 2}
```

示例中的 `task` 有删节。

不带 `reveal=1` 时，新增接口不得超出两个来源：现有 `GET /ui/runs/<id>` 返回的内容，以及 E 经 `/records/*` 和 `/tickets` 能读到的内容；私有验收文件、holdout 输出和 V 的 `reasons` 不得出现。带 `reveal=1` 时可见范围不超过现有看板接口加上本节的问题单；holdout 的 `output_tail` 任何情况下都不返回。

### 13. 兼容与数据

- toy、无工作流的 code、flywheel-v1、flywheel-v2 运行都能调用新接口。toy 运行的 `experiments` 为空数组。
- 旧账本（缺少后来新增的列和表）打开后，管理员 token 可调用新接口。
- board 只由账本推导，不读取工作流文件；工作流文件与冻结 sha 不一致时照常返回。

### 14. 页面

保留现有四个标签页及其名称，不新增 `role="tab"` 元素（现有浏览器脚本要求正好四个）。在 `dashboard.html` 的静态标记中新增四个容器，另按第 6 节的内容接口显示文字内容：

| 容器 | 位置 | 数据来源 | 渲染出的元素须带 |
|---|---|---|---|
| `id="board-tasks"` | `id="tabs"` 之前（默认紧凑，不把双轮图挤出第一屏） | `/ui/tasks` | 每个任务 `data-run`、`data-state` |
| `id="board-nodes"` | `id="panel-overview"` 内、`id="flow"` 之后 | `/board` 的 `nodes` | 每个节点 `data-step`（取 `key`）、`data-status` |
| `id="board-states"` | `id="panel-overview"` 内、`id="flow"` 之后 | `/board` 的 `states`、`edges`、`transitions` | 每个状态 `data-state`，每条边 `data-from`、`data-to` |
| `id="board-shared"` | `id="panel-rounds"` 内 | `/shared` | 每张问题单 `data-ticket-id` |

- 页面中文显示。点击任务列表中的一项与在下拉框中选择该运行效果相同。
- `board-states` 显示状态关系和本运行实际发生的切换（含时间和耗时）；`board-shared` 显示问题单（含历史）、实验记录和任务记录的历史，不带 `reveal` 时显示隐藏的 `v_only` 数量。
- 新视图随现有轮询刷新；勾选「显示私有内容」时 `/shared` 带 `?reveal=1`。
- `clearPrivate` 的清空列表须包含 `'board-tasks'`、`'board-nodes'`、`'board-states'`、`'board-shared'`；迟到的旧响应不得渲染（沿用 `viewGen` 做法）。
- 服务端文字一律用 `textContent` 等方式写入，不拼进 HTML。
- 页面仍是单个自包含文件：没有 `<script src=`、`<link`，除 SVG 命名空间外没有 `http://` 或 `https://`；CSP 响应头不变。

内容显示（数据来自 `/content`）：

- `markdown` 项和阶段模板按 `doc` 显示为标题、段落、列表、表格、代码块；`fallback` 非 `null` 时按纯文本显示 `text` 并提示原因。
- 代码项和 Markdown 中的代码块用等宽字体，带语言标签、行号、横向滚动、复制按钮（复制 `text` 原文）；超过 30 行默认折叠。`add`、`del` 行有背景色且保留行首 `+`、`-`。
- 复制优先用 `navigator.clipboard`，不可用时（局域网 HTTP）退回选区复制。
- 代码块元素带 `data-format`，复制按钮带 `data-copy`，内容容器带 `data-item`（取项的 `id`）；按 `sha256` 判断是否需要重绘。
- 保留现有 `appendInline` 函数及其行为（`tests_ui/` 使用）。

单元测试只检查：四个容器 id 及其相对位置；源码中出现上表和本节、第 7 节的数据属性名、四个接口路径片段（`/ui/tasks`、`/board`、`/shared`、`/content`）和 `prefers-reduced-motion`；`clearPrivate` 列表；自包含规则和第 15 节。不检查布局和脚本行为。

### 15. 不可信内容与 CSP

任务、方案、摘要、问题单、聊天都可能由 E 或 V 写入，一律视为不可信。`GET /ui` 现有的 CSP 响应头（`default-src 'none'` 等）能阻止外部加载，但因为允许内联脚本，挡不住注入的标记，所以：

- CSP 响应头保持逐字不变。
- 页面只用 `createElement`、`textContent`、`createTextNode` 显示服务端内容；源码中不得出现 `insertAdjacentHTML`、`outerHTML`、`document.write`、`eval(`、`new Function`，`innerHTML` 最多出现现有的 1 处。
- 链接的 `href` 只取解析结果中的 `link` 节点，带 `target="_blank"` 和 `rel="noopener noreferrer"`。

### 16. 合并前预览

新增 `workbench/preview_dashboard.py`，让人在任意检出目录中查看候选版本的看板：

```
python3 -B workbench/preview_dashboard.py [--host H] [--port N]
```

- 在临时目录新建账本并写入合成数据，只提供这份合成数据；默认端口 0（系统分配）。不需要 docker。除系统临时目录外不写任何文件（检出目录可能是只读的）。
- `--host H` 是监听地址（IPv4），默认 `127.0.0.1`。服务绑定 H，`url` 使用 H 和实际端口；H 为 `0.0.0.0` 时 `url` 使用 `127.0.0.1`。
- H 不是回环地址（`127.0.0.0/8`）时，包括 `0.0.0.0`，向 stderr 输出一行警告，说明 token 经明文 HTTP 传输，警告中不含 token；H 是回环地址时不输出该警告。stdout 第一行始终是下面的 JSON 对象。
- 单元测试只在本机回环上访问预览：不带 `--host`、`--host 127.0.0.1`，以及 `--host 0.0.0.0`（经 `127.0.0.1` 访问）。
- 不读取任何已有账本或 token 文件，忽略环境变量 `WB_ADMIN_TOKEN` 和 `WB_LARK_WEBHOOK_URL`，不发通知。
- stdout 第一行是一个 JSON 对象并立即刷新，之后保持运行：

```json
{"url": "http://127.0.0.1:40123/ui", "admin_token": "…",
 "runs": {"awaiting": {"run_id": "…", "observer_token": "…"}, "retry": {"run_id": "…", "observer_token": "…"},
          "adopted": {"run_id": "…", "observer_token": "…"}}}
```

- 三个运行都是带 `human_gate` 的 flywheel-v2 code 运行，状态依次为 `awaiting_decision`、`verdict_fail`、`adopted`。`awaiting` 至少有一张 `shared` 和一张 `v_only` 问题单。任务或问题单内容须含 Markdown 表格、嵌套列表和围栏代码，公开测试为 Python 文件，以便目视检查。
- 这些 token 只对本次临时账本有效，所以可以打印。
- 收到 SIGINT 或 SIGTERM 时删除临时目录并以退出码 0 结束。

### 17. 文档

在 `workbench/README.md` 增加简短说明：新接口和 `render.py` 的结构、observer 可见范围、预览命令。

## 兼容

- 现有测试应继续通过，不得修改测试文件和 `tests_ui/`。
- 现有飞轮节点图、状态卡片、四个标签页、登录和私有内容开关的行为不变。
- 不得修改 `workflow/` 下的任何文件（包括 flywheel-v1、`workflow/contracts/` 和 v2 模板）。
- 只用标准库，不引入外部资源或前端库。

## 通过标准

第 1 至 17 节中可由单元测试验证的要求全部通过。公开测试和隐藏测试只依据本文写明的名称、字段、规则和错误码。下面的人工清单不写成测试。

## 浏览器自查（E 和 V，不是单元测试，不属于冻结的验收）

E 和 V 可以使用 nanopi 配置中已有的 Playwright MCP（工具名形如 `mcp__playwright__browser_navigate`、`browser_snapshot`、`browser_take_screenshot`、`browser_console_messages`、`browser_evaluate`、`browser_resize`）。浏览器在单独的容器中运行：能访问宿主机局域网地址上的端口，但那里的 `127.0.0.1` 是浏览器容器自己，所以只监听回环的预览打不开。下文的 `<局域网地址>` 指宿主机的局域网 IPv4，运行时自行填入，不要写进提交的文件。

E，每次提交候选之前：

- 在方案的 `verification` 字段写明将做浏览器自查。
- 在自己的检出目录运行 `python3 -B workbench/preview_dashboard.py --host <局域网地址>`，用浏览器打开输出的 `url`，通过登录表单登录。
- 逐项检查下面的人工目视检查清单，确认控制台没有报错；用 `browser_resize` 检查 390px 宽度；工具支持时检查「减少动态效果」，不支持就写明未检查。
- 停止预览，用 `wb say` 报告结果：查了哪些、发现什么、哪些没查。

V，拿到证据之后、请人决定之前：

- 把候选补丁应用到自己的临时检出目录，独立检查同一份清单，不以 E 的报告代替。
- 裁决仍只依据冻结的验收和通过规则。浏览器中的发现写进给人的报告，必要时另开问题单，由人决定是否据此拒绝并写明理由。
- 预览运行的是 E 写的代码，不要直接在宿主机上运行，应放进容器：

```
docker run -d --name wb-preview-v --pull never --init --read-only \
  --tmpfs /tmp:rw,noexec,nosuid,size=64m --user 65534:65534 \
  --cap-drop ALL --security-opt no-new-privileges --memory 512m --pids-limit 64 \
  -e PYTHONDONTWRITEBYTECODE=1 -e HOME=/tmp \
  -p <局域网地址>::8000 -v <检出目录>:/work/repo:ro -w /work/repo \
  wb-runner-git:local python3 -B workbench/preview_dashboard.py --host 0.0.0.0 --port 8000
docker logs wb-preview-v          # 第一行 JSON 中有 token
docker port wb-preview-v 8000     # 查看发布端口
docker rm -f wb-preview-v         # 检查完后清理
```

- 容器内监听 `0.0.0.0`，所以 JSON 中的 `url` 只在容器内有效；浏览器应打开 `http://<局域网地址>:<发布端口>/ui`。
- `<检出目录>` 用宿主机上的绝对路径，且须让容器内的非 root 用户可读（`mktemp -d` 建的目录默认不可读）；其中不要放隐藏测试或其他私有文件。不要挂载 docker socket，不要发布其他端口。

E 和 V 都要遵守：

- 浏览器服务由 E 和 V 共用，只打开合成数据的预览。不打开真实运行的看板，不输入真实 token，不显示私有验收内容；截图和文件名中不得出现隐藏测试的内容。
- 检查完关闭页面。
- 没有实际做过的目视检查不得说成做过。MCP 不可用时如实说明，然后继续流程。

## 人工目视检查清单（不在测试范围内）

测试沙箱没有浏览器和 node，测试通过不代表页面能正常运行（脚本语法错误也测不出来）。E 和 V 会先按上一节用浏览器自查，但以人的检查为准。采纳前由人运行第 16 节的预览命令，打开 `url`，逐项确认：

最重要的三项：

- [ ] Markdown：任务正文、阶段模板、方案、问题单中的表格、嵌套列表、代码块、链接显示正确；写入的 HTML 只显示为文字。
- [ ] 双轮图：三秒内能看出当前在哪一步、哪个环、等谁、从何时起、第几轮；动效适度，终态静止；系统开启「减少动态效果」后无动效；灰度下仍可辨认。
- [ ] 代码：JSON 有缩进，代码和补丁有行号与高亮，增删行清楚，复制得到原文，长内容可折叠，横向可滚动。

其他：

- [ ] 页面能登录，浏览器控制台没有报错。
- [ ] 停留超过两个轮询周期，滚动位置、展开区、标签页不变，动画不重启。
- [ ] 任务列表一眼能看出每个任务的状态、责任方和已等待时间；点击可切换。
- [ ] 关键节点和切换记录按顺序排列，带时间和耗时，重试回路看得懂。
- [ ] 共享区中问题单的状态、归属环、严重程度和历史清楚可读。
- [ ] 勾选「显示私有内容」后出现 `v_only` 问题单；取消后立即消失，只剩数量。
- [ ] 窗口宽度 390px 时整页不横向滚动。
- [ ] 原有的标签页和事件日志照常工作。

## 约束

- 只能修改 `workbench/`，不能修改测试文件；补丁不超过 128 KiB，最多 3 个候选。
- 测试沙箱为 Python 3.11、有 git、单 CPU、`/tmp` 不可执行；除本机回环外无网络，无浏览器、node、docker，自动测试不得依赖这些。E 和 V 在沙箱外可通过 Playwright MCP 使用浏览器，仅用于「浏览器自查」一节。测试需用 `PYTHONPATH=workbench` 直接导入模块；脚本用 `python3` 启动。
- 本轮不做跨账本的任务历史和问题单导出导入（第 4 轮），不在看板上做任何写操作。
