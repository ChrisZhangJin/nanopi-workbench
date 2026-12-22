# E3 按冻结验收实现候选

## 目的

E 依据已提交的 `plan_ready` 实现一份候选补丁，并提交 `candidate_ready`。候选必须与本轮方案一致。

## 输入

- `plan_ready` 事件：本轮 `attempt` 与 `plan`（服务端已存储）。
- 仓库快照（`wb repo` 或 `/repo`，仅公开文件）。
- `acceptance_frozen` 的公开部分与 `plan.strategy`、`plan.criteria`。

## 必须产出

提交 `candidate_ready`，payload 为：

- `attempt`：整数，必须等于 `plan_ready` 中的 `attempt`。
- `patch`：统一补丁文本（代码运行），通过 `wb submit-patch` 提交，包含 `sha256` 与 `base_sha256`。
- `base_sha256`：必须等于运行的基础快照 sha256。
- `sha256`：补丁文本的 sha256。
- `note`（可选）：简短说明。

## 完成标准

- 服务端接受候选（状态 `plan_ready` → `candidate_ready`），且事件记录了 `plan`。
- 补丁只修改允许路径，并能通过 `git apply --check`。

## 禁止事项

- 不得在没有 `plan_ready`（同一 `attempt`）时提交候选；服务端返回 400 `submit plan_ready first`。
- 不得提交与历史候选完全相同的补丁（服务端返回 409）。
- 不得修改 `attempt` 为其他值或伪造 `base_sha256`。
- 不得在候选中包含私有测试或 holdout 内容。

## 阻塞时如何报告

若无法依据方案完成实现，使用 `say` 说明原因；不要提交与方案无关的补丁，也不要绕过 `plan_ready`。
