import asyncio
from contextlib import suppress
from dataclasses import dataclass
from ipaddress import IPv4Address
import secrets
import struct
from uuid import uuid4

from .codec import ProtocolError, Reader
from .control import CONTROL_PORT, login, ues_hosts
from .messages import CONNECTION_ID, RID, STATUS, Fields, message, number, tlv
from .packet_filter import frame_allowed
from .wire import Channel, authenticate, open_control_channel, respond

SERVICE_VERSION = 0x01000302
MAC = 0x09000304
RELAY_STATE = 0x010001DF
TICKET = 0x090001CA
PEER_LIMIT = 65536


@dataclass(frozen=True)
class Offer:
    cid: int
    rid: int
    password: bytes

    @classmethod
    def from_fields(cls, fields):
        cid = fields.integer(CONNECTION_ID, 8)
        entry = fields.nested(0x00001235)
        rid = entry.integer(RID, 8)
        password = entry.require(0x0A0001CD)
        if not cid or not rid or not 6 <= len(password) <= 1024:
            raise ProtocolError("Invalid VPN peer invitation")
        return cls(cid, rid, password)


@dataclass(frozen=True)
class Ticket:
    host: str
    port: int
    value: bytes

    @classmethod
    def from_fields(cls, fields):
        entry = fields.nested(0x0000123F)
        host = str(IPv4Address(entry.string(0x030001CB)))
        port = entry.integer(0x010001CC)
        ticket = entry.require(TICKET)
        if not 1 <= port <= 65535 or len(ticket) != 256:
            raise ProtocolError("Invalid VPN relay ticket")
        return cls(host, port, ticket)


async def outgoing_coordinator(identity, peer, *, proxy=None):
    channel = await open_control_channel(
        peer.coordinator, CONTROL_PORT, 5, identity.rid, bytes.fromhex(identity.credential),
        proxy=proxy,
    )
    try:
        await channel.send(login(identity.name, peer.rid))
        server_id = 0
        hosts = ()
        while True:
            fields = Fields(await channel.receive())
            operation = fields.server_op()
            if operation == 21:
                server_id = fields.integer(0x0100025B, default=0)
                hosts = ues_hosts(fields)
            elif operation == 11:
                offer = Offer.from_fields(fields)
                if offer.rid != peer.rid:
                    raise ProtocolError("The coordinator specified a different VPN peer")
                return channel, offer, server_id, hosts
            elif operation in (16, 44):
                raise ProtocolError("The coordinator did not confirm the peer connection")
    except BaseException:
        await channel.close()
        raise


def remote_mac(fields):
    mac = fields.require(MAC)
    if len(mac) != 6 or mac[0] & 1 or not any(mac):
        raise ProtocolError("The peer sent an invalid Ethernet address")
    return mac


async def open_relay(ticket, *, proxy=None):
    channel = await Channel.open(ticket.host, ticket.port, proxy=proxy)
    try:
        await channel.send(number(RELAY_STATE, 1) + number(0x0100032B, 2) + tlv(TICKET, ticket.value))
        reply = Fields(await asyncio.wait_for(channel.receive(8192), 33))
        if reply.integer(RELAY_STATE) != 2:
            raise ProtocolError("The relay rejected the connection")

        return channel
    except BaseException:
        await channel.close()
        raise


async def authenticate_peer(channel, offer, identity, mac, initiate):
    if initiate:
        key = await authenticate(channel, offer.rid, offer.password)
        channel.use_key(key)
        await channel.send(b"\xef\xbe\xad\xde")
        await channel.send(uuid4().bytes_le)
        await channel.send(number(SERVICE_VERSION, 8) + tlv(MAC, mac) + number(RID, identity.rid, 8))
        sync = Fields(await channel.receive(8192))
        version = min(8, sync.integer(SERVICE_VERSION))
        if sync.integer(STATUS, 8) != 0 or version < 5:
            raise ProtocolError("The peer rejected the Ethernet channel")
        return remote_mac(sync), number(STATUS, 0, 8) + number(SERVICE_VERSION, version)
    key = await respond(channel, identity.rid, offer.password)
    channel.use_key(key)
    if await channel.receive(8192) != b"\xef\xbe\xad\xde" or len(await channel.receive(8192)) != 16:
        raise ProtocolError("The peer did not acknowledge the Ethernet channel")
    sync = Fields(await channel.receive(8192))
    version = min(8, sync.integer(SERVICE_VERSION))
    if sync.integer(RID, 8) != offer.rid or version < 5:
        raise ProtocolError("The peer did not negotiate the Ethernet channel")
    address = remote_mac(sync)
    await channel.send(number(STATUS, 0, 8) + number(SERVICE_VERSION, version) + tlv(MAC, mac))
    ack = Fields(await channel.receive(8192))
    if ack.integer(STATUS, 8) != 0 or ack.integer(SERVICE_VERSION) != version:
        raise ProtocolError("The peer did not acknowledge the Ethernet channel")
    return address, None


def ethernet_frames(payload):
    reader = Reader(payload)
    frames = []
    while reader.remaining:
        flags, length = reader.u32(), reader.u32()
        if flags or not 14 <= length <= 1518:
            raise ProtocolError("The peer sent an unsupported Ethernet frame")
        frames.append(reader.take(length))
    return frames


def ethernet_record(frame):
    return struct.pack(">H", 0) + struct.pack("<II", 0, len(frame)) + frame


def arp_announcement(ip, mac):
    broadcast = b"\xff" * 6
    address = IPv4Address(ip).packed
    arp = struct.pack(">HHBBH", 1, 0x0800, 6, 4, 2)
    return broadcast + mac + b"\x08\x06" + arp + mac + address + broadcast + address


class Link:
    def __init__(self, channel, mac, path, deliver, filtered=True):
        self.channel = channel
        self.mac = mac
        self.path = path
        self.deliver = deliver
        self.filtered = filtered
        self.outgoing = asyncio.Queue(maxsize=128)

    def set_filtered(self, filtered):
        if filtered and not self.filtered:
            for _ in range(self.outgoing.qsize()):
                frame = self.outgoing.get_nowait()
                if frame_allowed(frame):
                    self.outgoing.put_nowait(frame)
        self.filtered = filtered

    def enqueue(self, frame):
        if self.filtered and not frame_allowed(frame):
            return
        with suppress(asyncio.QueueFull):
            self.outgoing.put_nowait(frame)

    async def receive(self):
        while True:
            body = await asyncio.wait_for(self.channel.receive(PEER_LIMIT), 50)
            if body.startswith(b"\0\0"):
                for frame in ethernet_frames(body[2:]):
                    if not self.filtered or frame_allowed(frame):
                        self.deliver(self.mac, frame)
            elif len(body) == 6 and body.startswith(b"\0\3"):
                await self.channel.send(b"\0\7" + body[2:])

    async def send(self):
        while True:
            try:
                frame = await asyncio.wait_for(self.outgoing.get(), 15)
            except TimeoutError:
                await self.channel.send(b"\0\3" + struct.pack(">I", secrets.randbits(32)))
            else:
                await self.channel.send(ethernet_record(frame))

    async def run(self):
        tasks = (asyncio.create_task(self.receive()), asyncio.create_task(self.send()))
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
