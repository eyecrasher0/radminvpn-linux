import argparse
from contextlib import contextmanager
from datetime import datetime
import getpass
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import threading
import time

from . import __version__
from .cli import call_service, execute, start_service
from .storage import default_directory

PKTTYAGENT = "/usr/bin/pkttyagent"
WATCH_SECONDS = 25


class Failure(Exception):
    pass


def invoke(directory, command, **values):
    reply = execute(directory, {"command": command, **values})
    if not reply["ok"]:
        raise Failure(reply["error"])
    return reply["result"]


def chat_request(directory, command, **values):
    try:
        reply = call_service(directory, {"command": command, **values}, WATCH_SECONDS + 20)
    except (FileNotFoundError, ConnectionRefusedError):
        raise Failure("Connect to the VPN first") from None
    if not reply["ok"]:
        raise Failure(reply["error"])
    return reply["result"]


def printable(text):
    return "".join(char if char.isprintable() else " " for char in text or "")


def service_process(directory):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(3)
        connection.connect(str(directory / "control.sock"))
        return struct.unpack("3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[0]


@contextmanager
def authorization(directory):
    if os.geteuid() == 0 or not sys.stdin.isatty() or not os.access(PKTTYAGENT, os.X_OK):
        yield
        return
    agent = subprocess.Popen([PKTTYAGENT, "--fallback", "--process", str(service_process(directory))])
    try:
        time.sleep(0.3)
        yield
    finally:
        agent.terminate()
        agent.wait()


def network_password(args, *, confirm=False):
    if args.password_stdin:
        password = sys.stdin.read(4097).removesuffix("\n").removesuffix("\r")
    elif sys.stdin.isatty():
        password = getpass.getpass("Network password: ")
        if confirm and password != getpass.getpass("Repeat password: "):
            raise Failure("The passwords do not match")
    else:
        raise Failure("Use --password-stdin to read the password from standard input")
    if not 1 <= len(password) <= 256 or "\0" in password:
        raise Failure("Enter a network password between 1 and 256 characters")
    return password


def show_status(status):
    state = status["state"].capitalize()
    if status.get("message"):
        state = f"{state} ({printable(status['message'])})"
    print(f"Status:  {state}")
    print(f"Name:    {printable(status['name']) or '-'}")
    print(f"Address: {status['ip'] or '-'}")
    show_networks(status["networks"])


def show_networks(networks):
    for network in networks:
        notes = [network["role"]] + ([] if network["enabled"] else ["disabled"])
        print(f"\n{printable(network['name'])} [{', '.join(notes)}]")
        width = max((len(printable(peer["name"])) for peer in network["peers"]), default=0)
        for peer in network["peers"]:
            details = peer["transport"] or ("Online" if peer["online"] else "Offline")
            role = f"  {peer['role']}" if peer["role"] != "member" else ""
            print(f"  {'●' if peer['online'] else '○'} {printable(peer['name']):<{width}}  {peer['ip']:<15}  {details}{role}")


def resolve_peer(directory, value, network=None):
    peers = {
        peer["ip"]: peer["name"]
        for entry in invoke(directory, "status")["networks"] if network in (None, entry["name"])
        for peer in entry["peers"]
    }
    if value in peers:
        return value
    matches = [address for address, name in peers.items() if name.casefold() == value.casefold()]
    if len(matches) == 1:
        return matches[0]
    raise Failure("Several members have this name. Use an IPv4 address" if matches else f"Member not found: {value}")


def connect_service(directory, name=None, no_tap=False):
    current = invoke(directory, "status")
    if current["state"] not in ("online", "connecting"):
        try:
            call_service(directory, {"command": "status"})
        except (FileNotFoundError, ConnectionRefusedError):
            start_service(directory)
    with authorization(directory):
        invoke(directory, "connect", name=name, no_tap=no_tap)
        deadline = time.monotonic() + 120
        while (status := invoke(directory, "status"))["state"] == "connecting" and time.monotonic() < deadline:
            time.sleep(0.3)
    if status["state"] != "online":
        raise Failure(status.get("message") or "Could not connect to the VPN")
    return status


def find_conversation(directory, target):
    conversations = chat_request(directory, "chat-watch", wait=0)["conversations"]
    matches = [entry for entry in conversations if target.casefold() == entry["name"].casefold()]
    groups = [entry for entry in matches if entry["kind"] == "group"]
    if len(groups) == 1:
        return groups[0]["id"]
    if not groups:
        try:
            address = resolve_peer(directory, target)
        except Failure:
            if len(matches) == 1:
                return matches[0]["id"]
            raise
        return chat_request(directory, "chat-open", ip=address)["id"]
    raise Failure("Several conversations have this name")


def format_entry(entry):
    moment = datetime.fromtimestamp(entry["time"]).strftime("%Y-%m-%d %H:%M")
    author = printable(entry["author"])
    if entry["kind"] != "message":
        return f"{moment}  * {author} {'created the chat' if entry['kind'] == 'started' else 'joined'}"
    return f"{moment}  {author}: {printable(entry['text'])}"


class ChatSession:
    def __init__(self, directory, conversation):
        self.directory = directory
        self.conversation = conversation
        self.shown = set()

    def refresh(self, limit=None):
        history = chat_request(self.directory, "chat-history", id=self.conversation)
        entries = [entry for entry in history["entries"] if entry["id"] not in self.shown]
        for entry in entries[-limit:] if limit else entries:
            print(format_entry(entry), flush=True)
        self.shown.update(entry["id"] for entry in entries)
        if history["unread_through"] is not None:
            chat_request(self.directory, "chat-read", id=self.conversation, through=history["unread_through"])

    def follow(self):
        session = revision = None
        try:
            while True:
                update = chat_request(
                    self.directory, "chat-watch", session=session, revision=revision, wait=WATCH_SECONDS
                )
                session, revision = update["session"], update["revision"]
                self.refresh()
        except (Failure, OSError) as error:
            print(f"Chat stopped: {error}", file=sys.stderr)
            os._exit(1)


def chat(directory, args):
    if args.target is None:
        conversations = chat_request(directory, "chat-watch", wait=0)["conversations"]
        if args.json:
            return conversations
        for entry in conversations:
            unread = f"  {entry['unread']} unread" if entry["unread"] else ""
            print(f"{entry['kind']:<8} {printable(entry['name'])}{unread}")
        if not conversations:
            print("No conversations")
        return None
    conversation = find_conversation(directory, args.target)
    if args.message:
        chat_request(directory, "chat-send", id=conversation, text=" ".join(args.message))
        return None
    if args.json:
        return chat_request(directory, "chat-history", id=conversation)["entries"]
    session = ChatSession(directory, conversation)
    session.refresh(args.lines)
    if not sys.stdin.isatty():
        return None
    print("Type a message and press Enter. Press Ctrl+D to leave.", file=sys.stderr)
    threading.Thread(target=session.follow, daemon=True).start()
    while True:
        try:
            line = input()
        except (EOFError, KeyboardInterrupt):
            return None
        if line.strip():
            try:
                chat_request(directory, "chat-send", id=conversation, text=line)
            except Failure as error:
                print(error, file=sys.stderr)


def search(directory, args):
    result = invoke(directory, "search", query=args.query, cursor=0)
    if args.json:
        return result
    for network in result["networks"]:
        print(f"{network['members']:>5}  {printable(network['name'])}")
    if not result["networks"]:
        print("No networks found")
    return None


def update(_directory, _args):
    from .update import install_update, latest_update

    available = latest_update()
    if available is None:
        print("No updates available")
        return None
    print(f"Installing {available.version}…")
    install_update(available)
    print("Updated. The running VPN session stays connected.")
    return None


def build_parser():
    parser = argparse.ArgumentParser(prog="radminvpn", description="Radmin VPN networks in the terminal",
                                     epilog="Run radminvpn without a command to open the terminal interface.")
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--json", action="store_true", help="print machine-readable results")
    parser.add_argument("--state-dir", type=Path, default=default_directory(), help="profile directory")
    commands = parser.add_subparsers(dest="command", metavar="COMMAND")
    commands.add_parser("status", help="show the connection, networks and members")
    entry = commands.add_parser("up", aliases=["connect"], help="connect to the VPN")
    entry.add_argument("--name", help="your name on Radmin VPN")
    entry.add_argument("--no-tap", action="store_true", help="connect without a network adapter")
    commands.add_parser("down", aliases=["disconnect"], help="disconnect from the VPN")
    for command, text in (("join", "join a network"), ("create", "create a private network")):
        entry = commands.add_parser(command, help=text)
        entry.add_argument("network")
        entry.add_argument("--password-stdin", action="store_true", help="read the password from standard input")
        if command == "join":
            entry.add_argument("--gaming", action="store_true", help="join a gaming network without a password")
    for command, text in (
        ("leave", "leave a network"), ("delete", "delete your network"), ("enable", "enable a network"),
        ("disable", "disable a network"),
    ):
        commands.add_parser(command, help=text).add_argument("network")
    commands.add_parser("rename", help="change your name").add_argument("name")
    for command, text in (
        ("kick", "remove a member"), ("grant-admin", "make a member an administrator"),
        ("revoke-admin", "remove administrator rights"),
    ):
        entry = commands.add_parser(command, help=text)
        entry.add_argument("network")
        entry.add_argument("member", help="name or IPv4 address")
    commands.add_parser("search", help="find gaming networks").add_argument("query", nargs="?", default="")
    commands.add_parser("ping", help="ping a member").add_argument("member", help="name or IPv4 address")
    entry = commands.add_parser("chat", help="list conversations, read or send messages")
    entry.add_argument("target", nargs="?", metavar="NETWORK_OR_MEMBER")
    entry.add_argument("message", nargs="*", help="send this text and exit")
    entry.add_argument("-n", "--lines", type=int, default=20, help="messages to show first")
    commands.add_parser("update", help="install the latest release")
    return parser


def dispatch(directory, args):
    command = {"connect": "up", "disconnect": "down"}.get(args.command, args.command)
    if command in ("status", "up"):
        status = invoke(directory, "status") if command == "status" else connect_service(directory, args.name, args.no_tap)
        if args.json:
            return status
        show_status(status)
        return None
    if command == "down":
        return invoke(directory, "disconnect")
    if command == "join" and args.gaming:
        return invoke(directory, "join", name=args.network, public=True)
    if command in ("join", "create"):
        return invoke(directory, command, name=args.network, password=network_password(args, confirm=command == "create"))
    if command in ("leave", "delete", "enable", "disable"):
        return invoke(directory, command, name=args.network)
    if command == "rename":
        return invoke(directory, "rename", name=args.name)
    if command in ("kick", "grant-admin", "revoke-admin"):
        target = resolve_peer(directory, args.member, args.network)
        return invoke(directory, command, name=args.network, target=target)
    if command == "ping":
        return invoke(directory, "ping", ip=resolve_peer(directory, args.member))
    return {"chat": chat, "search": search, "update": update}[command](directory, args)


def main():
    parser = build_parser()
    args = parser.parse_args()
    directory = args.state_dir.expanduser().absolute()
    if args.command is None:
        if args.json or not sys.stdin.isatty() or not sys.stdout.isatty():
            parser.error("choose a command")
        from .terminal import run

        run(directory)
        return 0
    try:
        result = dispatch(directory, args)
    except KeyboardInterrupt:
        return 130
    except (Failure, OSError, ValueError) as error:
        if args.json:
            print(json.dumps({"ok": False, "result": None, "error": str(error)}, ensure_ascii=False))
        else:
            print(f"radminvpn: {error}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps({"ok": True, "result": result, "error": None}, ensure_ascii=False))
    elif args.command == "ping" and result is not None:
        print(result["reply"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
