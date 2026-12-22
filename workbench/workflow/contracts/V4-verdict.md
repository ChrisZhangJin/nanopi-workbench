# V4 判定并归档

## 目的

V 依据 `evidence_ready` 做出 pass/fail 判定，并提交 `verdict`。判定结果决定下一步：fail 且未达上限 → `verdict_fail`（回到 E）；pass 或达上限 → `awaiting_decision`（交人工）。

## 输入

- `evidence_ready` 事件（完整证据，V 可读）。
- `candidate_ready` 事件与 `plan_ready` 事件（方案，作为判定上下文）。
- 冻结的验收（含 private）。

## 必须产出

提交 `verdict`，payload 为：

- `verdict`：`pass` | `fail`。
- `summary`（工作流运行必需）：字符串，公开可见的判定摘要（≤2048 字节），E 与观察者都会看到。
- `reasons`（可选）：数组，仅 V 可见的理由。
- `result`（toy 运行）：按既有格式。

## 完成标准

- 服务端接受判定（状态 `evidence_ready` → `verdict_fail` 或 `awaiting_decision`）。
- `summary` 非空且不包含 holdout 的名称、输出或哈希。

## 禁止事项

- 不得在 `summary` 中泄露私有测试内容。
- 不得在没有 `evidence_ready` 时提交判定。
- 不得修改已记录的证据。
- 不得把 `pass` 判定作为绕过人工审核的理由（pass 仍进入 `awaiting_decision`）。

## 阻塞时如何报告

若证据不足以判定（例如 `inconclusive`），仍需提交 `fail` 并在 `summary` 中说明原因，或使用 `say` 请求人工处理。
