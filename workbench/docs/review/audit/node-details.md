# Dashboard node details (run e9eb6e86638c)

Captured 2026-12-21T14:44:25.353Z from http://${WB_HOST}:34557/ui

## E 任务 (`etask`)

- Status: ✓ 已记录

```text
E 读任务/反馈 · ✓ 已记录

输入：任务与工作流事件
标准：–
输出：E 已在本 run 提交事件
证据：#3 candidate_ready
```

## E 方案 (`plan`)

- Status: 未记录

```text
E 方案 · 未记录

输入：任务与验收记录
标准：未记录
输出：未记录独立方案
证据：无
```

## E 补丁 (`candidate`)

- Status: ✓ 已记录

```text
E 候选补丁 · ✓ 已记录

输入：任务与验收记录
标准：未记录
输出：候选 #3 · dff1e6971d70
证据：第 1 轮，1202 bytes
```

## E 诊断 (`diagnose`)

- Status: 未记录

```text
E 读证据/诊断 · 未记录

输入：裁决或工作流事件
标准：–
输出：未记录交接给 E
证据：无；交接不一定代表重试已完成
```

## V 冻结 (`freeze`)

- Status: ✓ 已记录

```text
V 冻结验收 · ✓ 已记录

输入：任务
标准：未记录
输出：验收记录已冻结
证据：无公开策略
```

## Runner (`runner`)

- Status: ✓ ok

```text
Runner 执行测试 · ✓ ok

输入：候选补丁
标准：公开测试与私有测试
输出：ok
证据：公开测试 exit=0 · run=15 · holdout=通过
```

## V 判定 (`verdict`)

- Status: ✓ pass

```text
V 判定 · ✓ pass

输入：Runner 证据
标准：未记录
输出：pass
证据：第 1 轮 · 3:51:20 PM
```

## 共享交换 (`exchange`)

- Status: ✓ 验收1 候选1 证据1

```text
共享交换 · ✓ 验收1 候选1 证据1

输入：工作流事件
标准：公开验收 / 候选 / 证据摘要
输出：下一责任方 人工决策
证据：#1 task_submitted → V
#2 acceptance_frozen → E
#3 candidate_ready → runner
#4 evidence_ready → V
#5 awaiting_decision → 人工
```

## 人工决策 (`human`)

- Status: ✓ 已交接

```text
人工决策 · ✓ 已交接（当前责任方）

输入：工作流交接
标准：–
输出：等待人工决策
证据：#5 awaiting_decision
```

## Console errors

- none
