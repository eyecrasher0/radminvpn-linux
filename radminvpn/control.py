import asyncio
from collections import deque
from dataclasses import replace
from ipaddress import IPv4Address
import logging
import secrets
import socket
import struct

from .codec import ProtocolError
from .conversations import CONVERSATION, Conversations
from .messages import (
    AUTH_MESSAGE, AUTH_SEQUENCE, DEVICE, GUID, NETWORK_NAME, REQUEST, RID, STATUS,
    VIRTUAL_IP, Fields, Member, Network, message, number, text, tlv,
)
from .proxy import ProxyError
from .storage import Identity
from .wire import Initiator, UINT64, integer_bytes, open_control_channel, verifier

BOOTSTRAP = "148.113.190.78"
REGISTRATION_POOL = "fail.radminte.com"
MAX_REGISTRATION_SERVERS = 8
CONTROL_PORT = 17301
DIALECT = "2.1.4952.2"
ROSTER = 0x00001316
OWN_ROLE = 0x0100030A
PRESENCE = 0x010003A0
COORDINATOR = 0x030001C9
ACTION = 0x0100030C
CONTEXT = 0x0100034A
ERROR = 0x010001D2
DISCONNECT = 0x0000123B
CURSOR = 0x0200030F
NETWORK_FLAGS = 0x010003A3
NETWORK_PUBLIC = 0x0B00033F
MANAGEMENT_ACTIONS = {"create": 1, "leave": 3, "kick": 4, "delete": 7, "grant-admin": 8, "revoke-admin": 9}

log = logging.getLogger("radminvpn.service.registration")


def login(name, peer=None):
    fields = [
        number(0x010003E0, 11),
        tlv(0x0000122F, number(0x0100023B, 31) + number(0x0100025A, 0) + text(DEVICE, name)),
        tlv(0x00001286, number(0x010001EC, 8) + text(0x030001ED, DIALECT)),
    ]
    if peer is not None:
        fields.extend((number(0x0200030B, peer, 8), number(0x01000377, 0)))
    return message(20, *fields)


async def registration_servers():
    loop = asyncio.get_running_loop()
    try:
        records = await asyncio.wait_for(
            loop.getaddrinfo(REGISTRATION_POOL, CONTROL_PORT, family=socket.AF_INET, type=socket.SOCK_STREAM),
            timeout=3,
        )
    except OSError:
        return ()
    hosts = {}
    for _, _, _, _, (host, _) in records:
        address = IPv4Address(host)
        if address.is_global and not address.is_multicast:
            hosts[str(address)] = None
        if len(hosts) == MAX_REGISTRATION_SERVERS:
            break
    return tuple(hosts)


def registration_redirect(packet):
    hosts = {}
    for target in packet.nested(0x00001238).records(0x00001234):
        try:
            address = IPv4Address(target.string(COORDINATOR))
        except (ValueError, ProtocolError):
            continue
        if address.is_global and not address.is_multicast:
            hosts[str(address)] = None
        if len(hosts) == MAX_REGISTRATION_SERVERS:
            break
    if not hosts:
        raise ProtocolError("The server supplied an invalid registration address")
    return tuple(hosts)


def disconnect_detail(packet):
    reason = packet.get(ERROR, b"")
    if len(reason) != 4:
        body = packet.get(DISCONNECT, b"")
        try:
            reason = Fields(body).get(ERROR, b"")
        except ProtocolError:
            reason = b""
    return f"reason {int.from_bytes(reason, 'big')}" if len(reason) == 4 else "no reason provided"


