# 任务（第 15 轮）：自动交接——已采纳且下一轮已批准，到可以启动之间由一条命令完成

> 草稿 v4（修订 v3；v1–v3 保留），经用户批准后才能使用。来源：rsi-plan.md 第 15 轮；宪法 workbench-runs/constitution-draft/decision-constitution.v2.md 第 1、2、4、6、7 条。

## 目标

新增由人在宿主机运行的命令 `python3 -B workbench/handoff_round.py run`。它完成"运行已采纳，且下一轮草稿已批准"到"可以启动"之间的机械步骤。所有配置从账本与 next-task 目录读取，人不粘贴哈希。真实仓库在 S4 通过之前不被触碰：落地、计数、归档与放入都在临时克隆中完成；通过后以仅快进（--ff-only）方式推进真实分支。快进之前失败，仓库字节不变，无需回退。快进之后失败，只做 unsync 与一个新的恢复提交（树为基线树）。不启动运行，不推送。

## 命令行

```
python3 -B workbench/handoff_round.py run --root ROOT --repo DIR --live DIR [--host HOST] [--backup NEWDIR] [--timeout SECONDS]
python3 -B workbench/handoff_round.py verify-record --record FILE
```

- 数据来源：见「数据来源」表。
- ROOT：该运行的根目录（含 ledger.sqlite、pids、next-task/）。RUNS = dirname(ROOT)（即 --runs-dir）。
- DIR：真实仓库顶层（git top level）。LIVE：运行目录，是与 DIR 分开的目录（当前为 /home/chris/workspace/nanopi-workbench，无 .git，内容为 workbench 的同布局文件，另含 gsd-2/、.nanopi/ 等额外文件）；LIVE 在 DIR 之内即拒绝（R1）。
- --backup 缺省 RUNS/handoff-backup-<run_id>；已存在即拒绝。
- --host 缺省取 ROOT/pids 中停止前记录的 URL 主机；都没有则 127.0.0.1。
- --timeout 缺省 1800 秒。
- 退出码：0 完成；1 前置或快进前失败，仓库与运行目录字节不变；2 快进后失败，已 unsync 并以新提交恢复到基线树；3 恢复失败，需人工处理。

## 数据来源（人不输入任何哈希或路径；程序从账本与文件读取，只读）

| 值 | 来源（代码位置） | 校验 |
|---|---|---|
| run_id | runs 表中唯一 state='adopted' 的行（不唯一即拒绝） | 必须恰有一个 |
| 任务名 | runs.spec 的 JSON 字段 fixture（wb-start.sh 的任务名，即 fixtures/<任务名>/） | 须匹配 wb-start.sh 的名字规则 |
| 工作流 | runs.workflow 列 | 须为 workflow 注册名 |
| 候选哈希 | events 中最新 kind='adopted' 的 payload.candidate_sha256 | 与 candidate_ready 补丁文本的 sha256 一致 |
| 基线提交 | events 中 kind='task_submitted' 的 payload.commit（land.py read 同源） | 等于仓库 HEAD |
| 草稿 | wrapup_events 中最新 status='approved' 的行：payload.draft_sha256，draft 列字节 | 字节哈希与 payload 一致 |
| 经验包 | 同一行：payload.bundle_sha256，bundle 列字节 | 字节哈希与 payload 一致 |
| 草稿文件 | ROOT/next-task/TASK.next.md（workbench.py _wrap_export 写入） | 字节与 draft 列逐字节相同 |
| 经验包文件 | ROOT/next-task/bundle.json | 字节与 bundle 列逐字节相同 |
| 停止前主机 | ROOT/pids 的 url | 仅用于 --host 缺省 |

账本全程 `mode=ro` 打开；不调用 Ledger 类（它会迁移表）。

## 步骤顺序（固定，每步写决策记录开始行与结束行）

在临时克隆 CLONE（临时目录内，`git clone --shared --no-checkout DIR CLONE`）中完成以下 S3–S5；真实仓库 DIR 只在 S7 被快进。

