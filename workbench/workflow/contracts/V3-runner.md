# V3 Runner 运行测试

## 目的

Runner 在隔离环境中对候选运行公开与 holdout 测试，并提交 `evidence_ready`。Runner 只报告事实，不做判定。

## 输入

- `candidate_ready` 事件（`sha256`、`attempt`、`paths`）。
- 基础快照与私有 holdout 文件（仅 runner 可读）。

## 必须产出

提交 `evidence_ready`，payload 为：

- `candidate_sha256`：必须等于当前候选的 `sha256`。
- `status`：`ok` | `inconclusive` | `patch_rejected`。
- `suites`：恰好包含 `public` 与 `holdout` 两个对象，各含 `status`、`exit_code`、`run`、`failures`、`errors`、`output_tail` 等字段。
- `attempt`、`isolation`、`runner_version`（如有）。

## 完成标准

- 服务端接受证据（状态 `candidate_ready` → `evidence_ready`），且证据不超过 64 KiB。
- `suites` 键集合精确等于 `{public, holdout}`。

## 禁止事项

- 不得在证据中给出判定（pass/fail）；判定由 V4 完成。
- 不得修改候选补丁或测试文件。
- 不得把 holdout 的名称或输出放入 E 可见字段（服务端会裁剪，但 runner 不应主动输出）。

## 阻塞时如何报告

若测试环境无法启动，提交 `status: inconclusive` 并在 `reason` 中说明，而不是伪造通过结果。
