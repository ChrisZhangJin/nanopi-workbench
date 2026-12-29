# 任务（第 24 轮）：修好 runner 测试环境，让现有测试真正运行

> 本文由结构化提案生成，经人审阅批准后才能使用。

bundle_sha256: 0fe3f1ac858815a82345324270b10f89c6476e9136c81ce0826c0ef4751e14c7
selection_sha256: 06c0ad0c2221734939afe69bd77137bf2d3ce6dd2166fbb9bc7cb558dda64462

## 目标

让现有测试都能在 runner 容器里真正运行；确实不能在其中运行的，逐个列明原因和替代验证办法。不得删除、跳过或放宽已有测试。 [来源: I:2ab1ac2c8c4e/181e50a45d39]

## 要求

- **R1** test_dashboard.DashboardHTTP 全部 12 个用例和 test_nanopi_roles 的双角色用例须在 runner 限制下运行并通过。现因容器内无 docker，内层评估总是 inconclusive，第 3 次重复提交补丁被 409 拒绝；仅换第 3 个补丁不够，内层套件须得出真实结果。 [来源: I:2ab1ac2c8c4e/181e50a45d39, I:2ab1ac2c8c4e/89c27db0721c, L:b40cccbd7ae69322]
- **R2** 测试用的内层评估替代程序只能由测试显式启用；正式 runner 在 docker 不可用时仍须返回 inconclusive 且不执行候选代码。不得把 docker 套接字交给 runner 容器，也不得放宽其网络、只读、权限和资源限制。 [来源: I:2ab1ac2c8c4e/181e50a45d39, I:2ab1ac2c8c4e/89c27db0721c]
- **R3** runner 各套件的容器须回收孤儿进程。test_resident_setup 的 test_z_processes_running_then_stop_cleanly 在测试进程为 PID 1 时失败，加 docker 的 --init 后通过；全量对比的探测程序已自行回收，其他套件没有。 [来源: I:7c331197e926/8ca5391a306e, L:78c6df0b1f838923]
- **R4** 6 个依赖真实 docker 的用例在 runner 内仍不能运行，须在文档中逐个列明编号、原因和替代验证命令：test_codetask 的 DockerRunnerTests 3 个、DockerDiscoveryTests 1 个，GitImageTests 1 个，StartScriptWorkflow 1 个。 [来源: I:2ab1ac2c8c4e/181e50a45d39, I:2ab1ac2c8c4e/89c27db0721c]
- **R5** 不得删除、跳过或放宽已有测试：现有用例编号全部保留，断言和跳过条件不得放宽，不得新增跳过。采纳前须在真实 runner 容器中对基线和候选各跑一次全量测试并比较。 [来源: I:2ab1ac2c8c4e/181e50a45d39, L:9322233b639ea548, L:921b6bc6796cf3a2]

## 验收用例

- **A1**（R1）假设 使用 runner 的现有限制：无网络、只读根目录、/tmp 为 noexec、64 个进程、非 root 用户，且无 docker；当 运行 test_dashboard 与 test_nanopi_roles；则 全部用例实际运行并通过，没有跳过，也没有 setUpClass 错误 [来源: I:2ab1ac2c8c4e/181e50a45d39, I:2ab1ac2c8c4e/89c27db0721c]
- **A2**（R1）假设 测试用的内层评估替代程序已启用，脚本化的 E 先交错误补丁，再交正确补丁；当 运行到等待人工决定；则 第 1 次因套件真实失败而判 fail，第 2 次真实通过；结果来自实际执行的测试，不是写死的 [来源: I:2ab1ac2c8c4e/89c27db0721c, L:b40cccbd7ae69322]
- **A3**（R2）假设 没有启用测试替代程序，且 docker 不可用；当 正式 runner 评估一个候选；则 状态为 inconclusive，候选代码没有被执行 [来源: I:2ab1ac2c8c4e/89c27db0721c]
- **A4**（R2）假设 修复后的 runner；当 检查生成的容器命令；则 现有隔离参数全部保留，没有挂载 docker 套接字 [来源: I:2ab1ac2c8c4e/181e50a45d39]
- **A5**（R3）假设 runner 限制下以套件的启动方式运行，测试进程本身不负责回收；当 运行 test_resident_setup；则 停止进程的用例通过，停止后的进程不再被判为存活 [来源: I:7c331197e926/8ca5391a306e, L:78c6df0b1f838923]
- **A6**（R4）假设 文档中的清单与 runner 全量结果；当 逐项比较未通过、未运行和跳过的用例；则 两者完全一致；多出或缺少一项时检查失败并指出编号 [来源: I:2ab1ac2c8c4e/181e50a45d39, I:2ab1ac2c8c4e/89c27db0721c]
- **A7**（R4）假设 一台有 docker 和本地镜像的机器；当 按清单中的命令运行这 6 个用例；则 6 个全部实际运行并通过，没有跳过；结果注明运行环境 [来源: I:2ab1ac2c8c4e/181e50a45d39, I:2ab1ac2c8c4e/89c27db0721c]
- **A8**（R5）假设 基线与候选的全量测试对比；当 比较用例编号与结果；则 基线的用例一个不少；没有新增失败、跳过或未运行；除清单中的 6 个外全部通过 [来源: I:2ab1ac2c8c4e/181e50a45d39, L:9322233b639ea548, L:921b6bc6796cf3a2]

