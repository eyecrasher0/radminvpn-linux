import asyncio
from collections import deque
from dataclasses import dataclass, field
import logging
import secrets
from time import monotonic
from uuid import uuid4

from .codec import ProtocolError
from .messages import DEVICE, REQUEST, RID, VIRTUAL_IP, Fields, message, number, tlv
from .storage import private_json, save_private_json

CONVERSATION = 0x02000381
MESSAGE_ID = 0x02000383
SUBTYPE = 0x01000380
MESSAGE_KIND = 0x01000382
LOCAL_NUMBER = 0x01000384
RECEIPT_STATE = 0x01000385
MESSAGE_FLAGS = 0x01000387
MESSAGE_TEXT = 0x0E000386
EDITED = 0x04000389
DIRECTION = 0x01000397
INCLUDE_ANCHOR = 0x0B00039E
CONTEXT = 0x0100034A
ERROR = 0x010001D2
STATE = 0x010003A0
PEER = 0x00001317
MESSAGE = 0x00001346
PRIVATE = 0x00001347
CLIENT_REQUEST = 0x00001348
SERVER_REPLY = 0x00001349
RECEIPT = 0x0000134A
EVENTS = 0x0000134C
REPLY_BODY = 0x00001351
COMMAND = 0x00001352
BLOCK_CHANGE = 0x00001355
PRESENCE_CHANGE = 0x00001366
NETWORK_RECORDS = (0x00001315, 0x00001323, 0x00001329)

OPEN, SEND, BLOCK, UNBLOCK, HISTORY, ACKNOWLEDGE = 0, 2, 7, 8, 9, 10
TEXT, STARTED, JOINED = 0, 1, 138
DELIVERED, READ = 2, 3
ONLINE_BIT, BLOCKED_BIT = 1, 2
REJECTED_BY_PEER = 28
EPOCH = 1640995200000
NEWEST = 2**63 - 1
RECEIPT_CONTEXT = 0xFFFFFFFF

MAX_TEXT = 3999
MAX_MESSAGES = 300
MAX_INCOMING = 64
MAX_UNCLAIMED = 256
MAX_SAVED = 2000
MAX_FILE = 1024 * 1024
REPLY_SECONDS = 15
SAVE_SECONDS = 1
BLOCK_SECONDS = 2

DISCONNECTED = "The VPN disconnected"
UNAVAILABLE = "The conversation is no longer available"
NO_REPLY = "The server did not respond to the chat request"

log = logging.getLogger(__name__)


@dataclass
class Message:
    conversation: int
    id: int
    kind: int
    author: int
    text: str | None
    deleted: bool = False
    edited: bool = False
    live: bool = False

    @property
    def readable(self):
        return self.kind == TEXT and self.text is not None and not self.deleted


@dataclass
class Peer:
    rid: int
    name: str
    ip: str
    online: bool


@dataclass
class Marks:
    read: int | None = None
    delivered: int = 0
    seen: int = 0
    muted: bool = False


@dataclass(eq=False)
class Chat:
    id: int
    marks: Marks
    peer: Peer | None = None
    latest: int = 0
    messages: dict = field(default_factory=dict)
    generation: int = 0
    loaded: bool = False
    failed: bool = False
    estimated: bool = False
    load: asyncio.Task | None = None
    received: int = 0
    acknowledged: int = 0


def parsed(fields, tag, parse):
    results = []
    for value in fields.items.get(tag, ()):
        try:
            results.append(parse(Fields(value)))
        except (ProtocolError, ValueError) as error:
            log.debug("Malformed chat record %08x ignored: %s", tag, error)
    return results


def identifier(fields, tag):
    value = fields.integer(tag, 8)
    if value == 0:
        raise ProtocolError(f"Empty identifier in field {tag:08x}")
    return value


