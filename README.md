# RadminVPN Linux

RadminVPN Linux is a native client for Radmin VPN networks with a GTK4 interface modeled on the Windows app. You can join private and gaming networks, create your own networks, and manage members.

The client connects to Famatech's servers and uses a Linux TAP adapter for virtual Ethernet. It tries direct UDP or TCP first and falls back to Relay/TCP when a direct connection is unavailable.

Tested with Radmin VPN 2.1.4952.2 for Windows. Built-in chat and Radmin Viewer integration are pending.

## Install on Arch Linux

```sh
git clone https://github.com/eyecrasher0/radminvpn-linux.git
cd radminvpn-linux
makepkg -si
```

Open **RadminVPN Linux** and authorize creation of the virtual adapter. Your desktop session needs a running Polkit authentication agent.

## Experimental Linux builds

On Debian, install the package with `sudo apt install ./radminvpn-linux_0.2.1-1_all.deb`.

For the portable build, extract the archive and run `./install.sh` and `./install.sh --tap-helper`. It requires Python 3.11+, GTK4, PyGObject, cryptography, OpenSSL with `libcrypto.so.3`, iproute2, iputils, and Polkit.

Testing on other Linux distributions is welcome. Send test results or get in touch via [EyeCrasher](https://guns.lol/eyecrasher).

Licensed under [GPL-3.0-only](LICENSE).
