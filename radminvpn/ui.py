from __future__ import annotations

import argparse
import json
import os
import socket
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from ipaddress import IPv4Address
from pathlib import Path
from threading import Thread
from typing import TYPE_CHECKING, Any

import gi

gi.require_version("Gdk", "4.0")
gi.require_version("Gtk", "4.0")
from gi.repository import Gdk, Gio, GLib, GObject, Gtk, Pango

from . import i18n
from .chat import ConversationRef
from .chat_service import ServiceChat
from .notifications import DesktopNotifications
from .proxy import ProxySettings, read_proxy, save_proxy
from .storage import default_directory, private_json, save_private_json
from .update import Update, install_update, latest_update

if TYPE_CHECKING:
    from .chat_window import ChatWindow

APP_ID = "io.github.eyecrasher.RadminVPN"
APP_TITLE = "RadminVPN Linux"
STATUS_LABELS = {
    "offline": "Offline",
    "connecting": "Connecting…",
    "online": "Online",
    "error": "Connection failed",
}
INVALID_RESPONSE = "The VPN service returned an invalid response."


@dataclass(frozen=True)
class Peer:
    name: str
    ip: str
    online: bool
    transport: str | None
    role: str = "member"


@dataclass(frozen=True)
class Network:
    name: str
    role: str
    peers: tuple[Peer, ...]
    enabled: bool = True


@dataclass(frozen=True)
class MemberJoin:
    sequence: int
    network: str
    member: str
    occurred_at: float


@dataclass(frozen=True)
class Status:
    state: str = "offline"
    name: str | None = None
    ip: str | None = None
    tap: bool = False
    message: str | None = None
    networks: tuple[Network, ...] = ()
    member_join_session: str | None = None
    member_joins: tuple[MemberJoin, ...] = ()

    @classmethod
    def from_reply(cls, result: dict[str, Any]) -> Status:
        state = result["state"]
        if state not in STATUS_LABELS:
            raise ValueError("Unrecognized VPN state")
        return cls(
            state=state,
            name=result.get("name"),
            ip=result.get("ip"),
            tap=result.get("tap", False),
            message=result.get("message"),
            member_join_session=result.get("member_join_session"),
            member_joins=tuple(MemberJoin(**event) for event in result.get("member_joins", ())),
            networks=tuple(
                Network(
                    name=network["name"],
                    role=network["role"],
                    peers=tuple(Peer(**peer) for peer in network["peers"]),
                    enabled=network.get("enabled", True),
                )
                for network in result["networks"]
            ),
        )


ReplyHandler = Callable[[dict[str, Any] | None, str | None], None]
UpdateCheckHandler = Callable[[Update | None, str | None], None]


class Backend:
    def __init__(self, state_dir: str | None):
        self.directory = Path(state_dir).expanduser().absolute() if state_dir is not None else default_directory()
        self.argv = [sys.executable, "-m", "radminvpn.cli", "--json"]
        if state_dir is not None:
            self.argv.extend(("--state-dir", state_dir))

    def request(
        self,
        args: Sequence[str],
        callback: ReplyHandler,
        *,
        password: str | None = None,
    ) -> None:
        flags = Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_SILENCE
        if password is not None:
            flags |= Gio.SubprocessFlags.STDIN_PIPE
        try:
            process = Gio.Subprocess.new([*self.argv, *args], flags)
        except (GLib.Error, ValueError):
            callback(None, "Could not start the VPN service.")
            return

        expired = False

        def expire() -> bool:
            nonlocal expired
            expired = True
            process.force_exit()
            return GLib.SOURCE_REMOVE

        timeout = GLib.timeout_add_seconds(12 if args[0] == "status" else 60, expire)

        def finished(source: Gio.Subprocess, task: Gio.AsyncResult) -> None:
            if not expired:
                GLib.source_remove(timeout)
            try:
                _, stdout, _ = source.communicate_utf8_finish(task)
                reply = json.loads(stdout)
            except (GLib.Error, TypeError, ValueError):
                reply = None
            if expired:
                callback(None, "The VPN service did not respond in time.")
            elif not isinstance(reply, dict) or type(reply.get("ok")) is not bool:
                callback(None, INVALID_RESPONSE)
            elif reply["ok"]:
                result = reply.get("result")
                if result is None or isinstance(result, dict):
                    callback(result, None)
                else:
                    callback(None, INVALID_RESPONSE)
            else:
                error = reply.get("error")
                callback(None, error if isinstance(error, str) and error else INVALID_RESPONSE)

        process.communicate_utf8_async(
            None if password is None else password + "\n", None, finished
        )


ASSETS = Path(__file__).with_name("assets")
HELP_URL = "https://www.radmin-vpn.com/help/"
SUPPORT_URL = "https://guns.lol/eyecrasher"
ISSUES_URL = "https://github.com/eyecrasher0/radminvpn-linux/issues/new"
COMMUNITY_URL = "https://radmin-club.com/radmin-vpn/?sort=rating"
DISCORD_URL = "https://discord.gg/BHsfTuXxMn"
SERVER_URL = "https://www.radmin.com/download/"
VIEWER_EXECUTABLE = "radmin-compatible-viewer"
VIEWER_ACTIONS = (("Full Control", "control"), ("View Only", "view"), ("File Transfer", "transfer"))
THEMES = ("Light", "Dark", "Auto")
NETWORK_TITLES = {"create": "Create Network", "join": "Join Network"}
NETWORK_COMMANDS = {"create": "Create", "join": "Join"}


def label(text: str = "", style: str | None = None, *, ellipsize: bool = False) -> Gtk.Label:
    widget = Gtk.Label(label=text, xalign=0)
    if style:
        widget.add_css_class(style)
    if ellipsize:
        widget.set_ellipsize(Pango.EllipsizeMode.END)
    return widget


class TextBindings:
    def __init__(self, translate: Callable[[str], str]):
        self.translate = translate
        self._bindings: list[tuple[Callable[[str], None], str]] = []

    def bind(self, setter: Callable[[str], None], message: str) -> None:
        self._bindings.append((setter, message))
        setter(self.translate(message))

    def label(self, message: str, style: str | None = None, *, ellipsize: bool = False) -> Gtk.Label:
        widget = label(style=style, ellipsize=ellipsize)
        self.bind(widget.set_text, message)
        return widget

    def refresh(self) -> None:
        for setter, message in self._bindings:
            setter(self.translate(message))

    def clear(self) -> None:
        self._bindings.clear()


def vertical_box(*, css: str, spacing: int = 0) -> Gtk.Box:
    return Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=spacing, css_classes=[css])


def asset(name: str, width: int, height: int) -> Gtk.Picture:
    widget = Gtk.Picture.new_for_filename(str(ASSETS / name))
    widget.set_size_request(width, height)
    widget.set_can_shrink(False)
    widget.set_halign(Gtk.Align.CENTER)
    widget.set_valign(Gtk.Align.CENTER)
    return widget


def symbol(name: str, size: int = 12) -> Gtk.Image:
    image = Gtk.Image.new_from_icon_name(name)
    image.set_pixel_size(size)
    return image


def button(text: str, action: Callable[[], None], *, css: str) -> Gtk.Button:
    widget = Gtk.Button(label=text, css_classes=[css])
    widget.connect("clicked", lambda _button: action())
    return widget


def window_control(text: str, action: Callable[[], None], texts: TextBindings) -> Gtk.Button:
    glyph = Gtk.DrawingArea(content_width=14, content_height=14, halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)

    def draw(_widget, ctx, width: int, height: int) -> None:
        ctx.translate(width / 2, height / 2)
        color = glyph.get_style_context().get_color()
        ctx.set_source_rgba(color.red, color.green, color.blue, color.alpha)
        ctx.set_line_width(1.3)
        if text == "Minimize":
            ctx.move_to(-4, 0)
            ctx.line_to(4, 0)
        elif text == "Maximize":
            ctx.rectangle(-3.5, -3.5, 7, 7)
        else:
            ctx.move_to(-3.5, -3.5)
            ctx.line_to(3.5, 3.5)
            ctx.move_to(3.5, -3.5)
            ctx.line_to(-3.5, 3.5)
        ctx.stroke()

    glyph.set_draw_func(draw)
    control = Gtk.Button(child=glyph, css_classes=["window-control", text.lower()])

    def set_name(translated: str) -> None:
        control.update_property([Gtk.AccessibleProperty.LABEL], [translated])
        control.set_tooltip_text(translated)

    texts.bind(set_name, text)
    control.connect("clicked", lambda _button: action())
    return control


