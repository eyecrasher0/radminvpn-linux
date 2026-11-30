import asyncio
from contextlib import suppress
from dataclasses import dataclass, field
import secrets
import struct

from .codec import ProtocolError
from .direct import canonical, rendezvous_checksum, socket_endpoint
from .wire import RecordCipher

MAX_RECORD = 65536
SEND_WINDOW = 256
RECEIVE_WINDOW = 512
COMMAND_SIZE = (0, 8, 40, 36, 8, 4, 6, 8, 24, 8, 12, 16)
SERVICE_PARAMETERS = struct.pack(">7I", 32768, 1, 0, 0, 5000, 2, 2)


def punch(nonce, remote_port, local_port, kind):
    return struct.pack(">HHHc", nonce, remote_port, local_port, kind)


def punch_kind(data, nonce):
    if len(data) != 7:
        return None
    received, remote, local, kind = struct.unpack(">HHHc", data)
    if received == nonce and remote and local and kind in (b"P", b"A", b"C"):
        return kind
    return None


async def rendezvous(channel, endpoints, nonce, initiate, progress):
    loop = asyncio.get_running_loop()
    local_port = channel.getsockname()[1]
    allowed_hosts = {host for host, _ in endpoints}
    known = set(endpoints)
    while True:
        for endpoint in known:
            with suppress(OSError):
                await loop.sock_sendto(
                    channel, punch(nonce, endpoint[1], local_port, b"P"),
                    socket_endpoint(endpoint, channel.family),
                )
        try:
            async with asyncio.timeout(0.1):
                while True:
                    data, source = await loop.sock_recvfrom(channel, 4096)
                    endpoint = canonical(source)
                    kind = punch_kind(data, nonce)
                    if kind is None or endpoint[0] not in allowed_hosts:
                        continue
                    if endpoint not in known:
                        if len(known) >= len(endpoints) + 8:
                            continue
                        known.add(endpoint)
                    progress()
                    if initiate and kind == b"C":
                        return endpoint
                    if kind == b"P" or (not initiate and kind == b"A"):
                        response = b"A" if initiate else b"C"
                        await loop.sock_sendto(
                            channel, punch(nonce, endpoint[1], local_port, response), source,
                        )
                        if not initiate:
                            return endpoint
        except TimeoutError:
            continue


async def open_datagram(channel, endpoints, nonce, initiate, progress):
    loop = asyncio.get_running_loop()
    transport = None
    try:
        async with asyncio.timeout(14):
            endpoint = await rendezvous(channel, endpoints, nonce, initiate, progress)
            channel.connect(socket_endpoint(endpoint, channel.family))
            transport, peer = await loop.create_datagram_endpoint(
                lambda: DatagramChannel(initiate, nonce, endpoint), sock=channel,
            )
            await peer.established.wait()
            peer.check_open()
            return peer
    except BaseException:
        if transport is not None:
            transport.close()
        else:
            channel.close()
        raise


@dataclass
class Pending:
    command: bytes
    sent: float
    expires: float


@dataclass
class Fragments:
    count: int
    total: int
    parts: dict = field(default_factory=dict)
    received: int = 0

    def add(self, index, offset, payload):
        existing = self.parts.get(index)
        if existing is None:
            self.received += len(payload)
            if self.received > self.total:
                raise ProtocolError("UDP fragments exceed the record size")
            self.parts[index] = (offset, payload)
        elif existing != (offset, payload):
            raise ProtocolError("A retransmitted UDP fragment differs from the original")
        if len(self.parts) != self.count:
            return None
        return self.assemble()

    def assemble(self):
        data = bytearray()
        for index in range(self.count):
            offset, payload = self.parts[index]
            if offset != len(data) or len(data) + len(payload) > self.total:
                raise ProtocolError("UDP fragments overlap or are incomplete")
            data.extend(payload)
        if len(data) != self.total:
            raise ProtocolError("The reassembled UDP record has the wrong size")
        return bytes(data)


