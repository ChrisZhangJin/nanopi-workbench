# 区间运算

完成 `intervals.py`。区间是二元组 `(start, end)`，表示半开区间 [start, end)，端点为整数。只用标准库。

## `merge(intervals)`
- 输入是任意可迭代对象（可能是只能遍历一次的生成器），元素顺序任意。
- 返回按 start 升序排列、互不重叠也不相接的元组列表；重叠或首尾相接（如 [1,3) 与 [3,5)）的区间合并。
- `start == end` 是空区间，忽略，不出现在结果里。
- 任一区间 `start > end` 时抛 `ValueError`。
- 元素可能是列表，结果中一律是元组。不得修改输入。

## `subtract(base, holes)`
- 返回 base 覆盖而 holes 不覆盖的部分，格式同 `merge` 的结果。
- base 与 holes 都按 `merge` 的规则处理和校验：即使 base 为空，holes 里的非法区间也要抛 `ValueError`。

## `gaps(intervals, lo, hi)`
- 返回窗口 [lo, hi) 中未被 intervals 覆盖的部分，格式同上。
- `lo == hi` 返回 `[]`；`lo > hi` 抛 `ValueError`。intervals 可超出窗口。