def titlebar(
    window: Gtk.Window, title: Gtk.Widget, texts: TextBindings, *, main: bool = False, resizable: bool = False
) -> Gtk.WindowHandle:
    header = Gtk.WindowHandle(css_classes=["vpn-header"] if main else ["vpn-header", "dialog-header"])
    layout = Gtk.CenterBox()
    controls = Gtk.Box(spacing=1)
    if main or resizable:
        controls.append(window_control("Minimize", window.minimize, texts))
    if resizable:
        controls.append(window_control(
            "Maximize", lambda: window.unmaximize() if window.is_maximized() else window.maximize(), texts
        ))
    close = window_control("Close", window.close, texts)
    window.bind_property("deletable", close, "visible", GObject.BindingFlags.SYNC_CREATE)
    controls.append(close)
    layout.set_end_widget(controls)
    if main:
        layout.set_start_widget(Gtk.Box(width_request=49))
        layout.set_center_widget(title)
    else:
        layout.set_start_widget(title)
    header.set_child(layout)
    return header


class Menu(Gtk.MenuButton):
    def __init__(
        self, texts: TextBindings, child: Gtk.Widget, description: str, *classes: str, translate_description: bool = True
    ):
        super().__init__(child=child, has_frame=False, css_classes=["vpn-menu", *classes])
        self.texts = texts
        if translate_description:
            texts.bind(self._set_description, description)
        else:
            self._set_description(description)
        self.popup_panel = Gtk.Popover(has_arrow=False, css_classes=["vpn-popover"])
        self.items = vertical_box(css="menu-items")
        self.popup_panel.set_child(self.items)
        self.set_popover(self.popup_panel)

    def _set_description(self, description: str) -> None:
        self.update_property([Gtk.AccessibleProperty.LABEL], [description])
        child = self.get_child()
        if isinstance(child, Gtk.Label):
            child.set_text(description)

    def add(self, text: str, action: Callable[[], None] | None = None, key: str = "") -> Gtk.Button:
        item_content = Gtk.Box(spacing=10)
        title = self.texts.label(text)
        title.set_hexpand(True)
        item_content.append(title)
        if key:
            item_content.append(label(key))
        item = Gtk.Button(child=item_content, css_classes=["menu-item"], sensitive=action is not None)
        if action is not None:
            def invoke(_button: Gtk.Button) -> None:
                self.popdown()
                action()

            item.connect("clicked", invoke)
        self.items.append(item)
        return item

    def separator(self) -> None:
        self.items.append(Gtk.Separator())

    def attach_context(self, widget: Gtk.Widget, action: Callable[[], None] | None = None) -> None:
        def popup(*_args: Any) -> None:
            if action is not None:
                action()
            self.popup()

        click = Gtk.GestureClick(button=Gdk.BUTTON_SECONDARY)
        click.connect("pressed", popup)
        widget.add_controller(click)
        keys = Gtk.EventControllerKey()

        def show_menu(_controller: Gtk.EventControllerKey, key: int, _code: int, mods: Gdk.ModifierType) -> bool:
            if key == Gdk.KEY_Menu or (key == Gdk.KEY_F10 and mods & Gdk.ModifierType.SHIFT_MASK):
                popup()
                return True
            return False

        keys.connect("key-pressed", show_menu)
        widget.add_controller(keys)


class Signal(Gtk.DrawingArea):
    def __init__(self, online: bool):
        super().__init__(content_width=15, content_height=12, valign=Gtk.Align.CENTER)
        self.online = online
        self.set_draw_func(self._draw)

    def _draw(self, _widget, ctx, width: int, height: int) -> None:
        for offset, size in enumerate((3, 5, 7, 10)):
            if self.online:
                ctx.set_source_rgb(0.0, 0.69, 0.01)
            else:
                ctx.set_source_rgb(0.27, 0.32, 0.38)
            ctx.rectangle(width - 12 + offset * 3, height - 1 - size, 2, size)
            ctx.fill()
        if not self.online:
            ctx.set_source_rgb(0.67, 0.75, 0.79)
            ctx.set_line_width(0.75)
            ctx.move_to(1, height - 5)
            ctx.line_to(5, height - 1)
            ctx.move_to(5, height - 5)
            ctx.line_to(1, height - 1)
            ctx.stroke()


class NetworkCard(Gtk.Box):
    def __init__(self, window: MainWindow, network: Network):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, css_classes=["network-card"])
        self.window = window
        self.network = network
        self._texts = TextBindings(window.translate)
        self._peer_texts = TextBindings(window.translate)
        self._last_peers: tuple[Peer, ...] | None = None
        self._message_items: list[Gtk.Button] = []
        self._peer_menus: list[tuple[Peer, tuple[Gtk.Button, ...], Gtk.Button, Gtk.Button]] = []
        self.header = Gtk.Box(css_classes=["network-header"])
        self.append(self.header)

        heading = Gtk.Box(spacing=6)
        self.chevron = symbol("pan-down-symbolic", 10)
        heading.append(self.chevron)
        self.title = label(network.name, "network-name", ellipsize=True)
        self.title.set_hexpand(True)
        heading.append(self.title)
        toggle = Gtk.Button(child=heading, hexpand=True, css_classes=["network-toggle"])
        toggle.connect("clicked", self._toggle)
        self.header.append(toggle)

        menu = Menu(self._texts, asset("chat.svg", 12, 12), "Network Actions", "network-menu")
        self.chat = menu.add("Open Chat", lambda: window.open_network_chat(self.network.name))
        menu.separator()
        self.enable = menu.add("Enable Network", lambda: self._change_access(True))
        self.disable = menu.add("Disable Network", lambda: self._change_access(False))
        self.leave = menu.add("Leave Network", lambda: window.remove_network(self.network.name, delete=False))
        self.delete = menu.add("Delete Network", lambda: window.remove_network(self.network.name, delete=True))
        menu.separator()
        menu.add("Copy Network Name", lambda: window.copy(self.network.name))
        menu.separator()
        menu.add("Properties", self._properties)
        self.header.append(menu)
        menu.attach_context(toggle, lambda: window.select_network(self))

        self.peers = vertical_box(css="peer-list")
        self.revealer = Gtk.Revealer(transition_type=Gtk.RevealerTransitionType.NONE)
        self.revealer.set_child(self.peers)
        self.revealer.set_reveal_child(True)
        self.append(self.revealer)
        self.update(network)

    def _toggle(self, _button: Gtk.Button) -> None:
        self.window.select_network(self)
        if self.network.peers:
            visible = not self.revealer.get_reveal_child()
            self.revealer.set_reveal_child(visible)
            self.chevron.set_from_icon_name("pan-down-symbolic" if visible else "pan-end-symbolic")

    def _change_access(self, value: bool) -> None:
        self.window.run_command(("enable" if value else "disable", "--", self.network.name))

    def _properties(self) -> None:
        access = {"admin": "Administrator", "pending": "Pending"}.get(self.network.role, "Member")
        self.window.properties(
            "Network Properties",
            (
                ("Network name:", self.network.name),
                ("Role:", self.window.translate(access)),
                ("Members:", str(len(self.network.peers))),
                ("Status:", self.window.translate("Enabled" if self.network.enabled else "Disabled")),
            ),
        )

    def update(self, network: Network) -> None:
        self.network = network
        self.title.set_text(network.name)
        self.title.set_tooltip_text(network.name)
        self.chevron.set_opacity(1 if network.peers else 0)
        self.revealer.set_visible(bool(network.peers))
        if network.enabled:
            self.remove_css_class("is-disabled")
        else:
            self.add_css_class("is-disabled")
        self.enable.set_visible(not network.enabled)
        self.disable.set_visible(network.enabled)
        self.delete.set_visible(network.role == "admin")
        if network.peers != self._last_peers:
            while child := self.peers.get_first_child():
                self.peers.remove(child)
            self._peer_menus.clear()
            self._message_items.clear()
            self._peer_texts.clear()
            for peer in network.peers:
                self.peers.append(self._peer_row(peer))
            self._last_peers = network.peers
        self.sync_actions()

    def refresh_language(self) -> None:
        self._texts.refresh()
        self._peer_texts.refresh()

    def sync_actions(self) -> None:
        can_edit = self.window.can_edit_networks
        for item in (self.enable, self.disable, self.leave, self.delete, *self._message_items):
            item.set_sensitive(can_edit)
        self.chat.set_sensitive(can_edit and self.network.role != "pending")
        for peer, online_actions, admin, kick in self._peer_menus:
            reachable = can_edit and self.window.status.tap and self.network.enabled and peer.online
            for action in online_actions:
                action.set_sensitive(reachable)
            admin.set_visible(self.network.role == "admin")
            kick.set_visible(self.network.role == "admin")
            admin.set_sensitive(can_edit)
            kick.set_sensitive(can_edit)

    def _peer_row(self, peer: Peer) -> Gtk.Widget:
        body = Gtk.Box(spacing=4, css_classes=["peer-row"])
        body.append(Signal(peer.online))
        identity = label(peer.name, "peer-name", ellipsize=True)
        identity.set_hexpand(True)
        body.append(identity)
        address = label(peer.ip, "peer-address")
        address.set_xalign(0)
        body.append(address)
        menu = Menu(self._peer_texts, body, peer.name, "peer-menu", translate_description=False)
        self._peer_texts.bind(menu.set_tooltip_text, peer.transport or ("Online" if peer.online else "Offline"))
        menu.attach_context(menu, lambda: self.window.select_network(self))
        message = menu.add("Message", lambda: self.window.open_peer_chat(peer.ip))
        self._message_items.append(message)
        menu.add("Copy IP Address", lambda: self.window.copy(peer.ip))
        menu.separator()
        ping = menu.add("Ping", lambda: self.window.ping(peer.ip))
        shares = menu.add("Shared Folders", lambda: self.window.open_shared_folders(peer.ip))
        menu.separator()
        viewer = tuple(
            menu.add(title, lambda operation=mode: self.window.open_viewer(peer.ip, operation))
            for title, mode in VIEWER_ACTIONS
        )
        menu.separator()
        kick = menu.add("Remove", lambda: self._member_action("kick", peer))
        admin = menu.add(
            "Revoke Admin Rights" if peer.role == "admin" else "Grant Admin Rights",
            lambda: self._member_action("revoke-admin" if peer.role == "admin" else "grant-admin", peer),
        )
        menu.separator()
        menu.add("Properties", lambda: self._peer_properties(peer))
        self._peer_menus.append((peer, (ping, shares, *viewer), admin, kick))
        return menu

    def _member_action(self, command: str, peer: Peer) -> None:
        title, question = {
            "kick": ("Remove Member", "Remove Member ({name})?"),
            "grant-admin": ("Grant Admin Rights", "Grant Admin Rights ({name})?"),
            "revoke-admin": ("Revoke Admin Rights", "Revoke Admin Rights ({name})?"),
        }[command]
        self.window.confirm(
            title,
            self.window.translate(question, name=peer.name),
            lambda: self.window.run_command((command, "--", self.network.name, peer.ip)),
        )

    def _peer_properties(self, peer: Peer) -> None:
        state = self.window.translate("Online" if peer.online else "Offline")
        fields = [("Name:", peer.name), ("IP address:", peer.ip), ("Status:", state)]
        if peer.transport:
            fields.append(("Connection:", self.window.translate(peer.transport)))
        self.window.properties("Properties", fields)


