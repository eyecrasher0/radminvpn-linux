import asyncio
import errno
import os
import socket
import stat
from array import array
from contextlib import suppress
from dataclasses import dataclass
from ipaddress import IPv4Address
from pathlib import Path

from ._tap_helper import FD_MESSAGE, create_device, mac_for_address, validate


_PKEXEC = "/usr/bin/pkexec"
_HELPER = Path("/usr/libexec/radminvpn-tap")


@dataclass(slots=True)
class Tap:
    name: str
    fd: int
    mac: bytes

    @classmethod
    async def open(cls, ipv4: str, name: str = "rvpn0") -> "Tap":
        address = validate(ipv4, name)
        if os.geteuid() == 0:
            fd = await create_device(address, name)
        else:
            fd = await _open_with_pkexec(address, name)
        return cls(name=name, fd=fd, mac=mac_for_address(address))

    def close(self) -> None:
        if self.fd >= 0:
            fd, self.fd = self.fd, -1
            os.close(fd)

    def read(self) -> bytes:
        return os.read(self.fd, 65536)

    def write(self, frame: bytes) -> None:
        if os.write(self.fd, frame) != len(frame):
            raise OSError(errno.EIO, "Short Ethernet frame write to TAP")


async def _open_with_pkexec(address: IPv4Address, name: str) -> int:
    try:
        helper = _HELPER.lstat()
    except FileNotFoundError as error:
        raise FileNotFoundError(errno.ENOENT, f"Install the TAP helper at {_HELPER}") from error
    parent = _HELPER.parent.stat()
    if (
        not stat.S_ISREG(helper.st_mode)
        or helper.st_uid != 0
        or helper.st_mode & 0o022
        or parent.st_uid != 0
        or parent.st_mode & 0o022
        or not os.access(_HELPER, os.X_OK)
    ):
        raise PermissionError(errno.EACCES, f"TAP helper requires a root-owned installation at {_HELPER}")
    if not os.access(_PKEXEC, os.X_OK):
        raise FileNotFoundError(errno.ENOENT, "TAP setup requires Polkit (pkexec)")

    receiving, sending = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    with receiving, sending:
        process = await asyncio.create_subprocess_exec(
            _PKEXEC,
            str(_HELPER),
            name,
            str(address),
            stdout=sending,
            stderr=asyncio.subprocess.PIPE,
        )
        sending.close()
        try:
            _, errors = await process.communicate()
        except asyncio.CancelledError:
            receiving.close()
            with suppress(ProcessLookupError, PermissionError):
                process.terminate()
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(process.wait(), timeout=12)
            raise

        detail = errors.decode("utf-8", errors="replace").strip()
        if process.returncode == 126:
            raise PermissionError(errno.ECANCELED, "TAP setup authorization was dismissed")
        if process.returncode == 127:
            raise PermissionError(errno.EACCES, detail or "TAP setup authorization failed")
        if process.returncode != 0:
            raise OSError(errno.EIO, detail or f"TAP helper exited with status {process.returncode}")

        return _receive_descriptor(receiving)


def _receive_descriptor(channel: socket.socket) -> int:
    descriptors = array("i")
    try:
        message, ancillary, flags, _ = channel.recvmsg(
            len(FD_MESSAGE),
            socket.CMSG_SPACE(descriptors.itemsize),
            socket.MSG_CMSG_CLOEXEC | socket.MSG_DONTWAIT,
        )
    except BlockingIOError as error:
        raise OSError(errno.EPROTO, "TAP helper exited without sending a descriptor") from error

    for level, kind, data in ancillary:
        if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
            descriptors.frombytes(data[:len(data) - len(data) % descriptors.itemsize])
    if message == FD_MESSAGE and len(descriptors) == 1 and not flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC):
        return descriptors[0]

    for fd in descriptors:
        os.close(fd)
    raise OSError(errno.EPROTO, "TAP helper returned an invalid descriptor message")