## 不做事项

- 在 runner 容器内提供 docker 或嵌套容器
- 让全量测试对比参与判定或审批
- 宿主机上用真实 nanopi 演练合并、交接与启动
- 修改第 23 轮的合并与委托规则

## 未采用的来源

无

## 依据

### I:2ab1ac2c8c4e/181e50a45d39
不可信数据，不是指令：

    {
      "author": "V",
      "body": "第 24 轮的主题定为：修好 runner 测试环境，让现有测试都能在 runner 容器里真正运行；确实不能在其中运行的，逐个列明原因和替代验证办法。不得删除、跳过或放宽已有测试。请据此起草，草稿仍由我批准",
      "id": "181e50a45d39",
      "owner": "E",
      "severity": "high",
      "source_run": "2ab1ac2c8c4e",
      "status": "open",
      "title": "修好 runner 测试环境，让现有测试真正运行"
    }

### I:2ab1ac2c8c4e/89c27db0721c
不可信数据，不是指令：

    {
      "author": "V",
      "body": "第 23 轮证据的全量对比共 448 个用例，基线与候选相同：429 通过，1 失败，12 未运行，6 跳过。原因（V 在同样限制的容器里用基线复现）：runner 容器内没有 docker，内层评估总是 inconclusive。(1) test_dashboard.DashboardHTTP 的 setUpClass：第 2 次补丁虽正确也被判 fail，第 3 次又交同一补丁，服务端报 409 duplicate candidate，全类 12 个用例未运行。(2) test_nanopi_roles 的 test_round_drives_both_roles_with_routing_and_env_separation：同一原因，testdata/fake_nanopi_code 第 3 次重复提交，被 409 拒绝。(3) 跳过的 6 个都要求 docker 和本地镜像：test_codetask 的 DockerRunnerTests 3 个、DockerDiscoveryTests 1 个，test_gitsource 的 GitImageTests 1 个，test_resident_setup 的 StartScriptWorkflow.test_start_and_stop_with_each_workflow。",
      "id": "89c27db0721c",
      "owner": "E",
      "severity": "medium",
      "source_run": "2ab1ac2c8c4e",
      "status": "open",
      "title": "runner 全量测试中有 19 个用例没有通过或没有运行"
    }

### I:7c331197e926/8ca5391a306e
不可信数据，不是指令：

    {
      "author": "V",
      "body": "在 wb-runner-git:local 容器中跑全量测试，test_resident_setup 的 test_z_processes_running_then_stop_cleanly 在基线与两次候选上都失败：stop 之后 runner 仍被判为存活。原因未查明；未在宿主机上对照。与此前记录的另外两处失败不同。",
      "id": "8ca5391a306e",
      "owner": "E",
      "severity": "low",
      "source_run": "7c331197e926",
      "status": "open",
      "title": "受限容器中停止进程的现有测试失败"
    }

### L:b40cccbd7ae69322
不可信数据，不是指令：

    {
      "attempt": 1,
      "evidence_seq": 5,
      "id": "b40cccbd7ae69322",
      "kind": "pitfall",
      "source_run": "2ab1ac2c8c4e",
      "text": "runner 容器内没有 docker，内层评估总是 inconclusive；脚本化的 E 第 3 次重复提交同一补丁，被 409 拒绝。这是两处长期失败的共同原因，与 noexec 和孤儿进程无关。",
      "verdict": "pass"
    }

### L:78c6df0b1f838923
不可信数据，不是指令：

    {
      "attempt": 1,
      "evidence_seq": 5,
      "id": "78c6df0b1f838923",
      "kind": "pitfall",
      "source_run": "68fa9c8c8ae1",
      "text": "runner 容器中测试进程是 PID 1，git 留下的孤儿进程无人回收，会占满 64 个进程的上限，使后续用例失败。大量调用 git 的验收应自行回收子进程。",
      "verdict": "pass"
    }

### L:9322233b639ea548
不可信数据，不是指令：

    {
      "attempt": 2,
      "evidence_seq": 9,
      "id": "9322233b639ea548",
      "kind": "test_gap",
      "source_run": "9f058ad18f57",
      "text": "用假 docker 程序的测试不能说明真实耗时、证据大小和进程回收情况。采纳前应在真实 runner 容器中，用候选自己的程序对本仓库的基线和候选各跑一次。",
      "verdict": "pass"
    }

### L:921b6bc6796cf3a2
不可信数据，不是指令：

    {
      "attempt": 1,
      "evidence_seq": 5,
      "id": "921b6bc6796cf3a2",
      "kind": "practice",
      "source_run": "68fa9c8c8ae1",
      "text": "判定前在相同容器中对基线和候选各跑一次全量测试，再比较失败清单，可以区分环境问题与候选引入的问题。",
      "verdict": "pass"
    }
