#!/bin/sh
set -eu

base=https://github.com/eyecrasher0/radminvpn-linux/releases/latest/download
cli=false
method=

fail() {
    printf 'radminvpn-linux: %s\n' "$1" >&2
    exit 1
}

usage() {
    cat <<'TEXT'
Install RadminVPN Linux.

  get.sh              choose the package for this distribution
  get.sh --cli        install only the radminvpn terminal command
  get.sh --appimage   install the AppImage for the current user
  get.sh --portable   install the portable build for the current user
TEXT
}

for option do
    case $option in
        --cli) cli=true ;;
        --appimage) method=appimage ;;
        --portable) method=portable ;;
        -h|--help) usage; exit 0 ;;
        *) usage >&2; exit 2 ;;
    esac
done

have() {
    command -v "$1" >/dev/null 2>&1
}

root() {
    if [ "$(id -u)" = 0 ]; then
        "$@"
    elif have sudo; then
        sudo "$@"
    elif have pkexec; then
        pkexec "$@"
    else
        fail 'Install sudo or run this script as root.'
    fi
}

fetch() {
    if have curl; then
        curl -fL --proto '=https' --proto-redir '=https' --retry 2 -o "$2" "$1"
    elif have wget; then
        wget -O "$2" "$1"
    else
        fail 'Install curl or wget.'
    fi || fail "Could not download $1"
}

download() {
    fetch "$base/SHA256SUMS" "$work/SHA256SUMS"
    fetch "$base/$1" "$work/$1"
    expected=$(awk -v name="$1" '$2 == name || $2 == "*" name { print $1 }' "$work/SHA256SUMS")
    actual=$(sha256sum "$work/$1" | cut -d ' ' -f 1)
    [ -n "$expected" ] && [ "$expected" = "$actual" ] || fail "The checksum of $1 does not match."
}

have sha256sum || fail 'Install coreutils.'
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
trap 'exit 1' HUP INT TERM
chmod 755 "$work"
data=${XDG_DATA_HOME:-$HOME/.local/share}/radminvpn-linux

if [ -z "$method" ]; then
    if have pacman; then
        method=arch
    elif have apt-get; then
        method=debian
    elif have dnf || have zypper; then
        method=portable
    elif $cli; then
        method=portable
    else
        method=appimage
    fi
fi

case $method in
    arch)
        download radminvpn-linux-arch.pkg.tar.zst
        root pacman -U --needed "$work/radminvpn-linux-arch.pkg.tar.zst"
        ;;
    debian)
        download radminvpn-linux-debian.deb
        root apt-get update
        if $cli; then
            root apt-get install --no-install-recommends "$work/radminvpn-linux-debian.deb"
        else
            root apt-get install "$work/radminvpn-linux-debian.deb"
        fi
        ;;
    portable)
        if have dnf; then
            set -- python3-pycryptodomex python3-pycurl iproute iputils polkit
            $cli || set -- "$@" gtk4 python3-gobject python3-cairo
            root dnf install -y "$@"
        elif have zypper; then
            set -- python3-pycryptodomex python3-pycurl iproute2 iputils polkit
            $cli || set -- "$@" typelib-1_0-Gtk-4_0 python3-gobject python3-gobject-cairo
            root zypper --non-interactive install "$@"
        fi
        download radminvpn-linux-portable.tar.gz
        mkdir -p -- "$data/versions"
        target=$(mktemp -d -- "$data/versions/install.XXXXXX")
        tar -xzf "$work/radminvpn-linux-portable.tar.gz" -C "$target" --strip-components=1
        root install -D -o root -g root -m 0755 "$target/radminvpn/_tap_helper.py" /usr/libexec/radminvpn-tap
        if $cli; then
            sh "$target/install.sh" --cli
        else
            sh "$target/install.sh"
        fi
        ;;
    appimage)
        [ "$(uname -m)" = x86_64 ] || fail 'The AppImage requires an x86_64 computer. Use --portable.'
        download radminvpn-linux-x86_64.AppImage
        mkdir -p -- "$data" "$HOME/.local/bin"
        install -m 755 "$work/radminvpn-linux-x86_64.AppImage" "$data/radminvpn-linux.AppImage"
        "$data/radminvpn-linux.AppImage" --install
        ;;
esac

printf '\n%s\n' 'RadminVPN Linux is installed.'
$cli || printf '%s\n' 'Open RadminVPN Linux from the application menu.'
printf '%s\n' 'Terminal command: radminvpn --help'
