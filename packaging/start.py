import os
from pathlib import Path
import tempfile

root = Path(os.environ["APPDIR"]) / "usr"
libraries = root / "lib/x86_64-linux-gnu"
inherited = dict(os.environ)
with tempfile.TemporaryDirectory(prefix="radminvpn-") as directory:
    cache = Path(directory) / "loaders.cache"
    cache.write_text((root / "share/loaders.cache").read_text().replace("@ROOT@", str(root)))
    data = os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share"
    os.environ.update({
        "GI_TYPELIB_PATH": str(libraries / "girepository-1.0"),
        "GSETTINGS_SCHEMA_DIR": str(root / "share/glib-2.0/schemas"),
        "GIO_MODULE_DIR": str(libraries / "gio/modules"),
        "GTK_PATH": str(libraries / "gtk-4.0"),
        "GDK_PIXBUF_MODULE_FILE": str(cache),
        "XDG_DATA_DIRS": f"{data}:{root / 'share'}",
    })

    import gi

    gi.require_version("GdkPixbuf", "2.0")
    gi.require_version("Gtk", "4.0")
    from gi.repository import GdkPixbuf, Gio, GLib, Gtk

    GdkPixbuf.Pixbuf.new_from_file(str(root / "lib/radminvpn-linux/radminvpn/assets/shield.svg"))
    Gio.SettingsSchemaSource.get_default()
    Gio.Vfs.get_default()
    GLib.get_system_data_dirs()
    Gtk.init_check()
for name in ("GI_TYPELIB_PATH", "GSETTINGS_SCHEMA_DIR", "GIO_MODULE_DIR", "GTK_PATH", "GDK_PIXBUF_MODULE_FILE", "XDG_DATA_DIRS"):
    if name in inherited:
        os.environ[name] = inherited[name]
    else:
        os.environ.pop(name, None)

from radminvpn.ui import main

raise SystemExit(main())
