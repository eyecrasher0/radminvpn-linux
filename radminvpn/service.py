import argparse
import asyncio
import contextlib
import dataclasses
import fcntl
from ipaddress import IPv4Address
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import signal
import socket
import struct

from .codec import ProtocolError
from . import __version__
from .proxy import read_proxy
from .storage import private_directory, read_identity, save_identity


log = logging.getLogger("radminvpn.service")


class Service:
    def __init__(self, directory):
        self.directory = directory
        self.identity = read_identity(directory)
        self.state = "offline"
        self.message = None
        self.client = None
        self.connection = None
        self.connection_name = None
        self.actions = asyncio.Lock()
        self.no_tap = False

    def status(self, *, include_member_joins=False):
        status = {
            "state": self.state,
            "message": self.message,
            "name": self.identity.name if self.identity else None,
            "ip": self.identity.ip if self.identity else None,
            "tap": bool(self.client and self.client.tap),
            "networks": self.client.networks() if self.client else [],
        }
        if include_member_joins and self.client is not None and self.state == "online":
            status["member_join_session"] = self.client.member_join_session
            status["member_joins"] = list(self.client.member_joins)
        return status

    async def run_connection(self, name, no_tap):
        self.state = "connecting"
        self.message = None
        try:
            from .client import VpnClient
            from .control import register

            proxy = read_proxy(self.directory)
            connection_options = {"proxy": proxy} if proxy.enabled else {}
            if proxy.enabled:
                self.message = f"Connecting via proxy {proxy.endpoint}"
            if self.identity is None:
                log.info("Registering this device")
                identity = await asyncio.wait_for(register(name, **connection_options), timeout=30)
                save_identity(self.directory, identity)
                self.identity = identity
                log.info("VPN registration completed")
            async with VpnClient(self.identity, no_tap=no_tap, directory=self.directory, **connection_options) as client:
                self.client = client
                self.state = "online"
                self.message = "Test mode without a network adapter" if no_tap else None
                log.info("Connected to the VPN")
                await client.wait()
                self.state = "error"
                self.message = "Lost connection to the server"
                log.warning("%s", self.message)
        except (ProtocolError, OSError, ValueError, ImportError) as error:
            self.state = "error"
            self.message = str(error) or "The VPN server did not respond in time"
            log.warning("Connection failed: %s", self.message)
        finally:
            self.client = None

    def start(self, name, no_tap):
        self.state = "connecting"
        self.message = None
        self.connection_name = name
        self.no_tap = no_tap
        self.connection = asyncio.create_task(self.run_connection(name, no_tap))

    async def disconnect(self):
        if self.connection is not None:
            self.connection.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.connection
            self.connection = None
            log.info("Disconnected from the VPN")
        self.state = "offline"
        self.message = None

    async def dispatch(self, data):
        if not isinstance(data, dict):
            raise ValueError("Invalid VPN command")
        command = data.get("command")
        if command == "status":
            return self.status(include_member_joins=data.get("member_joins") is True)
        if isinstance(command, str) and command.startswith("chat-"):
            return await self.chat(command, data)
        async with self.actions:
            if command == "connect":
                if self.connection is None or self.connection.done():
                    name = data.get("name") or socket.gethostname()
                    validate_name(name)
                    self.start(name, data.get("no_tap") is True)
                return self.status()
            if command == "disconnect":
                await self.disconnect()
                return None
            if command == "reconnect":
                if self.connection is not None and not self.connection.done():
                    name = self.identity.name if self.identity is not None else self.connection_name
                    await self.disconnect()
                    self.start(name, self.no_tap)
                return self.status()
            if command == "rename":
                if self.identity is None:
                    raise ValueError("Choose a name when you first connect")
                name = data.get("name")
                validate_name(name)
                rename = dataclasses.replace(self.identity, name=name)
                save_identity(self.directory, rename)
                self.identity = rename
                if self.connection is not None and not self.connection.done():
                    await self.disconnect()
                    self.start(name, self.no_tap)
                return {"name": name}
            if self.client is None:
                raise ValueError("Connect to the VPN first")
            if command == "ping":
                return await self.client.ping(data.get("ip"))
            if command == "search":
                query = data.get("query", "")
                cursor = data.get("cursor", 0)
                validate_network_text(query, query=True)
                if type(cursor) is not int or not 0 <= cursor < 2**64:
                    raise ValueError("Invalid network list cursor")
                return await self.client.action(command, query, None, cursor=cursor)
            if command not in ("join", "create", "leave", "delete", "kick", "grant-admin", "revoke-admin", "enable", "disable"):
                raise ValueError("Unknown VPN command")
            name = data.get("name")
            validate_network_text(name)
            password = data.get("password")
            if command in ("kick", "grant-admin", "revoke-admin"):
                target = data.get("target")
                if not isinstance(target, str):
                    raise ValueError("Enter the member's IPv4 address")
                try:
                    target = str(IPv4Address(target))
                except ValueError as error:
                    raise ValueError("Invalid member IPv4 address") from error
                return await self.client.action(command, name, None, target=target)
            if command == "join" and data.get("public") is True:
                if password is not None:
                    raise ValueError("Public networks do not require a password")
                return await self.client.action(command, name, None, public=True)
            if command in ("join", "create"):
                if not isinstance(password, str) or not 1 <= len(password) <= 256 or "\0" in password:
                    raise ValueError("Invalid network password")
                return await self.client.action(command, name, password)
            return await self.client.action(command, name, None)

    async def chat(self, command, data):
        if self.client is None or self.client.control is None or self.state != "online":
            raise ValueError("Connect to the VPN first")
        chat = self.client.control.chat
        if command == "chat-watch":
            wait = data.get("wait", 0)
            if type(wait) is not int or not 0 <= wait <= 30:
                raise ValueError("Invalid VPN command")
            return await chat.watch(data.get("session"), data.get("revision"), wait)
        if command == "chat-open":
            return await chat.open(data.get("ip"))
        conversation = chat.resolve(data.get("id"))
        if command == "chat-history":
            return await chat.history(conversation)
        if command == "chat-send":
            return await chat.send(conversation, data.get("text"))
        if command == "chat-read":
            return await chat.mark_read(conversation, data.get("through"))
        if command == "chat-notifications" and type(data.get("enabled")) is bool:
            return chat.set_notifications(conversation, data["enabled"])
        if command == "chat-block" and type(data.get("blocked")) is bool:
            return await chat.set_blocked(conversation, data["blocked"])
        raise ValueError("Unknown VPN command")

    async def handle_request(self, reader, writer):
        try:
            client_socket = writer.get_extra_info("socket")
            _, uid, _ = struct.unpack("3i", client_socket.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            if uid != os.getuid():
                return
            try:
                line = await asyncio.wait_for(reader.readline(), timeout=5)
                if not line.endswith(b"\n"):
                    return
                result = await self.dispatch(json.loads(line))
                reply = {"ok": True, "result": result, "error": None}
            except (OSError, ValueError, ProtocolError) as error:
                reply = {"ok": False, "result": None, "error": str(error) or "The request timed out"}
            reply["version"] = __version__
            writer.write(json.dumps(reply, ensure_ascii=False).encode() + b"\n")
            await asyncio.wait_for(writer.drain(), timeout=5)
        except OSError:
            pass
        finally:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()


def validate_name(name):
    if not isinstance(name, str) or not 1 <= len(name) <= 128 or any(ord(c) < 32 for c in name):
        raise ValueError("Enter a name between 1 and 128 characters without control characters")
    name.encode("utf-16-be")


def validate_network_text(value, *, query=False):
    if (not isinstance(value, str) or (not query and not value.strip())
            or len(value.encode("utf-16-be")) > (512 if query else 510)
            or any(ord(char) < 32 or 127 <= ord(char) < 160 for char in value)):
        raise ValueError("Invalid search query" if query else "Invalid network name")


async def serve(directory):
    private_directory(directory)
    lock = os.open(directory / "service.lock", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    handler = None
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        handler = RotatingFileHandler(directory / "service.log", maxBytes=65536, backupCount=1, encoding="utf-8", delay=True)
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        log.addHandler(handler)
        log.setLevel(logging.INFO)
        service = Service(directory)
        path = directory / "control.sock"
        path.unlink(missing_ok=True)
        server = await asyncio.start_unix_server(service.handle_request, path, limit=65536)
        try:
            os.chmod(path, 0o600)
            stopped = asyncio.Event()
            loop = asyncio.get_running_loop()
            for kind in (signal.SIGINT, signal.SIGTERM):
                loop.add_signal_handler(kind, stopped.set)
            async with server:
                await stopped.wait()
                await service.disconnect()
        finally:
            await service.disconnect()
            path.unlink(missing_ok=True)
    finally:
        os.close(lock)
        if handler is not None:
            log.removeHandler(handler)
            handler.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--state-dir", type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    asyncio.run(serve(args.state_dir))


if __name__ == "__main__":
    main()
