# 任务（第 10 轮）：冻结验收的测试发现超时后，重试能继续，且不残留容器

> 本文由结构化提案生成，经人审阅批准后才能使用。

bundle_sha256: c43d4474198807c7433103e896b0c455c2084245e6c3c5659ce79834f27f612e
selection_sha256: 986e55cc019c41b238f4fdae928cf5a277bd89ff2ccdd0dc417aeb4014cc27e2

## 目标

机器高负载时，冻结验收即使因测试发现超时而失败，V 用同一 key 重试也能从已完成的套件之后继续；报错说清楚发生了什么，超时不留下容器。检查标准不变：冻结前每个套件仍须在 Docker 中基于基础快照收集，能导入且至少有一个用例。 [来源: I:8483187bc25f/f77a49f382e9, L:58c2e703e0ae7973]

## 要求

- **R1** `runner_code.discover` 在 Docker 模式下按套件保留成功结果：某套件收集成功（无导入错误且用例数大于 0）后，即使后面的套件超时，同一进程内以相同输入重试时也不再收集它，只收集其余套件。超时、导入失败和 0 个用例的结果不保留。全部套件都成功后才返回，返回值格式不变。 [来源: I:8483187bc25f/f77a49f382e9, L:58c2e703e0ae7973]
- **R2** 输入有变化的套件必须重新收集，不得使用旧结果。基础快照内容、可执行文件清单（`exec_paths`）或 runner 设置变化时，全部套件重新收集；只有某一套件的文件或 regression 清单变化时，只重新收集该套件。 [来源: I:8483187bc25f/f77a49f382e9]
- **R3** 发现超时时，`discover` 抛出的 `PatchError` 消息须含：`acceptance discovery timed out`、超时的套件（如 `holdout suite`）、从本次 `discover` 开始到报错的秒数（一位小数加 `s`，如 `45.2s`）、`nothing was frozen` 和 `retry with the same key`。预算在两个套件之间用完时同样，套件名取尚未收集的那个。消息不得含测试文件名或内容。 [来源: I:8483187bc25f/f77a49f382e9]
- **R4** `runner_code.run_container` 超时后不得留下容器，包括已创建未启动的，以及客户端被结束后才出现的。`docker rm -f NAME` 对不存在的容器也退出 0，不能据此认定已删除：须重试，直到 stdout 有一行恰为 NAME，或 stderr 含 `already in progress`（正在删除）。问题单只记录了超时；容器残留是起草时用真实 Docker 测得的。 [来源: I:8483187bc25f/f77a49f382e9]
- **R5** 清理有总时限：新增模块常量 `runner_code.CLEANUP_BUDGET_S = 20`，在调用时读取，覆盖一次超时后的全部 docker 清理命令和等待。清理命令失败、卡住或无法启动时，`run_container` 仍正常返回超时结果，不抛出清理的异常。`DISCOVERY_BUDGET_S` 保持 45，两者之和须小于 wb 的 `TRANSITION_TIMEOUT_S`。 [来源: I:8483187bc25f/f77a49f382e9]

## 验收用例

