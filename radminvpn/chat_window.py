from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk, Pango

from .chat import (
    ActionFinished,
    ChatBackend,
    ChatMember,
    Conversation,
    ConversationHistory,
    ConversationKind,
    ConversationRef,
    MessageState,
    SystemEvent,
    SystemEventKind,
    TimelineEntry,
    Unsubscribe,
)
from .ui import TextBindings, label, symbol, titlebar, vertical_box


class ConversationRow(Gtk.ListBoxRow):
    def __init__(self, ref: ConversationRef):
        super().__init__(css_classes=["chat-conversation"])
        self.ref = ref
        self.position = 0
        line = Gtk.Box(spacing=6)
        self.name = label(ellipsize=True)
        self.name.set_hexpand(True)
        self.unread = label(style="chat-unread")
        self.unread.set_valign(Gtk.Align.CENTER)
        self.unread.set_xalign(0.5)
        line.append(self.name)
        line.append(self.unread)
        self.set_child(line)

    def update(self, conversation: Conversation, position: int, translate: Callable[[str], str]) -> None:
        self.name.set_text(conversation.name)
        self.unread.set_text(str(conversation.unread))
        self.unread.set_visible(conversation.unread > 0)
        description = conversation.name
        if conversation.unread > 0:
            unread = translate("Unread messages: {count}").format(count=conversation.unread)
            description = f"{description}\n{unread}"
        self.update_property([Gtk.AccessibleProperty.LABEL], [description])
        self.set_tooltip_text(description)
        if self.position != position:
            self.position = position
            self.changed()