def parse_message(fields):
    deleted = bool(fields.integer(MESSAGE_FLAGS, default=0) & 1)
    content = None if deleted else fields.get(MESSAGE_TEXT)
    if content is not None:
        content = content.partition(b"\0")[0].decode("utf-8", "replace")[:MAX_TEXT]
    return Message(
        identifier(fields, CONVERSATION), identifier(fields, MESSAGE_ID), fields.integer(MESSAGE_KIND),
        fields.integer(RID, 8), content, deleted, fields.get(EDITED) is not None,
    )


def parse_private(fields):
    peer = fields.nested(PEER)
    return (
        identifier(fields, CONVERSATION), fields.integer(MESSAGE_ID, 8, default=0), identifier(peer, RID),
        peer.string(DEVICE, default=""), peer.ipv4(VIRTUAL_IP) if peer.get(VIRTUAL_IP) is not None else "",
        peer.integer(STATE) if peer.get(STATE) is not None else None,
    )


def parse_receipt(fields):
    return identifier(fields, CONVERSATION), identifier(fields, MESSAGE_ID), fields.integer(RECEIPT_STATE)


def parse_latest(fields):
    return fields.integer(CONVERSATION, 8, default=0), fields.integer(MESSAGE_ID, 8, default=0)


def parse_peer_state(fields):
    return identifier(fields, RID), fields.integer(STATE)


def parse_id(value):
    if isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= 20 and int(value) < 2**64:
        return int(value)
    return None


def discard(future):
    if not future.cancel() and not future.cancelled():
        future.exception()


def saved_marks(record):
    def mark(key, default):
        value = record.get(key)
        return value if type(value) is int and 0 <= value < 2**64 else default

    return Marks(mark("read", None), mark("delivered", 0), mark("seen", 0), record.get("muted") is True)


