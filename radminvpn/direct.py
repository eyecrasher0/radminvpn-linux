import asyncio
from contextlib import suppress
from ipaddress import ip_address
import json
import secrets
import socket
import struct

from .codec import ProtocolError
from .messages import CONNECTION_ID, message, number, text, tlv
from .wire import Channel

TCP_ADDRESS = 0x00001230
UDP_ADDRESS = 0x0000127B
NONCE = 0x0100020A
MAX_ENDPOINTS = 16
TCP_MAGIC = b"\x00\x14\x00\x01"
TRANSPORT_ERRORS = (OSError, ProtocolError, ValueError)


def _crc_byte(value):
    value <<= 24
    for _ in range(8):
        value = (value << 1) ^ (0x104C11DB7 if value & 0x80000000 else 0)
    return value


_CRC = tuple(_crc_byte(value) for value in range(256))


def rendezvous_checksum(data):
    value = 0xFFFFFFFF
    for byte in data:
        value = ((value << 8) & 0xFFFFFFFF) ^ _CRC[value >> 24] ^ byte
    return value ^ 0xFFFFFFFF


def peer_address(value):
    ip = ip_address(value)
    if getattr(ip, "ipv4_mapped", None) is not None:
        ip = ip.ipv4_mapped
    if (
        ip.is_unspecified or ip.is_multicast or ip.is_loopback or ip.is_link_local or ip.is_reserved
        or (ip.version == 4 and ip.packed[0] in (0, 26))
        or getattr(ip, "scope_id", None)
    ):
        raise ValueError("Invalid direct connection address")
    return ip