class DatagramChannel(asyncio.DatagramProtocol):
    def __init__(self, initiate, nonce, endpoint):
        self.initiate = initiate
        self.nonce = nonce
        self.endpoint = endpoint
        self.loop = asyncio.get_running_loop()
        self.started = self.loop.time()
        self.transport = None
        self.remote_id = 0x7FFF
        self.cookie = secrets.token_bytes(4)
        self.mtu = 1400
        self.failure = None
        self.established = asyncio.Event()
        self.room = asyncio.Event()
        self.received = asyncio.Event()
        self.send_lock = asyncio.Lock()
        self.pending = {}
        self.retry = None
        self.outgoing = 0
        self.incoming = 0
        self.ordered = {}
        self.fragments = {}
        self.cipher = None

    def connection_made(self, transport):
        self.transport = transport
        if self.initiate:
            self.queue(self.control_command(0x82) + self.cookie)

    def connection_lost(self, error):
        self.finish(error or ProtocolError("The direct UDP channel is closed"))

    def finish(self, error):
        if self.failure is None:
            self.failure = error
        if self.retry is not None:
            self.retry.cancel()
            self.retry = None
        self.established.set()
        self.room.set()
        self.received.set()

    def check_open(self):
        if self.failure is not None:
            raise self.failure

    async def close(self):
        self.finish(ProtocolError("The direct UDP channel is closed"))
        self.transport.close()

    def use_key(self, key):
        self.cipher = RecordCipher(key[:32])

    def control_command(self, kind):
        return struct.pack(">BBHHH", kind, 255, 1, 0, self.mtu) + SERVICE_PARAMETERS

    def transmit(self, command):
        timestamp = int((self.loop.time() - self.started) * 1000) & 0xFFFF
        header = struct.pack(">IHH", 0, self.remote_id | 0x8000, timestamp)
        packet = header + command
        self.transport.sendto(struct.pack(">I", rendezvous_checksum(packet)) + packet[4:])

    def queue(self, command):
        channel = command[1]
        sequence = struct.unpack_from(">H", command, 2)[0]
        now = self.loop.time()
        self.pending[(channel, sequence)] = Pending(command, now, now + 12)
        self.transmit(command)
        if self.retry is None:
            self.retry = self.loop.call_later(0.4, self.retransmit)

    def retransmit(self):
        self.retry = None
        now = self.loop.time()
        try:
            for pending in self.pending.values():
                if now >= pending.expires:
                    raise ProtocolError("The peer stopped acknowledging UDP packets")
                if now - pending.sent >= 0.38:
                    self.transmit(pending.command)
                    pending.sent = now
        except (OSError, ProtocolError) as error:
            self.finish(error)
            self.transport.close()
        else:
            if self.pending:
                self.retry = self.loop.call_later(0.4, self.retransmit)

    def acknowledged(self, channel, sequence):
        removed = self.pending.pop((channel, sequence), None)
        if removed is not None:
            self.room.set()
        return removed

    def datagram_received(self, packet, _address):
        if not self.initiate and punch_kind(packet, self.nonce) in (b"P", b"A"):
            local = self.transport.get_extra_info("sockname")[1]
            self.transport.sendto(punch(self.nonce, self.endpoint[1], local, b"C"))
            return
        if not 6 <= len(packet) <= 4096:
            return
        checksum, peer_id = struct.unpack_from(">IH", packet)
        if checksum != rendezvous_checksum(bytes(4) + packet[4:]):
            return
        local_id = peer_id & 0x7FFF
        if local_id and (self.initiate or local_id != 0x7FFF):
            return
        timed = bool(peer_id & 0x8000)
        if timed and len(packet) < 8:
            return
        timestamp = struct.unpack_from(">H", packet, 6)[0] if timed else 0
        try:
            self.ingest(packet, 8 if timed else 6, timestamp, timed)
        except (OSError, ProtocolError) as error:
            self.finish(error)
            self.transport.close()

    def ingest(self, packet, position, timestamp, timed):
        for _ in range(32):
            if position == len(packet):
                return
            if len(packet) - position < 4:
                break
            flags, channel, sequence = struct.unpack_from(">BBH", packet, position)
            kind = flags & 15
            if not 0 < kind < len(COMMAND_SIZE):
                break
            end = position + COMMAND_SIZE[kind]
            if end > len(packet):
                break
            command = packet[position:end]
            length = struct.unpack_from(">H", command, 4 if kind == 6 else 6)[0] if 6 <= kind <= 9 else 0
            position = end + length
            if position > len(packet) or (flags & 0x80 and not timed):
                break
            valid = self.handle_command(kind, channel, sequence, command, packet[end:position])
            if valid and flags & 0x80:
                self.transmit(struct.pack(">BBHHH", 1, channel, 0, sequence, timestamp))
        if position != len(packet):
            raise ProtocolError("Malformed direct UDP packet")

    def handle_command(self, kind, channel, sequence, command, payload):
        if kind == 1:
            ack = struct.unpack_from(">H", command, 4)[0]
            removed = self.acknowledged(channel, ack)
            if not self.initiate and channel == 255 and ack == 1 and removed is not None:
                self.established.set()
        elif kind in (2, 3):
            self.handshake(kind, channel, sequence, command)
        elif kind == 4:
            raise ProtocolError("The peer closed the direct UDP channel")
        elif kind == 6 and channel == 0 and payload:
            return self.store(sequence, 1, payload)
        elif kind == 8 and channel == 0 and payload:
            return self.fragment(sequence, command, payload)
        elif kind not in (5, 10, 11):
            raise ProtocolError("Unsupported direct UDP command")
        return True

    def handshake(self, kind, channel, sequence, command):
        remote_id, mtu, _, channels, _, _, interval, acceleration, deceleration = struct.unpack_from(">HH7I", command, 4)
        if (
            channel != 255 or sequence != 1 or command[0] != 0x80 | kind
            or self.initiate != (kind == 3) or remote_id >= 0x7FFF
            or (channels, interval, acceleration, deceleration) != (1, 5000, 2, 2)
        ):
            raise ProtocolError("Incompatible peer UDP channel")
        if self.initiate:
            self.remote_id = remote_id
            self.mtu = min(self.mtu, max(576, mtu))
            self.acknowledged(255, 1)
            self.established.set()
        elif self.remote_id == 0x7FFF:
            self.remote_id = remote_id
            self.mtu = min(self.mtu, max(576, mtu))
            self.cookie = command[36:40]
            self.queue(self.control_command(0x83))
        elif self.remote_id != remote_id or self.cookie != command[36:40]:
            raise ProtocolError("The peer changed the UDP channel parameters")

    def offset(self, sequence):
        return (sequence - self.incoming) & 0xFFFF

    def store(self, start, count, payload):
        distance = self.offset(start)
        if distance == 0 or distance > 0x8000:
            return True
        if distance > RECEIVE_WINDOW or (distance != 1 and len(self.ordered) >= 256):
            return False
        self.ordered.setdefault(start, (count, payload))
        if distance == 1:
            self.received.set()
        return True

    def fragment(self, sequence, command, payload):
        start, _, count, index, total, offset = struct.unpack_from(">HH4I", command, 4)
        distance = self.offset(start)
        if distance == 0 or distance > 0x8000 or start in self.ordered:
            return True
        if (
            not 1 <= count <= 128 or index >= count or sequence != (start + index) & 0xFFFF
            or not 1 <= total <= MAX_RECORD or offset + len(payload) > total
        ):
            raise ProtocolError("Invalid UDP fragment")
        if distance > RECEIVE_WINDOW or (start not in self.fragments and len(self.fragments) >= 16 and distance != 1):
            return False
        entry = self.fragments.setdefault(start, Fragments(count, total))
        if entry.count != count or entry.total != total:
            raise ProtocolError("UDP fragment parameters do not match")
        complete = entry.add(index, offset, payload)
        if complete is not None:
            if not self.store(start, count, complete):
                return False
            self.fragments.pop(start)
        return True

    def outstanding_span(self):
        oldest = next((sequence for channel, sequence in self.pending if channel == 0), None)
        return ((self.outgoing - oldest) & 0xFFFF) + 1 if oldest is not None else 0

    async def send(self, payload):
        async with self.send_lock:
            length = len(payload) + (-(len(payload) + 9) % 16 + 9 if self.cipher else 0)
            if not 0 < len(payload) or length > MAX_RECORD:
                raise ProtocolError("Invalid UDP record size")
            fragment_size = self.mtu - 32
            count = (length + fragment_size - 1) // fragment_size
            while self.outstanding_span() + count > SEND_WINDOW:
                self.check_open()
                self.room.clear()
                await self.room.wait()
            self.check_open()
            data = self.cipher.encrypt(payload) if self.cipher else payload
            start = (self.outgoing + 1) & 0xFFFF
            for index, offset in enumerate(range(0, length, fragment_size)):
                part = data[offset:offset + fragment_size]
                self.outgoing = (start + index) & 0xFFFF
                if count == 1:
                    head = struct.pack(">BBHH", 0x86, 0, self.outgoing, len(part))
                else:
                    head = struct.pack(">BBHHH4I", 0x88, 0, self.outgoing, start, len(part), count, index, length, offset)
                self.queue(head + part)

    async def receive(self, maximum=MAX_RECORD):
        while True:
            self.check_open()
            start = (self.incoming + 1) & 0xFFFF
            if record := self.ordered.pop(start, None):
                count, payload = record
                self.incoming = (self.incoming + count) & 0xFFFF
                for sequence in tuple(self.fragments):
                    if not 1 <= self.offset(sequence) <= RECEIVE_WINDOW:
                        self.fragments.pop(sequence)
                if len(payload) > maximum:
                    raise ProtocolError("The UDP record exceeds the size limit")
                return self.cipher.decrypt(payload) if self.cipher else payload
            self.received.clear()
            await self.received.wait()