class Conversations:
    def __init__(self, control, directory=None):
        self.control = control
        self.path = directory / "chat.json" if directory is not None else None
        self.session = uuid4().hex
        self.revision = 1
        self.closed = False
        self.chats = {}
        self.blocked = set()
        self.unclaimed = deque(maxlen=MAX_UNCLAIMED)
        self.incoming = deque(maxlen=MAX_INCOMING)
        self.sequence = 0
        self.pending = {}
        self.confirming = set()
        self.tasks = ()
        self.changed = asyncio.Event()
        self.unsynced = asyncio.Event()
        self.unacknowledged = asyncio.Event()
        self.unsaved = asyncio.Event()
        self.marks = self._restore()
        self.written = self._payload()

    def _restore(self):
        if self.path is None:
            return {}
        try:
            payload = private_json(self.path, MAX_FILE)
        except (OSError, ValueError, RecursionError) as error:
            log.warning("Chat state was not loaded: %s", error)
            return {}
        records = payload.get("conversations") if isinstance(payload, dict) else None
        if not isinstance(records, dict):
            return {}
        return {
            conversation: saved_marks(record) for key, record in records.items()
            if (conversation := parse_id(key)) and isinstance(record, dict)
        }

    def _payload(self):
        records = {
            conversation: marks for conversation, marks in self.marks.items()
            if marks.read is not None or marks.delivered or marks.seen or marks.muted
        }
        if len(records) > MAX_SAVED:
            kept = sorted(
                records, key=lambda key: (key in self.chats, records[key].read or 0), reverse=True,
            )[:MAX_SAVED]
            records = {key: records[key] for key in kept}
        return {"conversations": {
            str(conversation): {
                "read": marks.read, "delivered": marks.delivered, "seen": marks.seen, "muted": marks.muted,
            }
            for conversation, marks in records.items()
        }}

    def _save(self):
        self.unsaved.clear()
        if self.path is None:
            return
        payload = self._payload()
        if payload != self.written:
            save_private_json(self.path, payload)
            self.written = payload

    def start(self):
        if self.closed or self.tasks:
            return
        self.tasks = tuple(
            asyncio.create_task(work) for work in (self._synchronize(), self._acknowledge(), self._persist())
        )

    def close(self):
        if self.closed:
            return
        self.closed = True
        for task in self.tasks:
            task.cancel()
        for _, _, future in (*self.pending.values(), *self.confirming):
            if not future.done():
                future.set_exception(ProtocolError(DISCONNECTED))
        self.changed.set()
        try:
            self._save()
        except OSError as error:
            log.warning("Chat state was not saved: %s", error)

    async def _synchronize(self):
        while True:
            await self.unsynced.wait()
            self.unsynced.clear()
            for chat in tuple(self.chats.values()):
                read = chat.marks.read
                current = read is not None and 0 < chat.latest <= read
                if chat.loaded or chat.failed or current or self.chats.get(chat.id) is not chat:
                    continue
                try:
                    await self._loaded(chat)
                except ProtocolError as error:
                    chat.failed = True
                    log.debug("Chat history was not loaded: %s", error)

    async def _acknowledge(self):
        while True:
            await self.unacknowledged.wait()
            self.unacknowledged.clear()
            for chat in tuple(self.chats.values()):
                if chat.peer is None or chat.peer.rid in self.blocked:
                    continue
                if chat.received <= max(chat.acknowledged, chat.marks.read or 0):
                    continue
                chat.acknowledged = chat.received
                try:
                    await self._send_receipt(chat, chat.received, DELIVERED)
                except ProtocolError as error:
                    log.debug("Chat receipt was not sent: %s", error)

    async def _persist(self):
        while True:
            await self.unsaved.wait()
            await asyncio.sleep(SAVE_SECONDS)
            try:
                self._save()
            except OSError as error:
                log.warning("Chat state was not saved: %s", error)

    def _networks(self):
        return {
            network.conversation: network for network in self.control.roster.networks.values()
            if network.conversation and network.role
        }

    def _notify(self):
        self.revision += 1
        self.changed.set()
        self.changed = asyncio.Event()

    def touch(self):
        if self.closed:
            return
        self._match_networks({})
        self._notify()

    def _match_networks(self, latest):
        networks = self._networks()
        for conversation, chat in tuple(self.chats.items()):
            if chat.peer is None and conversation not in networks:
                del self.chats[conversation]
        for conversation in networks:
            chat = self.chats.get(conversation)
            if chat is None:
                self._create(conversation, None, latest.get(conversation, 0))
            else:
                chat.latest = max(chat.latest, latest.get(conversation, 0))

    def _create(self, conversation, peer, latest):
        marks = self.marks.setdefault(conversation, Marks())
        if marks.read is None and (peer is not None or latest):
            marks.read = 0 if peer is not None else latest
            self.unsaved.set()
        chat = self.chats[conversation] = Chat(conversation, marks, peer, latest)
        self.unsynced.set()
        waiting = [entry for entry in self.unclaimed if entry.conversation == conversation]
        if waiting:
            self.unclaimed = deque(
                (entry for entry in self.unclaimed if entry.conversation != conversation), MAX_UNCLAIMED,
            )
            for entry in waiting:
                self._receive(chat, entry)
        return chat

    def _set_blocked(self, rid, blocked):
        if blocked:
            self.blocked.add(rid)
        else:
            self.blocked.discard(rid)

    def _update_private(self, conversation, latest, rid, name, ip, state):
        if rid == self.control.identity.rid:
            return
        if state is not None:
            self._set_blocked(rid, bool(state & BLOCKED_BIT))
        chat = self.chats.get(conversation)
        if chat is None:
            self._create(conversation, Peer(rid, name, ip, bool((state or 0) & ONLINE_BIT)), latest)
        elif chat.peer is not None:
            previous = chat.peer
            online = previous.online if state is None else bool(state & ONLINE_BIT)
            chat.peer = Peer(rid, name or previous.name, ip or previous.ip, online)
            chat.latest = max(chat.latest, latest)

    def update_roster(self, fields, snapshot=False):
        if self.closed:
            return
        latest = {}
        for tag in NETWORK_RECORDS:
            for conversation, newest in parsed(fields, tag, parse_latest):
                latest[conversation] = max(newest, latest.get(conversation, 0))
        if snapshot:
            for chat in self.chats.values():
                chat.generation += 1
                chat.loaded = chat.failed = False
        self._match_networks(latest)
        for record in parsed(fields, PRIVATE, parse_private):
            self._update_private(*record)
        for rid, state in parsed(fields, BLOCK_CHANGE, parse_peer_state):
            self._set_blocked(rid, bool(state & BLOCKED_BIT))
            for target, blocked, future in self.confirming:
                if target == rid and blocked == (rid in self.blocked) and not future.done():
                    future.set_result(None)
        presence = dict(parsed(fields, PRESENCE_CHANGE, parse_peer_state))
        for chat in self.chats.values():
            if chat.peer is not None and chat.peer.rid in presence:
                chat.peer.online = bool(presence[chat.peer.rid] & ONLINE_BIT)
        self.unsynced.set()
        self._notify()

    def on_events(self, fields):
        if self.closed:
            return
        batches = parsed(fields, EVENTS, lambda batch: (
            parsed(batch, PRIVATE, parse_private), parsed(batch, MESSAGE, parse_message),
            parsed(batch, RECEIPT, parse_receipt),
        ))
        changed = False
        for privates, messages, receipts in batches:
            changed = changed or bool(privates or messages or receipts)
            for record in privates:
                self._update_private(*record)
            for entry in messages:
                chat = self.chats.get(entry.conversation)
                if chat is None:
                    self.unclaimed.append(entry)
                else:
                    self._receive(chat, entry)
            for conversation, through, state in receipts:
                self._update_receipt(conversation, through, state)
        if changed:
            self._notify()

    def _update_receipt(self, conversation, through, state):
        chat = self.chats.get(conversation)
        if chat is None or chat.peer is None or state not in (DELIVERED, READ):
            return
        marks = chat.marks
        previous = marks.delivered, marks.seen
        marks.delivered = max(marks.delivered, through)
        if state == READ:
            marks.seen = max(marks.seen, through)
        if previous != (marks.delivered, marks.seen):
            self.unsaved.set()

    def _incoming(self, entry):
        return entry.readable and entry.author != self.control.identity.rid

    def _store(self, chat, entry):
        chat.latest = max(chat.latest, entry.id)
        previous = chat.messages.get(entry.id)
        if previous is not None:
            entry.live = entry.live or previous.live
            if previous.deleted or (previous.edited and not entry.edited and not entry.deleted):
                previous.live = entry.live
                return
        chat.messages[entry.id] = entry
        if len(chat.messages) > MAX_MESSAGES:
            del chat.messages[min(chat.messages)]
        if chat.peer is not None and self._incoming(entry) and entry.id > (chat.marks.read or 0):
            chat.received = max(chat.received, entry.id)
            self.unacknowledged.set()

    def _receive(self, chat, entry):
        marks = chat.marks
        previous = chat.messages.get(entry.id)
        fresh = not entry.edited and self._incoming(entry) and (previous is None or not previous.live)
        if marks.read is None or (chat.estimated and fresh and entry.id <= marks.read):
            marks.read = entry.id - 1
            self.unsaved.set()
        entry.live = True
        self._store(chat, entry)
        if not fresh or chat.messages.get(entry.id) is not entry or not self._announceable(chat, entry):
            return
        network = self._networks().get(chat.id) if chat.peer is None else None
        self.sequence += 1
        self.incoming.append((chat.id, entry.id, {
            "sequence": self.sequence, "conversation": str(chat.id), "author": self._name(chat, entry.author),
            "network": network.name if network is not None else None, "text": entry.text, "occurred_at": monotonic(),
        }))

    def _announceable(self, chat, entry):
        return (
            self._incoming(entry) and entry.id > (chat.marks.read or 0) and not chat.marks.muted
            and entry.author not in self.blocked
        )

    def _announcements(self):
        return [
            event for conversation, identity, event in self.incoming
            if (chat := self.chats.get(conversation)) is not None
            and (entry := chat.messages.get(identity)) is not None and self._announceable(chat, entry)
        ]

    def on_reply(self, fields):
        if self.closed:
            return
        for reply in parsed(fields, SERVER_REPLY, lambda reply: (reply.integer(REQUEST, 8), reply)):
            self._answer(*reply)

    def _answer(self, request_id, reply):
        subtype, accept, future = self.pending.get(request_id, (None, None, None))
        if future is None or future.done():
            return
        try:
            error = reply.integer(ERROR, default=0)
            if error == REJECTED_BY_PEER:
                raise ProtocolError("This user does not accept your messages")
            if error:
                raise ProtocolError(f"The server rejected the chat request ({error})")
            body = reply.nested(REPLY_BODY)
            if body.integer(SUBTYPE) != subtype:
                raise ProtocolError("The server responded to a different chat request")
            future.set_result(accept(body))
        except ProtocolError as error:
            future.set_exception(error)

    async def _transmit(self, request_id, context, subtype, *fields):
        command = number(SUBTYPE, subtype) + b"".join(fields)
        payload = number(REQUEST, request_id, 8) + number(CONTEXT, context) + tlv(COMMAND, command)
        try:
            await self.control.channel.send(message(48, tlv(CLIENT_REQUEST, payload)))
        except OSError as error:
            raise ProtocolError(DISCONNECTED) from error

    async def _request(self, accept, subtype, *fields):
        if self.closed:
            raise ProtocolError(DISCONNECTED)
        request_id, context = self.control.next_request()
        future = asyncio.get_running_loop().create_future()
        self.pending[request_id] = subtype, accept, future
        sending = asyncio.create_task(self._transmit(request_id, context, subtype, *fields))
        try:
            async with asyncio.timeout(REPLY_SECONDS):
                await asyncio.wait((sending, future), return_when=asyncio.FIRST_COMPLETED)
                if not future.done():
                    sending.result()
                return await future
        except TimeoutError as error:
            raise ProtocolError(NO_REPLY) from error
        finally:
            del self.pending[request_id]
            discard(future)
            sending.cancel()
            sending.add_done_callback(lambda task: task.cancelled() or task.exception())

    async def _send_receipt(self, chat, through, state):
        request_id, _ = self.control.next_request()
        await self._transmit(
            request_id, RECEIPT_CONTEXT, ACKNOWLEDGE, number(CONVERSATION, chat.id, 8),
            number(MESSAGE_ID, through, 8), number(RECEIPT_STATE, state),
        )

    async def _loaded(self, chat):
        while not chat.loaded:
            if self.closed:
                raise ProtocolError(DISCONNECTED)
            if chat.load is None:
                chat.load = asyncio.create_task(self._load(chat))
                chat.load.add_done_callback(lambda task: task.cancelled() or task.exception())
            await asyncio.shield(chat.load)

    async def _load(self, chat):
        def accept(body):
            entries = [entry for entry in parsed(body, MESSAGE, parse_message) if entry.conversation == chat.id]
            for entry in entries:
                self._store(chat, entry)
            return [entry.id for entry in entries]

        try:
            generation = chat.generation
            anchor, include, count = chat.latest or NEWEST, 1, 0
            while count < MAX_MESSAGES:
                page = await self._request(
                    accept, HISTORY, number(CONVERSATION, chat.id, 8), number(MESSAGE_ID, anchor, 8),
                    number(DIRECTION, 0), number(INCLUDE_ANCHOR, include),
                )
                older = {identity for identity in page if identity < anchor + include}
                if not older:
                    break
                count += len(older)
                anchor, include = min(older), 0
            else:
                for identity in [identity for identity in chat.messages if identity < anchor]:
                    del chat.messages[identity]
            if chat.marks.read is None:
                chat.marks.read = max((entry.id for entry in chat.messages.values() if not entry.live), default=0)
                chat.estimated = True
                self.unsaved.set()
            chat.loaded = generation == chat.generation
            chat.failed = False
            if not self.closed:
                self._notify()
        finally:
            chat.load = None

    def _chat(self, conversation):
        if self.closed:
            raise ProtocolError(DISCONNECTED)
        chat = self.chats.get(conversation)
        if chat is None or (chat.peer is None and conversation not in self._networks()):
            raise ValueError(UNAVAILABLE)
        return chat

    def resolve(self, value):
        return self._chat(parse_id(value)).id

    def _name(self, chat, rid):
        if rid == self.control.identity.rid:
            return self.control.identity.name
        peer = self.control.roster.peers.get(rid)
        if peer is None and chat.peer is not None and chat.peer.rid == rid:
            peer = chat.peer
        return peer.name if peer is not None and peer.name else "Unknown"

    def _unread(self, chat):
        read = chat.marks.read
        if read is None:
            return []
        return [entry.id for entry in chat.messages.values() if entry.id > read and self._incoming(entry)]

    def _members(self, network):
        identity, peers = self.control.identity, self.control.roster.peers
        others = [
            {"name": peers[rid].name, "address": peers[rid].ip, "online": peers[rid].online, "admin": role == 2}
            for rid, role in network.peers.items() if role and rid in peers and rid != identity.rid
        ]
        return [{"name": identity.name, "address": identity.ip, "online": True, "admin": network.role == 2}, *others]

    def _summary(self, chat, networks):
        summary = {"id": str(chat.id), "unread": len(self._unread(chat))}
        if chat.peer is None:
            network = networks[chat.id]
            return {**summary, "kind": "group", "name": network.name, "members": len(self._members(network))}
        peer = self.control.roster.peers.get(chat.peer.rid, chat.peer)
        return {
            **summary, "kind": "private", "name": self._name(chat, chat.peer.rid),
            "online": peer.online, "address": peer.ip,
        }

    def _entry(self, chat, entry):
        rid = self.control.identity.rid
        record = {
            "id": str(entry.id), "author": self._name(chat, entry.author), "time": ((entry.id >> 22) + EPOCH) / 1000,
            "kind": {TEXT: "message", STARTED: "started", JOINED: "joined"}[entry.kind],
        }
        if entry.kind == TEXT:
            record.update(text=entry.text, outgoing=entry.author == rid, edited=entry.edited)
            if chat.peer is not None and entry.author == rid:
                marks = chat.marks
                record["state"] = (
                    "read" if entry.id <= marks.seen else "delivered" if entry.id <= marks.delivered else "sent"
                )
        return record

    async def watch(self, session, revision, timeout):
        if not self.closed and session == self.session and revision == self.revision and timeout > 0:
            try:
                async with asyncio.timeout(timeout):
                    await self.changed.wait()
            except TimeoutError:
                pass
        if self.closed:
            raise ProtocolError(DISCONNECTED)
        networks = self._networks()
        chats = sorted(
            (chat for chat in self.chats.values() if chat.peer is not None or chat.id in networks),
            key=lambda chat: (chat.peer is None, chat.latest), reverse=True,
        )
        return {
            "session": self.session, "revision": self.revision,
            "conversations": [self._summary(chat, networks) for chat in chats], "incoming": self._announcements(),
        }

    async def open(self, ip):
        roster = self.control.roster
        matches = {
            rid for network in roster.networks.values() if network.role for rid, role in network.peers.items()
            if role and rid in roster.peers and roster.peers[rid].ip == ip
        }
        if len(matches) != 1:
            raise ValueError("No member with that VPN address was found in the network")
        rid = matches.pop()
        if self.closed:
            raise ProtocolError(DISCONNECTED)
        for chat in self.chats.values():
            if chat.peer is not None and chat.peer.rid == rid:
                return {"id": str(chat.id)}
        member = roster.peers[rid]

        def accept(body):
            conversation = identifier(body, CONVERSATION)
            chat = self.chats.get(conversation)
            if chat is None:
                chat = self._create(conversation, Peer(rid, member.name, member.ip, member.online), 0)
            for entry in parsed(body, MESSAGE, parse_message):
                if entry.conversation == conversation:
                    self._store(chat, entry)
            self._notify()
            return {"id": str(conversation)}

        return await self._request(accept, OPEN, number(RID, rid, 8))

    async def history(self, conversation):
        await self._loaded(self._chat(conversation))
        chat = self._chat(conversation)
        networks = self._networks()
        blocked = None if chat.peer is None else chat.peer.rid in self.blocked
        entries = [
            self._entry(chat, entry) for _, entry in sorted(chat.messages.items())
            if entry.readable or (entry.kind in (STARTED, JOINED) and not entry.deleted)
        ]
        through = max(self._unread(chat), default=None)
        return {
            "conversation": self._summary(chat, networks), "entries": entries,
            "members": self._members(networks[chat.id]) if chat.peer is None else [],
            "notifications": not chat.marks.muted, "blocked": blocked, "can_send": not blocked,
            "unread_through": str(through) if through is not None else None,
        }

    async def send(self, conversation, text):
        chat = self._chat(conversation)
        try:
            valid = isinstance(text, str) and text.strip() and "\0" not in text
            valid = valid and len(text.encode("utf-16-le")) // 2 <= MAX_TEXT
        except UnicodeEncodeError:
            valid = False
        if not valid:
            raise ValueError(f"Enter a message between 1 and {MAX_TEXT} characters")
        if chat.peer is not None and chat.peer.rid in self.blocked:
            raise ValueError("Unblock this user to send messages")

        def accept(body):
            identity = identifier(body, MESSAGE_ID)
            if identity not in chat.messages:
                self._store(chat, Message(chat.id, identity, TEXT, self.control.identity.rid, text, live=True))
                self._notify()
            return {"id": str(identity)}

        return await self._request(
            accept, SEND, number(CONVERSATION, chat.id, 8), number(LOCAL_NUMBER, secrets.randbelow(2**31 - 1) + 1),
            number(MESSAGE_ID, 0, 8), tlv(MESSAGE_TEXT, text.encode() + b"\0"),
        )

    async def mark_read(self, conversation, through):
        chat = self._chat(conversation)
        limit = parse_id(through)
        if limit is None:
            raise ValueError("Invalid message ID")
        newest = max((identity for identity in self._unread(chat) if identity <= limit), default=None)
        if newest is None:
            return
        await self._send_receipt(chat, newest, READ)
        if newest > chat.marks.read:
            chat.marks.read = newest
            chat.estimated = False
            self.unsaved.set()
            if not self.closed:
                self._notify()

    def set_notifications(self, conversation, enabled):
        chat = self._chat(conversation)
        if chat.marks.muted == (not enabled):
            return
        chat.marks.muted = not enabled
        self.unsaved.set()
        self._notify()

    async def set_blocked(self, conversation, blocked):
        chat = self._chat(conversation)
        if chat.peer is None:
            raise ValueError("Only private conversations can be blocked")
        rid = chat.peer.rid

        def accept(_):
            self._set_blocked(rid, blocked)
            self.unacknowledged.set()
            self._notify()

        changes = (rid in self.blocked) != blocked
        confirmed = asyncio.get_running_loop().create_future()
        confirmation = rid, blocked, confirmed
        self.confirming.add(confirmation)
        try:
            await self._request(accept, BLOCK if blocked else UNBLOCK, number(RID, rid, 8))
            if changes:
                await self._confirmed(confirmed)
        finally:
            self.confirming.discard(confirmation)
            discard(confirmed)

    async def _confirmed(self, future):
        try:
            async with asyncio.timeout(BLOCK_SECONDS):
                await future
        except TimeoutError:
            log.debug("The server did not confirm the block change")
