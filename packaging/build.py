import argparse
import hashlib
import io
import lzma
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import tempfile
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parent.parent
VERSION = re.search(r'"(.+)"', (ROOT / "radminvpn/__init__.py").read_text())[1]
APP_ID = "io.github.eyecrasher.RadminVPN"
MIRROR = "https://deb.debian.org/debian"
TOOLS = "https://github.com/AppImage"
PINNED = {
    f"{TOOLS}/appimagetool/releases/download/continuous/appimagetool-x86_64.AppImage":
        "e8c1169c4af66c3184d7ee110713d4be04befe671fa358e2c1591ee840553b03",
    f"{TOOLS}/type2-runtime/releases/download/continuous/runtime-x86_64":
        "617aa77314d57c8b8e4fae9c3f0b35af7b30d5529cb69e98f64f92510ed98a46",
}
LIBRARIES = "x86_64-linux-gnu"
SEEDS = (
    "python3.11", "python3-gi", "python3-gi-cairo", "python3-cairo", "gir1.2-gtk-4.0", "python3-pycryptodome",
    "python3-pycurl", "librsvg2-common", "glib-networking", "adwaita-icon-theme",
)
HOST = re.compile(
    r"^(libc6|libc-bin|libcrypt1|libgcc-s1|gcc-.*|libstdc\+\+6|libgl1|libglx.*|libegl.*|libglvnd0|libgles2|libopengl0|"
    r"libgl1-.*|libdrm.*|libgbm1|libx11.*|libxcb.*|libxau6|libxdmcp6|libwayland-.*|libexpat1|zlib1g|libzstd1|"
    r"libsystemd0|libudev1|libllvm.*|dpkg|perl.*|debconf.*|ucf|init-system-helpers|sensible-utils|media-types|"
    r"mime-support|python3|python3-minimal|libpython3-stdlib|python3-pkg-resources|libgstreamer.*|dconf.*|"
    r"gtk-update-icon-cache|libcups2|cups.*|fontconfig|fontconfig-config|libfontconfig1|libfreetype6|fonts-.*|dbus.*|libpam.*|adduser|passwd|"
    r"tzdata|coreutils|ca-certificates|openssl|at-spi2-common|libgtk-3.*)$"
)


def reset(info):
    info.uid = info.gid = 0
    info.uname = info.gname = "root"
    info.mode = 0o755 if info.isdir() or info.mode & 0o100 else 0o644
    return info


def project_files():
    package = ROOT / "radminvpn"
    names = [path for pattern in ("*.py", "*.css", "assets/*.svg") for path in sorted(package.glob(pattern))]
    return [(path, path.relative_to(ROOT)) for path in names]


def copy(source, target, mode=0o644):
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)
    target.chmod(mode)


def install_tree(target):
    for source, name in project_files():
        copy(source, target / "usr/lib/radminvpn-linux" / name)
    copy(ROOT / "radminvpn-linux", target / "usr/bin/radminvpn-linux", 0o755)
    copy(ROOT / "radminvpn-cli", target / "usr/bin/radminvpn", 0o755)
    copy(ROOT / "radminvpn/_tap_helper.py", target / "usr/libexec/radminvpn-tap", 0o755)
    copy(ROOT / f"{APP_ID}.desktop", target / f"usr/share/applications/{APP_ID}.desktop")
    copy(ROOT / "radminvpn/assets/shield.svg", target / f"usr/share/icons/hicolor/scalable/apps/{APP_ID}.svg")
    copy(ROOT / "LICENSE", target / "usr/share/doc/radminvpn-linux/copyright")


def tar_bytes(directory):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:xz", format=tarfile.GNU_FORMAT) as archive:
        archive.add(directory, arcname=".", filter=reset)
    return output.getvalue()


def build_debian(output, work):
    tree = work / "debian"
    install_tree(tree)
    size = sum(path.stat().st_size for path in tree.rglob("*") if path.is_file()) // 1024 + 1
    control = work / "control"
    control.mkdir()
    (control / "control").write_text(
        f"Package: radminvpn-linux\nVersion: {VERSION}-1\nArchitecture: all\n"
        "Maintainer: EyeCrasher <eyecrasher0@users.noreply.github.com>\n"
        f"Installed-Size: {size}\n"
        "Depends: python3 (>= 3.11), python3-pycryptodome, python3-pycurl, iproute2, iputils-ping, "
        "pkexec | policykit-1\n"
        "Recommends: python3-gi, python3-gi-cairo, gir1.2-gtk-4.0, gvfs-backends\n"
        "Section: net\nPriority: optional\nHomepage: https://github.com/eyecrasher0/radminvpn-linux\n"
        "Description: Native Linux client for Radmin VPN networks\n"
        " GTK4 application and terminal client compatible with Radmin VPN for Windows.\n"
    )
    members = (("debian-binary", b"2.0\n"), ("control.tar.xz", tar_bytes(control)), ("data.tar.xz", tar_bytes(tree)))
    with (output / "radminvpn-linux-debian.deb").open("wb") as archive:
        archive.write(b"!<arch>\n")
        for name, data in members:
            archive.write(f"{name:<16}{0:<12}{0:<6}{0:<6}{'100644':<8}{len(data):<10}`\n".encode() + data)
            if len(data) % 2:
                archive.write(b"\n")


