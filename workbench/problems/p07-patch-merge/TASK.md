# JSON 合并补丁

完成 `mergepatch.py`。数据是 JSON 值：dict（键为字符串）、list、str、int、float、bool、None。

## `merge_patch(target, patch)` -> 新值
- `patch` 不是 dict：结果就是 `patch`。
- `patch` 是 dict：若 `target` 不是 dict，则当作 `{}`。对 patch 的每个键：值为 `None` 时删除该键
  （不存在则忽略）；否则该键的新值是 `merge_patch(原值, 值)`。
  因此写进新位置的子字典里的 `None` 也会被去掉。
- 列表整体替换，列表内部的 `None` 原样保留。
- 不修改任何输入；返回值与输入不得共享任何可变对象（dict 或 list）。

## `diff(old, new)` -> 补丁
返回使 `merge_patch(old, patch)` 与 `new` 相同的最小补丁：
- old 与 new 都是 dict 时返回字典：没有变化的键不出现（完全相同返回 `{}`）；被删除的键值为 `None`；
  两边都是 dict 的键递归处理；其余变化的键给出新值的副本。
- 否则返回 `new` 的副本。
- “相同”要求类型也相同，且递归适用于列表和字典内部：`1`、`1.0`、`True` 互不相同，`0` 与 `False` 不同。
- 补丁无法表达把某个字典键设为 `None`：需要这样做时（新增或改成 `None`，或新写入的子字典里含值为 `None` 的键，
  任意字典嵌套深度）抛 `ValueError`。两边原本就相同的 `None` 不算；列表内部的 `None` 不受限制。
- 返回值不得与输入共享可变对象。
