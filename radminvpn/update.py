from dataclasses import dataclass
import hashlib
from http.client import HTTPException
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import tarfile
import tempfile
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from . import __version__


REPOSITORY = "eyecrasher0/radminvpn-linux"
RELEASE_API = f"https://api.github.com/repos/{REPOSITORY}/releases/latest"
PACKAGE_ROOT = Path("/usr/lib/radminvpn-linux")
SYSTEM_LAUNCHER = Path("/usr/bin/radminvpn-linux")
ASSETS = {
    "arch": "radminvpn-linux-arch.pkg.tar.zst",
    "debian": "radminvpn-linux-debian.deb",
    "portable": "radminvpn-linux-portable.tar.gz",
    "appimage": "radminvpn-linux-x86_64.AppImage",
}
VERSION = re.compile(r"[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}")
SHA256 = re.compile(r"sha256:([0-9a-fA-F]{64})")
MAX_METADATA = 1024 * 1024
MAX_DOWNLOAD = 192 * 1024 * 1024
MAX_UNPACKED = 64 * 1024 * 1024
CHECK_FAILED = "Could not check for updates."


@dataclass(frozen=True)
class Update:
    version: str
    kind: str
    url: str
    size: int
    digest: str


class HttpsRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.startswith("https://"):
            raise URLError("The update redirected to an insecure URL")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch(url, accept):
    headers = {"User-Agent": f"RadminVPN-Linux/{__version__}", "Accept": accept}
    return build_opener(HttpsRedirect()).open(Request(url, headers=headers), timeout=8)


def installation_kind():
    if "APPIMAGE" in os.environ:
        return "appimage"
    if Path(__file__).resolve().parent.parent == PACKAGE_ROOT:
        if Path("/usr/bin/pacman").is_file():
            return "arch"
        if Path("/usr/bin/dpkg-deb").is_file():
            return "debian"
    return "portable"


def version_tuple(version):
    return tuple(map(int, version.split(".")))


def valid_download_url(value):
    if not isinstance(value, str) or not value.isascii() or re.search(r"[\s\x00-\x1f\x7f]", value):
        return False
    try:
        url = urlsplit(value)
        return url.scheme in {"http", "https"} and bool(url.hostname) and url.port != 0
    except ValueError:
        return False


def latest_update():
    try:
        with fetch(RELEASE_API, "application/vnd.github+json") as reply:
            data = reply.read(MAX_METADATA + 1)
        if len(data) > MAX_METADATA:
            raise ValueError("Release metadata is too large")
        release = json.loads(data)
    except (OSError, ValueError, HTTPException, RecursionError) as error:
        raise OSError(CHECK_FAILED) from error
    if not isinstance(release, dict) or release.get("draft") is not False or release.get("prerelease") is not False:
        raise OSError(CHECK_FAILED)
    assets = release.get("assets")
    if not isinstance(assets, list):
        raise OSError(CHECK_FAILED)
    for asset in assets:
        if not isinstance(asset, dict):
            raise OSError(CHECK_FAILED)
        name, size, digest = asset.get("name"), asset.get("size"), asset.get("digest")
        if (
            not isinstance(name, str) or not name.strip()
            or asset.get("state") not in ("uploaded", "open", "starter")
            or not valid_download_url(asset.get("browser_download_url"))
            or type(size) is not int or size < 0
            or (digest is not None and not isinstance(digest, str))
        ):
            raise OSError(CHECK_FAILED)
        if digest is not None and digest.startswith("sha256:") and not SHA256.fullmatch(digest):
            raise OSError(CHECK_FAILED)
    tag = release.get("tag_name")
    if not isinstance(tag, str) or not tag.startswith("v") or not VERSION.fullmatch(tag[1:]):
        raise OSError(CHECK_FAILED)
    version = tag[1:]
    if version_tuple(version) <= version_tuple(__version__):
        return None
    kind = installation_kind()
    name = ASSETS[kind]
    url = f"https://github.com/{REPOSITORY}/releases/download/{tag}/{name}"
    for asset in assets:
        if asset["name"] != name or asset["state"] != "uploaded" or asset["browser_download_url"] != url:
            continue
        size, digest = asset["size"], asset.get("digest")
        if 0 < size <= MAX_DOWNLOAD and (checksum := SHA256.fullmatch(digest or "")):
            return Update(version, kind, url, size, checksum[1].lower())
    raise OSError("The latest release has no compatible update package.")


