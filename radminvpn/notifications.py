from collections.abc import Callable
from dataclasses import asdict, dataclass, fields
import os
from pathlib import Path
from time import monotonic

from gi.repository import Gio, GLib

from .storage import private_directory, private_json, save_private_json


NOTIFICATION_BUS = "org.freedesktop.Notifications"
NOTIFICATION_PATH = "/org/freedesktop/Notifications"
GNOME_SETTINGS = "org.gnome.desktop.notifications"


@dataclass(frozen=True)
class NotificationPreferences:
    desktop_notifications: bool = True
    allow_sound: bool = True
    respect_focus_mode: bool = False

    @classmethod
    def load(cls, path: Path) -> "NotificationPreferences":
        try:
            private_directory(path.parent, create=False)
            payload = private_json(path, 1024)
        except (OSError, ValueError, RecursionError):
            payload = None
        if not isinstance(payload, dict):
            return cls()
        return cls(**{
            field.name: payload[field.name]
            for field in fields(cls)
            if type(payload.get(field.name)) is bool
        })


def gnome_focus_settings() -> Gio.Settings | None:
    desktops = os.environ.get("XDG_CURRENT_DESKTOP", "").casefold().split(":")
    if "gnome" not in desktops:
        return None
    schemas = Gio.SettingsSchemaSource.get_default()
    schema = schemas.lookup(GNOME_SETTINGS, True) if schemas is not None else None
    if schema is None or not schema.has_key("show-banners"):
        return None
    return Gio.Settings.new_full(schema, None, None)


def check_noctalia_focus(connection: Gio.DBusConnection, checked: Callable[[bool], None]) -> None:
    executable = GLib.find_program_in_path("noctalia")
    if executable is None:
        checked(False)
        return

    def identified(source: Gio.DBusConnection, result: Gio.AsyncResult) -> None:
        try:
            info = source.call_finish(result).unpack()
        except GLib.Error:
            info = ()
        if info[:2] != ("noctalia", "noctalia-dev"):
            checked(False)
            return
        try:
            process = Gio.Subprocess.new(
                [executable, "msg", "notification-dnd-status"],
                Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_SILENCE,
            )
        except GLib.Error:
            checked(False)
            return

        cancellable = Gio.Cancellable()

        def expire() -> bool:
            nonlocal timeout
            timeout = 0
            cancellable.cancel()
            process.force_exit()
            return GLib.SOURCE_REMOVE

        def finished(command: Gio.Subprocess, task: Gio.AsyncResult) -> None:
            if timeout:
                GLib.source_remove(timeout)
            try:
                _, stdout, _ = command.communicate_utf8_finish(task)
            except GLib.Error:
                checked(False)
            else:
                checked(command.get_successful() and stdout.strip() == "on")

        timeout = GLib.timeout_add(750, expire)
        process.communicate_utf8_async(None, cancellable, finished)

    connection.call(
        NOTIFICATION_BUS, NOTIFICATION_PATH, NOTIFICATION_BUS, "GetServerInformation",
        None, GLib.VariantType.new("(ssss)"), Gio.DBusCallFlags.NO_AUTO_START, 1000, None, identified,
    )


class DesktopNotifications:
    def __init__(self, directory: Path, app_id: str, app_name: str):
        self._path = directory / "notifications.json"
        self.preferences = NotificationPreferences.load(self._path)
        self._app_id = app_id
        self._app_name = app_name
        self._gnome_settings = gnome_focus_settings()
        self._enabled_at = 0.0

    def set_preferences(self, preferences: NotificationPreferences) -> None:
        if preferences != self.preferences:
            save_private_json(self._path, asdict(preferences))
            if preferences.desktop_notifications and not self.preferences.desktop_notifications:
                self._enabled_at = monotonic()
            self.preferences = preferences

    def _enabled_for(self, occurred_at: float) -> bool:
        return self.preferences.desktop_notifications and occurred_at >= self._enabled_at

    def send(self, summary: str, occurred_at: float) -> None:
        if not self._enabled_for(occurred_at):
            return
        summary = " ".join(summary.replace("\0", " ").split())

        def notify(connection: Gio.DBusConnection, inhibited: bool = False) -> None:
            if not self._enabled_for(occurred_at) or (self.preferences.respect_focus_mode and inhibited):
                return
            hints = {
                "desktop-entry": GLib.Variant("s", self._app_id),
                "suppress-sound": GLib.Variant("b", not self.preferences.allow_sound),
            }
            if self.preferences.allow_sound:
                hints["sound-name"] = GLib.Variant("s", "message-new-instant")
            payload = GLib.Variant("(susssasa{sv}i)", (
                self._app_name, 0, self._app_id, summary, "", [], hints, -1,
            ))
            connection.call(
                NOTIFICATION_BUS, NOTIFICATION_PATH, NOTIFICATION_BUS, "Notify",
                payload, None, Gio.DBusCallFlags.NONE, 1500,
            )

        def focus_checked(connection: Gio.DBusConnection, result: Gio.AsyncResult) -> None:
            try:
                state = connection.call_finish(result).unpack()[0]
            except GLib.Error:
                state = None
            if self.preferences.respect_focus_mode and state is None and self._enabled_for(occurred_at):
                check_noctalia_focus(connection, lambda inhibited: notify(connection, inhibited))
            else:
                notify(connection, inhibited=state is True)

        def connected(_source: Gio.DBusConnection | None, result: Gio.AsyncResult) -> None:
            try:
                connection = Gio.bus_get_finish(result)
            except GLib.Error:
                return
            if not self._enabled_for(occurred_at):
                return
            if not self.preferences.respect_focus_mode:
                notify(connection)
                return
            if self._gnome_settings is not None and not self._gnome_settings.get_boolean("show-banners"):
                return
            connection.call(
                NOTIFICATION_BUS, NOTIFICATION_PATH, "org.freedesktop.DBus.Properties", "Get",
                GLib.Variant("(ss)", (NOTIFICATION_BUS, "Inhibited")), GLib.VariantType.new("(v)"),
                Gio.DBusCallFlags.NO_AUTO_START, 1000, None, focus_checked,
            )

        Gio.bus_get(Gio.BusType.SESSION, None, connected)
