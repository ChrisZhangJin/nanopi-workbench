# 任务（第 1 轮）：为飞轮每个阶段提供明确的模板（flywheel-v2）

## 背景

总目标是让 Workbench 自我迭代：E、V 按飞轮状态正常工作，两个飞轮的共享区有明确规定，看板清楚展示任务与状态切换。本轮只做阶段模板。

现状：flywheel-v1 只有 E2、E3、V2、V3、V4 五份模板，E1/E4/E5 共用 E2 模板，V1、V5、人工审核没有模板。

## 要求

1. 新增工作流 `flywheel-v2`：文件为 `workbench/workflow/flywheel-v2.json`，id 为 `flywheel-v2`，version 为 2，节点和边的 id 与 v1 相同；并将其加入 `workbench.py` 的 `WORKFLOWS`。
2. 除共享节点 X 外，每个节点都有独立模板，路径为 `workflow/contracts/v2/<节点ID>.md`，节点 ID 为 E1 E2 E3 E4 E5 V1 V2 V3 V4 V5 H；X 的 contract 为 null；V5 的 implemented 保持 false。
3. 每份模板依次包含以下二级标题，且每节非空：目的、输入、必须产出、完成标准、禁止事项、阻塞时如何报告、交接。「交接」一节写明下一节点 ID 和触发的状态或事件。模板内容须与服务端实际规则一致，E 侧模板不得要求读取私有或隐藏测试内容。
4. `workbench.py` 新增函数 `validate_contract(markdown)`，返回问题列表（字符串），合格时返回空列表；缺少标题、标题顺序错误、某节为空，都要在问题中报出对应的标题名。
5. `load_workflow("flywheel-v2")` 对每份模板做校验，任一模板不合格时抛出 `WBError` 500，错误信息包含该模板的路径。
6. `wb next` 在 v2 运行中下发的节点如下：
   - E：在 `acceptance_frozen`、`verdict_fail`、`decision_rejected` 时为 E2，在 `plan_ready` 时为 E3；
   - V：在 `new` 时为 V2，在 `evidence_ready` 时为 V4；
   - runner：在 `candidate_ready` 时为 V3。
7. 新增行为：开启 `human_gate` 的 v2 运行处于 `awaiting_decision` 时，V 的 `wb next` 返回节点 H 的模板。H 模板写明 V 需向人汇报、询问采纳还是驳回、结束本轮并等待回答，得到回答前不得提交决定。

## 兼容

- flywheel-v1 的行为和文件内容保持不变：不得改动 `workflow/flywheel-v1.json`，也不得改动 `workflow/contracts/` 下现有的五个文件。
- 未开启 `human_gate` 的运行不下发 H。
- 现有测试应继续通过。
- 只用标准库。

## 通过标准

以上要求全部可由单元测试验证并通过。

## 约束

- 只能修改 `workbench/`，不能修改测试文件。
- 沙箱无网络、无 docker，测试需用 `PYTHONPATH=workbench` 直接导入模块。
- 本轮不改看板。
