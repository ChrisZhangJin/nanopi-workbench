# 带过期时间的 LRU 缓存

完成 `ttlcache.py` 中的 `TTLCache(capacity, clock)`。`clock` 是无参函数，返回当前时间（秒）；不得用系统时间。

- `capacity` 必须是 >= 1 的整数，否则抛 `ValueError`。
- `put(key, value, ttl=None)`：`ttl=None` 表示永不过期；`ttl <= 0` 抛 `ValueError`，且缓存内容与顺序保持不变。
  过期时刻为写入时的 `clock() + ttl`；当前时间 **大于或等于** 过期时刻即已过期。
- 对已有键 `put`：更新值、按本次参数重设过期时间（不传 ttl 就变为永不过期）、成为最近使用；不淘汰任何其他键。
- 插入新键而缓存已满时：先清除所有已过期的条目；仍然满时才淘汰最久未使用的那个未过期条目。
- `get(key, default=None)`：命中未过期条目时返回值并使其成为最近使用；否则返回 `default`。值本身可以是 `None`。
- `key in cache`：只判断是否存在且未过期，**不**改变使用顺序。
- `len(cache)`：只计未过期条目。
- `keys()`：返回未过期键的列表，从最久未使用到最近使用；不改变使用顺序。