async def registration_reply(channel, name):
    acknowledged = False
    for _ in range(6):
        packet = Fields(await channel.receive())
        operation = packet.server_op()
        if operation == 12:
            return registration_redirect(packet)
        if operation == 8:
            response = packet.nested(0x00001233)
            secret = response.require(0x0A0001C8)
            if not 6 <= len(secret) <= 4096:
                raise ProtocolError("The server sent an invalid device profile")
            return Identity(
                response.integer(RID, 8), response.ipv4(VIRTUAL_IP),
                response.string(0x030001E2), secret.hex(), response.string(DEVICE, default=name),
            )
        if operation == 21:
            acknowledged = True
        elif operation == 16:
            fields = ", ".join(f"{tag:08x}" for tag in sorted(packet.keys())[:16])
            phase = "after acknowledging registration" if acknowledged else "before acknowledging registration"
            log.info("The server closed the session %s. Reply fields: %s", phase, fields)
            raise ProtocolError(f"The VPN server rejected device registration ({disconnect_detail(packet)})")
        elif operation != 9:
            raise ProtocolError(f"The server rejected VPN registration ({operation})")
    raise ProtocolError("The server did not return a device profile")


async def register(name, *, proxy=None):
    pending = deque([BOOTSTRAP])
    visited = set()
    checked_pool = False
    redirected = False
    last_error = None
    selector = secrets.randbelow(1000) + 1
    request = login(name)
    connection_options = {"proxy": proxy} if proxy is not None else {}
    while len(visited) < MAX_REGISTRATION_SERVERS:
        if not pending:
            if checked_pool:
                break
            pending.extend(await registration_servers())
            checked_pool = True
            if not pending:
                break
        host = pending.popleft()
        if host in visited:
            continue
        visited.add(host)
        log.info("Using registration server %s", host)
        try:
            channel = await asyncio.wait_for(
                open_control_channel(host, CONTROL_PORT, 3, selector, b"rpassword", **connection_options), timeout=5,
            )
        except (OSError, ProtocolError) as error:
            last_error = error
            continue
        try:
            await channel.send(request)
            reply = await registration_reply(channel, name)
        finally:
            await channel.close()
        if isinstance(reply, Identity):
            return reply
        redirected = True
        log.info("Registration redirected to %s", ", ".join(reply))
        pending.extendleft(reversed(reply))
    if isinstance(last_error, ProxyError):
        raise last_error
    if redirected:
        raise ProtocolError("The registration servers could not find a working route. Try again later.") from last_error
    raise ProtocolError("Could not reach a VPN registration server. Check your connection and try again.") from last_error


def network_guid(fields):
    value = fields.require(GUID)
    if len(value) != 16 or not any(value):
        raise ProtocolError("Invalid network ID")
    return value


def gaming_network(fields, default):
    if fields.get(NETWORK_FLAGS) is None and fields.get(NETWORK_PUBLIC) is None:
        return default
    return bool(fields.integer(NETWORK_FLAGS, default=0) & 1 or fields.integer(NETWORK_PUBLIC, default=0))


def ues_hosts(fields):
    body = fields.get(0x00001340)
    if body is None:
        return ()
    hosts = {}
    for value in Fields(body).items.get(0x0E00036C, ())[:32]:
        raw = bytes(value)
        if not 2 <= len(raw) <= 16 or not raw.endswith(b"\0"):
            continue
        try:
            address = IPv4Address(raw[:-1].decode("ascii"))
        except ValueError:
            continue
        if address.is_global and not address.is_multicast:
            hosts[str(address)] = None
    return tuple(hosts)


def parse_member(fields, previous=None, delta=False):
    coordinator = fields.string(COORDINATOR, default=previous.coordinator if previous else "")
    if coordinator:
        try:
            coordinator = str(IPv4Address(coordinator))
        except ValueError:
            coordinator = ""
    default_online = previous.online if previous else bool(delta and coordinator)
    state = fields.integer(PRESENCE, default=int(default_online))
    return Member(
        fields.integer(RID, 8), fields.string(DEVICE, default=previous.name if previous else ""),
        fields.ipv4(VIRTUAL_IP), coordinator, state in (1, 5),
    )


