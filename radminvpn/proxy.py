import asyncio
from dataclasses import asdict, dataclass, field
from ipaddress import ip_address
import os
import re
import socket

from .storage import private_json, save_private_json


HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.IGNORECASE)


class ProxyError(OSError):
    pass


def proxy_address(value):
    address = value.strip()
    if address.startswith("[") and address.endswith("]"):
        address = address[1:-1]
    if "%" in address:
        raise ValueError("Invalid proxy address format.")
    try:
        return str(ip_address(address))
    except ValueError:
        pass
    try:
        hostname = address.encode("idna").decode("ascii")
    except UnicodeError:
        raise ValueError("Invalid proxy address format.") from None
    if len(hostname) > 253 or not all(HOST_LABEL.fullmatch(part) for part in hostname.removesuffix(".").split(".")):
        raise ValueError("Invalid proxy address format.")
    return hostname


def authority(host, port):
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


@dataclass(frozen=True)
class ProxySettings:
    enabled: bool = False
    address: str = ""
    port: int | None = None
    username: str = field(default="", repr=False)
    password: str = field(default="", repr=False)

    def __post_init__(self):
        if type(self.enabled) is not bool or not isinstance(self.address, str):
            raise ValueError("Invalid proxy settings.")
        if self.address.strip():
            object.__setattr__(self, "address", proxy_address(self.address))
        elif self.enabled:
            raise ValueError("Enter a proxy address.")
        if self.port is not None or self.enabled:
            if type(self.port) is not int or not 1 <= self.port <= 65535:
                raise ValueError("Enter a proxy port between 1 and 65535.")
        for credential in (self.username, self.password):
            if not isinstance(credential, str) or len(credential) > 1024 or any(char in credential for char in "\0\r\n"):
                raise ValueError("Invalid proxy credentials.")
            try:
                credential.encode("utf-8")
            except UnicodeError:
                raise ValueError("Invalid proxy credentials.") from None

    @property
    def endpoint(self):
        return authority(self.address, self.port)


def read_proxy(directory):
    try:
        payload = private_json(directory / "proxy.json", 16 * 1024)
        return ProxySettings() if payload is None else ProxySettings(**payload)
    except (RecursionError, TypeError):
        raise ValueError("Invalid proxy settings.") from None


def save_proxy(directory, settings):
    save_private_json(directory / "proxy.json", asdict(settings))


def connect_socket(proxy, host, port):
    try:
        import pycurl
    except ImportError:
        raise ProxyError("HTTP proxy support requires PycURL.") from None

    curl = pycurl.Curl()
    try:
        curl.setopt(pycurl.URL, f"http://{authority(host, port)}/")
        curl.setopt(pycurl.PROXY, f"http://{proxy.endpoint}")
        curl.setopt(pycurl.NOPROXY, "")
        curl.setopt(pycurl.HTTPPROXYTUNNEL, 1)
        curl.setopt(pycurl.PROXYAUTH, pycurl.HTTPAUTH_ANY)
        curl.setopt(pycurl.CONNECT_ONLY, 1)
        curl.setopt(pycurl.NOSIGNAL, 1)
        curl.setopt(pycurl.TIMEOUT_MS, 10000)
        if proxy.username or proxy.password:
            curl.setopt(pycurl.PROXYUSERNAME, proxy.username.encode("utf-8"))
            curl.setopt(pycurl.PROXYPASSWORD, proxy.password.encode("utf-8"))
        try:
            curl.perform()
        except pycurl.error:
            if curl.getinfo(pycurl.HTTP_CONNECTCODE) == 407:
                raise ProxyError("Proxy authentication failed.") from None
            raise ProxyError("Could not connect through the proxy.") from None
        socket_info = getattr(pycurl, "ACTIVESOCKET", None) or pycurl.LASTSOCKET
        descriptor = curl.getinfo(socket_info)
        if descriptor < 0:
            raise ProxyError("Could not connect through the proxy.")
        duplicate = os.dup(descriptor)
        try:
            return socket.socket(fileno=duplicate)
        except OSError:
            os.close(duplicate)
            raise
    finally:
        curl.close()


async def open_proxy_tunnel(proxy, host, port):
    loop = asyncio.get_running_loop()
    pending = loop.run_in_executor(None, connect_socket, proxy, host, port)
    try:
        channel_socket = await asyncio.shield(pending)
    except asyncio.CancelledError:
        def discard(finished):
            if not finished.cancelled() and finished.exception() is None:
                finished.result().close()

        pending.add_done_callback(discard)
        raise
    try:
        return await asyncio.open_connection(sock=channel_socket)
    except BaseException:
        channel_socket.close()
        raise
