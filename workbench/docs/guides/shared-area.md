# 共享区：任务记录、实验记录、问题单

共享区是 E、V 两个飞轮在同一次运行（run）里共用的三类记录。

| 记录 | 内容 | 来源 | 命令 |
|---|---|---|---|
| 任务记录 | 任务全文、当前状态、事件历史（不含 payload 和聊天） | 从 `runs`、`events` 推导 | `wb record task` |
| 实验记录 | 每次尝试的方案、改动、证据计数、判定、人工决定 | 从 `events` 推导 | `wb record experiments` |
| 问题单 | 发现的问题、归属、状态和处理历史 | 只追加的 `ticket_events` 表 | `wb ticket …` |

任务记录和实验记录没有写接口，只随状态转移产生，各角色看到的内容相同。实验记录不含补丁正文、V 的 `reasons`、人的原话、
套件输出和 holdout 名称。没有工作流的 code 运行从提交候选起才有实验记录，toy 运行没有实验记录。

## 权限

| 角色 token | 任务记录、实验记录 | 问题单：读 | 问题单：写 |
|---|---|---|---|
| E | 可读 | 仅 `shared` | 可新建、可更新 |
| V | 可读 | 全部 | 可新建、可更新 |
| human | 可读 | 全部 | 可新建、可更新 |
| runner | 可读 | 全部 | 403 |
| observer、watch | 403 | 403 | 403 |

token 只能访问自己所属的运行。

## 问题单

```sh
wb ticket new --title "空输入时报错" --body "复现步骤…" --source experiment --severity high \
  --owner E --visibility shared --attempt 1 --key t-1
wb ticket list --status open
wb ticket show ID
wb ticket update ID --status in_progress --note "开始处理" --key t-2
```

| 字段 | 取值 |
|---|---|
| `title`、`body` | 非空，最多 200、8192 个 UTF-8 字节 |
| `source` | `task`、`experiment`、`review`、`human`、`other` |
| `severity` | `low`、`medium`、`high`、`critical` |
| `owner` | 归属环：`E` 或 `V` |
| `visibility` | `shared` 或 `v_only`；省略时 E 新建的为 `shared`，V 和 human 新建的为 `v_only` |
| `attempt` | 实验记录中已有的尝试编号，可省略 |

- E 不能新建 `v_only` 问题单；归属为 `E` 的问题单必须是 `shared`，所以 V 给 E 开单时要写明 `--visibility shared`。
- 除状态外，字段新建后不可修改。写错时关闭原单，另建新单。
- 只给 `--note` 表示评论，状态不变；`note` 最多 4096 个 UTF-8 字节。
- `--key` 必填。同一角色用同一 key 重发相同请求，得到首次的结果，不会重复写入；用于不同请求时返回 400。
  以 `item-` 开头的 key 留给工作项回执，问题单不可使用。
- 问题单不改变运行状态，不产生工作项，也不出现在 `wb next`、时间线和看板中，需要主动用 `wb ticket list` 查看。
  运行结束后仍可读写。

## 状态转换

新建时为 `open`。只允许以下转换，其余返回 400：

| 从 | 到 | 谁可以 |
|---|---|---|
| `open` | `in_progress` | 归属环、human |
| `in_progress` | `open` | 归属环、human |
| `in_progress` | `resolved` | 归属环、human |
| `open` | `closed` | V、human |
| `resolved` | `closed` | V、human |
| `resolved` | `in_progress` | V、human |

- 转换合法但角色不符时返回 403：E 可以声明已解决，只有 V 或 human 能确认关闭或退回。
- 改为 `resolved` 或 `closed` 时必须写 `note`。
- `closed` 是终态，之后不能再更新或评论。

## holdout 规则

- 涉及 holdout 的内容只能写进 `v_only` 问题单。E 的列表中没有这类问题单，按 id 读取或更新时得到的 404 与 id 不存在时相同。
- V、human 写入 `shared` 问题单的 `title`、`body`、`note` 会逐个检查，命中则返回 400，什么都不写入。命中指照抄了以下任一内容：
  - 名称：私有测试的文件名、`test_…` 函数名、名称含 `test` 的类名；
  - 哈希：私有验收、私有文件或 holdout 输出的 sha256 中连续 12 位以上；
  - 原文：私有文件或 holdout 输出中至少 20 个字符的一行。
- 公开测试文件中同样存在的名称，以及公开文件或公开套件输出中同样存在的行，不算命中。
- E 读取时会重新检查。V 或 human 写的字段若此时命中（例如写于冻结之前），E 看到 `[已屏蔽]`；库中原文不变，V 仍看到原文。
- E 自己写的内容不检查、不屏蔽，否则 E 可以借报错试探隐藏测试的名称。
- 检查只能拦截照抄，拦不住改写后的描述。公开的内容由 V 负责。

## 不跨运行

问题单属于单次运行，不跨运行共享。`wb-start.sh` 每次启动都使用新账本，所以上一轮的问题单不会自动带到下一轮；
需要沿用的内容须由人或 V 另行保存。目前没有跨账本的导出和导入。

## 升级注意

- 旧账本可直接打开，会自动建立 `ticket_events` 表。
- 修改 v2 模板会改变 flywheel-v2 的 sha256，进行中的 v2 运行取模板时会返回 409。把新版本同步到运行目录前，
  先确认没有进行中的 v2 运行。