class Roster:
    def __init__(self, rid):
        self.rid = rid
        self.networks = {}
        self.peers = {}

    def remember_network(self, fields, default_role=1, gaming=None):
        guid = network_guid(fields)
        current = self.networks.get(guid)
        roles = current.peers if current else {}
        role = fields.integer(OWN_ROLE, default=current.role if current else default_role)
        conversation = fields.integer(CONVERSATION, 8, default=current.conversation if current else 0)
        gaming = gaming_network(fields, current.gaming if current else gaming)
        network = Network(guid, fields.string(NETWORK_NAME), role, roles, conversation, gaming)
        self.networks[guid] = network
        return network

    def associate(self, fields):
        guid = network_guid(fields)
        rid = fields.integer(RID, 8)
        network = self.networks.get(guid)
        if network is None:
            return
        if rid == self.rid:
            network.role = fields.integer(OWN_ROLE, default=network.role)
        else:
            network.peers[rid] = fields.integer(OWN_ROLE, default=network.peers.get(rid, 1))

    def snapshot(self, fields, merge=False):
        previous = self.peers.copy()
        if not merge:
            self.networks.clear()
            self.peers.clear()
        for entry in fields.records(0x00001315):
            self.remember_network(entry, gaming=None if merge else False)
        for entry in fields.records(0x00001317):
            rid = entry.integer(RID, 8)
            peer = parse_member(entry, previous.get(rid))
            if peer.rid != self.rid:
                self.peers[peer.rid] = peer
        for entry in fields.records(0x00001318):
            self.associate(entry)

    def update(self, fields):
        approvals = set()
        for entry in fields.records(0x00001323):
            self.remember_network(entry)
        for entry in fields.records(0x00001329):
            network = self.networks.get(network_guid(entry))
            if network is not None:
                network.conversation = entry.integer(CONVERSATION, 8, default=network.conversation)
                network.gaming = gaming_network(entry, network.gaming)
        for entry in fields.records(0x0000131E):
            rid = entry.integer(RID, 8)
            if rid != self.rid and entry.get(VIRTUAL_IP) is not None:
                self.peers[rid] = parse_member(entry, self.peers.get(rid), delta=True)
            self.associate(entry)
            approvals.add(network_guid(entry))
        for entry in fields.records(0x00001318):
            self.associate(entry)
        for entry in fields.records(0x00001366):
            rid = entry.integer(RID, 8)
            if rid in self.peers:
                self.peers[rid] = replace(self.peers[rid], online=entry.integer(PRESENCE) in (1, 5))
        for entry in fields.records(0x0000131D):
            rid = entry.integer(RID, 8)
            guid = network_guid(entry)
            if rid == self.rid:
                self.networks.pop(guid, None)
            elif guid in self.networks:
                self.networks[guid].peers.pop(rid, None)
        for entry in fields.records(0x0000132E):
            self.networks.pop(network_guid(entry), None)
        return approvals

    def by_name(self, name):
        matches = [network for network in self.networks.values() if network.name == name]
        if len(matches) != 1:
            raise ValueError("The network name is unknown or ambiguous")
        return matches[0]

    def active_peers(self, disabled=()):
        return {
            rid: self.peers[rid]
            for network in self.networks.values() if network.role and network.guid.hex() not in disabled
            for rid, role in network.peers.items()
            if role and rid in self.peers and self.peers[rid].online and self.peers[rid].coordinator
        }

    def unrestricted_peers(self, disabled=()):
        return {
            rid
            for network in self.networks.values()
            if network.role and network.gaming is False and network.guid.hex() not in disabled
            for rid, role in network.peers.items() if role
        }


def network_identity(name):
    value = UINT64
    for octet in name.encode("utf-16-le"):
        value ^= octet << 56
        for _ in range(8):
            high_bit = value >> 63
            value = (value << 1) & UINT64
            if high_bit:
                value ^= 0x42F0E1EBA9EA3693
    return value ^ UINT64


