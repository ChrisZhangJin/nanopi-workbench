# 重试退避计划

完成 `retry.py`。只用标准库，不得睡眠，不得读取系统时间。

## `schedule(attempts, base, factor=2, cap=None, budget=None, hints=None)` -> 延迟列表
- `attempts` 是总尝试次数（含第一次），所以最多有 `attempts - 1` 个延迟。
- 第 i 个延迟（从 0 起）是 `base * factor**i`，再以 `cap` 为上限（`cap=None` 不设限）。
- `hints` 是可选字典 {i: 秒数}，表示服务器要求的最短等待：第 i 个延迟取上一步结果与该秒数中较大者。
  服务器要求**不受 `cap` 限制**。超出范围的下标忽略。
- `budget` 是延迟总和上限（含 hints 抬高后的值）：第一个会使总和**超过** `budget` 的延迟及其之后的全部丢弃，
  不做截短；总和恰好等于 budget 允许。
- 校验（违反抛 `ValueError`）：`attempts` 是 >= 1 的 int；`base >= 0`；`factor >= 1`；
  `cap`、`budget` 为 None 或 >= 0；hints 中每个秒数 >= 0。
- `attempts` 可达 10000，`factor` 可为浮点数：给了 `cap` 时不得因中间结果过大抛 `OverflowError`。

## `parse_retry_after(value, now)` -> 秒数或 None
- 先去掉首尾空白。全部是 ASCII 数字时返回该整数。
- 或者是形如 `Sun, 06 Nov 1994 08:49:37 GMT` 的 HTTP 日期（只接受这一种格式，时区必须是 GMT，星期名不核对）：
  返回该时刻减 `now`（Unix 秒）的差，过去的时刻返回 0。
- 其他输入（负数、小数、空串、非法日期如 30 Feb）返回 `None`，不抛异常。
