from collections import OrderedDict


class TTLCache:
    def __init__(self, capacity, clock):
        self.capacity, self.clock, self.data = capacity, clock, OrderedDict()

    def put(self, key, value, ttl=None):
        if len(self.data) >= self.capacity:
            self.data.popitem(last=False)
        self.data[key] = value

    def get(self, key, default=None):
        return self.data.get(key, default)