class MainWindow(Gtk.ApplicationWindow):
    def __init__(self, application: Application, backend: Backend):
        super().__init__(
            application=application,
            title=APP_TITLE,
            default_width=266,
            default_height=368,
            resizable=False,
            css_classes=["vpn-window"],
        )
        self.backend = backend
        self.translate = application.translate
        self.diagnostic = application.diagnostic
        self._texts = TextBindings(self.translate)
        self.status = Status()
        self._last_member_join = 0
        self._initial_name = socket.gethostname()
        self._closed = False
        self._status_pending = False
        self._status_queued = False
        self._operation: str | None = None
        self._operation_running = False
        self._revision = 0
        self._dialog: Gtk.Window | None = None
        self._pending_update: Update | None = None
        self._update_check_running = False
        self._update_check_callback: UpdateCheckHandler | None = None
        self._cards: dict[str, NetworkCard] = {}
        self._selected: NetworkCard | None = None
        self._power_connected = False
        self._chat_window: ChatWindow | None = None
        self.connect("close-request", self._closing)

        logo = asset("title.svg", 120, 23)
        logo.update_property([Gtk.AccessibleProperty.LABEL], ["Radmin VPN"])
        self.set_titlebar(titlebar(self, logo, self._texts, main=True))

        layout = Gtk.Overlay()
        body = vertical_box(css="vpn-body", spacing=4)
        layout.set_child(body)
        body.append(self._menubar())
        body.append(self._connection_card())

        self.networks = vertical_box(css="networks", spacing=4)
        scroller = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
        scroller.set_child(self.networks)
        empty = vertical_box(css="network-empty")
        empty.set_halign(Gtk.Align.CENTER)
        empty.set_valign(Gtk.Align.START)
        tip = Gtk.Frame(width_request=224, css_classes=["network-tip"])
        tip.set_label_widget(self._texts.label("Tip:", "network-tip-title"))
        hint = Gtk.Label(
            wrap=True,
            max_width_chars=37,
            justify=Gtk.Justification.CENTER,
            css_classes=["network-tip-text"],
        )
        self._texts.bind(hint.set_text, "Join the same network to play or chat with a friend")
        tip.set_child(hint)
        empty.append(tip)
        actions = vertical_box(css="network-empty-actions", spacing=5)
        actions.set_halign(Gtk.Align.CENTER)
        self.create_button = button("", lambda: self._network_form("create"), css="dialog-action")
        self.join_button = button("", lambda: self._network_form("join"), css="dialog-action")
        self._texts.bind(self.create_button.set_label, NETWORK_TITLES["create"])
        self._texts.bind(self.join_button.set_label, NETWORK_TITLES["join"])
        actions.append(self.create_button)
        actions.append(self.join_button)
        empty.append(actions)
        self.network_stack = Gtk.Stack(vexpand=True, vhomogeneous=False)
        self.network_stack.add_named(empty, "empty")
        self.network_stack.add_named(scroller, "networks")
        self.network_stack.add_named(Gtk.Box(), "blank")
        body.append(self.network_stack)

        grip = asset("grip.svg", 10, 10)
        grip.set_halign(Gtk.Align.END)
        grip.set_valign(Gtk.Align.END)
        grip.set_cursor_from_name("se-resize")
        click = Gtk.GestureClick(button=Gdk.BUTTON_PRIMARY)
        click.connect("pressed", self._resize)
        grip.add_controller(click)
        layout.add_overlay(grip)
        self.set_child(layout)

        shortcuts = (
            ("refresh", "F5", self._fetch_status),
            ("rename", "<Primary>e", self._rename),
            ("create", "Insert", lambda: self._network_form("create")),
            ("join", "KP_Add", lambda: self._network_form("join")),
            ("help", "F1", lambda: self._open_url(HELP_URL)),
            ("close", "<Primary>q", self._exit),
        )
        for name, key, callback in shortcuts:
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", lambda _action, _target, invoke=callback: invoke())
            self.add_action(action)
            application.set_accels_for_action(f"win.{name}", [key])
        self._sync()
        self._poll_source = GLib.timeout_add_seconds(4, self._poll)
        self._chat = ServiceChat(backend.directory, self._chat_received, self._show_unread)
        self._fetch_status()
        self.connect("notify::is-active", self._enable_resize)

    def _enable_resize(self, _window: Gtk.Window, _property: Any) -> None:
        if self.is_active():
            self.set_resizable(True)

    def _menubar(self) -> Gtk.Box:
        strip = Gtk.Box(css_classes=["menubar"])
        system = Menu(self._texts, label(), "System", "bar-menu")
        system.add("Change Name", self._rename)
        system.add("Settings", self._settings)
        system.separator()
        self.exit_item = system.add("Exit", self._exit)
        strip.append(system)
        network = Menu(self._texts, label(), "Network", "bar-menu")
        self.create_item = network.add(NETWORK_TITLES["create"], lambda: self._network_form("create"), "Ins")
        self.join_item = network.add(NETWORK_TITLES["join"], lambda: self._network_form("join"), "+")
        strip.append(network)
        help_menu = Menu(self._texts, label(), "Help", "bar-menu")
        help_menu.add("Help", lambda: self._open_url(HELP_URL), "F1")
        help_menu.add("View Log", self._view_log)
        help_menu.separator()
        help_menu.add("Report a Bug", lambda: self._open_url(ISSUES_URL))
        help_menu.add("Request a Feature", lambda: self._open_url(ISSUES_URL))
        help_menu.add("Technical Support", lambda: self._open_url(SUPPORT_URL))
        help_menu.add("Community", lambda: self._open_url(COMMUNITY_URL))
        help_menu.add("Discord", lambda: self._open_url(DISCORD_URL))
        help_menu.separator()
        help_menu.add("Install Radmin Server", lambda: self._open_url(SERVER_URL))
        help_menu.separator()
        help_menu.add("About…", self._about)
        strip.append(help_menu)
        strip.append(Gtk.Box(hexpand=True))
        chat = Menu(self._texts, asset("chat.svg", 12, 12), "Chat", "chat-menu")
        chat.add("Open Chat", self.open_chat)
        self.chat_menu = chat
        strip.append(chat)
        return strip

    def _connection_card(self) -> Gtk.Box:
        card = Gtk.Box(spacing=5, css_classes=["connection-card"])
        artwork = Gtk.Overlay()
        self.power_background = asset("power-off.svg", 52, 52)
        artwork.set_child(self.power_background)
        legend = vertical_box(css="power-legend")
        legend.set_valign(Gtk.Align.CENTER)
        legend.set_halign(Gtk.Align.CENTER)
        legend.append(symbol("system-shutdown-symbolic", 14))
        self.power_text = label("OFF", "power-text")
        self.power_text.set_xalign(0.5)
        legend.append(self.power_text)
        artwork.add_overlay(legend)
        self.power = Gtk.Button(child=artwork, valign=Gtk.Align.CENTER, css_classes=["power-button"])
        self.power.connect("clicked", lambda _button: self._toggle_connection())
        card.append(self.power)
        identity = vertical_box(css="identity", spacing=1)
        identity.set_hexpand(True)
        identity.set_valign(Gtk.Align.CENTER)
        self.device_text = label(style="device-name", ellipsize=True)
        self.device = Gtk.Button(child=self.device_text, halign=Gtk.Align.FILL, css_classes=["identity-action"])
        self._texts.bind(self.device.set_tooltip_text, "Change Name")
        self.device.connect("clicked", lambda _button: self._rename())
        identity.append(self.device)
        self.address = label(style="address", ellipsize=True)
        self.copy_address = Gtk.Button(child=self.address, halign=Gtk.Align.FILL, css_classes=["identity-action"])
        self._texts.bind(self.copy_address.set_tooltip_text, "Copy IP Address")
        self.copy_address.connect("clicked", lambda _button: self._copy_address())
        identity.append(self.copy_address)
        self.status_text = label(style="connection-status", ellipsize=True)
        self.status_text.set_halign(Gtk.Align.START)
        identity.append(self.status_text)
        card.append(identity)
        return card

    def _resize(self, gesture: Gtk.GestureClick, _count: int, _x: float, _y: float) -> None:
        event = gesture.get_current_event()
        surface = self.get_surface()
        if event is not None and isinstance(surface, Gdk.Toplevel):
            has_position, x, y = event.get_position()
            if has_position:
                surface.begin_resize(
                    Gdk.SurfaceEdge.SOUTH_EAST, event.get_device(), Gdk.BUTTON_PRIMARY, x, y, event.get_time()
                )

    @property
    def can_edit_networks(self) -> bool:
        return self.status.state == "online" and self._operation is None

    def _closing(self, _window: Gtk.Window) -> bool:
        if self._operation == "update":
            return True
        self._closed = True
        GLib.source_remove(self._poll_source)
        self._chat.close()
        if self._chat_window is not None:
            self._chat_window.close()
        return False

    def open_chat(self, ref: ConversationRef | None = None) -> None:
        if self._chat_window is None:
            from .chat_window import ChatWindow

            self._chat_window = ChatWindow(self.get_application(), self._chat, self.translate)
            self._chat_window.connect("close-request", self._chat_closed)
        if ref is not None:
            self._chat_window.open_conversation(ref)
        self._chat_window.present()

    def _chat_closed(self, _window: Gtk.Window) -> bool:
        self._chat_window = None
        return False

    def open_network_chat(self, name: str) -> None:
        self.open_chat(self._chat.group(name))

    def open_peer_chat(self, address: str) -> None:
        def opened(ref: ConversationRef | None, error: str | None) -> None:
            if ref is None:
                self._show_error(error or "Could not open the conversation.")
            else:
                self.open_chat(ref)

        self._chat.open_private(address, opened)

    def _show_unread(self, count: int) -> None:
        if count:
            self.chat_menu.add_css_class("has-unread")
        else:
            self.chat_menu.remove_css_class("has-unread")

    def _chat_received(self, event: dict[str, Any]) -> None:
        window = self._chat_window
        if window is None or not window.is_showing(event["conversation"]):
            self.get_application().notify_message(event)

    def _poll(self) -> bool:
        if not self._status_pending:
            self._fetch_status()
        return GLib.SOURCE_CONTINUE

    def _fetch_status(self) -> None:
        if self._closed or self._operation_running:
            return
        if self._status_pending:
            self._status_queued = True
            return
        self._status_pending = True
        self._status_queued = False
        revision = self._revision

        def refreshed(result: dict[str, Any] | None, error: str | None) -> None:
            self._status_pending = False
            if self._closed:
                return
            if revision == self._revision and not self._operation_running:
                self._operation = None
                previous_session = self.status.member_join_session
                if error is None:
                    try:
                        self.status = Status.from_reply(result or {})
                    except (TypeError, KeyError, ValueError):
                        error = INVALID_RESPONSE
                if error is not None:
                    self.status = Status(state="error", name=self.status.name, message=error)
                self._sync()
                self._notify_member_joins(previous_session)
                self._offer_update()
            if self._status_queued:
                self._fetch_status()

        self.backend.request(("status", "--member-joins"), refreshed)

    def _notify_member_joins(self, previous_session: str | None) -> None:
        if self.status.state != "online" or self.status.member_join_session is None:
            return
        joins = self.status.member_joins
        if self.status.member_join_session != previous_session:
            self._last_member_join = joins[-1].sequence if joins else 0
            return
        for joined in joins:
            if joined.sequence > self._last_member_join:
                self._last_member_join = joined.sequence
                self.get_application().notify_member_join(joined)

    def _sync(self) -> None:
        state = self.status.state
        status_text = STATUS_LABELS[state]
        if self._operation in ("connect", "reconnect"):
            state, status_text = "connecting", STATUS_LABELS["connecting"]
        elif self._operation == "disconnect":
            state, status_text = "connecting", "Disconnecting…"
        connected = state in ("online", "connecting")
        power_action = self.translate("Turn Off" if connected else "Turn On")
        if self._power_connected != connected:
            self._power_connected = connected
            self.power_background.set_filename(str(ASSETS / ("power.svg" if connected else "power-off.svg")))
        self.power.set_css_classes(["power-button", "is-on" if connected else "is-off"])
        self.power_text.set_text("ON" if connected else "OFF")
        self.power.set_sensitive(self._operation is None)
        self.power.set_tooltip_text(power_action)
        self.power.update_property([Gtk.AccessibleProperty.LABEL], [power_action])
        self.status_text.set_css_classes(["connection-status", f"is-{state}"])
        self.status_text.set_text(self.translate(status_text))
        status_detail = self.status.message
        if state == "online" and not self.status.tap and not status_detail:
            status_detail = "The VPN adapter is inactive."
        self.status_text.set_tooltip_text(self.diagnostic(status_detail))
        self.address.set_text(self.status.ip or "")
        self.copy_address.set_sensitive(bool(self.status.ip))
        self.device_text.set_text(self.status.name or self._initial_name)
        self.device.set_sensitive(self._operation is None)
        self.exit_item.set_sensitive(self._operation is None)
        for action in (self.create_button, self.join_button, self.create_item, self.join_item):
            action.set_sensitive(self.can_edit_networks)
        self._update_networks()

    def _update_networks(self) -> None:
        previous = None
        active_names = {network.name for network in self.status.networks}
        for name in self._cards.keys() - active_names:
            card = self._cards.pop(name)
            if self._selected is card:
                self._selected = None
            self.networks.remove(card)
        for network in self.status.networks:
            card = self._cards.get(network.name)
            if card is None:
                card = NetworkCard(self, network)
                self._cards[network.name] = card
                self.networks.append(card)
            elif card.network != network:
                card.update(network)
            else:
                card.sync_actions()
            if card.get_prev_sibling() != previous:
                self.networks.reorder_child_after(card, previous)
            previous = card
        if self._selected is None and self._cards:
            self.select_network(self.networks.get_first_child())
        active_view = "networks" if active_names else "empty" if self.status.state == "online" else "blank"
        self.network_stack.set_visible_child_name(active_view)

    def select_network(self, card: NetworkCard) -> None:
        if self._selected is not None:
            self._selected.header.remove_css_class("is-selected")
        self._selected = card
        card.header.add_css_class("is-selected")

    def run_command(
        self,
        args: Sequence[str],
        *,
        password: str | None = None,
        on_success: Callable[[dict[str, Any] | None], None] | None = None,
        on_error: Callable[[str], None] | None = None,
    ) -> None:
        if self._operation is not None:
            return
        if args[0] not in {"connect", "disconnect", "reconnect", "rename"} and not self.can_edit_networks:
            self._show_error("Connect to the VPN first.")
            return
        self._revision += 1
        self._operation = args[0]
        self._operation_running = True
        self._sync()

        def completed(result: dict[str, Any] | None, error: str | None) -> None:
            self._operation_running = False
            if self._closed:
                return
            if error is not None:
                (on_error or self._show_error)(error)
            elif on_success is not None:
                on_success(result)
            self._fetch_status()

        self.backend.request(args, completed, password=password)

    def _toggle_connection(self) -> None:
        if self.status.state in ("online", "connecting"):
            self.run_command(("disconnect",))
        elif self.status.name is None:
            self.run_command(("connect", f"--name={self._initial_name}"))
        else:
            self.run_command(("connect",))

    def _exit(self) -> None:
        self.run_command(("disconnect",), on_success=lambda _result: self.close())

    def _copy_address(self) -> None:
        if self.status.ip:
            self.copy(self.status.ip)

    def copy(self, value: str) -> None:
        self.get_clipboard().set(value)

    def ping(self, address: str) -> None:
        if self.can_edit_networks and self.status.tap:
            self.run_command(("ping", "--", address), on_success=self._ping_reply)

    def _ping_reply(self, result: dict[str, Any] | None) -> None:
        if result and result.get("reply"):
            self._message("Ping", str(result["reply"]))

    def _reachable_address(self, address: str) -> IPv4Address | None:
        if not self.can_edit_networks or not self.status.tap:
            return None
        try:
            peer = IPv4Address(address)
            if peer.packed[0] == 26:
                return peer
        except ValueError:
            pass
        self._show_error("Invalid VPN address")
        return None

    def open_shared_folders(self, address: str) -> None:
        peer = self._reachable_address(address)
        if peer is not None:
            self._open_url(f"smb://{peer}/")

    def open_viewer(self, address: str, mode: str) -> None:
        peer = self._reachable_address(address)
        if peer is None:
            return
        viewer = GLib.find_program_in_path(VIEWER_EXECUTABLE)
        if viewer is None:
            self._show_error("Install Radmin Compatible Viewer to use this action.")
            return
        try:
            process = Gio.Subprocess.new(
                [viewer, "--host", str(peer), "--port", "4899", "--mode", mode],
                Gio.SubprocessFlags.STDOUT_SILENCE | Gio.SubprocessFlags.STDERR_SILENCE,
            )
        except GLib.Error:
            self._show_error("Could not launch Radmin Compatible Viewer.")
            return

        def exited(source: Gio.Subprocess, result: Gio.AsyncResult) -> None:
            try:
                source.wait_check_finish(result)
            except GLib.Error:
                if not self._closed:
                    self._show_error("Could not launch Radmin Compatible Viewer.")

        process.wait_check_async(None, exited)

    def _open_url(self, address: str) -> None:
        def launched(_source: Gio.AppInfo | None, result: Gio.AsyncResult) -> None:
            try:
                Gio.AppInfo.launch_default_for_uri_finish(result)
            except GLib.Error as error:
                if not self._closed:
                    self._show_error(error.message)

        Gio.AppInfo.launch_default_for_uri_async(address, None, None, launched)

    def _about(self) -> None:
        from . import __version__

        self._message("About", f"{APP_TITLE} {__version__}")

    def _view_log(self) -> None:
        try:
            descriptor = os.open(self.backend.directory / "service.log", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(descriptor, encoding="utf-8", errors="replace") as source:
                text = source.read(65536)
        except FileNotFoundError:
            text = ""
        except OSError as error:
            self._show_error(str(error))
            return
        shell = self._dialog_shell("Log", 480)
        if shell is None:
            return
        dialog, body = shell
        scroller = Gtk.ScrolledWindow(min_content_height=220)
        log = Gtk.TextView(editable=False, monospace=True, wrap_mode=Gtk.WrapMode.WORD_CHAR)
        log.get_buffer().set_text(text or self.translate("No VPN activity has been recorded."))
        scroller.set_child(log)
        body.append(scroller)
        dialog.present()

    def _settings(self) -> None:
        texts = TextBindings(self.translate)
        shell = self._dialog_shell("Settings", 329, texts=texts)
        if shell is None:
            return
        dialog, body = shell
        dialog.set_default_size(329, 306)
        panel = Gtk.Box(spacing=7, css_classes=["settings-panel"])
        panel.set_vexpand(True)
        body.append(panel)
        stack = Gtk.Stack(hexpand=True)
        sidebar = Gtk.StackSidebar(stack=stack, width_request=96)
        panel.append(sidebar)
        panel.append(stack)

        appearance = vertical_box(css="settings-page", spacing=4)
        appearance.append(texts.label("Choose your color theme"))
        application = self.get_application()
        options = {}
        error = label()
        error.set_wrap(True)
        theme_error = None

        def changed(choice: Gtk.CheckButton, theme: str) -> None:
            nonlocal theme_error
            if choice.get_active() and theme != application.theme:
                try:
                    application.set_theme(theme)
                except OSError as problem:
                    theme_error = str(problem)
                    options[application.theme].set_active(True)
                else:
                    theme_error = None
                error.set_text(self.diagnostic(theme_error) or "")

        for theme in THEMES:
            choice = Gtk.CheckButton()
            texts.bind(choice.set_label, theme)
            if options:
                choice.set_group(next(iter(options.values())))
            choice.set_active(theme == application.theme)
            options[theme] = choice
            appearance.append(choice)
            choice.connect("toggled", changed, theme)
        appearance.append(error)
        texts.bind(stack.add_titled(appearance, "theme", "").set_title, "Theme")

        advanced = vertical_box(css="settings-page", spacing=7)
        automatic = Gtk.Switch(halign=Gtk.Align.START, active=application.automatic_updates)
        automatic_notice = Gtk.Label(xalign=0, wrap=True, max_width_chars=31)
        automatic_error = None

        def automatic_changed(switch: Gtk.Switch, _property: Any) -> None:
            nonlocal automatic_error
            enabled = switch.get_active()
            if enabled == application.automatic_updates:
                return
            try:
                application.set_automatic_updates(enabled)
            except OSError as problem:
                automatic_error = str(problem)
                switch.set_active(application.automatic_updates)
            else:
                automatic_error = None
                if not enabled:
                    self._pending_update = None
            automatic_notice.set_text(self.diagnostic(automatic_error) or "")

        advanced.append(texts.label("Automatic updates"))
        texts.bind(
            lambda text: automatic.update_property([Gtk.AccessibleProperty.LABEL], [text]),
            "Automatic updates",
        )
        advanced.append(automatic)
        advanced.append(automatic_notice)
        automatic.connect("notify::active", automatic_changed)
        proxy_group, refresh_proxy = self._proxy_settings(texts)
        advanced.append(proxy_group)

        updates = vertical_box(css="settings-page", spacing=7)
        update_status = ""
        update_notice = Gtk.Label(xalign=0, wrap=True, max_width_chars=31)

        def show_update_status(message: str) -> None:
            nonlocal update_status
            update_status = message
            update_notice.set_text(self.translate(message))

        def check_updates() -> None:
            check_button.set_sensitive(False)
            show_update_status("Checking for updates…")
            self.check_for_update(update_checked)

        def update_checked(update: Update | None, problem: str | None) -> None:
            if self._dialog is not dialog:
                return
            if update is not None:
                dialog.close()
                return
            check_button.set_sensitive(True)
            show_update_status(problem or "No updates available.")

        check_button = button("", check_updates, css="dialog-action")
        check_button.set_halign(Gtk.Align.START)
        texts.bind(check_button.set_label, "Check for Updates")
        updates.append(check_button)
        updates.append(update_notice)

        def refresh_language() -> None:
            texts.refresh()
            error.set_text(self.diagnostic(theme_error) or "")
            automatic_notice.set_text(self.diagnostic(automatic_error) or "")
            refresh_proxy()
            show_update_status(update_status)
            self._texts.refresh()
            for card in self._cards.values():
                card.refresh_language()
            self._sync()

        language = self._language_page(texts, refresh_language)
        texts.bind(stack.add_titled(language, "language", "").set_title, "Language")
        texts.bind(stack.add_titled(advanced, "advanced", "").set_title, "Advanced")
        notifications = self._notifications_page(texts)
        texts.bind(stack.add_titled(notifications, "notifications", "").set_title, "Notifications")
        texts.bind(stack.add_titled(updates, "updates", "").set_title, "Updates")
        dialog.present()

    def _proxy_settings(self, texts: TextBindings) -> tuple[Gtk.Box, Callable[[], None]]:
        directory = self.backend.directory
        message = ""
        try:
            saved = read_proxy(directory)
        except (OSError, ValueError) as problem:
            saved = ProxySettings()
            message = str(problem)
        proxy = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        proxy.append(texts.label("Use a proxy server"))
        enabled = Gtk.Switch(halign=Gtk.Align.START, active=saved.enabled)
        texts.bind(
            lambda text: enabled.update_property([Gtk.AccessibleProperty.LABEL], [text]),
            "Use a proxy server",
        )
        proxy.append(enabled)

        grid = Gtk.Grid(column_spacing=6, row_spacing=4, css_classes=["proxy-fields"])
        address = Gtk.Entry(hexpand=True, width_chars=13, placeholder_text="proxy.example.com", text=saved.address)
        port = Gtk.Entry(width_chars=5, input_purpose=Gtk.InputPurpose.DIGITS, placeholder_text="443")
        if saved.port is not None:
            port.set_text(str(saved.port))
        username = Gtk.Entry(hexpand=True, width_chars=13, max_length=1024, text=saved.username)
        password = Gtk.Entry(hexpand=True, width_chars=13, max_length=1024, visibility=False, text=saved.password)
        for row, (title, entry) in enumerate((
            ("Address:", address), ("Port:", port), ("Username:", username), ("Password:", password),
        )):
            grid.attach(texts.label(title), 0, row, 1, 1)
            texts.bind(lambda text, field=entry: field.update_property([Gtk.AccessibleProperty.LABEL], [text]), title)
            grid.attach(entry, 1, row, 1, 1)
        notice = Gtk.Label(xalign=0, wrap=True, max_width_chars=31)

        def refresh_notice() -> None:
            notice.set_text(self.diagnostic(message) or "")

        def persist(settings: ProxySettings) -> bool:
            nonlocal saved, message
            if settings == saved:
                return True
            if self._operation is not None:
                message = "Wait for the previous request to finish"
                refresh_notice()
                return False
            try:
                save_proxy(directory, settings)
            except OSError as problem:
                message = str(problem)
                refresh_notice()
                return False
            saved = settings
            if self.status.state in ("online", "connecting"):
                enabled.set_sensitive(False)
                grid.set_sensitive(False)
                message = "Applying proxy settings…"
                self.run_command(("reconnect",), on_success=lambda _result: reconnected(), on_error=reconnected)
            else:
                message = "Proxy settings saved."
            refresh_notice()
            return True

        def reconnected(problem: str | None = None) -> None:
            nonlocal message
            enabled.set_sensitive(True)
            grid.set_sensitive(enabled.get_active())
            message = problem or "Proxy settings saved."
            refresh_notice()

        def apply() -> None:
            nonlocal message
            if not enabled.get_active():
                return
            try:
                value = port.get_text()
                number = int(value) if len(value) <= 5 and value.isdecimal() else None
                settings = ProxySettings(True, address.get_text(), number, username.get_text(), password.get_text())
            except ValueError as problem:
                message = str(problem)
                refresh_notice()
            else:
                persist(settings)

        save = button("", apply, css="dialog-action")
        save.set_halign(Gtk.Align.END)
        texts.bind(save.set_label, "Save")
        grid.attach(save, 1, 4, 1, 1)
        grid.set_sensitive(saved.enabled)

        def toggled(switch: Gtk.Switch, _property: Any) -> None:
            active = switch.get_active()
            if not active and saved.enabled and not persist(replace(saved, enabled=False)):
                switch.set_active(True)
                return
            grid.set_sensitive(active and switch.get_sensitive())

        enabled.connect("notify::active", toggled)
        proxy.append(grid)
        proxy.append(notice)
        refresh_notice()
        return proxy, refresh_notice

    def _notifications_page(self, texts: TextBindings) -> Gtk.Box:
        page = vertical_box(css="settings-page", spacing=7)
        notifications = self.get_application().notifications
        error = texts.label("Could not save notification settings.")
        error.set_wrap(True)
        error.set_visible(False)

        def changed(toggle: Gtk.Switch, _property: Any, key: str) -> None:
            preferences = notifications.preferences
            active = toggle.get_active()
            if active == getattr(preferences, key):
                return
            try:
                notifications.set_preferences(replace(preferences, **{key: active}))
            except OSError:
                toggle.set_active(not active)
                error.set_visible(True)
            else:
                error.set_visible(False)

        for key, message in (
            ("desktop_notifications", "Desktop notifications"),
            ("allow_sound", "Allow sound"),
            ("respect_focus_mode", "Respect system Focus Mode"),
        ):
            description = Gtk.Label(xalign=0, wrap=True, max_width_chars=31)
            texts.bind(description.set_text, message)
            page.append(description)
            toggle = Gtk.Switch(active=getattr(notifications.preferences, key), halign=Gtk.Align.START)
            texts.bind(
                lambda text, control=toggle: control.update_property([Gtk.AccessibleProperty.LABEL], [text]),
                message,
            )
            toggle.connect("notify::active", changed, key)
            page.append(toggle)
        page.append(error)
        return page

    def _language_page(self, texts: TextBindings, refresh_language: Callable[[], None]) -> Gtk.Box:
        language = vertical_box(css="settings-page", spacing=4)
        language.append(texts.label("Choose a language"))
        search = Gtk.SearchEntry()
        texts.bind(lambda text: search.set_property("placeholder-text", text), "Search languages")
        language.append(search)
        choices = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE, css_classes=["language-list"])
        empty = texts.label("No matching languages", "language-muted")
        empty.set_wrap(True)
        choices.set_placeholder(empty)
        scroller = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        scroller.set_child(choices)
        language.append(scroller)
        error = label()
        error.set_wrap(True)
        language.append(error)

        application = self.get_application()
        options = {}

        def changed(choice: Gtk.CheckButton, locale: str) -> None:
            if choice.get_active() and locale != application.language:
                try:
                    application.set_language(locale)
                except OSError as problem:
                    options[application.language].set_active(True)
                    error.set_text(self.diagnostic(str(problem)))
                else:
                    error.set_text("")
                    refresh_language()

        for locale, names in i18n.LANGUAGES.items():
            native, english = names[:2]
            content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
            content.append(label(native))
            content.append(label(english, "language-muted"))
            choice = Gtk.CheckButton()
            choice.update_property([Gtk.AccessibleProperty.LABEL], [f"{native}, {english}"])
            if options:
                choice.set_group(next(iter(options.values())))
            choice.set_active(locale == application.language)
            options[locale] = choice
            choice.connect("toggled", changed, locale)
            layout = Gtk.Box(spacing=3)
            layout.append(choice)
            layout.append(content)
            row = Gtk.ListBoxRow(child=layout)
            row.locale = locale
            row.search_names = tuple(name.casefold() for name in names)
            choices.append(row)

        choices.connect("row-activated", lambda _list, row: options[row.locale].set_active(True))

        def matches(row: Gtk.ListBoxRow) -> bool:
            query = search.get_text().strip().casefold()
            return any(query in name for name in row.search_names)

        choices.set_filter_func(matches)
        search.connect("changed", lambda _entry: choices.invalidate_filter())
        return language

    def check_for_update(self, callback: UpdateCheckHandler | None = None) -> None:
        application = self.get_application()
        if callback is None and not application.automatic_updates:
            return
        if callback is not None:
            self._update_check_callback = callback
        if self._update_check_running:
            return
        self._pending_update = None
        self._update_check_running = True

        def complete(update: Update | None, problem: str | None) -> bool:
            self._update_check_running = False
            notify = self._update_check_callback
            self._update_check_callback = None
            if not self._closed:
                if notify is not None:
                    notify(update, problem)
                if update is not None and (notify is not None or application.automatic_updates):
                    self._pending_update = update
                    self._offer_update()
            return GLib.SOURCE_REMOVE

        def check() -> None:
            try:
                update = latest_update()
            except OSError as error:
                GLib.idle_add(complete, None, str(error))
            else:
                GLib.idle_add(complete, update, None)

        Thread(target=check, daemon=True).start()

    def _offer_update(self) -> bool:
        if self._closed or self._pending_update is None or self._dialog is not None or self._operation is not None:
            return GLib.SOURCE_REMOVE
        update = self._pending_update
        self._pending_update = None
        dialog, body = self._dialog_shell("Update Available")
        text = self.translate(
            "Version {version} is available. Install it and restart RadminVPN Linux?", version=update.version
        )
        message = label(text, "message-text")
        message.set_wrap(True)
        body.append(message)
        accept, later = self._dialog_footer(dialog, body, "Update", "Later")
        dialog.set_default_widget(later)
        dialog.set_focus(later)

        def update_application(_button: Gtk.Button) -> None:
            dialog.close()
            self._apply_update(update)

        accept.connect("clicked", update_application)
        dialog.present()
        return GLib.SOURCE_REMOVE

    def _apply_update(self, update: Update) -> None:
        dialog, body = self._dialog_shell("Updating RadminVPN Linux")
        dialog.set_deletable(False)
        spinner = Gtk.Spinner(spinning=True, halign=Gtk.Align.CENTER)
        body.append(spinner)
        text = self.translate("Downloading and installing version {version}…", version=update.version)
        message = label(text, "message-text")
        message.set_wrap(True)
        body.append(message)
        self._revision += 1
        self._operation = "update"
        self._operation_running = True
        self._sync()
        dialog.present()

        def done(launcher: Path | None, error: str | None) -> bool:
            self._operation_running = False
            self._operation = None
            dialog.set_deletable(True)
            dialog.close()
            if launcher is None:
                self._sync()
                self._fetch_status()
                self._message("Update Failed", self.diagnostic(error or "Could not install the update."))
            else:
                application = self.get_application()
                application.restart_launcher = launcher
                application.quit()
            return GLib.SOURCE_REMOVE

        def apply() -> None:
            try:
                launcher = install_update(update)
            except OSError as error:
                GLib.idle_add(done, None, str(error))
            else:
                GLib.idle_add(done, launcher, None)

        Thread(target=apply, daemon=True).start()

    def _dialog_shell(
        self, title: str, width: int = 296, *, texts: TextBindings | None = None
    ) -> tuple[Gtk.Window, Gtk.Box] | None:
        if self._dialog is not None:
            self._dialog.present()
            return None
        dialog = Gtk.Window(
            transient_for=self,
            modal=True,
            destroy_with_parent=True,
            resizable=False,
            default_width=width,
            css_classes=["vpn-dialog"],
        )
        self._dialog = dialog

        def closed(_window: Gtk.Window) -> bool:
            if self._operation == "update":
                return True
            self._dialog = None
            if self._pending_update is not None:
                GLib.idle_add(self._offer_update)
            return False

        dialog.connect("close-request", closed)
        keys = Gtk.EventControllerKey()

        def escape(_keys: Gtk.EventControllerKey, key: int, *_args: Any) -> bool:
            if key == Gdk.KEY_Escape:
                dialog.close()
                return True
            return False

        keys.connect("key-pressed", escape)
        dialog.add_controller(keys)
        texts = texts if texts is not None else TextBindings(self.translate)
        texts.bind(dialog.set_title, title)
        title_widget = texts.label(title, "dialog-title", ellipsize=True)
        title_widget.set_hexpand(True)
        dialog.set_titlebar(titlebar(dialog, title_widget, texts))
        body = vertical_box(css="dialog-body", spacing=7)
        dialog.set_child(body)
        return dialog, body

    def _dialog_footer(
        self, dialog: Gtk.Window, body: Gtk.Box, confirm_title: str, cancel_title: str | None = "Cancel"
    ) -> tuple[Gtk.Button, Gtk.Button | None]:
        footer = Gtk.Box(spacing=4, halign=Gtk.Align.END, css_classes=["dialog-footer"])
        confirm = Gtk.Button(label=self.translate(confirm_title), css_classes=["dialog-action"])
        footer.append(confirm)
        cancel = None
        if cancel_title is not None:
            cancel = button(self.translate(cancel_title), dialog.close, css="dialog-action")
            footer.append(cancel)
        body.append(footer)
        dialog.set_default_widget(confirm)
        return confirm, cancel

    def _rename(self) -> None:
        if self._operation is not None:
            return
        shell = self._dialog_shell("Change Name")
        if shell is None:
            return
        dialog, body = shell
        fields = Gtk.Grid(column_spacing=6, row_spacing=4)
        body.append(fields)
        entry = Gtk.Entry(text=self.status.name or self._initial_name, max_length=128)
        self._field(fields, 0, "Computer name:", entry)
        confirm, _cancel = self._dialog_footer(dialog, body, "OK")

        def accept(_widget: Gtk.Widget) -> None:
            name = entry.get_text()
            if not name:
                return
            dialog.close()
            if self.status.name is None:
                self._initial_name = name
                self._sync()
            else:
                self.run_command(("rename", "--", name))

        entry.connect("changed", lambda _entry: confirm.set_sensitive(bool(entry.get_text())))
        entry.connect("activate", accept)
        confirm.connect("clicked", accept)
        dialog.set_focus(entry)
        dialog.present()

    def _field(self, fields: Gtk.Grid, row: int, text: str, widget: Gtk.Widget) -> None:
        caption = label(self.translate(text), "field-label")
        caption.set_mnemonic_widget(widget)
        fields.attach(caption, 0, row, 1, 1)
        widget.set_hexpand(True)
        widget.set_valign(Gtk.Align.CENTER)
        fields.attach(widget, 1, row, 1, 1)

    def _network_form(self, action: str) -> None:
        if not self.can_edit_networks:
            return
        joining = action == "join"
        shell = self._dialog_shell(NETWORK_TITLES[action], 330 if joining else 296)
        if shell is None:
            return
        dialog, body = shell
        fields = Gtk.Grid(column_spacing=6, row_spacing=4, css_classes=["network-fields"])
        name = Gtk.Entry(max_length=128)
        password = Gtk.PasswordEntry()
        self._field(fields, 0, "Network name:", name)
        self._field(fields, 1, "Password:", password)
        repeated = None
        tabs = None
        catalog = None
        if joining:
            tab_panel = vertical_box(css="network-tabs")
            tabs = Gtk.Stack(vhomogeneous=False)
            tab_bar = Gtk.StackSwitcher(stack=tabs, halign=Gtk.Align.START)
            tabs.add_titled(fields, "private", self.translate("Private Network"))
            catalog = Catalog(self.backend, self.get_application().language)
            tabs.add_titled(catalog, "public", self.translate("Gaming Network"))
            tabs.set_visible_child_name("private")
            tab_panel.append(tab_bar)
            tab_panel.append(tabs)
            body.append(tab_panel)
        else:
            repeated = Gtk.PasswordEntry()
            self._field(fields, 2, "Confirm password:", repeated)
            body.append(fields)
        confirm, _cancel = self._dialog_footer(dialog, body, NETWORK_COMMANDS[action])

        def is_catalog() -> bool:
            return tabs is not None and tabs.get_visible_child_name() == "public"

        def validate(*_args: Any) -> None:
            if catalog is not None and is_catalog():
                confirm.set_sensitive(catalog.selection() is not None)
                return
            secret = password.get_text()
            matches = repeated is None or repeated.get_text() == secret
            confirm.set_sensitive(bool(name.get_text()) and 0 < len(secret) <= 256 and matches)

        def accept(_widget: Gtk.Widget) -> None:
            if not confirm.get_sensitive():
                return
            if catalog is not None and is_catalog():
                selected = catalog.selection()
                if selected is not None:
                    dialog.close()
                    self.run_command(("join", "--public", "--", selected))
                return
            network_name = name.get_text()
            secret = password.get_text()
            dialog.close()
            self.run_command((action, "--password-stdin", "--", network_name), password=secret)

        def clear(_window: Gtk.Window) -> bool:
            password.set_text("")
            if repeated is not None:
                repeated.set_text("")
            if catalog is not None:
                catalog.closed = True
            return False

        dialog.connect("close-request", clear)
        confirm.connect("clicked", accept)
        name.connect("changed", validate)
        name.connect("activate", lambda _entry: password.grab_focus())
        password.connect("changed", validate)
        if repeated is not None:
            password.connect("activate", lambda _entry: repeated.grab_focus())
            repeated.connect("changed", validate)
            repeated.connect("activate", accept)
        else:
            password.connect("activate", accept)
        if tabs is not None and catalog is not None:
            def switch(_tabs: Gtk.Stack, _property: Any) -> None:
                if is_catalog():
                    catalog.load()
                dialog.set_default_size(330, 320 if is_catalog() else 148)
                validate()

            tabs.connect("notify::visible-child-name", switch)
            catalog.search.connect("changed", validate)
            catalog.list.connect("row-selected", validate)
            catalog.list.connect("row-activated", lambda _list, _row: accept(confirm))
            dialog.set_default_size(330, 148)
        validate()
        dialog.set_focus(name)
        dialog.present()

    def properties(self, title: str, values: Sequence[tuple[str, str]]) -> None:
        shell = self._dialog_shell(title)
        if shell is None:
            return
        dialog, body = shell
        fields = Gtk.Grid(column_spacing=8, row_spacing=5)
        for i, (name, value) in enumerate(values):
            fields.attach(label(self.translate(name)), 0, i, 1, 1)
            field = label(value)
            field.set_width_chars(24)
            field.set_wrap(True)
            field.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            field.set_selectable(True)
            fields.attach(field, 1, i, 1, 1)
        body.append(fields)
        confirm, _cancel = self._dialog_footer(dialog, body, "OK", None)
        confirm.connect("clicked", lambda _button: dialog.close())
        dialog.present()

    def remove_network(self, name: str, *, delete: bool) -> None:
        if not self.can_edit_networks:
            return
        if delete:
            command, title, question = "delete", "Delete Network", 'Delete Network "{name}"?'
        else:
            command, title, question = "leave", "Leave Network", 'Leave Network "{name}"?'
        self.confirm(title, self.translate(question, name=name), lambda: self.run_command((command, "--", name)))

    def confirm(self, title: str, message: str, action: Callable[[], None]) -> None:
        shell = self._dialog_shell(title, 240)
        if shell is None:
            return
        dialog, body = shell
        content = Gtk.Box(spacing=10)
        warning = label("!", "confirm-warning")
        warning.set_xalign(0.5)
        warning.set_valign(Gtk.Align.START)
        content.append(warning)
        text = vertical_box(css="confirm-text", spacing=6)
        text.append(label(self.translate("Confirm Action"), "confirm-title"))
        question = label(message)
        question.set_wrap(True)
        question.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        text.append(question)
        content.append(text)
        body.append(content)
        confirm, cancel = self._dialog_footer(dialog, body, "Yes", "No")

        def accept(_button: Gtk.Button) -> None:
            dialog.close()
            action()

        confirm.connect("clicked", accept)
        dialog.set_default_widget(cancel)
        dialog.set_focus(cancel)
        dialog.present()

    def _message(self, title: str, message: str) -> None:
        shell = self._dialog_shell(title)
        if shell is None:
            return
        dialog, body = shell
        content = label(message, "message-text")
        content.set_wrap(True)
        content.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        body.append(content)
        confirm, _cancel = self._dialog_footer(dialog, body, "OK", None)
        confirm.connect("clicked", lambda _button: dialog.close())
        dialog.present()

    def _show_error(self, message: str) -> None:
        self._message("Error", self.diagnostic(message))