class ChatWindow(Gtk.Window):
    def __init__(self, application: Gtk.Application, backend: ChatBackend, translate: Callable[[str], str]):
        super().__init__(
            application=application, default_width=860, default_height=540, css_classes=["vpn-dialog", "chat-window"]
        )
        self._backend = backend
        self._translate = translate
        self._texts = TextBindings(translate)
        self._directory: dict[ConversationRef, Conversation] = {}
        self._directory_status = "Loading conversations…"
        self._rows: dict[ConversationRef, ConversationRow] = {}
        self._selected: ConversationRef | None = None
        self._selection = 0
        self._syncing_rows = False
        self._history: ConversationHistory | None = None
        self._history_failed = False
        self._unwatch_directory: Unsubscribe | None = None
        self._unwatch_history: Unsubscribe | None = None
        self._read_requested: str | None = None
        self._timeline_rows: dict[str, tuple[TimelineEntry, Gtk.Widget]] = {}
        self._scroll_to_latest = False
        self._members: tuple[ChatMember, ...] = ()
        self._drafts: dict[ConversationRef, str] = {}
        self._sending: set[ConversationRef] = set()
        self._saving_preferences: set[ConversationRef] = set()
        self._errors: dict[ConversationRef, str] = {}
        self._closed = False

        self._style = Gtk.CssProvider()
        self._style.load_from_path(str(Path(__file__).with_name("chat.css")))
        Gtk.StyleContext.add_provider_for_display(
            self.get_display(), self._style, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )

        self._texts.bind(self.set_title, "Chat")
        self.set_titlebar(titlebar(self, self._texts.label("Chat", "dialog-title"), self._texts))
        panes = Gtk.Box()
        panes.append(self._build_conversations())
        panes.append(self._build_conversation())
        self._details_revealer = self._build_details()
        panes.append(self._details_revealer)
        self.set_child(panes)
        self.connect("notify::is-active", self._mark_read)
        self.connect("map", self._mark_read)
        self._window_removed = application.connect("window-removed", self._on_window_removed)
        self._update_conversation()
        unwatch = backend.watch_conversations(self._directory_changed)
        if self._closed:
            unwatch()
        else:
            self._unwatch_directory = unwatch

    def _build_conversations(self) -> Gtk.ScrolledWindow:
        sidebar = vertical_box(css="chat-sidebar", spacing=8)
        scroller = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, width_request=174, child=sidebar)
        self._directory_label = label(style="chat-muted")
        self._directory_label.set_wrap(True)
        sidebar.append(self._directory_label)
        self._sections: dict[ConversationKind, Gtk.Expander] = {}
        self._lists: dict[ConversationKind, Gtk.ListBox] = {}
        for kind, name in ((ConversationKind.GROUP, "Group chats"), (ConversationKind.PRIVATE, "Private chats")):
            rows = Gtk.ListBox(css_classes=["chat-conversations"])
            rows.set_sort_func(lambda left, right: left.position - right.position)
            rows.connect("row-selected", self._select_row)
            section = Gtk.Expander(expanded=True, child=rows, css_classes=["chat-section"])
            self._texts.bind(section.set_label, name)
            self._sections[kind] = section
            self._lists[kind] = rows
            sidebar.append(section)
        return scroller

    def _build_conversation(self) -> Gtk.Box:
        center = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
        header = Gtk.Box(spacing=8, css_classes=["chat-heading"])
        headings = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
        self._heading = label(style="chat-title", ellipsize=True)
        subtitle_row = Gtk.Box(spacing=4)
        self._presence = label("●", "chat-presence")
        self._subtitle = label(style="chat-muted", ellipsize=True)
        headings.append(self._heading)
        subtitle_row.append(self._presence)
        subtitle_row.append(self._subtitle)
        headings.append(subtitle_row)
        header.append(headings)
        self._details_toggle = Gtk.ToggleButton(
            icon_name="sidebar-show-right-symbolic", active=True, valign=Gtk.Align.CENTER, css_classes=["chat-tool"]
        )
        self._bind_control_name(self._details_toggle, "Conversation information")
        self._details_toggle.connect("toggled", lambda _button: self._update_details_visibility())
        header.append(self._details_toggle)
        center.append(header)

        self._stack = Gtk.Stack(vexpand=True)
        notice = vertical_box(css="chat-notice", spacing=8)
        notice.set_valign(Gtk.Align.CENTER)
        self._status = label(style="chat-muted")
        self._status.set_xalign(0.5)
        self._status.set_wrap(True)
        notice.append(self._status)
        self._retry = Gtk.Button(css_classes=["dialog-action"], halign=Gtk.Align.CENTER)
        self._texts.bind(self._retry.set_label, "Retry")
        self._retry.connect("clicked", self._retry_history)
        notice.append(self._retry)
        self._stack.add_named(notice, "status")
        self._timeline = vertical_box(css="chat-timeline", spacing=8)
        scroller = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, child=self._timeline)
        self._timeline_adjustment = scroller.get_vadjustment()
        self._timeline_adjustment.connect("changed", self._scroll_after_layout)
        self._timeline_adjustment.connect("value-changed", self._cancel_pending_scroll)
        self._stack.add_named(scroller, "messages")
        center.append(self._stack)

        self._composer = vertical_box(css="chat-composer", spacing=4)
        self._action_error = label(style="chat-muted")
        self._action_error.set_wrap(True)
        self._composer.append(self._action_error)
        compose = Gtk.Box(spacing=6)
        self._entry = Gtk.Entry(hexpand=True, width_chars=12)
        self._texts.bind(self._entry.set_placeholder_text, "Write a message")
        self._bind_control_name(self._entry, "Message")
        self._entry.connect("changed", self._draft_changed)
        self._entry.connect("activate", self._send)
        compose.append(self._entry)
        chooser = Gtk.EmojiChooser()
        chooser.connect("emoji-picked", self._insert_emoji)
        self._emoji = Gtk.MenuButton(icon_name="face-smile-symbolic", popover=chooser, css_classes=["chat-tool"])
        self._bind_control_name(self._emoji, "Insert emoji")
        compose.append(self._emoji)
        self._send_button = Gtk.Button(css_classes=["dialog-action"])
        self._texts.bind(self._send_button.set_label, "Send")
        self._send_button.connect("clicked", self._send)
        compose.append(self._send_button)
        self._composer.append(compose)
        center.append(self._composer)
        return center

    def _build_details(self) -> Gtk.Revealer:
        details = vertical_box(css="chat-details", spacing=10)
        info = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, width_request=207, child=details)
        revealer = Gtk.Revealer(transition_type=Gtk.RevealerTransitionType.SLIDE_LEFT, child=info, hexpand=False)
        details.append(self._texts.label("Conversation information", "chat-title", ellipsize=True))
        self._detail_summary = label(style="chat-muted", ellipsize=True)
        self._detail_summary.set_selectable(True)
        details.append(self._detail_summary)

        self._notification_row = Gtk.Box(spacing=6)
        caption = self._texts.label("Notifications", ellipsize=True)
        caption.set_hexpand(True)
        self._notification_row.append(caption)
        self._notifications = Gtk.Switch(valign=Gtk.Align.CENTER)
        self._bind_control_name(self._notifications, "Notifications")
        self._notification_handler = self._notifications.connect("state-set", self._set_notifications)
        self._notification_row.append(self._notifications)
        details.append(self._notification_row)

        self._block = Gtk.Button(css_classes=["dialog-action"], halign=Gtk.Align.START)
        self._block.connect("clicked", self._toggle_block)
        details.append(self._block)
        self._member_list = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=7)
        details.append(self._member_list)
        return revealer

    def _bind_control_name(self, control: Gtk.Widget, message: str) -> None:
        def set_name(text: str) -> None:
            control.update_property([Gtk.AccessibleProperty.LABEL], [text])
            control.set_tooltip_text(text)

        self._texts.bind(set_name, message)

    def _directory_changed(self, conversations: tuple[Conversation, ...] | None) -> None:
        if self._closed:
            return
        self._directory_status = "Could not load conversations." if conversations is None else ""
        if conversations is not None:
            self._syncing_rows = True
            self._directory = {conversation.ref: conversation for conversation in conversations}
            for ref in self._rows.keys() - self._directory.keys():
                self._lists[ref.kind].remove(self._rows.pop(ref))
            for position, (ref, conversation) in enumerate(self._directory.items()):
                row = self._rows.get(ref)
                if row is None:
                    row = ConversationRow(ref)
                    self._rows[ref] = row
                    self._lists[ref.kind].append(row)
                row.update(conversation, position, self._translate)
            self._update_row_selection()
        self._update_conversation()

    def _update_row_selection(self) -> None:
        self._syncing_rows = True
        row = self._rows.get(self._selected)
        for kind, rows in self._lists.items():
            rows.select_row(row if row is not None and row.ref.kind == kind else None)
        self._syncing_rows = False

    def _select_row(self, _list: Gtk.ListBox, row: ConversationRow | None) -> None:
        if row is not None and not self._syncing_rows:
            self.open_conversation(row.ref)

    def open_conversation(self, ref: ConversationRef) -> None:
        if self._closed:
            return
        self._sections[ref.kind].set_expanded(True)
        if self._selected == ref and not self._history_failed:
            return
        self._selection += 1
        selection = self._selection
        if self._unwatch_history is not None:
            self._unwatch_history()
            self._unwatch_history = None

        self._selected = ref
        self._history = None
        self._history_failed = False
        self._read_requested = None
        self._entry.set_text(self._drafts.get(ref, ""))
        self._update_row_selection()
        self._render_timeline(())
        self._render_members(())
        self._update_conversation()

        def changed(history: ConversationHistory | None) -> None:
            if self._closed or selection != self._selection:
                return
            if history is not None and history.conversation.ref != ref:
                history = None
            if self._history_failed == (history is None) and self._history == history:
                return
            previous = self._history
            self._history = history
            self._history_failed = history is None
            entries = history.entries if history else ()
            if previous is None or entries != previous.entries:
                self._render_timeline(entries, first_load=previous is None)
            self._render_members(history.members if history else ())
            self._update_conversation()
            self._mark_read()

        unwatch = self._backend.watch_conversation(ref, changed)
        if self._closed or selection != self._selection:
            unwatch()
        else:
            self._unwatch_history = unwatch

    def _retry_history(self, _button: Gtk.Button) -> None:
        if self._selected is not None:
            self.open_conversation(self._selected)

    def _update_conversation(self) -> None:
        self._directory_label.set_text(self._translate(self._directory_status))
        self._directory_label.set_visible(bool(self._directory_status and (self._directory or self._selected)))
        summary = self._directory.get(self._selected)
        if summary is None and self._history is not None:
            summary = self._history.conversation
        self._heading.set_text(summary.name if summary else "")
        self._heading.set_tooltip_text(summary.name if summary else None)
        self._presence.set_visible(summary is not None and summary.ref.kind == ConversationKind.PRIVATE)
        self._presence.remove_css_class("is-online")
        subtitle = detail = ""
        if summary is not None:
            if summary.ref.kind == ConversationKind.GROUP:
                subtitle = detail = f"{self._translate('Members:')} {summary.member_count}"
            else:
                subtitle = self._translate("Online" if summary.online else "Offline")
                detail = summary.address
                if summary.online:
                    self._presence.add_css_class("is-online")
        self._subtitle.set_text(subtitle)
        self._subtitle.set_visible(bool(subtitle))
        self._detail_summary.set_text(detail)
        self._detail_summary.set_visible(bool(detail))
        self._details_toggle.set_sensitive(self._selected is not None)
        self._composer.set_visible(self._selected is not None)
        self._update_details_visibility()

        if self._history is not None:
            self._stack.set_visible_child_name("messages")
        else:
            if self._selected is None:
                status = "Select a conversation" if self._directory else self._directory_status or "No conversations"
            else:
                status = "Could not load this conversation." if self._history_failed else "Loading conversation…"
            self._status.set_text(self._translate(status))
            self._retry.set_visible(self._history_failed)
            self._stack.set_visible_child_name("status")
        self._update_controls()

    def _update_details_visibility(self) -> None:
        self._details_revealer.set_reveal_child(self._selected is not None and self._details_toggle.get_active())

    def _render_timeline(
        self, entries: tuple[TimelineEntry, ...], *, first_load: bool = False, force: bool = False
    ) -> None:
        adjustment = self._timeline_adjustment
        near_latest = adjustment.get_value() + adjustment.get_page_size() >= adjustment.get_upper() - 8
        self._scroll_to_latest = bool(entries) and (first_load or near_latest)
        previous = None
        old_rows = self._timeline_rows
        self._timeline_rows = {}
        for entry in {entry.id: entry for entry in entries}.values():
            old = old_rows.pop(entry.id, None)
            if old is not None and old[0] == entry and not force:
                row = old[1]
                if row.get_prev_sibling() != previous:
                    self._timeline.reorder_child_after(row, previous)
            else:
                if old is not None:
                    self._timeline.remove(old[1])
                row = self._timeline_row(entry)
                self._timeline.insert_child_after(row, previous)
            self._timeline_rows[entry.id] = (entry, row)
            previous = row
        for _, row in old_rows.values():
            self._timeline.remove(row)

    def _scroll_after_layout(self, adjustment: Gtk.Adjustment) -> None:
        if self._scroll_to_latest:
            self._scroll_to_latest = False
            adjustment.set_value(adjustment.get_upper() - adjustment.get_page_size())

    def _cancel_pending_scroll(self, _adjustment: Gtk.Adjustment) -> None:
        self._scroll_to_latest = False

    def _timeline_row(self, entry: TimelineEntry) -> Gtk.Widget:
        if isinstance(entry, SystemEvent):
            if entry.kind == SystemEventKind.CONVERSATION_STARTED:
                text = self._translate("Conversation started")
            else:
                text = self._translate("{name} joined the network").format(name=entry.name)
            notice = label(text, "chat-system-event")
            notice.set_xalign(0.5)
            notice.set_wrap(True)
            notice.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            return notice

        bubble = vertical_box(css="chat-bubble", spacing=3)
        bubble.set_halign(Gtk.Align.END if entry.outgoing else Gtk.Align.START)
        if entry.outgoing:
            bubble.add_css_class("is-outgoing")
        metadata = Gtk.Box(spacing=6)
        author = label(entry.author, "chat-author", ellipsize=True)
        author.set_hexpand(True)
        metadata.append(author)
        if entry.timestamp is not None:
            metadata.append(label(entry.timestamp.astimezone().strftime("%H:%M"), "chat-muted"))
        if entry.outgoing and entry.state is not None:
            state = self._translate({
                MessageState.SENT: "Sent", MessageState.DELIVERED: "Delivered", MessageState.READ: "Read",
            }[entry.state])
            check = label("✓" if entry.state == MessageState.SENT else "✓✓", "chat-message-state")
            if entry.state == MessageState.READ:
                check.add_css_class("is-read")
            check.update_property([Gtk.AccessibleProperty.LABEL], [state])
            check.set_tooltip_text(state)
            metadata.append(check)
        bubble.append(metadata)
        body = label(entry.text)
        body.set_wrap(True)
        body.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        body.set_max_width_chars(52)
        body.set_selectable(True)
        bubble.append(body)
        return bubble

    def _render_members(self, members: tuple[ChatMember, ...], *, force: bool = False) -> None:
        if members == self._members and not force:
            return
        self._members = members
        while child := self._member_list.get_first_child():
            self._member_list.remove(child)
        for member in members:
            row = Gtk.Box(spacing=6, css_classes=["chat-member"])
            presence = label("●", "chat-presence")
            if member.online:
                presence.add_css_class("is-online")
            state = self._translate("Online" if member.online else "Offline")
            presence.update_property([Gtk.AccessibleProperty.LABEL], [state])
            presence.set_tooltip_text(state)
            row.append(presence)
            identity = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
            identity.append(label(member.name, ellipsize=True))
            identity.append(label(member.address, "chat-muted", ellipsize=True))
            row.append(identity)
            if member.administrator:
                badge = symbol("starred-symbolic", 13)
                administrator = self._translate("Administrator")
                badge.update_property([Gtk.AccessibleProperty.LABEL], [administrator])
                badge.set_tooltip_text(administrator)
                row.append(badge)
            self._member_list.append(row)

    def _draft_changed(self, entry: Gtk.Entry) -> None:
        if self._selected is not None:
            draft = entry.get_text()
            if draft:
                self._drafts[self._selected] = draft
            else:
                self._drafts.pop(self._selected, None)
        self._update_send_button()

    def _insert_emoji(self, _chooser: Gtk.EmojiChooser, emoji: str) -> None:
        bounds = self._entry.get_selection_bounds()
        if bounds:
            start, end = bounds
            self._entry.delete_text(start, end)
        else:
            start = self._entry.get_position()
        self._entry.set_position(self._entry.insert_text(emoji, start))
        self._entry.grab_focus()

    def _update_send_button(self) -> None:
        draft = self._entry.get_text()
        self._send_button.set_sensitive(
            self._entry.get_sensitive() and bool(draft) and self._selected not in self._sending
        )

    def _send(self, _widget: Gtk.Widget) -> None:
        ref = self._selected
        if ref is None or not self._send_button.get_sensitive():
            return
        draft = self._entry.get_text()
        self._sending.add(ref)
        self._errors.pop(ref, None)
        self._update_controls()

        def finished(success: bool) -> None:
            if self._closed:
                return
            self._sending.discard(ref)
            if not success:
                self._errors[ref] = "Could not send the message."
            elif self._drafts.get(ref) == draft:
                self._drafts.pop(ref, None)
                if self._selected == ref:
                    self._entry.set_text("")
            if self._selected == ref:
                self._update_controls()

        self._backend.send(ref, draft, finished)

    def _mark_read(self, *_args: object) -> None:
        ref = self._selected
        if self._closed or ref is None or self._history is None or not self.get_mapped() or not self.is_active():
            return
        through = self._history.unread_through
        if through == self._read_requested:
            return
        self._read_requested = through
        if through is None:
            return
        selection = self._selection

        def finished(success: bool) -> None:
            if not success and not self._closed and self._selection == selection and through == self._read_requested:
                self._read_requested = None

        self._backend.mark_read(ref, through, finished)

    def _update_controls(self) -> None:
        ref = self._selected
        history = self._history
        can_send = history is not None and history.can_send
        self._entry.set_sensitive(can_send)
        self._emoji.set_sensitive(can_send)
        self._update_send_button()
        error = self._errors.get(ref)
        self._action_error.set_text(self._translate(error) if error else "")
        self._action_error.set_visible(error is not None)

        enabled = history.notifications_enabled if history else None
        self._notification_row.set_visible(enabled is not None)
        self._notifications.set_sensitive(ref not in self._saving_preferences)
        with self._notifications.handler_block(self._notification_handler):
            self._notifications.set_active(bool(enabled))
            self._notifications.set_state(bool(enabled))
        private = ref is not None and ref.kind == ConversationKind.PRIVATE
        blocked = history.blocked if history is not None and private else None
        self._block.set_visible(blocked is not None)
        self._block.set_sensitive(ref not in self._saving_preferences)
        self._block.set_label(self._translate("Unblock" if blocked else "Block"))

    def _set_notifications(self, _switch: Gtk.Switch, state: bool) -> bool:
        if self._history is not None and self._history.notifications_enabled is not None:
            self._change_preference(self._backend.set_notifications, state)
        return True

    def _toggle_block(self, _button: Gtk.Button) -> None:
        if self._history is not None and self._history.blocked is not None:
            self._change_preference(self._backend.set_blocked, not self._history.blocked)

    def _change_preference(
        self, change: Callable[[ConversationRef, bool, ActionFinished], None], value: bool
    ) -> None:
        ref = self._selected
        if ref is None or self._history is None or ref in self._saving_preferences:
            return
        self._saving_preferences.add(ref)
        self._errors.pop(ref, None)
        self._update_controls()

        def finished(success: bool) -> None:
            if self._closed:
                return
            self._saving_preferences.discard(ref)
            if not success:
                self._errors[ref] = "Could not save the conversation setting."
            if self._selected == ref:
                self._update_controls()

        change(ref, value, finished)

    def refresh_language(self) -> None:
        self._texts.refresh()
        for ref, row in self._rows.items():
            row.update(self._directory[ref], row.position, self._translate)
        if self._history is not None:
            self._render_timeline(self._history.entries, force=True)
        self._render_members(self._members, force=True)
        self._update_conversation()

    def _on_window_removed(self, application: Gtk.Application, window: Gtk.Window) -> None:
        if window != self:
            return
        self._closed = True
        application.disconnect(self._window_removed)
        if self._unwatch_directory is not None:
            self._unwatch_directory()
            self._unwatch_directory = None
        if self._unwatch_history is not None:
            self._unwatch_history()
            self._unwatch_history = None
        Gtk.StyleContext.remove_provider_for_display(self.get_display(), self._style)