async def local_addresses(channel, tap_name):
    route = channel.writer.get_extra_info("sockname")
    addresses = []
    if route:
        with suppress(ValueError):
            addresses.append(str(peer_address(route[0])))
    try:
        process = await asyncio.create_subprocess_exec(
            "/usr/bin/ip", "-j", "address", "show", "up",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            output, _ = await asyncio.wait_for(process.communicate(), 2)
        finally:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
        for interface in json.loads(output):
            if interface.get("ifname") == tap_name:
                continue
            for item in interface.get("addr_info", ()):
                with suppress(ValueError, KeyError):
                    addresses.append(str(peer_address(item["local"])))
    except (OSError, ValueError):
        pass
    return tuple(dict.fromkeys(addresses))[:MAX_ENDPOINTS]


def advertise(cid, operation, addresses, port, nonce=0):
    fields = b"".join(
        tlv(0x127D, text(0x030001C2, address) + number(0x010001C3, port))
        for address in addresses
    )
    if nonce:
        fields += number(NONCE, nonce)
    body = tlv(TCP_ADDRESS if operation == 2 else UDP_ADDRESS, fields)
    return message(operation, number(CONNECTION_ID, cid, 8), body)


def candidates(fields, operation):
    root = 0x1236 if operation == 6 else 0x127C
    body = fields.nested(root)
    result = {}
    for index, candidate in enumerate(body.records(0x127D)):
        if index == 32:
            break
        try:
            ip = peer_address(candidate.string(0x030001C2))
            port = candidate.integer(0x010001C3)
            if 1 <= port <= 65535:
                result[(str(ip), port)] = (ip.is_global, ip.version != 6)
        except TRANSPORT_ERRORS:
            continue
    ordered = sorted(result, key=result.__getitem__)
    return ordered[:MAX_ENDPOINTS], body.integer(NONCE, default=0)


def mapped_candidate(fields):
    body = fields.nested(0x1237)
    ip = peer_address(body.string(0x030001C4))
    port = body.integer(0x010001C5)
    if ip.version != 4 or not 1 <= port <= 65535:
        raise ProtocolError("Invalid public address for the peer")
    return (str(ip), port), body.integer(NONCE, default=0)


def mapped_advertisement(cid, endpoint, nonce):
    host, port = endpoint
    body = (
        text(0x030001C4, host) + number(0x010001C5, port)
        + number(0x0B0001DC, 0) + number(0x0B0001DB, 0)
    )
    if nonce:
        body += number(NONCE, nonce)
    return message(3, number(CONNECTION_ID, cid, 8), tlv(0x1231, body))


def udp_socket():
    for family, address in ((socket.AF_INET6, "::"), (socket.AF_INET, "0.0.0.0")):
        try:
            return bound_socket(family, socket.SOCK_DGRAM, address)
        except OSError:
            if family == socket.AF_INET:
                raise


def bound_socket(family, kind, address):
    channel = socket.socket(family, kind)
    try:
        if family == socket.AF_INET6:
            channel.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        channel.setblocking(False)
        channel.bind((address, 0))
        return channel
    except BaseException:
        channel.close()
        raise


def socket_endpoint(endpoint, family):
    host, port = endpoint
    if family == socket.AF_INET6 and ip_address(host).version == 4:
        return f"::ffff:{host}", port, 0, 0
    return endpoint


def canonical(source):
    ip = ip_address(source[0])
    return str(getattr(ip, "ipv4_mapped", None) or ip), source[1]


def ues_mapping(data, transaction):
    if len(data) < 20 or data[:2] != b"\x01\x01" or data[4:20] != transaction:
        return None
    if int.from_bytes(data[2:4], "big") != len(data) - 20:
        return None
    pos = 20
    while pos + 4 <= len(data):
        kind, length = struct.unpack_from(">HH", data, pos)
        pos += 4
        if pos + length > len(data):
            return None
        value = data[pos:pos + length]
        if kind == 1 and length == 8 and value[:2] == b"\x00\x01":
            port = int.from_bytes(value[2:4], "big")
            with suppress(ValueError):
                ip = peer_address(str(ip_address(value[4:])))
                if port:
                    return str(ip), port
        pos += length
    return None


async def discover_mapping(channel, hosts):
    if len(hosts) < 2:
        return None
    loop = asyncio.get_running_loop()
    start = secrets.randbelow(len(hosts))
    servers = {
        (hosts[(start + index) % len(hosts)], 17301 + secrets.randbelow(99)): secrets.token_bytes(16)
        for index in range(2)
    }
    replies = {}
    for interval in (0.4, 0.5, 0.6, 1.0):
        for server, transaction in servers.items():
            if server not in replies:
                with suppress(OSError):
                    await loop.sock_sendto(channel, b"\x00\x01\x00\x00" + transaction, socket_endpoint(server, channel.family))
        try:
            async with asyncio.timeout(interval):
                while len(replies) < len(servers):
                    data, source = await loop.sock_recvfrom(channel, 1536)
                    endpoint = canonical(source)
                    transaction = servers.get(endpoint)
                    if transaction is not None and (observed := ues_mapping(data, transaction)):
                        replies[endpoint] = observed
        except TimeoutError:
            continue
        break
    return next(iter(replies.values()), None)


async def tcp_dial(endpoint, rid, cid, server_id):
    async with asyncio.timeout(3):
        channel = await Channel.open(*endpoint)
        try:
            body = struct.pack(">QQI", rid, cid, server_id)
            await channel.write_raw(TCP_MAGIC + body)
            checksum = await channel.read_raw(4)
            if checksum != struct.pack(">I", rendezvous_checksum(body)):
                raise ProtocolError("The peer did not acknowledge the direct TCP channel")
            return channel
        except BaseException:
            await channel.close()
            raise


async def tcp_accept(channel, rid, cid):
    async with asyncio.timeout(3):
        preamble = await channel.read_raw(24)
        body = preamble[4:]
        remote, connection, server_id = struct.unpack(">QQI", body)
        if preamble[:4] != TCP_MAGIC or remote != rid or connection != cid or server_id == 0:
            raise ProtocolError("Invalid direct TCP invitation")
        await channel.write_raw(struct.pack(">I", rendezvous_checksum(body)))


async def tcp_listener(on_stream):
    try:
        listener = bound_socket(socket.AF_INET6, socket.SOCK_STREAM, "::")
    except OSError:
        listener = bound_socket(socket.AF_INET, socket.SOCK_STREAM, "0.0.0.0")
    try:
        listener.listen(8)
        return await asyncio.start_server(on_stream, sock=listener, backlog=8)
    except BaseException:
        listener.close()
        raise