class Catalog(Gtk.Box):
    def __init__(self, backend: Backend, language: str):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=5, css_classes=["catalog"])
        self.backend = backend
        self.language = language
        self.closed = False
        self.loaded = False
        self.cursor = 0
        self._request_id = 0
        self._result_query: str | None = None
        self._seen: set[str] = set()
        self.search = Gtk.SearchEntry(placeholder_text=self.translate("Search networks"))
        self.search.connect("search-changed", self._new_query)
        self.append(self.search)
        columns = Gtk.Box(css_classes=["catalog-columns"])
        name = label(self.translate("Network name"))
        name.set_hexpand(True)
        columns.append(name)
        columns.append(label(self.translate("Members")))
        self.append(columns)
        self.list = Gtk.ListBox(css_classes=["catalog-list"])
        self.list.set_placeholder(label(self.translate("No networks"), "catalog-status"))
        scroller = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, min_content_height=146)
        scroller.set_child(self.list)
        self.append(scroller)
        status_row = Gtk.Box()
        self.status = label(style="catalog-status", ellipsize=True)
        self.status.set_hexpand(True)
        status_row.append(self.status)
        self.more = button(self.translate("More…"), lambda: self._fetch(self.cursor), css="dialog-action")
        self.more.set_visible(False)
        status_row.append(self.more)
        self.append(status_row)

    def translate(self, message: str) -> str:
        return i18n.translate(self.language, message)

    def selection(self) -> str | None:
        row = self.list.get_selected_row()
        if row is not None and self._result_query == self.search.get_text():
            return row.network_name
        return None

    def load(self) -> None:
        if not self.loaded:
            self._new_query(self.search)

    def _new_query(self, _search: Gtk.SearchEntry) -> None:
        self.loaded = True
        self._seen.clear()
        while row := self.list.get_row_at_index(0):
            self.list.remove(row)
        self._fetch(0)

    def _fetch(self, cursor: int) -> None:
        self._request_id += 1
        request_id = self._request_id
        query = self.search.get_text()
        self.status.set_text(self.translate("Searching…"))
        self.more.set_visible(False)

        def complete(result: dict[str, Any] | None, error: str | None) -> None:
            if self.closed or request_id != self._request_id:
                return
            if error is not None:
                detail = i18n.diagnostic(self.language, error)
                self.status.set_text(detail)
                self.status.set_tooltip_text(detail)
                return
            try:
                networks = result["networks"]
                self.cursor = int(result["cursor"])
                self._result_query = query
                for network in networks:
                    name = network["name"]
                    if name not in self._seen:
                        self._add_network(name, network["members"])
                        self._seen.add(name)
            except (KeyError, TypeError, ValueError):
                self.status.set_text(i18n.diagnostic(self.language, INVALID_RESPONSE))
                return
            self.status.set_text("")
            self.status.set_tooltip_text(None)
            self.more.set_visible(self.cursor > 0 and self.cursor != cursor)

        args = ("search", "--cursor", str(cursor), "--", query) if query else ("search", "--cursor", str(cursor))
        self.backend.request(args, complete)

    def _add_network(self, name: str, members: int) -> None:
        content = Gtk.Box(spacing=5, css_classes=["catalog-row"])
        title = label(name, ellipsize=True)
        title.set_hexpand(True)
        content.append(title)
        content.append(label(str(members)))
        row = Gtk.ListBoxRow(child=content)
        row.network_name = name
        row.set_tooltip_text(name)
        self.list.append(row)


