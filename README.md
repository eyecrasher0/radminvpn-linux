# RadminVPN Linux

RadminVPN Linux is a native client for Radmin VPN networks with a GTK4 interface modeled on the Windows app. You can join private and gaming networks, create your own networks, and manage members.

The client connects to Famatech's servers and uses a Linux TAP adapter for virtual Ethernet. It tries direct UDP or TCP first and falls back to Relay/TCP when a direct connection is unavailable.

Tested with Radmin VPN 2.1.4952.2 for Windows.

**Chat** works with Windows users: network and private conversations, history, delivery and read marks, blocking, and messages sent while you were offline.

**Gaming networks** have a built-in packet filter. It blocks file sharing, remote access, database, and other sensitive ports between members. Members who share an enabled private network with you are not filtered.

**Shared Folders** opens the peer's SMB location in your desktop file manager. **Full Control**, **View Only**, and **File Transfer** use the optional native Radmin Compatible Viewer in `PATH` and a Radmin Server account with Radmin authentication. [Viewer releases](https://github.com/hassidan/radmin-compatible-viewer/releases)

**System → Settings → Advanced** contains the automatic update switch and HTTP CONNECT proxy settings. Applying a new proxy reconnects the current VPN session. The proxy applies to VPN control and TCP relay connections. **Notifications** controls desktop alerts for new network members, sound, and system Focus Mode where supported.

## Install

```sh
curl -fsSL https://raw.githubusercontent.com/eyecrasher0/radminvpn-linux/main/get.sh | sh
```

The script picks the package for your distribution, checks its SHA-256 checksum, and asks for your password to install it.

| System | Package |
| --- | --- |
| Arch Linux and derivatives | `radminvpn-linux-arch.pkg.tar.zst` |
| Debian 12+, Ubuntu 24.04+ and derivatives | `radminvpn-linux-debian.deb` |
| Fedora, openSUSE | `radminvpn-linux-portable.tar.gz` |
| Other x86_64 systems | `radminvpn-linux-x86_64.AppImage` |

Add options after `sh -s --`: `--cli` installs only the terminal client, `--appimage` and `--portable` choose the format.

You can also download a package from [GitHub Releases](https://github.com/eyecrasher0/radminvpn-linux/releases/latest). Install the Debian package with `sudo apt install ./radminvpn-linux-debian.deb`. Make the AppImage executable and open it. On Arch Linux, you can build from source with `makepkg -si`.

Open **RadminVPN Linux** and authorize creation of the virtual adapter. Your desktop session needs a running Polkit authentication agent.

At startup, the app checks [GitHub Releases](https://github.com/eyecrasher0/radminvpn-linux/releases/latest). You can also use **System → Settings → Updates → Check for Updates**. If a newer release has a compatible package, the app asks before downloading and installing it. Starting with 0.2.6, updates restart the window and keep the running VPN session active. System package updates use Polkit.

## Terminal

Run `radminvpn` to open the terminal interface with networks, members, and chat. Press `?` for the keys.

Commands work without the interface:

```sh
radminvpn up
radminvpn join "My network"
radminvpn status
radminvpn chat "My network" "Hello"
radminvpn down
```

`radminvpn --help` lists every command. Add `--json` before the command for scripts. The VPN stays connected after you close the terminal.

## Build packages

`python3 packaging/build.py` creates every package in `.build`. Pass `deb`, `arch`, `portable`, or `appimage` to build one. It requires `bsdtar`, `makepkg` for Arch packages, and `glib-compile-schemas` for the AppImage.

The portable build requires Python 3.11+, GTK4, PyGObject with Cairo support, PyCryptodome in the `Cryptodome` namespace, PycURL, iproute2, iputils, and Polkit. Extract it and run `./install.sh` and `./install.sh --tap-helper`.

Testing on other Linux distributions is welcome. Send test results or get in touch via [EyeCrasher](https://guns.lol/eyecrasher).

Licensed under [GPL-3.0-only](LICENSE).