class Control:
    def __init__(self, identity, channel, directory=None):
        self.identity = identity
        self.channel = channel
        self.roster = Roster(identity.rid)
        self.pending = None
        self.sequence = 0
        self.ues = ()
        self.chat = Conversations(self, directory)

    def next_request(self):
        self.sequence = self.sequence % (0x7FFFFFFF - 101) + 1
        return self.sequence + 100, self.sequence

    @classmethod
    async def attach(cls, identity, *, proxy=None, directory=None):
        channel = await open_control_channel(
            identity.home, CONTROL_PORT, 4, identity.rid, bytes.fromhex(identity.credential),
            proxy=proxy,
        )
        try:
            await channel.send(login(identity.name))
            control = cls(identity, channel, directory)
            while True:
                fields = Fields(await channel.receive())
                operation = fields.server_op()
                if operation == 38:
                    roster = fields.nested(ROSTER)
                    control.roster.snapshot(roster)
                    control.chat.update_roster(roster, snapshot=True)
                    return control
                if operation == 21:
                    control.ues = ues_hosts(fields)
                elif operation == 16:
                    raise ProtocolError(f"The VPN server rejected the connection ({disconnect_detail(fields)})")
                elif operation != 9:
                    raise ProtocolError(f"The server rejected the VPN connection ({operation})")
        except BaseException:
            await channel.close()
            raise

    async def read_events(self, on_peer_signal, refresh):
        while True:
            fields = Fields(await self.channel.receive())
            operation = fields.server_op()
            if operation == 16:
                raise ProtocolError(f"The VPN server disconnected the device ({disconnect_detail(fields)})")
            if operation == 38:
                roster = fields.nested(ROSTER)
                self.roster.snapshot(roster)
                self.chat.update_roster(roster, snapshot=True)
                refresh()
            if operation in (47, 48):
                try:
                    if operation == 47:
                        self.chat.on_reply(fields)
                    else:
                        self.chat.on_events(fields)
                except ProtocolError as error:
                    log.debug("Chat message ignored: %s", error)
            if operation in (41, 42):
                changes = fields.nested(0x0000131F)
                approvals = self.roster.update(changes)
                self.chat.update_roster(changes)
                refresh()
                if operation == 42 and self.pending is not None:
                    self.pending.put_nowait((operation, approvals))
            if operation in (37, 40, 45) and self.pending is not None:
                self.pending.put_nowait((operation, fields))
            if operation in (6, 7, 11, 23, 29, 44):
                on_peer_signal(operation, fields)

    async def heartbeat(self):
        while True:
            await self.channel.send(message(4))
            await asyncio.sleep(10)

    async def search(self, query, cursor):
        request_id, _ = self.next_request()
        payload = number(REQUEST, request_id, 8) + number(CURSOR, cursor, 8) + text(NETWORK_NAME, query)
        await self.channel.send(message(43, tlv(0x00001332, payload)))
        while True:
            operation, response = await self.pending.get()
            if operation != 45:
                continue
            entry = response.nested(0x00001334)
            if entry.integer(REQUEST, 8) != request_id:
                continue
            networks = [
                {"name": network.string(NETWORK_NAME), "members": network.integer(0x01000341)}
                for network in entry.records(0x00001333)
            ]
            return {"networks": networks, "cursor": entry.integer(CURSOR, 8)}

    async def manage(self, command, name, password, target=None):
        action = MANAGEMENT_ACTIONS[command]
        member = None
        if command == "create":
            salt = secrets.token_bytes(32)
            secret = password.encode() + b"\0"
            encoded = struct.pack("<I", 32) + salt + integer_bytes(verifier(network_identity(name), secret, salt))
            details = tlv(0x00001314, number(0x0B000308, 0) + text(NETWORK_NAME, name) + tlv(0x0A000307, encoded))
        else:
            network = self.roster.by_name(name)
            details = tlv(GUID, network.guid)
            if command in ("kick", "grant-admin", "revoke-admin"):
                members = [
                    rid for rid in network.peers
                    if (peer := self.roster.peers.get(rid)) is not None and peer.ip == target
                ]
                if len(members) != 1:
                    raise ValueError("No member with that VPN address was found in the network")
                member = members[0]
                details += number(RID, member, 8)
        request_id, context = self.next_request()
        payload = number(ACTION, action) + number(REQUEST, request_id, 8) + number(CONTEXT, context) + details
        await self.channel.send(message(52, tlv(0x00001319, payload)))
        while True:
            operation, response = await self.pending.get()
            if operation != 37:
                continue
            entry = response.nested(0x0000131A)
            if entry.integer(REQUEST, 8, default=0) != request_id:
                continue
            if entry.integer(ACTION) != action or entry.integer(CONTEXT) != context:
                raise ProtocolError("The server responded to a different network action")
            self.check_error(entry)
            if command == "create":
                created = entry.nested(0x00001315)
                if created.string(NETWORK_NAME) != name:
                    raise ProtocolError("The server confirmed the creation of a different network")
                self.roster.remember_network(created, default_role=2)
                self.chat.touch()
            else:
                if network_guid(entry) != network.guid or (member is not None and entry.integer(RID, 8) != member):
                    raise ProtocolError("The server confirmed an action for a different network or member")
                current = self.roster.networks.get(network.guid)
                if member is None:
                    self.roster.networks.pop(network.guid, None)
                    self.chat.touch()
                elif current is not None and member in current.peers:
                    if command == "kick":
                        current.peers.pop(member)
                    else:
                        current.peers[member] = 2 if command == "grant-admin" else 1
            return {"name": name}

    async def join(self, name, password, public=False):
        request_id, sequence = self.next_request()
        exchange = None if public else Initiator(network_identity(name), password.encode() + b"\0")

        async def send(payload):
            await self.channel.send(message(39, tlv(0x0000131C, payload + number(AUTH_SEQUENCE, sequence))))

        payload = text(NETWORK_NAME, name) + number(NETWORK_PUBLIC, int(public))
        if exchange is not None:
            payload += tlv(AUTH_MESSAGE, exchange.hello())
        await send(payload + number(REQUEST, request_id, 8))
        approvals = set()
        completed = None
        stage = 0
        while True:
            operation, response = await self.pending.get()
            if operation == 42:
                approvals.update(response)
            elif operation == 37:
                entry = response.nested(0x0000131A)
                if entry.integer(REQUEST, 8, default=0) == request_id and entry.integer(ACTION) == 2:
                    self.check_error(entry)
                    completed = entry.nested(ROSTER)
            elif operation == 40:
                entry = response.nested(0x0000131C)
                if (entry.integer(REQUEST, 8, default=request_id) != request_id
                        or entry.integer(AUTH_SEQUENCE, default=sequence) != sequence):
                    continue
                if entry.integer(CONTEXT, default=0) != 0:
                    raise ProtocolError("Invalid response to the network join request")
                if entry.integer(STATUS, 8):
                    raise ProtocolError("The server rejected the network name or password")
                if exchange is None:
                    raise ProtocolError("A password is required to join this network")
                blob = entry.require(AUTH_MESSAGE)
                if stage == 0:
                    await send(tlv(AUTH_MESSAGE, exchange.challenge(blob)))
                elif stage == 1:
                    await send(tlv(AUTH_MESSAGE, exchange.proof(blob)))
                elif stage == 2:
                    exchange.confirm(blob)
                else:
                    raise ProtocolError("Unexpected network authentication step")
                stage += 1
            if completed is not None and (exchange is None or stage == 3):
                matches = [entry for entry in completed.records(0x00001315) if entry.string(NETWORK_NAME) == name]
                if len(matches) != 1:
                    raise ProtocolError("The server confirmed a different network")
                entry = matches[0]
                role = entry.integer(OWN_ROLE, default=1)
                if role == 0 or network_guid(entry) in approvals:
                    self.roster.snapshot(completed, merge=True)
                    self.chat.update_roster(completed)
                    return {"name": name, "pending": role == 0}

    @staticmethod
    def check_error(entry):
        error = entry.integer(ERROR, default=0)
        if error:
            details = {5: "You do not have permission for this action", 19: "Assign another administrator first"}
            raise ProtocolError(details.get(error, f"The server rejected the action ({error})"))

    async def action(self, command, name, password, *, target=None, cursor=0, public=False):
        if self.pending is not None:
            raise ProtocolError("Wait for the previous request to finish")
        self.pending = asyncio.Queue()
        try:
            async with asyncio.timeout(18):
                if command == "search":
                    return await self.search(name, cursor)
                if command == "join":
                    return await self.join(name, password, public)
                return await self.manage(command, name, password, target)
        except TimeoutError as error:
            if command == "search":
                raise ProtocolError("The server did not return the network list") from error
            raise ProtocolError("The server did not confirm the network change") from error
        finally:
            self.pending = None
