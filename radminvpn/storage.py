from dataclasses import asdict, dataclass
import ipaddress
import json
import os
from pathlib import Path
import stat
import tempfile


def default_directory():
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    return state / "radminvpn-linux"


def private_directory(directory, *, create=True):
    if create:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise OSError("The VPN profile must be owned by the current user")
    if info.st_mode & 0o077:
        raise OSError("The VPN profile directory must have mode 0700")


@dataclass(frozen=True)
class Identity:
    rid: int
    ip: str
    home: str
    credential: str
    name: str

    def __post_init__(self):
        if type(self.rid) is not int or not 0 < self.rid < 2**64:
            raise ValueError("Invalid device ID")
        if ipaddress.IPv4Address(self.ip).packed[0] != 26:
            raise ValueError("Invalid VPN address")
        home = ipaddress.IPv4Address(self.home)
        if home.is_multicast or home.is_unspecified:
            raise ValueError("Invalid server address")
        if not self.credential or not self.name:
            raise ValueError("The device profile is corrupted")


def read_identity(directory):
    payload = private_json(directory / "identity.json", 16 * 1024)
    return None if payload is None else Identity(**payload)


def private_json(path, limit):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "r", encoding="utf-8") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise OSError("The profile file must be owned by the current user with no access for others")
        payload = handle.read(limit + 1)
    if len(payload) > limit:
        raise ValueError("The profile file is too large")
    return json.loads(payload)


def save_identity(directory, identity):
    save_private_json(directory / "identity.json", asdict(identity))


def disabled_networks(directory):
    payload = private_json(directory / "networks.json", 64 * 1024)
    if payload is None:
        return set()
    if not isinstance(payload, list) or any(not isinstance(key, str) or len(key) != 32 for key in payload):
        raise ValueError("The VPN network settings are corrupted")
    return set(payload)


def save_private_json(path, payload):
    private_directory(path.parent)
    fd, filename = tempfile.mkstemp(dir=path.parent, prefix=f".{path.stem}.")
    temporary = Path(filename)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(path)
        dir_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        temporary.unlink(missing_ok=True)
