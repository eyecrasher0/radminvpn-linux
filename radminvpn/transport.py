import asyncio
from ipaddress import ip_address
import logging
import secrets
import socket

from .codec import ProtocolError
from .direct import (
    TRANSPORT_ERRORS, advertise, candidates, discover_mapping, mapped_advertisement, mapped_candidate,
    tcp_accept, tcp_dial, tcp_listener, udp_socket,
)
from .eudp import open_datagram
from .messages import CONNECTION_ID, Fields, message, number
from .peer import Ticket, authenticate_peer, open_relay
from .wire import Channel

DIRECT_UDP = "Direct/UDP"
DIRECT_TCP = "Direct/TCP"
RELAY_TCP = "Relay/TCP"

log = logging.getLogger(__name__)


class Negotiation:
    def __init__(self, owner, offer, control, signals, server_id=0, hosts=()):
        self.owner = owner
        self.offer = offer
        self.control = control
        self.signals = signals
        self.initiate = signals is None
        self.server_id = server_id
        self.hosts = hosts
        self.loop = asyncio.get_running_loop()
        self.started = self.loop.time()
        self.last_progress = None
        self.winner = self.loop.create_future()
        self.commit = asyncio.Lock()
        self.tcp_handshake = asyncio.Lock()
        self.tcp_slots = asyncio.Semaphore(4)
        self.streams = set()
        self.workers = set()
        self.listener = None
        self.accepted = 0
        self.relay_allowed = asyncio.Event()
        self.relay_started = False
        self.tcp_started = set()
        self.nonce = 0 if self.initiate else secrets.randbelow(65535) + 1
        self.udp = {}
        self.remote_udp = {}

    async def run(self):
        selected = None
        self.spawn(self.read_controls())
        self.spawn(self.fallback())
        try:
            await self.advertise()
            selected = await asyncio.shield(self.winner)
            return selected
        finally:
            if self.listener is not None:
                self.listener.close()
            for task in self.workers:
                task.cancel()
            await asyncio.gather(*self.workers, return_exceptions=True)
            for channel in self.udp.values():
                channel.close()
            for stream in self.streams:
                await stream.close()
            if not self.winner.done():
                self.winner.cancel()
            elif not self.winner.cancelled() and self.winner.exception() is None and selected is None:
                await self.winner.result()[0].close()

    async def advertise(self):
        addresses = self.owner.addresses
        if self.initiate:
            await self.control.send(message(2, number(CONNECTION_ID, self.offer.cid, 8)))
        elif addresses:
            try:
                self.listener = await tcp_listener(self.accept_tcp)
                listener = self.listener.sockets[0]
                endpoints = self.advertised_addresses(addresses, listener.family)
                if endpoints:
                    await self.control.send(advertise(self.offer.cid, 2, endpoints, listener.getsockname()[1]))
            except OSError as error:
                log.debug("TCP listener: %s", error)
        if addresses:
            try:
                channel = udp_socket()
            except OSError as error:
                log.debug("UDP listener: %s", error)
            else:
                endpoints = self.advertised_addresses(addresses, channel.family)
                if endpoints:
                    self.udp["lan"] = channel
                    self.start_udp("lan")
                    await self.control.send(advertise(self.offer.cid, 28, endpoints, channel.getsockname()[1], self.nonce))
                else:
                    channel.close()
        if len(self.hosts) >= 2:
            self.spawn(self.map_udp())

    def progress(self):
        self.last_progress = self.loop.time()

    @staticmethod
    def advertised_addresses(addresses, family):
        if family == socket.AF_INET:
            return [address for address in addresses if ip_address(address).version == 4]
        return addresses

    def spawn(self, coroutine):
        task = self.loop.create_task(coroutine)
        self.workers.add(task)
        task.add_done_callback(self.worker_done)

    def worker_done(self, task):
        self.workers.discard(task)
        if not task.cancelled() and task.exception() is not None:
            log.debug("Peer %d setup: %s", self.offer.rid, task.exception())

    async def read_controls(self):
        try:
            while True:
                if self.initiate:
                    fields = Fields(await self.control.receive())
                    operation = fields.server_op()
                    if operation == 16:
                        raise ProtocolError("The coordinator closed the connection")
                    if fields.integer(CONNECTION_ID, 8, default=0) != self.offer.cid:
                        continue
                else:
                    operation, fields = await self.signals.get()
                if operation == 44:
                    raise ProtocolError("The peer rejected the connection")
                try:
                    self.handle_signal(operation, fields)
                except TRANSPORT_ERRORS as error:
                    log.debug("Peer %d control operation %d: %s", self.offer.rid, operation, error)
        except TRANSPORT_ERRORS as error:
            if not self.winner.done():
                self.winner.set_exception(error)

    def handle_signal(self, operation, fields):
        if operation == 6 and self.initiate and self.server_id:
            endpoints, _ = candidates(fields, operation)
            for endpoint in endpoints:
                if endpoint not in self.tcp_started and len(self.tcp_started) < 16:
                    self.tcp_started.add(endpoint)
                    self.spawn(self.dial_tcp(endpoint))
        elif operation == 29:
            endpoints, nonce = candidates(fields, operation)
            if endpoints:
                self.remote_udp["lan"] = endpoints, nonce
                self.start_udp("lan")
        elif operation == 7:
            endpoint, nonce = mapped_candidate(fields)
            self.remote_udp["mapped"] = [endpoint], nonce
            self.start_udp("mapped")
        elif operation == 23 and not self.relay_started:
            ticket = Ticket.from_fields(fields)
            self.relay_started = True
            self.spawn(self.try_relay(ticket))

    async def fallback(self):
        await asyncio.sleep(4)
        while self.last_progress is not None:
            now = self.loop.time()
            if now - self.last_progress > 2.5 or now - self.started >= 12:
                break
            await asyncio.sleep(0.5)
        self.relay_allowed.set()
        if not self.relay_started:
            await self.control.send(message(22, number(CONNECTION_ID, self.offer.cid, 8)))

    async def try_relay(self, ticket):
        if self.initiate:
            await self.relay_allowed.wait()
        stream = await open_relay(ticket, proxy=self.owner.proxy)
        await self.authenticate(stream, RELAY_TCP, timeout=25)

    async def map_udp(self):
        channel = udp_socket()
        try:
            endpoint = await discover_mapping(channel, self.hosts)
            if endpoint is None:
                return
            await self.control.send(mapped_advertisement(self.offer.cid, endpoint, self.nonce))
            self.udp["mapped"] = channel
            channel = None
            self.start_udp("mapped")
        finally:
            if channel is not None:
                channel.close()

    def start_udp(self, kind):
        if kind not in self.remote_udp or kind not in self.udp:
            return
        endpoints, nonce = self.remote_udp[kind]
        nonce = nonce if self.initiate else self.nonce
        if 1 <= nonce <= 65535:
            self.spawn(self.try_udp(kind, endpoints, nonce))

    async def try_udp(self, kind, endpoints, nonce):
        channel = self.udp.pop(kind, None)
        if channel is None:
            return
        usable = self.advertised_addresses([host for host, _ in endpoints], channel.family)
        endpoints = [(host, port) for host, port in endpoints if host in usable]
        if not endpoints:
            channel.close()
            return
        stream = await open_datagram(channel, endpoints, nonce, self.initiate, self.progress)
        await self.authenticate(stream, DIRECT_UDP, timeout=12)

    def accept_tcp(self, reader, writer):
        if self.winner.done() or self.accepted >= 8:
            writer.close()
            return
        self.accepted += 1
        channel = Channel(reader, writer)
        self.streams.add(channel)
        self.spawn(self.accept_stream(channel))

    async def accept_stream(self, channel):
        try:
            async with self.tcp_slots:
                await tcp_accept(channel, self.offer.rid, self.offer.cid)
            self.progress()
            async with self.tcp_handshake:
                await self.authenticate(channel, DIRECT_TCP)
        finally:
            if channel in self.streams:
                self.streams.discard(channel)
                await channel.close()

    async def dial_tcp(self, endpoint):
        async with self.tcp_slots:
            channel = await tcp_dial(endpoint, self.owner.identity.rid, self.offer.cid, self.server_id)
        self.progress()
        self.streams.add(channel)
        try:
            async with self.tcp_handshake:
                await self.authenticate(channel, DIRECT_TCP)
        finally:
            if channel in self.streams:
                self.streams.discard(channel)
                await channel.close()

    async def authenticate(self, stream, path, timeout=10):
        chosen = False
        try:
            if self.winner.done():
                return
            async with asyncio.timeout(timeout):
                mac, ack = await authenticate_peer(
                    stream, self.offer, self.owner.identity, self.owner.tap.mac, self.initiate,
                )
                async with self.commit:
                    if not self.winner.done():
                        if ack is not None:
                            await stream.send(ack)
                        self.winner.set_result((stream, mac, path))
                        self.streams.discard(stream)
                        chosen = True
        finally:
            if not chosen:
                self.streams.discard(stream)
                await stream.close()
