# V2 定义并冻结验收

## 目的

在候选实现开始前，由 V 确定公开验收（public）与私有验收（private/holdout），并把它们冻结。冻结后 E 只能按公开部分实现，私有部分永不透露给 E。

## 输入

- 任务本身（`task` 事件，含 `fixture` 与基础仓库快照 `base_sha256`）。
- V1 阶段整理的澄清需求（若有，由 V 自行记录，不向 E 转发）。

## 必须产出

提交 `acceptance_frozen`，payload 必须包含：

- `public`：对象，代码运行为 `{"files": {PATH: TEXT}}`，E 可见。
- `private`：对象，代码运行为 `{"files": {PATH: TEXT}}`，仅 V 与 runner 可见。
- `pass_rule`：字符串，代码运行固定为 `"all suites pass"`。
- `plan`（工作流运行必需）：对象，且**必须**包含
  - `strategy`：字符串，≤2048 字节，说明验收如何覆盖任务（公开语言，不含私有用例内容）。
  - `criteria`：字符串，≤2048 字节，列出通过判据（公开语言）。

## 完成标准

- 服务端接受该转移（状态 `new` → `acceptance_frozen`）。
- 公开文件可被导入并收集到测试（discovery 通过）。
- `strategy` 与 `criteria` 非空，且不泄露私有用例的具体输入或期望值。

## 禁止事项

- 不得把私有文件内容、期望值或 holdout 名称写入 `plan`、`public` 或任何对 E 可见的字段。
- 不得在冻结后修改 acceptance（冻结是不可变的）。
- 不得替 E 编写候选实现。
- 不得使用 `plan` 之外的字段名（只允许 `strategy` 与 `criteria`）。

## 阻塞时如何报告

若任务无法给出可测验收（例如缺少 fixture 或 discovery 失败），不要强行冻结；在对话中用 `say` 说明阻塞原因，并保持状态为 `new`，由人工介入。
