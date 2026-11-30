class ProtocolError(Exception):
    pass


class Reader:
    def __init__(self, data):
        self.data = memoryview(data)
        self.offset = 0

    @property
    def remaining(self):
        return len(self.data) - self.offset

    def take(self, size):
        if not 0 <= size <= self.remaining:
            raise ProtocolError("Incomplete VPN message")
        end = self.offset + size
        value = self.data[self.offset:end]
        self.offset = end
        return value.tobytes()

    def u32(self):
        return int.from_bytes(self.take(4), "little")