1. **S1 前置检查**（只读，针对真实 DIR 与账本）。
2. **S2 停止**：`resident_setup.py --stop ROOT`，不带 --force。
3. **S3 落地（克隆内）**：`land.py apply --ledger ROOT/ledger.sqlite --run RUN_ID --repo CLONE --candidate SHA --test-cmd CMD --timeout SECONDS`，成功输出 `{commit, parent}`（land.py 输出键不变）。CMD 见 R3。
4. **S4 测试数核对（克隆内）**：独立发现数 N0 与 CMD 的 `Ran N tests` 相等且 > 0。
5. **S5 归档与放入（克隆内）**：两个提交，见 R5。
6. **S6 快进（真实仓库）**：S1 时的分支与 HEAD 不变且树干净，`git fetch CLONE <分支>` 后 `git merge --ff-only`。
7. **S7 同步与运行目录测试**：`land.py sync --repo DIR --target LIVE --runs RUNS --backup NEWDIR`，然后在 LIVE 中跑 CMD 并核对 N0。
8. **S8 启动脚本**：写 RUNS/next-start-<run_id>.sh。

## 要求

- **R1** S1（只读）：账本 mode=ro；run_id 唯一（state='adopted'）；候选、基线、草稿、经验包哈希与下表一致；DIR 在分支上、无未提交或未跟踪内容、无 assume-unchanged；HEAD 等于基线；RUNS 下除 ROOT 外无 pids 文件；LIVE 不在 DIR 之内（否则 live_inside_repo）。失败：退出 1，precondition_failed，不写任何东西。重试时若 ROOT 无 pids 且决策记录已有 S2 结束行，S2 跳过；HEAD 与基线不同即 precondition_failed（见冲突）。
- **R2** S2：`resident_setup.py --stop ROOT`，不带 --force。wrapup_pending 拒绝：退出 1，wrapup_pending，pids 保留。成功后 ROOT/pids 必须不存在，否则 stop_unconfirmed 退出 1。
- **R3** CMD 固定为 `python3 -B <本脚本目录>/handoff_count.py --log RUNS/handoff-logs/RUN_ID.log --cwd CLONE_OR_LIVE`。handoff_count.py 从运行中的 handoff 脚本所在目录执行（不从被测副本执行），因此不要求它存在于基线提交。它在 CWD 的 workbench/ 目录下运行 `python3 -B -m unittest discover -s . -p 'test_*.py'`（即 `env -C workbench …` 的等价形式），保留退出码，把 `Ran N tests` 写入 --log。
- **R4** 测试数：N0 由 handoff_count.py 另行 TestLoader.discover 得到（不运行）。N 与 N0 须相等且 > 0，否则 count_mismatch。
- **R5** S5：TASK 文件为 fixtures/<任务名>/TASK.md（克隆内）；归档 rounds/R<n>-TASK.md，n 取旧 TASK.md 首行 `（第 n 轮）`，失败即 unexpected_state；归档已存在即拒绝。TASK.next.md 首行须为第 n+1 轮，否则 unexpected_state。两个提交："Archive round n task"、"Install round n+1 task"，各自前后核对字节哈希。
- **R6** S7 sync：--backup 必须是新建路径（已存在即 backup_exists）。sync 拒绝（local_changes、run_active、target_unsafe）时无写入。
- **R6b** 运行目录测试规则（S7，2B）：LIVE 是与仓库分开的目录（不在 DIR 之内，无 .git；由程序检查，在 DIR 之内即拒绝）。LIVE 中的额外文件（如 dashboard-r3.html、gsd-2/、.nanopi/）不参与计数，因为 unittest discover 只收集 test_*.py 模块。在 LIVE 中运行 `python3 -B -m unittest discover -s . -p 'test_*.py'`，得到 N_live，与克隆中的 N（S4）相等且 > 0，否则 count_mismatch，退出 2 并按 R8 恢复。规则不写死测试文件数：只比较两个发现数。LIVE 中多出的 test_*.py 若会改变计数，同样因 count_mismatch 停止，不静默通过。
- **R7** S8 启动脚本：RUNS/next-start-<run_id>.sh（每轮不同，不冲突），临时文件写入后改名，755。内容固定：
  ```
  cd LIVE && WB_WORKFLOW=<workflow> WB_HOST=<host> WB_RUNS_DIR=<RUNS> WB_EXPERIENCE=<ROOT/next-task/bundle.json> WB_EXPERIENCE_SHA256=<H> ./wb-start.sh <任务名>
  ```
  wb-start.sh 由 SCRIPT_DIR 解析自身目录，读取 WB_WORKFLOW、WB_HOST、WB_RUNS_DIR、WB_EXPERIENCE、WB_EXPERIENCE_SHA256（已核对）。脚本本身不启动运行。bash -n 检查。不含 --replace、--force。