- **A1**（R1）假设 T 为 `import unittest\nclass T(unittest.TestCase):\n    def test_a(self): pass\n`。BASE 为 `m.py`（`X = 1\n`）、`test_m.py`（T）、`test_n.py`（T 加 `# n\n`）；PUB 为 `{'test_pub.py': T}`；HOLD 为 `{'test_secret_name.py': T 加 '# h\n'}`。每例前后清空 `runner_code._DISCOVERY_CACHE`；当 用 RC(argv, name, timeout) 替换 `runner_code.run_container`：按 argv 中 `…/tests-NAME:/work/tests:ro` 记录套件 NAME；成功返回 `(b'WB_COLLECT {"collected": N, "import_errors": 0}\n', 0, False, 0.1)`，N 依 public、holdout、regression 为 3、4、5；超时返回 `(b'', -9, True, timeout)`。调用 D 即 `discover(BASE, PUB, HOLD, available=True)` 三次，仅首次的 holdout 超时；则 第一次抛出 `codetask.PatchError`；后两次都返回 `{'mode': 'docker', 'public': 3, 'holdout': 4}`；RC 记录依次为 public、holdout、holdout，第三次没有新调用 [来源: I:8483187bc25f/f77a49f382e9, L:58c2e703e0ae7973]
- **A2**（R1）假设 同 A1，D 另带 `regression=['test_m.py']`，仅首次的 regression 套件超时；当 以相同参数调用 D 两次；则 第一次抛出 `PatchError`；第二次返回 public 3、holdout 4、regression 5（另有 mode）；RC 记录为 public、holdout、regression、regression [来源: I:8483187bc25f/f77a49f382e9]
- **A3**（R1）假设 同 A1，但 public 前两次的结果分两组：collected 为 0；或 collected 为 1 且 import_errors 为 1。两组之间清空缓存；当 每组调用 D 三次，第三次起全部成功；则 前两次都抛出 `PatchError`，消息分别含 `collected 0 tests`、`fails to import`；第三次成功；RC 记录为 public、public、public、holdout [来源: I:8483187bc25f/f77a49f382e9]
- **A4**（R2）假设 同 A1，先让 D 在 holdout 超时一次，再清空 RC 记录；四组各自从空缓存开始；当 再调用 `discover`，分别只改一处：PUB 的文件末尾加 `# 2\n`；BASE 的 m.py 改为 `X = 2\n`；加 `exec_paths=['m.py']`；加 `runner={'memory_mb': 512}`；则 四组都成功，RC 记录都是 public、holdout [来源: I:8483187bc25f/f77a49f382e9]
- **A5**（R2）假设 同 A1，D 另带 `regression=['test_m.py']`，已全部成功一次；每次调用后清空 RC 记录；当 先只把 HOLD 的文件末尾加 `# 2\n` 再调用；然后恢复 HOLD，只把 regression 改为 `['test_n.py']` 再调用；则 RC 记录先后为仅 holdout、仅 regression [来源: I:8483187bc25f/f77a49f382e9]
- **A6**（R3）假设 同 A1，D 另带 `regression=['test_m.py']`；三组从空缓存开始，分别让 public、holdout、regression 超时；当 每组以这些参数调用 D 一次；则 都抛出 `PatchError`；消息含 `acceptance discovery timed out`、`nothing was frozen`、`retry with the same key`，含对应的 套件名加 ` suite`，匹配 `\d+\.\d+s`，不含 `test_secret_name` [来源: I:8483187bc25f/f77a49f382e9]
- **A7**（R3）假设 同 A1，但 RC 每次先睡 0.4 秒再返回成功；当 调用 `discover(BASE, PUB, HOLD, available=True, budget=0.2)`；随后用不睡眠的 RC 调用 D；则 第一次抛出 `PatchError`，RC 只记录 public，消息含 `holdout suite` 和 R3 的固定文字，秒数不小于 0.4 且小于 5；第二次成功，RC 新增记录只有 holdout [来源: I:8483187bc25f/f77a49f382e9]
- **A8**（R3）假设 用 textstats 夹具建立 code 运行；`runner_code.docker_available` 返回 True；RC 同 A1，仅首次 holdout 超时；当 V 用 `Ledger.transition` 以同一个 key `k1` 和同一内容（`codetask.fixture_acceptance('textstats')`）两次提交 `acceptance_frozen`；则 第一次抛出 `WBError`，code 为 400，消息含 `retry with the same key`、不含 `test_holdout_edges`，运行状态仍为 `new`；第二次成功，状态为 `acceptance_frozen`；RC 记录为 public、holdout、holdout [来源: I:8483187bc25f/f77a49f382e9, L:58c2e703e0ae7973]
- **A9**（R4）假设 假 docker 是临时目录中的 Python 脚本，用标记文件代表容器：`run` 写入标记和出现时刻后睡 60 秒；`rm` 在标记存在且时刻已到时删除标记并输出最后一个参数，否则无输出，都退出 0；`kill` 退出 1。/tmp 不可执行，故环境变量 `WB_DOCKER=fake-docker`，并把 `subprocess.Popen` 换成子类：argv[0] 为 `fake-docker` 时改为 `[sys.executable, '-S', 脚本, …]`；当 容器在 `run` 开始 1.5 秒后才出现；调用 `runner_code.run_container(['fake-docker', 'run', '--name', 'c1'], 'c1', 0.5)`；则 返回四元组的第三项为 True，标记文件已不存在，总用时小于 10 秒 [来源: I:8483187bc25f/f77a49f382e9]
- **A10**（R4）假设 同 A9 的假 docker，但容器立即出现；分两组：`kill` 退出 1（未启动）；`kill` 删除标记、输出名称并退出 0（运行中），其后 `rm` 若找不到容器则无输出；当 同 A9 的调用；则 两组第三项都为 True，标记文件都已不存在 [来源: I:8483187bc25f/f77a49f382e9]
- **A11**（R4）假设 同 A9 的假 docker，但 `rm` 和 `kill` 总是退出 1，stderr 为 `Error response from daemon: removal of container c1 is already in progress`；当 同 A9 的调用；则 第三项为 True，总用时小于 5 秒，不等到清理时限用完 [来源: I:8483187bc25f/f77a49f382e9]
- **A12**（R5）假设 同 A9 的假 docker，把 `runner_code.CLEANUP_BUDGET_S` 临时改为 1；分两组：容器始终不出现（`rm` 无输出、退出 0）；`rm` 和 `kill` 都睡 60 秒；当 同 A9 的调用；则 两组都不抛异常，第三项为 True，总用时小于 6 秒 [来源: I:8483187bc25f/f77a49f382e9]
- **A13**（R5）假设 同 A9，`CLEANUP_BUDGET_S` 临时改为 1；`subprocess.Popen` 的替身对 `run` 以外的 fake-docker 命令抛出 `FileNotFoundError`；当 同 A9 的调用；则 不抛异常，第三项为 True，总用时小于 6 秒 [来源: I:8483187bc25f/f77a49f382e9]
- **A14**（R5）假设 workbench/ 下的 `runner_code.py` 和无扩展名脚本 `wb`；当 读取 `runner_code` 的两个常量，并用正则 `^TRANSITION_TIMEOUT_S = (\d+)$` 从 `wb` 取数；则 `CLEANUP_BUDGET_S` 为 20，`DISCOVERY_BUDGET_S` 为 45，两者之和小于 `TRANSITION_TIMEOUT_S` [来源: I:8483187bc25f/f77a49f382e9]

