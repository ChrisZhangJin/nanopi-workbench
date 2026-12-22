# E2 提出可测方案（含 E1/E4/E5 检查点）

## 目的

E 在编写候选前，基于冻结验收与（若有）上一轮反馈，提出一份可验证的方案。该方案由服务端记录，作为后续候选的依据。本文件同时覆盖以下检查点：

- **E1 取问题与经验**：读取任务描述与历史经验（仅首轮，`attempt` = 1）。
- **E4 读结果与证据**：在 `verdict_fail` 后读取公开反馈（exit_code、run、failures、errors、output_tail，以及 holdout 的通过/失败计数）。
- **E5 诊断调整**：根据 E4 的结果判断失败原因，决定下一轮方案的改动，并在 `plan` 中写明。

## 输入

- `acceptance_frozen` 事件（仅 `public` 部分与 `plan.strategy`、`plan.criteria`）。
- 首轮（attempt = 1）：任务描述与验收公开部分。
- 重试（attempt > 1）：`verdict_fail` 事件中的公开反馈，以及最近一次 `evidence_ready` 的 `seq`。

## 必须产出

提交 `plan_ready`，payload 为：

- `attempt`：整数，等于当前候选数 + 1（服务端会检查）。
- `plan`：对象，字段为
  - `hypothesis`：字符串，≤2048 字节，本轮假设（为什么会通过）。
  - `approach`：字符串，≤2048 字节，实现方式。
  - `verification`：字符串，≤2048 字节，自测方式（公开测试内）。
  - `changes`：字符串，≤2048 字节。**attempt > 1 时必填**，写明相对上一轮做了什么改动及原因。
- `evidence_seq`：整数。**attempt > 1 时必填**，必须等于最近一次 `evidence_ready` 事件的 `seq`。

## 完成标准

- 服务端接受 `plan_ready`（状态 `acceptance_frozen` 或 `verdict_fail` → `plan_ready`）。
- 所有字符串字段非空、≤2048 字节。
- 方案只使用公开反馈，不引用 holdout 的名称、输出或哈希。

## 禁止事项

- 不得在方案中引用私有或 holdout 的具体内容。
- 不得跳过 `plan_ready` 直接提交 `candidate_ready`（服务端会以 400 拒绝）。
- 不得修改 `attempt` 或 `evidence_seq` 的含义（不要伪造证据序号）。
- 不得未经 E4 读取反馈就直接提出重试方案。

## 阻塞时如何报告

若公开反馈不足以形成方案，使用 `say` 说明缺失的信息，并保持当前状态，不提交 `plan_ready`。