- **R8** 恢复（只针对 S6 之后）：
  - S1–S5、S6 之前失败：真实仓库与 LIVE 字节不变，无需恢复。克隆丢弃。
  - S6 快进之后、S7 之前或期间失败：若 BACKUP 存在，`land.py unsync --target LIVE --runs RUNS --backup BACKUP`；然后在真实仓库新建一个提交，树等于基线树（`git commit-tree <基线树> -p HEAD`，用 update-ref 前进分支）。历史只增不减。退出 2，stderr 以原错误码开头。
  - 恢复失败：退出 3，rollback_failed，列出需人工处理的路径。
  - 决策记录与 BACKUP 永不删除。
- **R9** 禁止：--replace、--force、git push、git reset、rebase、amend、重写历史、删除运行目录内容、写账本。
- **R10** 幂等（一条确定规则，无需人工判断）：重跑先读决策记录，有结束行的步骤不重做。
  - 状态 P（快进之前，即 DIR 的 HEAD 等于 S1 基线）：从 S1 重新开始，克隆重建，无需恢复。
  - 状态 Q（快进之后未恢复，即 DIR 的 HEAD 含 WB-Run 行为 RUN_ID 的落地提交）：S1 不再重做落地；重跑只执行 S7 与 S8 的未完成部分（sync 与运行目录测试），若 S7 之前失败则按 R8 恢复。
  - 状态 R（已恢复，即 DIR 的 HEAD 为恢复提交，树等于基线树，且决策记录中该 RUN_ID 有 S6 结束行）：默认退出 1，precondition_failed（该采纳已落地并被恢复；需要用户先修复原因）。若用户给出 `--again`，程序重新执行 S3–S8：在新克隆中再次落地同一 candidate（同一补丁、同一基线），运行 S4 测试与计数核对，再 S5 归档与放入，再以 --ff-only 快进；快进结果是一个新提交，树与之前落地的树相同。`--again` 不改写历史，也不跳过任何测试。决策记录新增 phase=again 的开始行与结束行。
  - 注意：`--again` 只在状态 R 下有效；在状态 P 或 Q 下给出 --again 即 precondition_failed。