class Application(Gtk.Application):
    def __init__(self, state_dir: str | None):
        flags = Gio.ApplicationFlags(0) if state_dir is None else Gio.ApplicationFlags.NON_UNIQUE
        super().__init__(application_id=APP_ID, flags=flags)
        self.backend = Backend(state_dir)
        self.notifications = DesktopNotifications(self.backend.directory, APP_ID, APP_TITLE)
        self.restart_launcher: Path | None = None
        self.theme_file = self.backend.directory / "theme.json"
        try:
            theme = private_json(self.theme_file, 64)
        except (OSError, ValueError):
            theme = None
        self.theme = theme if theme in THEMES else "Dark"
        self.language_file = self.backend.directory / "language.json"
        try:
            language = private_json(self.language_file, 64)
        except (OSError, ValueError):
            language = None
        self.language = language if isinstance(language, str) and language in i18n.LANGUAGES else i18n.DEFAULT_LANGUAGE
        self.automatic_updates_file = self.backend.directory / "updates.json"
        try:
            automatic_updates = private_json(self.automatic_updates_file, 64)
        except (OSError, ValueError):
            automatic_updates = None
        self.automatic_updates = automatic_updates is not False

    def do_startup(self) -> None:
        Gtk.Application.do_startup(self)
        provider = Gtk.CssProvider()
        provider.load_from_path(str(Path(__file__).with_name("style.css")))
        display = Gdk.Display.get_default()
        if display is not None:
            self.light_style = Gtk.CssProvider()
            self.light_style.load_from_path(str(Path(__file__).with_name("light.css")))
            Gtk.StyleContext.add_provider_for_display(display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
            self.apply_theme()

    def set_theme(self, theme: str) -> None:
        if theme != self.theme:
            save_private_json(self.theme_file, theme)
            self.theme = theme
            self.apply_theme()

    def set_language(self, language: str) -> None:
        if language != self.language:
            save_private_json(self.language_file, language)
            self.language = language

    def set_automatic_updates(self, enabled: bool) -> None:
        if enabled != self.automatic_updates:
            save_private_json(self.automatic_updates_file, enabled)
            self.automatic_updates = enabled

    def translate(self, message: str, **values: str) -> str:
        return i18n.translate(self.language, message, **values)

    def notify_member_join(self, joined: MemberJoin) -> None:
        summary = self.translate(
            "{member} joined the network “{network}”", member=joined.member, network=joined.network,
        )
        self.notifications.send(summary, joined.occurred_at)

    def notify_message(self, event: dict[str, Any]) -> None:
        sender = f"{event['author']} ({event['network']})" if event["network"] else event["author"]
        text = " ".join(event["text"].split())
        self.notifications.send(f"{sender}: {text if len(text) <= 160 else text[:159] + '…'}", event["occurred_at"])

    def diagnostic(self, message: str | None) -> str | None:
        return i18n.diagnostic(self.language, message)

    def apply_theme(self) -> None:
        display = Gdk.Display.get_default()
        settings = Gtk.Settings.get_for_display(display)
        modern = settings.find_property("gtk-interface-color-scheme") is not None
        if modern:
            name = "gtk-interface-color-scheme"
            values = {"Light": Gtk.InterfaceColorScheme.LIGHT, "Dark": Gtk.InterfaceColorScheme.DARK}
        else:
            name = "gtk-application-prefer-dark-theme"
            values = {"Light": False, "Dark": True}
        if self.theme == "Auto":
            settings.reset_property(name)
            dark = settings.get_property(name) == values["Dark"] or settings.get_property("gtk-theme-name").lower().endswith("-dark")
        else:
            settings.set_property(name, values[self.theme])
            dark = self.theme == "Dark"
        Gtk.StyleContext.remove_provider_for_display(display, self.light_style)
        if not dark:
            Gtk.StyleContext.add_provider_for_display(display, self.light_style, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1)

    def do_activate(self) -> None:
        window = self.get_active_window()
        if window is None:
            window = MainWindow(self, self.backend)
            window.check_for_update()
        window.present()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=APP_TITLE)
    parser.add_argument("--state-dir", help="VPN state directory")
    options = parser.parse_args(argv)
    application = Application(options.state_dir)
    status = application.run([sys.argv[0]])
    if application.restart_launcher is not None:
        launcher = application.restart_launcher
        args = ["--state-dir", str(application.backend.directory)] if options.state_dir is not None else []
        try:
            os.execv(launcher, [str(launcher), *args])
        except OSError as error:
            print(error, file=sys.stderr)
            return 1
    return status


if __name__ == "__main__":
    raise SystemExit(main())
