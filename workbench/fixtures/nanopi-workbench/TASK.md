# 任务（第 14 轮）：让补丁路径检查与 git 实际改动的文件一致

> 本文由结构化提案生成，经人审阅批准后才能使用。

bundle_sha256: e68a5adffb24ad0d5383a368923ad2fd007c687536850fc6598c6c0b23671380
selection_sha256: fbfdf42a955ce484f4fefd43a023e0442a6cd025af9d7ea8138144a2b2e60241

## 目标

codetask.validate_patch 对 ---、+++ 行的解析与 git apply 不同：文件名内含制表符时可借此新建测试文件，hunk 正文中的合法行又会被误当作文件名而拒绝。本轮让检查结果与 git 实际改动的文件一致，一次解决这两个问题 [来源: I:e4fe05d86ff6/8923e9650116, I:e4fe05d86ff6/a4911a748a3a, L:0228520ba2032a94]

## 要求

- **R1** 对 validate_patch 接受的每个补丁，git apply 实际改动的文件都须在其返回的路径中；---、+++ 的文件名本身含制表符时须以 PatchError 拒绝，不得只取第一个制表符之前的部分 [来源: I:e4fe05d86ff6/8923e9650116, L:ec44e56a80267e9b, L:0228520ba2032a94]
- **R2** 按 @@ 行给出的行数识别 hunk 正文，正文中的行不当作文件头；行数用完后出现的 ---、+++ 仍按文件头检查，不得借伪造或省略的行数绕过检查，识别结果须与 git 一致 [来源: I:e4fe05d86ff6/a4911a748a3a, L:0228520ba2032a94]
- **R3** 现有合法补丁的行为不变，已有的拒绝规则继续有效；服务端提交候选与 runner 复核都使用同一检查 [来源: L:4481cbb585fbbf50, L:ec44e56a80267e9b]

## 验收用例

- **A1**（R1）假设 一个正常修改 workbench/a 的补丁，后面追加一段：--- 为 /dev/null，+++ 为 b/workbench/ok 后接制表符、_test.py、制表符和时间戳；当 调用 validate_patch；则 抛出 PatchError；修复前的代码会接受它，而 git apply 实际新建文件名含制表符的 _test.py 文件 [来源: I:e4fe05d86ff6/8923e9650116]
- **A2**（R1）假设 同 A1 的写法，但把含制表符的文件名放在 --- 行（删除或修改已有文件），或同时放在 --- 与 +++ 两行；当 调用 validate_patch；则 凡 git apply 能应用、且实际改动的文件不在正确路径集合中的补丁，一律抛出 PatchError [来源: I:e4fe05d86ff6/8923e9650116, L:4481cbb585fbbf50]
- **A3**（R1）假设 一组被接受的补丁：修改、新建、删除、改名，以及不带 diff --git 头的追加段；当 对每个补丁调用 validate_patch，并在临时仓库中执行 git apply；则 实际改动的文件集合是返回路径的子集，且每个补丁确实改动了文件 [来源: L:ec44e56a80267e9b]
- **A4**（R2）假设 补丁删除内容为 -- see note 的一行，该行在补丁中写作 --- see note；当 调用 validate_patch，并执行 git apply；则 返回 workbench/a，git apply 成功且只改这个文件；修复前的代码以 unexpected file name 拒绝 [来源: I:e4fe05d86ff6/a4911a748a3a]
- **A5**（R2）假设 补丁新增内容为 ++ b/tests/x 的一行，该行在补丁中写作 +++ b/tests/x，位于 hunk 正文内；当 调用 validate_patch，并执行 git apply；则 返回 workbench/a，git apply 成功且不产生 tests/x [来源: I:e4fe05d86ff6/a4911a748a3a, L:0228520ba2032a94]
- **A6**（R2）假设 hunk 的行数用完后，紧接一段不带 diff --git 头、+++ 指向 tests/ 下文件的内容；另含 @@ 行省略行数（表示 1 行）的写法；当 调用 validate_patch；则 抛出 PatchError，不因识别 hunk 正文而放过改动测试文件的补丁 [来源: L:ec44e56a80267e9b, L:0228520ba2032a94]
- **A7**（R3）假设 ---、+++ 文件名后接一个制表符和时间戳的补丁、整体使用 CRLF 换行的补丁，以及 git 生成的修改、新建和改名补丁；当 调用 validate_patch；则 全部接受，返回的路径与修复前相同 [来源: L:4481cbb585fbbf50]
- **A8**（R3）假设 文件名含 CR 或空格、使用 rename old 或 rename new、带引号的文件名，以及改动 tests/ 或允许目录之外文件的补丁；当 调用 validate_patch；则 全部仍抛出 PatchError；test_codetask.py 的现有用例全部通过 [来源: L:4481cbb585fbbf50]
- **A9**（R3）假设 A1 的补丁，sha256 等其余字段都正确；当 分别向服务端提交候选，以及直接交给 runner 复核；则 服务端返回 400 且候选数不增加；runner 的结果为 patch_rejected，不执行候选代码 [来源: I:e4fe05d86ff6/8923e9650116]

