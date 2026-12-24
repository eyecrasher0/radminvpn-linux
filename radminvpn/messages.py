from collections import defaultdict
from dataclasses import dataclass
from ipaddress import IPv4Address
import struct

from .codec import ProtocolError

CLIENT_OP = 0x0100031F
SERVER_OP = 0x01000320
RID = 0x020001E1
VIRTUAL_IP = 0x01000305
DEVICE = 0x03000304
CONNECTION_ID = 0x020001C1
NETWORK_NAME = 0x03000306
GUID = 0x0D000309
REQUEST = 0x02000340
STATUS = 0x02000303
AUTH_SEQUENCE = 0x010003BE
AUTH_MESSAGE = 0x0A00030E


def tlv(tag, value):
    return struct.pack(">II", len(value), tag) + value


def number(tag, value, width=4):
    return tlv(tag, value.to_bytes(width, "big"))


def text(tag, value):
    return tlv(tag, value.encode("utf-16-be") + b"\0\1")


def message(operation, *fields):
    return number(CLIENT_OP, operation) + b"".join(fields)


class Fields:
    def __init__(self, body):
        view = memoryview(body)
        items = defaultdict(list)
        self.first = None
        for position in range(65536):
            if not view:
                break
            if len(view) < 8:
                raise ProtocolError("Incomplete VPN message field")
            size, tag = struct.unpack_from(">II", view)
            if len(view) < 8 + size:
                raise ProtocolError("Field extends beyond the end of the VPN message")
            if position == 0:
                self.first = tag
            items[tag].append(view[8:8 + size])
            view = view[8 + size:]
        if view:
            raise ProtocolError("Too many fields in the VPN message")
        self.items = items

    def get(self, tag, default=None):
        values = self.items.get(tag)
        return bytes(values[0]) if values else default

    def require(self, tag):
        value = self.get(tag)
        if value is None:
            raise ProtocolError(f"VPN message is missing field {tag:08x}")
        return value

    def nested(self, tag):
        return Fields(self.require(tag))

    def records(self, tag):
        return (Fields(value) for value in self.items.get(tag, ()))

    def keys(self):
        return self.items.keys()

    def integer(self, tag, width=4, default=None):
        value = self.get(tag)
        if value is None:
            if default is not None:
                return default
            raise ProtocolError(f"VPN message is missing numeric field {tag:08x}")
        if len(value) != width:
            raise ProtocolError(f"Invalid length for numeric field {tag:08x}")
        return int.from_bytes(value, "big")

    def string(self, tag, default=None):
        value = self.get(tag)
        if value is None and default is not None:
            return default
        if value is None or not value.endswith(b"\0\1"):
            raise ProtocolError(f"Invalid string field {tag:08x}")
        try:
            return value[:-2].decode("utf-16-be")
        except UnicodeError as error:
            raise ProtocolError(f"Invalid encoding for string field {tag:08x}") from error

    def ipv4(self, tag):
        return str(IPv4Address(self.require(tag)))

    def server_op(self):
        if self.first != SERVER_OP:
            raise ProtocolError("The VPN response is missing its operation code")
        return self.integer(SERVER_OP)


@dataclass(frozen=True)
class Member:
    rid: int
    name: str
    ip: str
    coordinator: str
    online: bool


@dataclass
class Network:
    guid: bytes
    name: str
    role: int
    peers: dict
    conversation: int = 0
    gaming: bool | None = None
