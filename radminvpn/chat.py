from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Protocol


class ConversationKind(Enum):
    GROUP = "group"
    PRIVATE = "private"


@dataclass(frozen=True)
class ConversationRef:
    kind: ConversationKind
    id: str


@dataclass(frozen=True)
class Conversation:
    ref: ConversationRef
    name: str
    unread: int = 0
    address: str = ""
    online: bool = False
    member_count: int = 0


@dataclass(frozen=True)
class ChatMember:
    name: str
    address: str
    online: bool
    administrator: bool = False


class MessageState(Enum):
    SENT = "sent"
    DELIVERED = "delivered"
    READ = "read"


@dataclass(frozen=True)
class ChatMessage:
    id: str
    author: str
    text: str
    timestamp: datetime | None = None
    outgoing: bool = False
    state: MessageState | None = None


class SystemEventKind(Enum):
    CONVERSATION_STARTED = "conversation_started"
    MEMBER_JOINED = "member_joined"


@dataclass(frozen=True)
class SystemEvent:
    id: str
    kind: SystemEventKind
    name: str = ""
    timestamp: datetime | None = None


TimelineEntry = ChatMessage | SystemEvent


@dataclass(frozen=True)
class ConversationHistory:
    conversation: Conversation
    entries: tuple[TimelineEntry, ...] = ()
    members: tuple[ChatMember, ...] = ()
    notifications_enabled: bool | None = None
    blocked: bool | None = None
    can_send: bool = True
    unread_through: str | None = None


Unsubscribe = Callable[[], None]
ConversationsChanged = Callable[[tuple[Conversation, ...] | None], None]
HistoryChanged = Callable[[ConversationHistory | None], None]
ActionFinished = Callable[[bool], None]


class ChatBackend(Protocol):
    def watch_conversations(self, changed: ConversationsChanged) -> Unsubscribe: ...

    def watch_conversation(self, ref: ConversationRef, changed: HistoryChanged) -> Unsubscribe: ...

    def send(self, ref: ConversationRef, text: str, finished: ActionFinished) -> None: ...

    def mark_read(self, ref: ConversationRef, through: str, finished: ActionFinished) -> None: ...

    def set_notifications(self, ref: ConversationRef, enabled: bool, finished: ActionFinished) -> None: ...

    def set_blocked(self, ref: ConversationRef, blocked: bool, finished: ActionFinished) -> None: ...
