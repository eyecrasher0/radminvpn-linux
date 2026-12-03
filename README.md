# RadminVPN Linux

RadminVPN Linux is a native client for Radmin VPN networks with a GTK4 interface modeled on the Windows app. You can join private and gaming networks, create your own networks, and manage members.

The client connects to Famatech's servers and uses a Linux TAP adapter for virtual Ethernet. It tries direct UDP or TCP first and falls back to Relay/TCP when a direct connection is unavailable.

Tested with Radmin VPN 2.1.4952.2 for Windows. Built-in chat is pending.

**Shared Folders** opens the peer's SMB location in your desktop file manager. **Full Control**, **View Only**, and **File Transfer** use the optional native Radmin Compatible Viewer in `PATH` and a Radmin Server account with Radmin authentication. [Viewer releases](https://github.com/hassidan/radmin-compatible-viewer/releases)

**System → Settings → Advanced** contains the automatic update switch and HTTP CONNECT proxy settings. Applying a new proxy reconnects the current VPN session. The proxy applies to VPN control and TCP relay connections. **Notifications** controls desktop alerts for new network members, sound, and system Focus Mode where supported.

## Install on Arch Linux

```sh
git clone https://github.com/eyecrasher0/radminvpn-linux.git
cd radminvpn-linux
makepkg -si
```

Open **RadminVPN Linux** and authorize creation of the virtual adapter. Your desktop session needs a running Polkit authentication agent.

At startup, the app checks [GitHub Releases](https://github.com/eyecrasher0/radminvpn-linux/releases/latest). You can also use **System → Settings → Updates → Check for Updates**. If a newer release has a compatible package, the app asks before downloading and installing it. Starting with 0.2.6, updates restart the window and keep the running VPN session active. System package updates use Polkit.

## Experimental Linux builds

On Debian, download the Debian package from GitHub Releases and install it with `sudo apt install ./radminvpn-linux-debian.deb`.

For the portable build, extract the archive and run `./install.sh` and `./install.sh --tap-helper`. It requires Python 3.11+, GTK4, PyGObject with Cairo support, PyCryptodome in the `Cryptodome` namespace, iproute2, iputils, and Polkit. HTTP proxying requires PycURL.

Testing on other Linux distributions is welcome. Send test results or get in touch via [EyeCrasher](https://guns.lol/eyecrasher).

Licensed under [GPL-3.0-only](LICENSE).