def build_portable(output, _work):
    root = f"radminvpn-linux-{VERSION}"
    extras = (
        "LICENSE", "README.md", "PKGBUILD", "install.sh", "radminvpn-linux", "radminvpn-cli", f"{APP_ID}.desktop",
    )
    with tarfile.open(output / "radminvpn-linux-portable.tar.gz", "w:gz") as archive:
        for source, name in [*project_files(), *((ROOT / name, name) for name in extras)]:
            archive.add(source, arcname=f"{root}/{name}", filter=reset)


def build_arch(output, work):
    source = work / "arch"
    for path, name in project_files():
        copy(path, source / name)
    for name in ("PKGBUILD", "LICENSE", "radminvpn-linux", "radminvpn-cli", f"{APP_ID}.desktop"):
        copy(ROOT / name, source / name, 0o755 if name in ("radminvpn-linux", "radminvpn-cli") else 0o644)
    environment = {**os.environ, "PKGDEST": str(source), "BUILDDIR": str(work / "makepkg"), "PKGEXT": ".pkg.tar.zst"}
    subprocess.run(["makepkg", "-f", "--nodeps"], cwd=source, env=environment, check=True)
    shutil.copyfile(next(source.glob("*.pkg.tar.zst")), output / "radminvpn-linux-arch.pkg.tar.zst")


def fetch(url, cache, digest=None):
    target = cache / url.rsplit("/", 1)[1]
    if not target.exists():
        with urlopen(url, timeout=60) as reply:
            data = reply.read()
        if digest is not None and hashlib.sha256(data).hexdigest() != digest:
            raise SystemExit(f"Checksum mismatch: {url}")
        target.write_bytes(data)
    elif digest is not None and hashlib.sha256(target.read_bytes()).hexdigest() != digest:
        raise SystemExit(f"Checksum mismatch: {target}")
    return target


def debian_index(cache):
    release = subprocess.run(
        ["gpgv", "--keyring", "/usr/share/keyrings/debian-archive-keyring.gpg", "--output", "-",
         fetch(f"{MIRROR}/dists/bookworm/InRelease", cache)],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False,
    ).stdout.decode() if shutil.which("gpgv") and Path("/usr/share/keyrings/debian-archive-keyring.gpg").exists() else ""
    release = release or fetch(f"{MIRROR}/dists/bookworm/InRelease", cache).read_text()
    digest = re.search(r"^ ([0-9a-f]{64})\s+\d+ main/binary-amd64/Packages\.xz$", release, re.M)[1]
    text = lzma.decompress(fetch(f"{MIRROR}/dists/bookworm/main/binary-amd64/Packages.xz", cache, digest).read_bytes()).decode()
    packages, provided = {}, {}
    for block in text.split("\n\n"):
        fields = dict(re.findall(r"^([A-Za-z0-9-]+): (.*)$", block, re.M))
        if "Package" in fields:
            packages[fields["Package"]] = fields
            for name in re.split(r",\s*", fields.get("Provides", "")):
                provided.setdefault(name.split(" ")[0], fields["Package"])
    return packages, provided


def debian_closure(packages, provided):
    pending, chosen = list(SEEDS), {}
    while pending:
        name = pending.pop()
        name = name if name in packages else provided.get(name)
        if name is None or name in chosen or HOST.match(name):
            continue
        fields = chosen[name] = packages[name]
        for group in re.split(r",\s*", ", ".join(filter(None, (fields.get("Pre-Depends"), fields.get("Depends"))))):
            options = [re.split(r"[ :(]", option.strip())[0] for option in group.split("|")]
            if options[0]:
                pending.append(next((option for option in options if option in packages), options[0]))
    return chosen