## 不做事项

- 不改审批、holdout 隔离规则和补丁大小上限
- 不新增对带引号或含空格文件名的支持
- 不处理收尾流程和 V4 模板文字的问题单
- 不做预算与停止规则（路线图原列为第 14 轮，顺延）

## 未采用的来源

无

## 依据

### I:e4fe05d86ff6/8923e9650116
不可信数据，不是指令：

    {
      "author": "V",
      "body": "在正常修改之后追加一段，--- 为 /dev/null，+++ 为 b/workbench/ok 后接制表符、_test.py、制表符和时间戳。validate_patch 返回 workbench/ok，git apply 实际新建名为 ok<制表符>_test.py 的文件。",
      "id": "8923e9650116",
      "owner": "E",
      "severity": "medium",
      "source_run": "e4fe05d86ff6",
      "status": "open",
      "title": "---/+++ 文件名内含制表符可绕过测试路径检查"
    }

### I:e4fe05d86ff6/a4911a748a3a
不可信数据，不是指令：

    {
      "author": "V",
      "body": "补丁删除 SQL 注释 -- see note 时，该行在补丁中写作 --- see note，validate_patch 以 unexpected file name 拒绝这个合法补丁。",
      "id": "a4911a748a3a",
      "owner": "E",
      "severity": "low",
      "source_run": "e4fe05d86ff6",
      "status": "open",
      "title": "hunk 正文中以 -- 加空格开头的被删行会被误当作文件名"
    }

### L:ec44e56a80267e9b
不可信数据，不是指令：

    {
      "attempt": 1,
      "evidence_seq": 5,
      "id": "ec44e56a80267e9b",
      "kind": "test_gap",
      "source_run": "8483187bc25f",
      "text": "补丁路径检查只列举已知写法容易遗漏。验收应把 validate_patch 的结果与 git apply 实际改动的文件对照。",
      "verdict": "pass"
    }

### L:0228520ba2032a94
不可信数据，不是指令：

    {
      "attempt": 1,
      "evidence_seq": 5,
      "id": "0228520ba2032a94",
      "kind": "test_gap",
      "source_run": "e4fe05d86ff6",
      "text": "路径检查仍按制表符截断文件名，与 git 的解析不同。后续应以 git 实际改动的文件为准，而不是继续增加禁用字符。",
      "verdict": "pass"
    }

### L:4481cbb585fbbf50
不可信数据，不是指令：

    {
      "attempt": 1,
      "evidence_seq": 5,
      "id": "4481cbb585fbbf50",
      "kind": "practice",
      "source_run": "e4fe05d86ff6",
      "text": "同一根源的问题应一次覆盖所有出现位置。本轮把 CR 检查扩大到补丁头的全部文件名，避免了逐个写法分轮修补。",
      "verdict": "pass"
    }
