from collections.abc import Callable
from datetime import UTC, datetime
from queue import SimpleQueue
from threading import Event, Thread
from typing import Any

from gi.repository import GLib

from .chat import (
    ActionFinished, ChatMember, ChatMessage, Conversation, ConversationHistory, ConversationKind, ConversationRef,
    ConversationsChanged, HistoryChanged, MessageState, SystemEvent, SystemEventKind, Unsubscribe,
)
from .cli import call_service

WATCH_SECONDS = 20
RETRY_SECONDS = 2


def conversation_from(record: dict[str, Any]) -> Conversation:
    return Conversation(
        ConversationRef(ConversationKind(record["kind"]), record["id"]), record["name"], record["unread"],
        record.get("address", ""), record.get("online", False), record.get("members", 0),
    )


def entry_from(record: dict[str, Any]) -> ChatMessage | SystemEvent:
    timestamp = datetime.fromtimestamp(record["time"], UTC)
    if record["kind"] == "started":
        return SystemEvent(record["id"], SystemEventKind.CONVERSATION_STARTED, record["author"], timestamp)
    if record["kind"] == "joined":
        return SystemEvent(record["id"], SystemEventKind.MEMBER_JOINED, record["author"], timestamp)
    state = record.get("state")
    return ChatMessage(
        record["id"], record["author"], record["text"], timestamp,
        record["outgoing"], MessageState(state) if state else None,
    )


def history_from(record: dict[str, Any]) -> ConversationHistory:
    return ConversationHistory(
        conversation_from(record["conversation"]), tuple(entry_from(entry) for entry in record["entries"]),
        tuple(ChatMember(item["name"], item["address"], item["online"], item["admin"]) for item in record["members"]),
        record["notifications"], record["blocked"], record["can_send"], record["unread_through"],
    )


class ServiceChat:
    def __init__(self, directory, received: Callable[[dict[str, Any]], None], unread: Callable[[int], None]):
        self._directory = directory
        self._received = received
        self._unread = unread
        self._conversations: tuple[Conversation, ...] | None = None
        self._session: str | None = None
        self._last_incoming = 0
        self._directory_watchers: dict[object, ConversationsChanged] = {}
        self._history_watchers: dict[object, tuple[ConversationRef, HistoryChanged]] = {}
        self._jobs: SimpleQueue = SimpleQueue()
        self._stopped = Event()
        Thread(target=self._watch, daemon=True).start()
        Thread(target=self._work, daemon=True).start()

    def close(self) -> None:
        self._stopped.set()
        self._jobs.put(None)

    def _call(self, request: dict[str, Any]) -> dict[str, Any] | None:
        reply = call_service(self._directory, request, WATCH_SECONDS + 20)
        if not reply["ok"]:
            raise ValueError(reply["error"])
        return reply["result"]

    def _deliver(self, action: Callable[..., None], *values: Any) -> None:
        def invoke() -> bool:
            if not self._stopped.is_set():
                action(*values)
            return GLib.SOURCE_REMOVE

        GLib.idle_add(invoke)

    def _watch(self) -> None:
        session, revision = None, 0
        while not self._stopped.is_set():
            try:
                update = self._call(
                    {"command": "chat-watch", "session": session, "revision": revision, "wait": WATCH_SECONDS}
                )
                conversations = tuple(conversation_from(item) for item in update["conversations"])
                changed = (session, revision) != (update["session"], update["revision"])
                session, revision = update["session"], update["revision"]
            except (OSError, ValueError, KeyError, TypeError):
                session, revision = None, 0
                self._deliver(self._update, None, None, ())
                self._stopped.wait(RETRY_SECONDS)
                continue
            if changed:
                self._deliver(self._update, conversations, session, tuple(update["incoming"]))
                self._stopped.wait(0.15)

    def _update(self, conversations, session, incoming) -> None:
        self._conversations = conversations
        self._unread(sum(item.unread for item in conversations or ()))
        if session is not None:
            if session != self._session:
                self._session = session
                self._last_incoming = 0
            for event in incoming:
                if event["sequence"] > self._last_incoming:
                    self._last_incoming = event["sequence"]
                    self._received(event)
        for changed in tuple(self._directory_watchers.values()):
            changed(conversations)
        for token in tuple(self._history_watchers):
            self._refresh(token)

    def _work(self) -> None:
        while (job := self._jobs.get()) is not None:
            request, finished = job
            try:
                result, error = self._call(request), None
            except (OSError, ValueError, KeyError, TypeError) as problem:
                result, error = None, str(problem)
            self._deliver(finished, result, error)

    def _request(self, finished: Callable[[Any, str | None], None], command: str, **values: Any) -> None:
        self._jobs.put(({"command": command, **values}, finished))

    def _refresh(self, token: object) -> None:
        watcher = self._history_watchers.get(token)
        if watcher is None:
            return

        def loaded(result: dict[str, Any] | None, _error: str | None) -> None:
            if token not in self._history_watchers:
                return
            try:
                history = history_from(result) if result is not None else None
            except (KeyError, TypeError, ValueError):
                history = None
            watcher[1](history)

        self._request(loaded, "chat-history", id=watcher[0].id)

    def watch_conversations(self, changed: ConversationsChanged) -> Unsubscribe:
        token = object()
        self._directory_watchers[token] = changed
        changed(self._conversations)
        return lambda: self._directory_watchers.pop(token, None)

    def watch_conversation(self, ref: ConversationRef, changed: HistoryChanged) -> Unsubscribe:
        token = object()
        self._history_watchers[token] = (ref, changed)
        self._refresh(token)
        return lambda: self._history_watchers.pop(token, None)

    def group(self, name: str) -> ConversationRef | None:
        matches = [
            item.ref for item in self._conversations or () if item.ref.kind == ConversationKind.GROUP and item.name == name
        ]
        return matches[0] if len(matches) == 1 else None

    def open_private(self, address: str, finished: Callable[[ConversationRef | None, str | None], None]) -> None:
        def opened(result: dict[str, Any] | None, error: str | None) -> None:
            finished(ConversationRef(ConversationKind.PRIVATE, result["id"]) if result else None, error)

        self._request(opened, "chat-open", ip=address)

    def _act(self, finished: ActionFinished, command: str, ref: ConversationRef, **values: Any) -> None:
        self._request(lambda _result, error: finished(error is None), command, id=ref.id, **values)

    def send(self, ref: ConversationRef, text: str, finished: ActionFinished) -> None:
        self._act(finished, "chat-send", ref, text=text)

    def mark_read(self, ref: ConversationRef, through: str, finished: ActionFinished) -> None:
        self._act(finished, "chat-read", ref, through=through)

    def set_notifications(self, ref: ConversationRef, enabled: bool, finished: ActionFinished) -> None:
        self._act(finished, "chat-notifications", ref, enabled=enabled)

    def set_blocked(self, ref: ConversationRef, blocked: bool, finished: ActionFinished) -> None:
        self._act(finished, "chat-block", ref, blocked=blocked)
