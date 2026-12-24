import argparse
import json
import os
from pathlib import Path
import select
import signal
import socket
import struct
import subprocess
import sys
import time

from . import __version__
from .storage import default_directory, private_directory, read_identity


MAX_REPLY = 8 * 1024 * 1024


def call_service(directory, request, timeout=40, *, restart_idle=False):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(timeout)
        connection.connect(str(directory / "control.sock"))
        credentials = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        pid, uid, _ = struct.unpack("3i", credentials)
        if uid != os.getuid():
            raise PermissionError("The VPN service must run as the current user")
        connection.sendall(json.dumps(request, ensure_ascii=False).encode() + b"\n")
        with connection.makefile("rb") as reader:
            reply = reader.readline(MAX_REPLY + 1)
    if not reply.endswith(b"\n") or len(reply) > MAX_REPLY:
        raise OSError("Invalid response from the VPN service")
    data = json.loads(reply)
    if data["ok"] and data.get("version") != __version__:
        if request["command"] == "disconnect":
            retire_service(pid, directory)
        elif restart_idle and data["result"]["state"] in {"offline", "error"}:
            if not retire_service(pid, directory):
                raise OSError("Could not stop the previous VPN service")
    return data


def retire_service(pid, directory):
    try:
        descriptor = os.pidfd_open(pid)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    try:
        if select.select([descriptor], [], [], 0)[0]:
            return True
        arguments = Path(f"/proc/{pid}/cmdline").read_bytes().rstrip(b"\0").split(b"\0")
        if arguments[1:] != [b"-m", b"radminvpn.service", b"--state-dir", os.fsencode(directory)]:
            return False
        signal.pidfd_send_signal(descriptor, signal.SIGTERM)
        return bool(select.select([descriptor], [], [], 2)[0])
    except (FileNotFoundError, ProcessLookupError):
        return True
    except OSError:
        return False
    finally:
        os.close(descriptor)


def offline(directory):
    identity = read_identity(directory)
    return {
        "state": "offline",
        "name": identity.name if identity else None,
        "ip": identity.ip if identity else None,
        "tap": False,
        "message": None,
        "networks": [],
    }


def start_service(directory):
    private_directory(directory)
    subprocess.Popen(
        [sys.executable, "-m", "radminvpn.service", "--state-dir", str(directory)],
        cwd=Path(__file__).resolve().parent.parent,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds="APPIMAGE" not in os.environ,
    )
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            call_service(directory, {"command": "status"}, timeout=1)
        except (FileNotFoundError, ConnectionRefusedError):
            time.sleep(0.08)
        else:
            return
    raise OSError("The VPN service failed to start")


def request_for(args):
    request = {"command": args.command}
    if getattr(args, "member_joins", False):
        request["member_joins"] = True
    if hasattr(args, "name"):
        request["name"] = args.name
    if getattr(args, "password_stdin", False):
        password = sys.stdin.read(4097).removesuffix("\n").removesuffix("\r")
        if not 1 <= len(password) <= 256 or "\0" in password:
            raise ValueError("Enter a network password between 1 and 256 characters")
        request["password"] = password
    if args.command == "connect":
        request["no_tap"] = args.no_tap
    if args.command == "ping":
        request["ip"] = args.ip
    if args.command == "search":
        request.update(query=args.query, cursor=args.cursor)
    if getattr(args, "public", False):
        request["public"] = True
    if hasattr(args, "target"):
        request["target"] = args.target
    return request


def execute(directory, request):
    command = request["command"]
    try:
        if command == "connect":
            call_service(directory, {"command": "status"}, restart_idle=True)
        if command == "reconnect":
            current = call_service(directory, {"command": "status"})
            if current.get("version") != __version__:
                return reconnect_older_service(directory, current)
        return call_service(directory, request)
    except (FileNotFoundError, ConnectionRefusedError):
        if command in ("status", "reconnect"):
            return {"ok": True, "result": offline(directory), "error": None}
        if command == "disconnect":
            return {"ok": True, "result": None, "error": None}
        if command not in ("connect", "rename"):
            raise OSError("Connect to the VPN first")
    start_service(directory)
    return call_service(directory, request)


def reconnect_older_service(directory, current):
    if not current["ok"] or current["result"]["state"] not in ("online", "connecting"):
        return current
    dropped = call_service(directory, {"command": "disconnect"})
    if not dropped["ok"]:
        return dropped
    status = current["result"]
    return execute(directory, {
        "command": "connect",
        "name": status.get("name"),
        "no_tap": status.get("message") == "Test mode without a network adapter",
    })


def main():
    parser = argparse.ArgumentParser(description="RadminVPN Linux")
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--state-dir", type=Path, default=default_directory())
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status").add_argument("--member-joins", action="store_true", help=argparse.SUPPRESS)
    connect = commands.add_parser("connect")
    connect.add_argument("--name")
    connect.add_argument("--no-tap", action="store_true", help="test the server connection without Linux TAP")
    commands.add_parser("disconnect")
    commands.add_parser("reconnect")
    for command in ("join", "create", "leave", "delete", "rename", "enable", "disable"):
        entry = commands.add_parser(command)
        entry.add_argument("name")
        if command == "join":
            mode = entry.add_mutually_exclusive_group(required=True)
            mode.add_argument("--public", action="store_true")
            mode.add_argument("--password-stdin", action="store_true")
        if command == "create":
            entry.add_argument("--password-stdin", action="store_true", required=True)
    for command in ("kick", "grant-admin", "revoke-admin"):
        entry = commands.add_parser(command)
        entry.add_argument("name", metavar="NETWORK")
        entry.add_argument("target", metavar="PEER_IPV4")
    search = commands.add_parser("search")
    search.add_argument("query", nargs="?", default="")
    search.add_argument("--cursor", type=int, default=0)
    commands.add_parser("ping").add_argument("ip")
    args = parser.parse_args()

    try:
        reply = execute(args.state_dir.expanduser().absolute(), request_for(args))
    except (OSError, ValueError) as error:
        reply = {"ok": False, "result": None, "error": str(error)}
    if args.json:
        print(json.dumps(reply, ensure_ascii=False))
    elif reply["ok"]:
        if reply["result"] is not None:
            print(json.dumps(reply["result"], ensure_ascii=False, indent=2))
    else:
        print(reply["error"], file=sys.stderr)
    return 0 if reply["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