def build_appimage(output, work):
    cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "radminvpn-linux-build"
    cache.mkdir(parents=True, exist_ok=True)
    tree = work / "AppDir"
    tree.mkdir()
    chosen = debian_closure(*debian_index(cache))
    for fields in chosen.values():
        archive = fetch(f"{MIRROR}/{fields['Filename']}", cache, fields["SHA256"])
        data = subprocess.run(["bsdtar", "-xOf", archive, "data.tar.*"], stdout=subprocess.PIPE, check=True).stdout
        subprocess.run(["bsdtar", "-xf", "-", "-C", tree], input=data, check=True)
    usr = tree / "usr"
    libraries = usr / "lib" / LIBRARIES
    if (tree / "lib" / LIBRARIES).is_dir():
        shutil.copytree(tree / "lib" / LIBRARIES, libraries, symlinks=True, dirs_exist_ok=True)
    for path in tree.iterdir():
        if path != usr:
            shutil.rmtree(path)
    keep = {"python3.11", "gdk-pixbuf"}
    for path in (usr / "bin").iterdir():
        if path.name not in keep:
            path.unlink()
    for name in ("sbin", "games", "include", "src", "share/locale", "share/man", "share/info", "share/lintian",
                 "share/bash-completion", "share/zsh", "share/python3", "share/pixmaps", "share/applications",
                 "lib/python3.11/test", "lib/python3.11/idlelib", "lib/python3.11/ensurepip", "lib/python3.11/pydoc_data"):
        shutil.rmtree(usr / name, ignore_errors=True)
    for path in (usr / "share/doc").iterdir():
        for entry in path.iterdir() if path.is_dir() and not path.is_symlink() else ():
            if entry.name != "copyright" and (entry.is_file() or entry.is_symlink()):
                entry.unlink()
    for path in [*usr.rglob("*.pyc"), *libraries.glob("*.a")]:
        path.unlink()
    subprocess.run(["glib-compile-schemas", usr / "share/glib-2.0/schemas"], check=True)
    pixbuf = libraries / "gdk-pixbuf-2.0"
    loaders = sorted(next(pixbuf.glob("2.*/loaders")).glob("*.so"))
    listing = subprocess.run(
        [pixbuf / "gdk-pixbuf-query-loaders", *loaders], stdout=subprocess.PIPE, text=True, check=True,
        env={**os.environ, "LD_LIBRARY_PATH": str(libraries)},
    ).stdout
    (usr / "share/loaders.cache").write_text(listing.replace(str(usr), "@ROOT@"))

    package = usr / "lib/radminvpn-linux"
    for source, name in project_files():
        copy(source, package / name)
    copy(ROOT / "install.sh", package / "install.sh", 0o755)
    copy(ROOT / "packaging/start.py", package / "start.py")
    for path in (usr / "lib/python3.11").glob("sitecustomize.py"):
        path.unlink()
    copy(ROOT / "packaging/sitecustomize.py", usr / "lib/python3.11/sitecustomize.py")
    copy(ROOT / "packaging/python3", usr / "bin/python3", 0o755)
    copy(ROOT / "packaging/AppRun", tree / "AppRun", 0o755)
    desktop = (ROOT / f"{APP_ID}.desktop").read_text()
    (tree / f"{APP_ID}.desktop").write_text(re.sub(r"^Exec=.*$", "Exec=AppRun", desktop, flags=re.M))
    copy(ROOT / "radminvpn/assets/shield.svg", tree / f"{APP_ID}.svg")
    copy(ROOT / "LICENSE", usr / "share/doc/radminvpn-linux/copyright")

    tool, runtime = (fetch(url, cache, digest) for url, digest in PINNED.items())
    tool.chmod(0o755)
    subprocess.run(
        [tool, "--no-appstream", "--runtime-file", runtime, tree, output / "radminvpn-linux-x86_64.AppImage"],
        env={**os.environ, "ARCH": "x86_64", "VERSION": VERSION, "APPIMAGE_EXTRACT_AND_RUN": "1"}, check=True,
    )


BUILDERS = {"deb": build_debian, "portable": build_portable, "arch": build_arch, "appimage": build_appimage}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("formats", nargs="*", choices=[*BUILDERS, []], default=[])
    parser.add_argument("--output", type=Path, default=ROOT / ".build")
    options = parser.parse_args()
    output = options.output.absolute()
    output.mkdir(parents=True, exist_ok=True)
    for name in options.formats or BUILDERS:
        with tempfile.TemporaryDirectory(prefix="radminvpn-build-") as directory:
            BUILDERS[name](output, Path(directory))
    names = sorted(path for path in output.glob("radminvpn-linux-*") if path.is_file())
    (output / "SHA256SUMS").write_text(
        "".join(f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}\n" for path in names)
    )


if __name__ == "__main__":
    main()
