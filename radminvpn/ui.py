from __future__ import annotations

import argparse
import json
import os
import socket
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from threading import Thread
from typing import Any

import gi

gi.require_version("Gdk", "4.0")
gi.require_version("Gtk", "4.0")
from gi.repository import Gdk, Gio, GLib, GObject, Gtk, Pango

from .storage import default_directory, private_json, save_private_json
from .update import Update, install_update, latest_update, restart_service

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
class Status:
    state: str = "offline"
    name: str | None = None
    ip: str | None = None
    tap: bool = False
    message: str | None = None
    networks: tuple[Network, ...] = ()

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


class Backend:
    def __init__(self, state_dir: str | None):
        self.state_dir = state_dir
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


def window_control(text: str, action: Callable[[], None]) -> Gtk.Button:
    glyph = Gtk.DrawingArea(content_width=14, content_height=14, halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)

    def draw(_widget, ctx, width: int, height: int) -> None:
        ctx.translate(width / 2, height / 2)
        color = glyph.get_style_context().get_color()
        ctx.set_source_rgba(color.red, color.green, color.blue, color.alpha)
        ctx.set_line_width(1.3)
        if text == "Minimize":
            ctx.move_to(-4, 0)
            ctx.line_to(4, 0)
        else:
            ctx.move_to(-3.5, -3.5)
            ctx.line_to(3.5, 3.5)
            ctx.move_to(3.5, -3.5)
            ctx.line_to(-3.5, 3.5)
        ctx.stroke()

    glyph.set_draw_func(draw)
    control = Gtk.Button(child=glyph, css_classes=["window-control", text.lower()])
    control.update_property([Gtk.AccessibleProperty.LABEL], [text])
    control.set_tooltip_text(text)
    control.connect("clicked", lambda _button: action())
    return control


def titlebar(window: Gtk.Window, title: Gtk.Widget, *, main: bool = False) -> Gtk.WindowHandle:
    header = Gtk.WindowHandle(css_classes=["vpn-header"] if main else ["vpn-header", "dialog-header"])
    layout = Gtk.CenterBox()
    controls = Gtk.Box(spacing=1)
    if main:
        controls.append(window_control("Minimize", window.minimize))
    close = window_control("Close", window.close)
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
    def __init__(self, child: Gtk.Widget, description: str, *classes: str):
        super().__init__(child=child, has_frame=False, css_classes=["vpn-menu", *classes])
        self.update_property([Gtk.AccessibleProperty.LABEL], [description])
        self.popup_panel = Gtk.Popover(has_arrow=False, css_classes=["vpn-popover"])
        self.items = vertical_box(css="menu-items")
        self.popup_panel.set_child(self.items)
        self.set_popover(self.popup_panel)

    def add(self, text: str, action: Callable[[], None] | None = None, key: str = "") -> Gtk.Button:
        item_content = Gtk.Box(spacing=10)
        title = label(text)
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
        self._last_peers: tuple[Peer, ...] | None = None
        self._peer_menus: list[tuple[Peer, Gtk.Button, Gtk.Button, Gtk.Button]] = []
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

        menu = Menu(asset("chat.svg", 12, 12), "Network Actions", "network-menu")
        menu.add("Open Chat")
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
                ("Role:", access),
                ("Members:", str(len(self.network.peers))),
                ("Status:", "Enabled" if self.network.enabled else "Disabled"),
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
            for peer in network.peers:
                self.peers.append(self._peer_row(peer))
            self._last_peers = network.peers
        self.sync_actions()

    def sync_actions(self) -> None:
        can_edit = self.window.can_edit_networks
        for item in (self.enable, self.disable, self.leave, self.delete):
            item.set_sensitive(can_edit)
        for peer, ping, admin, kick in self._peer_menus:
            ping.set_sensitive(can_edit and self.window.status.tap and self.network.enabled and peer.online)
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
        menu = Menu(body, peer.name, "peer-menu")
        menu.set_tooltip_text(peer.transport or ("Online" if peer.online else "Offline"))
        menu.attach_context(menu, lambda: self.window.select_network(self))
        menu.add("Copy IP Address", lambda: self.window.copy(peer.ip))
        menu.separator()
        ping = menu.add("Ping", lambda: self.window.ping(peer.ip))
        menu.separator()
        kick = menu.add("Remove", lambda: self._member_action("kick", peer))
        admin = menu.add(
            "Revoke Admin Rights" if peer.role == "admin" else "Grant Admin Rights",
            lambda: self._member_action("revoke-admin" if peer.role == "admin" else "grant-admin", peer),
        )
        menu.separator()
        menu.add("Properties", lambda: self._peer_properties(peer))
        self._peer_menus.append((peer, ping, admin, kick))
        return menu

    def _member_action(self, command: str, peer: Peer) -> None:
        title = {
            "kick": "Remove Member",
            "grant-admin": "Grant Admin Rights",
            "revoke-admin": "Revoke Admin Rights",
        }[command]
        self.window.confirm(
            title,
            f"{title} ({peer.name})?",
            lambda: self.window.run_command((command, "--", self.network.name, peer.ip)),
        )

    def _peer_properties(self, peer: Peer) -> None:
        state = "Online" if peer.online else "Offline"
        fields = [("Name:", peer.name), ("IP address:", peer.ip), ("Status:", state)]
        if peer.transport:
            fields.append(("Connection:", peer.transport))
        self.window.properties("Properties", fields)


