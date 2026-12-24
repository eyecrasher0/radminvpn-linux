import asyncio
from collections import deque
from contextlib import suppress
from ipaddress import IPv4Address
import logging
from time import monotonic
from uuid import uuid4

from .codec import ProtocolError
from .control import Control
from .direct import local_addresses
from .messages import CONNECTION_ID
from .peer import Link, Offer, arp_announcement, outgoing_coordinator
from .storage import disabled_networks, save_private_json
from .tap import Tap
from .transport import Negotiation


log = logging.getLogger(__name__)


class VpnClient:
    def __init__(self, identity, no_tap=False, directory=None, *, proxy=None):
        self.identity = identity
        self.no_tap = no_tap
        self.directory = directory
        self.proxy = proxy
        self.disabled = disabled_networks(directory) if directory is not None else set()
        self.control = None
        self.tap = None
        self.control_tasks = ()
        self.eligible = {}
        self.unrestricted = set()
        self.workers = {}
        self.retiring = set()
        self.links = {}
        self.addresses = ()
        self.offers = {}
        self.inboxes = {}
        self.retry = {}
        self.slots = asyncio.Semaphore(12)
        self.member_join_session = uuid4().hex
        self.member_joins = deque(maxlen=64)
        self._member_join_sequence = 0
        self._memberships = {}
        self._joining_network = None

    async def __aenter__(self):
        try:
            self.control = await self.attach()
            self._track_member_joins()
            self.control_tasks = (
                asyncio.create_task(self.control.read_events(self.on_signal, self.refresh)),
                asyncio.create_task(self.control.heartbeat()),
            )
            self.control.chat.start()
            if not self.no_tap:
                self.tap = await Tap.open(self.identity.ip)
                self.addresses = await local_addresses(self.control.channel, self.tap.name)
                asyncio.get_running_loop().add_reader(self.tap.fd, self.forward)
                self.refresh()
            return self
        except BaseException:
            await self.close()
            raise

    async def __aexit__(self, *_):
        await self.close()

    async def attach(self):
        for delay in (1, 3, None):
            try:
                return await asyncio.wait_for(Control.attach(self.identity, proxy=self.proxy, directory=self.directory), 15)
            except (OSError, ProtocolError):
                if delay is None:
                    raise
                await asyncio.sleep(delay)

    async def wait(self):
        done, _ = await asyncio.wait(self.control_tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()

    async def close(self):
        if self.control:
            self.control.chat.close()
        if self.tap:
            asyncio.get_running_loop().remove_reader(self.tap.fd)
        for timer in self.retry.values():
            timer.cancel()
        self.retry.clear()
        self.eligible.clear()
        self.offers.clear()
        self.inboxes.clear()
        tasks = (*self.control_tasks, *[task for task, _ in self.workers.values()], *self.retiring)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self.tap:
            self.tap.close()
            self.tap = None
        if self.control:
            await self.control.channel.close()

    def networks(self):
        roles = {0: "pending", 1: "member", 2: "admin"}
        roster = self.control.roster
        return [
            {
                "name": group.name,
                "role": roles.get(group.role, "member"),
                "enabled": group.guid.hex() not in self.disabled,
                "peers": [
                    {
                        "name": peer.name, "ip": peer.ip, "online": peer.online,
                        "role": roles.get(group.peers[rid], "member"),
                        "transport": self.links[rid].path if rid in self.links and group.guid.hex() not in self.disabled else None,
                    }
                    for rid in group.peers if (peer := roster.peers.get(rid)) is not None
                ],
            }
            for group in roster.networks.values()
        ]

    def _track_member_joins(self):
        roster = self.control.roster
        memberships = {
            group.guid: {rid for rid, role in group.peers.items() if role}
            for group in roster.networks.values()
            if group.role and group.guid.hex() not in self.disabled
        }
        for guid, members in memberships.items():
            previous = self._memberships.get(guid)
            network = roster.networks[guid]
            if previous is None or network.name == self._joining_network:
                continue
            for rid in sorted(members - previous):
                peer = roster.peers.get(rid)
                if peer is None:
                    continue
                self._member_join_sequence += 1
                self.member_joins.append({
                    "sequence": self._member_join_sequence,
                    "network": network.name,
                    "member": peer.name or peer.ip,
                    "occurred_at": monotonic(),
                })
        self._memberships = memberships

    def refresh(self):
        self._track_member_joins()
        if self.tap is None:
            return
        self.eligible = self.control.roster.active_peers(self.disabled)
        self.unrestricted = self.control.roster.unrestricted_peers(self.disabled)
        for rid, link in self.links.items():
            link.set_filtered(rid not in self.unrestricted)
        self.activate_offers()
        for rid, (task, _) in list(self.workers.items()):
            if rid not in self.eligible:
                task.cancel()
        for rid, timer in list(self.retry.items()):
            if rid not in self.eligible:
                timer.cancel()
                self.retry.pop(rid)
        for rid in self.eligible:
            if rid not in self.workers and rid not in self.retry:
                self.spawn(self.eligible[rid])

    def on_signal(self, operation, fields):
        if self.no_tap:
            return
        try:
            if operation == 11:
                offer = Offer.from_fields(fields)
                if offer.cid in self.inboxes or offer.rid in self.links:
                    return
                self.activate_offers()
                if len(self.offers) >= 128:
                    return
                inbox = asyncio.Queue(maxsize=32)
                self.inboxes[offer.cid] = inbox
                self.offers[offer.cid] = (offer, inbox, asyncio.get_running_loop().time() + 8)
                self.activate_offers()
            else:
                cid = fields.integer(CONNECTION_ID, 8, default=0)
                inbox = self.inboxes.get(cid)
                if inbox is not None:
                    with suppress(asyncio.QueueFull):
                        inbox.put_nowait((operation, fields))
        except (ValueError, ProtocolError) as error:
            log.debug("Peer offer ignored: %s", error)

    def activate_offers(self):
        now = asyncio.get_running_loop().time()
        for cid, (offer, inbox, expires) in tuple(self.offers.items()):
            peer = self.eligible.get(offer.rid)
            if now >= expires or offer.rid in self.links:
                self.offers.pop(cid)
                self.inboxes.pop(cid)
                continue
            if self.tap is None or peer is None:
                continue
            self.offers.pop(cid)
            existing = self.workers.get(peer.rid)
            if existing is not None:
                task, initiating = existing
                if not initiating or self.identity.rid < offer.rid:
                    self.inboxes.pop(cid)
                    continue
                self.retiring.add(task)
                task.cancel()
            timer = self.retry.pop(peer.rid, None)
            if timer:
                timer.cancel()
            self.spawn(peer, offer, inbox)

    def spawn(self, peer, offer=None, inbox=None):
        task = asyncio.create_task(self.connect_peer(peer, offer, inbox))
        self.workers[peer.rid] = (task, offer is None)
        task.add_done_callback(lambda finished: self.worker_done(peer.rid, finished, offer))

    def worker_done(self, rid, task, offer):
        self.retiring.discard(task)
        if offer is not None:
            self.inboxes.pop(offer.cid, None)
        if not task.cancelled() and task.exception() is not None:
            log.debug("Peer connection ended: %s", task.exception())
        current = self.workers.get(rid)
        if current is None or current[0] is not task:
            return
        self.workers.pop(rid)
        if rid in self.eligible:
            self.retry[rid] = asyncio.get_running_loop().call_later(8, self.retry_peer, rid)

    def retry_peer(self, rid):
        self.retry.pop(rid, None)
        peer = self.eligible.get(rid)
        if peer is not None and rid not in self.workers:
            self.spawn(peer)

    async def connect_peer(self, peer, offer, inbox):
        coordinator = None
        stream = None
        link = None
        try:
            async with asyncio.timeout(60), self.slots:
                if offer is None:
                    coordinator, offer, server, hosts = await outgoing_coordinator(self.identity, peer, proxy=self.proxy)
                    attempt = Negotiation(self, offer, coordinator, None, server, hosts or self.control.ues)
                else:
                    attempt = Negotiation(self, offer, self.control.channel, inbox, hosts=self.control.ues)
                if peer.rid not in self.eligible:
                    return
                stream, mac, path = await attempt.run()
            link = Link(stream, mac, path, self.deliver, peer.rid not in self.unrestricted)
            self.links[peer.rid] = link
            link.enqueue(arp_announcement(self.identity.ip, self.tap.mac))
            await link.run()
        finally:
            if link is not None and self.links.get(peer.rid) is link:
                self.links.pop(peer.rid)
            if stream is not None:
                await stream.close()
            if coordinator is not None:
                await coordinator.close()

    def forward(self):
        for _ in range(32):
            try:
                frame = self.tap.read()
            except BlockingIOError:
                return
            if not 14 <= len(frame) <= 1518:
                continue
            destination = frame[:6]
            multicast = destination[0] & 1
            recipients = [
                link for rid, link in self.links.items()
                if rid in self.eligible and (multicast or destination == link.mac)
            ]
            if multicast or len(recipients) == 1:
                for link in recipients:
                    link.enqueue(frame)

    def deliver(self, remote, frame):
        if frame[6:12] != remote:
            return
        if not frame[0] & 1 and frame[:6] != self.tap.mac:
            return
        with suppress(BlockingIOError):
            self.tap.write(frame)

    async def action(self, command, name, password, *, target=None, cursor=0, public=False):
        self._joining_network = name if command == "join" else None
        try:
            if command in ("enable", "disable"):
                guid = self.control.roster.by_name(name).guid.hex()
                updated = self.disabled - {guid} if command == "enable" else self.disabled | {guid}
                if self.directory is not None:
                    save_private_json(self.directory / "networks.json", sorted(updated))
                self.disabled = updated
                result = {"name": name, "enabled": command == "enable"}
            else:
                result = await self.control.action(command, name, password, target=target, cursor=cursor, public=public)
            self.refresh()
            return result
        finally:
            self._joining_network = None

    async def ping(self, remote):
        address = str(IPv4Address(remote))
        if self.tap is None or not any(peer.ip == address for peer in self.eligible.values()):
            raise ProtocolError("The peer is unavailable in an active VPN network")
        process = await asyncio.create_subprocess_exec(
            "/usr/bin/ping", "-n", "-I", self.tap.name, "-W", "3", "-c", "1", address,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            env={"LANG": "C"},
        )
        try:
            output, _ = await asyncio.wait_for(process.communicate(), 5)
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        if process.returncode:
            raise ProtocolError("The peer did not respond to the ping")
        return {"ip": address, "reply": output.decode().splitlines()[1]}