- **R11** 决策记录 RUNS/handoff-record.jsonl：每行 JSON，只追加，字段：seq、prev_sha256（上一行整行字节的 sha256，首行 64 个 0）、run、step、phase（start/end）、type、evidence（哈希、退出码、计数）、articles、ruling（allow / refuse / to_human）、undo、shadow（R12）。verify-record 校验哈希链，断链退出 1，record_broken，指出行号。
- **R12** 影子裁决：按路径分类（文档类 / 普通代码 / 保护类，保护类指 codetask.PROTECTED_PATHS、workbench/*.py 顶层、测试、conftest.py、.gitignore）与证据检查写入 shadow，不改变行为。
- **R13** 保护路径：handoff_round.py、handoff_count.py 与决策记录格式列入 codetask.PROTECTED_PATHS。
- **R14** 不推送，不启动运行，不停止 S2 以外的进程，不读运行的 V/ 与 E/，不写账本。

## 验收用例

全部 unittest，临时 git 仓库，脚本化账本，假 wb-start.sh 与假 CMD；无网络、无 Docker、无真实 nanopi；合计 300 秒以内。每个用例断言真实仓库 HEAD 与树，以及 LIVE 快照。

- **A1**（R1）假设 TASK.next.md 字节被改；当 run；则 退出 1，precondition_failed 含 draft；仓库、RUNS、决策记录字节不变。
- **A2**（R1）假设 DIR 有未跟踪文件；当 run；则 退出 1，precondition_failed 含 repo_dirty；仓库字节不变。
- **A3**（R1）假设 账本两个 adopted 运行；当 run；则 退出 1，precondition_failed 含 run_ambiguous。
- **A4**（R1）假设 账本只读；当 run；则 账本字节与修改时间不变。
- **A4b**（R1）假设 LIVE 路径位于 DIR 之内（如 DIR/workbench）；当 run；则 退出 1，precondition_failed 含 live_inside_repo；DIR 与 LIVE 字节不变。
- **A5**（R2）假设 收尾 awaiting_approval；当 run；则 退出 1，wrapup_pending；pids 保留；未发送信号。
- **A6**（S3–S5）假设 前置满足、CMD 通过；当 run；则 退出 0；DIR 的 HEAD 为快进后的提交，含 WB-Run 与 WB-Candidate；树与被测树一致。
- **A7**（R4）假设 N 与 N0 不一致（注入）；当 run；则 退出 1，count_mismatch（S4 在快进之前）；DIR 的 HEAD 与树等于 S1 时的值，LIVE 不变。
- **A8**（R5）假设 TASK.md 为第 14 轮，TASK.next.md 为第 15 轮；当 run；则 退出 0；rounds/R14-TASK.md 字节等于旧 TASK.md；TASK.md 字节等于 TASK.next.md；两个不同提交，且在 DIR 中可见。
- **A9**（R5）假设 TASK.next.md 为第 16 轮；当 run；则 退出 1，unexpected_state；DIR 不变。
- **A10**（R8）假设 S7 sync 中 LIVE 有本地改动；当 run；则 退出 2，local_changes；DIR 的树等于基线树（新提交）；LIVE 快照不变。
- **A11**（R8）假设 sync 写第二个文件时注入失败；当 run；则 退出 2，sync_failed；DIR 树等于基线树；LIVE 快照不变。
- **A12**（R8）假设 注入使 unsync 也失败；当 run；则 退出 3，rollback_failed，列出路径；DIR 的历史只增。
- **A13**（R7）假设 成功；当 bash 运行 RUNS/next-start-RUN.sh，LIVE/wb-start.sh 为记录参数的假脚本；则 假脚本的工作目录为 LIVE，WB_WORKFLOW、WB_HOST、WB_RUNS_DIR、WB_EXPERIENCE、WB_EXPERIENCE_SHA256 与账本一致，参数为任务名；脚本不含 --replace、--force（rg）。
- **A14**（R7）假设 next-start-RUN.sh 已存在；当 run；则 退出 1，precondition_failed 含 start_script_exists。
- **A15**（R10）假设 S6 快进后、S7 前被 SIGKILL（状态 Q）；当 再次 run；则 不再落地（WB-Run 提交数为 1）；完成 S7 与 S8；退出 0；决策记录每步开始行与结束行各一次。
- **A15b**（R10）假设 S7 失败并已恢复（状态 R）；当 再次 run 不带 --again；则 退出 1，precondition_failed；DIR 历史只增、树等于基线树。当 再次 run 带 --again（修复原因后）；则 退出 0；DIR 比恢复前多一次快进的落地提交，树与第一次落地的树相同；WB-Run 行的落地记录有两条 phase=again 与 phase=original 可区分；LIVE 快照与第一次成功时一致。
- **A16**（R11）假设 决策记录第 3 行被改；当 verify-record；则 退出 1，record_broken，指出第 3 行。
- **A17**（R12）假设 采纳补丁触及 workbench/codetask.py；当 run；则 shadow.path_class 为 protected，ruling 为 to_human；退出码不因 shadow 改变。
- **A18**（R13）假设 候选补丁修改 workbench/handoff_round.py；当 codetask 路径检查；则 判为保护路径。
- **A19**（R14）假设 远端已配置；当 run；则 ls-remote 前后不变；rg 找不到 push 调用。
- **A20**（R4）假设 CMD 报告 Ran 0；当 run；则 退出 1，count_mismatch；DIR 字节不变。

## 冲突与未覆盖

1. land.py commit 会自己移动 ref；S3 只在克隆内运行，不影响真实仓库。
2. 状态 R 默认退出（R10）；用户修复原因后可用 --again 重新落地同一采纳，无需改代码。
3. 首轮代码：handoff_round.py 与 handoff_count.py 在基线提交中不存在，首次须人工落地。
4. wrapup_pending 使 stop 拒绝；程序不加 --force。
5. 失败后运行保持停止；重启由人决定。
6. 不覆盖：启动运行、重启 TUI、ROADMAP 文字、预算、第 16 轮的收件箱与停滞机制。

## 不做事项

- 不启动运行，不重启 TUI，不改 ROADMAP 文字，不推送，不读 V/ 与 E/，不写账本，不做预算与停止规则。

## 依据

- 路线图：workbench-runs/r15-handoff/rsi-plan.md
- 代码：land.py（apply、read、rollback、sync、unsync、check_idle）、resident_setup.py（stop、pending_wrapup、--host、--import-experience）、wb-start.sh（WB_WORKFLOW、WB_HOST、WB_RUNS_DIR、WB_EXPERIENCE、WB_EXPERIENCE_SHA256）、workbench.py（_wrap、_wrap_export 写 ROOT/next-task）、wrapup.py（export）、codetask.py（PROTECTED_PATHS）、workbench-runs/r13-inputs/test_land_public.py（未纳入仓库跟踪；断言 apply 输出键为 {commit, parent}，R13 冻结公开验收）
- 格式参照：fixtures/nanopi-workbench/rounds/R13-TASK.md