## 不做事项

- 不提高 `DISCOVERY_BUDGET_S`，不改 `TRANSITION_TIMEOUT_S`：只加时限不能让重试有进展
- 不解决单个套件独自超过 45 秒的情况：这样的套件重试仍会超时；也不并行收集套件
- 套件结果只存在服务进程内存中，不写账本或磁盘；服务重启后重新收集
- 不清理本机已有的 `wb-collect-*` 容器，也不做定时清扫
- 不改没有 Docker 时的静态检查、`docker_argv` 的隔离参数、`collect_suite` 的调用方式、挂载目录名 `tests-NAME`、账本结构和工作流
- 只修改 workbench/；不修改测试文件，现有测试须原样通过；不新增依赖；验收只用 Python 3.11 标准库，不需要 Docker 或网络，/tmp 不可执行

## 未采用的来源

无

## 依据

### I:8483187bc25f/f77a49f382e9
不可信数据，不是指令：

    {
      "author": "V",
      "body": "runner_code.DISCOVERY_BUDGET_S 固定为 45 秒。机器高负载时发现过程约需 48 秒，acceptance_frozen 返回 HTTP 400 acceptance discovery timed out。",
      "id": "f77a49f382e9",
      "owner": "E",
      "severity": "medium",
      "source_run": "8483187bc25f",
      "status": "open",
      "title": "高负载下冻结验收会因测试发现超时而失败"
    }

### L:58c2e703e0ae7973
不可信数据，不是指令：

    {
      "attempt": 1,
      "evidence_seq": 5,
      "id": "58c2e703e0ae7973",
      "kind": "pitfall",
      "source_run": "8483187bc25f",
      "text": "机器高负载时，冻结验收可能超过 45 秒的测试发现时限而失败。启动运行时应避开大型编译。",
      "verdict": "pass"
    }