def download(update, destination):
    size = 0
    digest = hashlib.sha256()
    with fetch(update.url, "application/octet-stream") as reply, destination.open("xb") as output:
        while chunk := reply.read(64 * 1024):
            size += len(chunk)
            if size > update.size:
                raise OSError("The downloaded update has the wrong size")
            digest.update(chunk)
            output.write(chunk)
    if size != update.size or digest.hexdigest() != update.digest:
        raise OSError("The downloaded update did not pass verification")


def run(command):
    result = subprocess.run(
        command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, errors="replace",
    )
    if result.returncode:
        details = (result.stderr.strip() or result.stdout.strip()).splitlines()
        raise OSError(details[-1][:350] if details else "The update command failed")
    return result.stdout


def install_package(update, archive):
    prefix = [] if os.geteuid() == 0 else ["/usr/bin/pkexec", "--disable-internal-agent"]
    if update.kind == "arch":
        fields = run(["/usr/bin/pacman", "-Qp", "--", archive]).split()
        command = ["/usr/bin/pacman", "-U", "--noconfirm", "--", archive]
    else:
        package = run(["/usr/bin/dpkg-deb", "-f", archive, "Package"]).strip()
        version = run(["/usr/bin/dpkg-deb", "-f", archive, "Version"]).strip()
        fields = [package, version]
        command = ["/usr/bin/apt-get", "install", "--yes", archive]
    if len(fields) != 2 or fields[0] != "radminvpn-linux" or fields[1].split("-")[0] != update.version:
        raise OSError("The package does not match the requested release")
    run([*prefix, *command])
    return SYSTEM_LAUNCHER


def unpack_portable(archive, directory, version):
    root = f"radminvpn-linux-{version}"
    size = 0
    with tarfile.open(archive, "r:gz") as source:
        for index, member in enumerate(source):
            name = PurePosixPath(member.name)
            if (index >= 4096 or name.is_absolute() or not name.parts or name.parts[0] != root
                    or ".." in name.parts or not (member.isdir() or member.isfile())):
                raise OSError("The portable update contains an invalid entry")
            target = directory.joinpath(*name.parts)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                size += member.size
                if member.size < 0 or size > MAX_UNPACKED:
                    raise OSError("The portable update is too large")
                target.parent.mkdir(parents=True, exist_ok=True)
                with source.extractfile(member) as payload, target.open("xb") as output:
                    shutil.copyfileobj(payload, output)
                target.chmod(member.mode & 0o755)
    return directory / root


def install_portable(update, archive):
    data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share").absolute()
    versions = data / "radminvpn-linux" / "versions"
    versions.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix=f"{update.version}-", dir=versions))
    try:
        root = unpack_portable(archive, directory, update.version)
        launcher, installer = root / "radminvpn-linux", root / "install.sh"
        if not launcher.is_file() or not os.access(launcher, os.X_OK) or not installer.is_file():
            raise OSError("The portable update is incomplete")
        run(["/bin/sh", installer, "--tap-helper"])
        run(["/bin/sh", installer])
        return launcher
    except (OSError, ValueError, EOFError, tarfile.TarError):
        shutil.rmtree(directory, ignore_errors=True)
        raise


def install_appimage(update):
    target = Path(os.environ["APPIMAGE"]).resolve()
    with tempfile.TemporaryDirectory(prefix=".radminvpn-update-", dir=target.parent) as directory:
        archive = Path(directory) / target.name
        download(update, archive)
        archive.chmod(0o755)
        archive.replace(target)
    return target


def install_update(update):
    try:
        if update.kind == "appimage":
            return install_appimage(update)
        with tempfile.TemporaryDirectory(prefix="radminvpn-update-") as directory:
            archive = Path(directory) / ASSETS[update.kind]
            download(update, archive)
            if update.kind == "portable":
                return install_portable(update, archive)
            return install_package(update, archive)
    except (ValueError, EOFError, HTTPException, tarfile.TarError) as error:
        raise OSError(str(error) or "Could not read the update") from error
