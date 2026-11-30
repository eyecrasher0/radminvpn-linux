#!/usr/bin/python3 -IS

import asyncio
import errno
import fcntl
import os
import re
import socket
import struct
import sys
from array import array
from contextlib import suppress
from ipaddress import IPv4Address, IPv4Network


_VPN_NETWORK = IPv4Network("26.0.0.0/8")
_INTERFACE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,14}")
_MTU = 1500
_IP_PATHS = ("/usr/bin/ip", "/usr/sbin/ip", "/sbin/ip", "/bin/ip")

_LEGACY_IOCTL_ARCHES = ("alpha", "mips", "parisc", "powerpc", "ppc", "sparc")
_TUNSETIFF = 0x800454CA if os.uname().machine.startswith(_LEGACY_IOCTL_ARCHES) else 0x400454CA
_TAP_FLAGS = 0x0002 | 0x1000 | 0x8000
FD_MESSAGE = b"radminvpn-tap"


def validate(ipv4: str, name: str) -> IPv4Address:
    if not isinstance(name, str) or not _INTERFACE_NAME.fullmatch(name):
        raise ValueError("Invalid TAP interface name")
    if not isinstance(ipv4, str) or len(ipv4) > 15:
        raise ValueError("Expected an IPv4 address")
    address = IPv4Address(ipv4)
    if address not in _VPN_NETWORK or address in (
        _VPN_NETWORK.network_address,
        _VPN_NETWORK.broadcast_address,
    ):
        raise ValueError("TAP requires a host address in 26.0.0.0/8")
    return address


def mac_for_address(address: IPv4Address) -> bytes:
    return b"\x02\x1a" + address.packed


async def create_device(address: IPv4Address, name: str) -> int:
    ip = next((path for path in _IP_PATHS if os.access(path, os.X_OK)), None)
    if ip is None:
        raise FileNotFoundError(errno.ENOENT, "TAP setup requires iproute2")

    fd = os.open("/dev/net/tun", os.O_RDWR | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        ifreq = struct.pack("=16sH22x", name.encode("ascii"), _TAP_FLAGS)
        fcntl.ioctl(fd, _TUNSETIFF, ifreq)

        mac = mac_for_address(address).hex(":")
        commands = (
            ("-4", "address", "add", f"{address}/{_VPN_NETWORK.prefixlen}", "broadcast", "+", "dev", name),
            ("link", "set", "dev", name, "mtu", str(_MTU), "address", mac, "up"),
        )
        for arguments in commands:
            await _run_ip(ip, *arguments)
    except BaseException:
        os.close(fd)
        raise
    return fd


async def _run_ip(*command: str) -> None:
    process = await asyncio.create_subprocess_exec(
        *command,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
        cwd="/",
        env={"LC_ALL": "C"},
    )
    try:
        _, errors = await asyncio.wait_for(process.communicate(), timeout=5)
    except BaseException as error:
        with suppress(ProcessLookupError):
            process.kill()
        await process.communicate()
        if isinstance(error, asyncio.TimeoutError):
            raise TimeoutError(errno.ETIMEDOUT, "iproute2 timed out configuring the TAP") from error
        raise

    if process.returncode:
        detail = errors.decode("utf-8", errors="replace").strip()
        raise OSError(errno.EIO, detail or f"ip exited with status {process.returncode}")


def main() -> int:
    try:
        if os.geteuid() != 0:
            raise PermissionError(errno.EACCES, "TAP helper requires administrator authorization")
        if len(sys.argv) != 3:
            raise ValueError("Expected the TAP interface name and IPv4 address")
        name, ipv4 = sys.argv[1:]
        address = validate(ipv4, name)
        caller = os.environ.get("PKEXEC_UID", "")
        if not caller.isascii() or not caller.isdecimal():
            raise PermissionError(errno.EACCES, "TAP helper requires a Polkit caller")

        with socket.socket(fileno=1) as channel:
            if channel.family != socket.AF_UNIX or channel.type != socket.SOCK_SEQPACKET:
                raise ValueError("Expected a private Unix socket on stdout")
            credentials = struct.Struct("=iII")
            peer_pid, peer_uid, _ = credentials.unpack(
                channel.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, credentials.size)
            )
            if peer_pid != os.getppid() or peer_uid != int(caller):
                raise PermissionError(errno.EACCES, "TAP helper socket does not match the caller")
            channel.set_inheritable(False)

            fd = asyncio.run(create_device(address, name))
            try:
                rights = [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array("i", [fd]))]
                if channel.sendmsg([FD_MESSAGE], rights, socket.MSG_DONTWAIT) != len(FD_MESSAGE):
                    raise OSError(errno.EIO, "Could not send the TAP descriptor")
            finally:
                os.close(fd)
    except (OSError, ValueError) as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