class MainWindow(Gtk.ApplicationWindow):
    def __init__(self, application: Gtk.Application, backend: Backend):
        super().__init__(
            application=application,
            title=APP_TITLE,
            default_width=266,
            default_height=368,
            resizable=False,
            css_classes=["vpn-window"],
        )
        self.backend = backend
        self.status = Status()
        self._initial_name = socket.gethostname()
        self._closed = False
        self._status_pending = False
        self._status_queued = False
        self._operation: str | None = None
        self._operation_running = False
        self._revision = 0
        self._dialog: Gtk.Window | None = None
        self._pending_update: Update | None = None
        self._cards: dict[str, NetworkCard] = {}
        self._selected: NetworkCard | None = None
        self._power_connected = False
        self.connect("close-request", self._closing)

        logo = asset("title.svg", 120, 23)
        logo.update_property([Gtk.AccessibleProperty.LABEL], ["Radmin VPN"])
        self.set_titlebar(titlebar(self, logo, main=True))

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
        tip.set_label_widget(label("Tip:", "network-tip-title"))
        hint = Gtk.Label(
            label="Join the same network to play or chat with a friend",
            wrap=True,
            max_width_chars=37,
            justify=Gtk.Justification.CENTER,
            css_classes=["network-tip-text"],
        )
        tip.set_child(hint)
        empty.append(tip)
        actions = vertical_box(css="network-empty-actions", spacing=5)
        actions.set_halign(Gtk.Align.CENTER)
        self.create_button = button(NETWORK_TITLES["create"], lambda: self._network_form("create"), css="dialog-action")
        self.join_button = button(NETWORK_TITLES["join"], lambda: self._network_form("join"), css="dialog-action")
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
            ("close", "<Primary>q", self.close),
        )
        for name, key, callback in shortcuts:
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", lambda _action, _target, invoke=callback: invoke())
            self.add_action(action)
            application.set_accels_for_action(f"win.{name}", [key])
        self._sync()
        self._poll_source = GLib.timeout_add_seconds(4, self._poll)
        self._fetch_status()
        self.connect("notify::is-active", self._enable_resize)

    def _enable_resize(self, _window: Gtk.Window, _property: Any) -> None:
        if self.is_active():
            self.set_resizable(True)

    def _menubar(self) -> Gtk.Box:
        strip = Gtk.Box(css_classes=["menubar"])
        system = Menu(label("System"), "System", "bar-menu")
        system.add("Change Name", self._rename)
        system.add("Settings", self._settings)
        system.separator()
        system.add("Exit", self.close)
        strip.append(system)
        network = Menu(label("Network"), "Network", "bar-menu")
        self.create_item = network.add(NETWORK_TITLES["create"], lambda: self._network_form("create"), "Ins")
        self.join_item = network.add(NETWORK_TITLES["join"], lambda: self._network_form("join"), "+")
        strip.append(network)
        help_menu = Menu(label("Help"), "Help", "bar-menu")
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
        chat = Menu(asset("chat.svg", 12, 12), "Chat", "chat-menu")
        chat.add("Open Chat")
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
        self.device.set_tooltip_text("Change Name")
        self.device.connect("clicked", lambda _button: self._rename())
        identity.append(self.device)
        self.address = label(style="address", ellipsize=True)
        self.copy_address = Gtk.Button(child=self.address, halign=Gtk.Align.FILL, css_classes=["identity-action"])
        self.copy_address.set_tooltip_text("Copy IP Address")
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
        return False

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
                if error is None:
                    try:
                        self.status = Status.from_reply(result or {})
                    except (TypeError, KeyError, ValueError):
                        error = INVALID_RESPONSE
                if error is not None:
                    self.status = Status(state="error", name=self.status.name, message=error)
                self._sync()
                self._offer_update()
            if self._status_queued:
                self._fetch_status()

        self.backend.request(("status",), refreshed)

    def _sync(self) -> None:
        state = self.status.state
        status_text = STATUS_LABELS[state]
        if self._operation == "connect":
            state, status_text = "connecting", STATUS_LABELS["connecting"]
        elif self._operation == "disconnect":
            state, status_text = "connecting", "Disconnecting…"
        connected = state in ("online", "connecting")
        power_action = "Turn Off" if connected else "Turn On"
        if self._power_connected != connected:
            self._power_connected = connected
            self.power_background.set_filename(str(ASSETS / ("power.svg" if connected else "power-off.svg")))
        self.power.set_css_classes(["power-button", "is-on" if connected else "is-off"])
        self.power_text.set_text("ON" if connected else "OFF")
        self.power.set_sensitive(self._operation is None)
        self.power.set_tooltip_text(power_action)
        self.power.update_property([Gtk.AccessibleProperty.LABEL], [power_action])
        self.status_text.set_css_classes(["connection-status", f"is-{state}"])
        self.status_text.set_text(status_text)
        status_detail = self.status.message
        if state == "online" and not self.status.tap and not status_detail:
            status_detail = "The VPN adapter is inactive."
        self.status_text.set_tooltip_text(status_detail)
        self.address.set_text(self.status.ip or "")
        self.copy_address.set_sensitive(bool(self.status.ip))
        self.device_text.set_text(self.status.name or self._initial_name)
        self.device.set_sensitive(self._operation is None)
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
    ) -> None:
        if self._operation is not None:
            return
        if args[0] not in {"connect", "disconnect", "rename"} and not self.can_edit_networks:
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
                self._show_error(error)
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

    def _open_url(self, address: str) -> None:
        try:
            Gio.AppInfo.launch_default_for_uri(address)
        except GLib.Error as error:
            self._show_error(error.message)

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
        log.get_buffer().set_text(text or "No VPN activity has been recorded.")
        scroller.set_child(log)
        body.append(scroller)
        dialog.present()

    def _settings(self) -> None:
        shell = self._dialog_shell("Settings", 329)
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
        appearance.append(label("Choose your color theme"))
        application = self.get_application()
        options = {}
        error = label()
        error.set_wrap(True)

        def changed(choice: Gtk.CheckButton, theme: str) -> None:
            if choice.get_active():
                try:
                    application.set_theme(theme)
                except OSError as problem:
                    error.set_text(str(problem))
                    options[application.theme].set_active(True)
                else:
                    error.set_text("")

        for theme in THEMES:
            choice = Gtk.CheckButton(label=theme)
            if options:
                choice.set_group(next(iter(options.values())))
            choice.set_active(theme == application.theme)
            options[theme] = choice
            appearance.append(choice)
            choice.connect("toggled", changed, theme)
        appearance.append(error)
        stack.add_titled(appearance, "theme", "Theme")
        language = vertical_box(css="settings-page", spacing=4)
        language.append(label("Language"))
        language.append(label("English"))
        stack.add_titled(language, "language", "Language")
        dialog.present()

    def check_for_update(self) -> None:
        def check() -> None:
            update = latest_update()
            if update is not None:
                GLib.idle_add(self._update_found, update)

        Thread(target=check, daemon=True).start()

    def _update_found(self, update: Update) -> bool:
        self._pending_update = update
        return self._offer_update()

    def _offer_update(self) -> bool:
        if self._closed or self._pending_update is None or self._dialog is not None or self._operation is not None:
            return GLib.SOURCE_REMOVE
        update = self._pending_update
        self._pending_update = None
        dialog, body = self._dialog_shell("Update Available")
        message = label(f"Version {update.version} is available. Install it and restart RadminVPN Linux?", "message-text")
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
        message = label(f"Downloading and installing version {update.version}…", "message-text")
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
                self._message("Update Failed", error or "Could not install the update.")
            else:
                application = self.get_application()
                application.restart_launcher = launcher
                application.quit()
            return GLib.SOURCE_REMOVE

        def apply() -> None:
            try:
                launcher = install_update(update)
                restart_service(launcher, self.backend.state_dir)
            except OSError as error:
                GLib.idle_add(done, None, str(error))
            else:
                GLib.idle_add(done, launcher, None)

        Thread(target=apply, daemon=True).start()

    def _dialog_shell(self, title: str, width: int = 296) -> tuple[Gtk.Window, Gtk.Box] | None:
        if self._dialog is not None:
            self._dialog.present()
            return None
        dialog = Gtk.Window(
            title=title,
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
        title_widget = label(title, "dialog-title", ellipsize=True)
        title_widget.set_hexpand(True)
        dialog.set_titlebar(titlebar(dialog, title_widget))
        body = vertical_box(css="dialog-body", spacing=7)
        dialog.set_child(body)
        return dialog, body

    def _dialog_footer(
        self, dialog: Gtk.Window, body: Gtk.Box, confirm_title: str, cancel_title: str | None = "Cancel"
    ) -> tuple[Gtk.Button, Gtk.Button | None]:
        footer = Gtk.Box(spacing=4, halign=Gtk.Align.END, css_classes=["dialog-footer"])
        confirm = Gtk.Button(label=confirm_title, css_classes=["dialog-action"])
        footer.append(confirm)
        cancel = None
        if cancel_title is not None:
            cancel = button(cancel_title, dialog.close, css="dialog-action")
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

    @staticmethod
    def _field(fields: Gtk.Grid, row: int, text: str, widget: Gtk.Widget) -> None:
        caption = label(text, "field-label")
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
            tabs.add_titled(fields, "private", "Private Network")
            catalog = Catalog(self.backend)
            tabs.add_titled(catalog, "public", "Gaming Network")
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
            fields.attach(label(name), 0, i, 1, 1)
            field = label(value)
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
        title = "Delete Network" if delete else "Leave Network"
        command = "delete" if delete else "leave"
        self.confirm(title, f'{title} "{name}"?', lambda: self.run_command((command, "--", name)))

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
        text.append(label("Confirm Action", "confirm-title"))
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
        self._message("Error", message)


class Catalog(Gtk.Box):
    def __init__(self, backend: Backend):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=5, css_classes=["catalog"])
        self.backend = backend
        self.closed = False
        self.loaded = False
        self.cursor = 0
        self._request_id = 0
        self._result_query: str | None = None
        self._seen: set[str] = set()
        self.search = Gtk.SearchEntry(placeholder_text="Search networks")
        self.search.connect("search-changed", self._new_query)
        self.append(self.search)
        columns = Gtk.Box(css_classes=["catalog-columns"])
        name = label("Network name")
        name.set_hexpand(True)
        columns.append(name)
        columns.append(label("Members"))
        self.append(columns)
        self.list = Gtk.ListBox(css_classes=["catalog-list"])
        self.list.set_placeholder(label("No networks", "catalog-status"))
        scroller = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, min_content_height=146)
        scroller.set_child(self.list)
        self.append(scroller)
        status_row = Gtk.Box()
        self.status = label(style="catalog-status", ellipsize=True)
        self.status.set_hexpand(True)
        status_row.append(self.status)
        self.more = button("More…", lambda: self._fetch(self.cursor), css="dialog-action")
        self.more.set_visible(False)
        status_row.append(self.more)
        self.append(status_row)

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
        self.status.set_text("Searching…")
        self.more.set_visible(False)

        def complete(result: dict[str, Any] | None, error: str | None) -> None:
            if self.closed or request_id != self._request_id:
                return
            if error is not None:
                self.status.set_text(error)
                self.status.set_tooltip_text(error)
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
                self.status.set_text(INVALID_RESPONSE)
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
        flags = Gio.ApplicationFlags.NON_UNIQUE if state_dir else Gio.ApplicationFlags.DEFAULT_FLAGS
        super().__init__(application_id=APP_ID, flags=flags)
        self.backend = Backend(state_dir)
        self.restart_launcher: Path | None = None
        self.theme_file = self.backend.directory / "theme.json"
        try:
            theme = private_json(self.theme_file, 64)
        except (OSError, ValueError):
            theme = None
        self.theme = theme if theme in THEMES else "Dark"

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
        args = ["--state-dir", options.state_dir] if options.state_dir is not None else []
        try:
            os.execv(launcher, [str(launcher), *args])
        except OSError as error:
            print(error, file=sys.stderr)
            return 1
    return status


if __name__ == "__main__":
    raise SystemExit(main())
