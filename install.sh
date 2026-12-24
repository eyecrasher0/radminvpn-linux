#!/bin/sh
set -eu

project=$(dirname -- "$(readlink -f -- "$0")")
helper=/usr/libexec/radminvpn-tap

case "${1:-}" in
    --tap-helper)
        if [ "$(id -u)" = 0 ]; then
            set -- /usr/bin/install
        else
            set -- /usr/bin/pkexec /usr/bin/install
        fi
        if [ ! -L "$helper" ] && [ -f "$helper" ] &&
           [ "$(stat -c '%u:%a' -- "$helper")" = 0:755 ] &&
           cmp -s "$project/radminvpn/_tap_helper.py" "$helper"; then
            printf '%s\n' 'The Linux TAP helper is already installed.'
            exit 0
        fi
        staged=$(mktemp)
        trap 'rm -f -- "$staged"' EXIT HUP INT TERM
        cat "$project/radminvpn/_tap_helper.py" > "$staged"
        "$@" -D -o root -g root -m 0755 -- "$staged" "$helper"
        printf '%s\n' 'Installed the Linux TAP helper.'
        exit 0
        ;;
    -h|--help)
        printf '%s\n' 'install.sh adds RadminVPN Linux to your application menu.' 'install.sh --tap-helper installs the system TAP helper.' 'install.sh --cli adds only the radminvpn terminal command.'
        exit 0
        ;;
    --cli)
        mkdir -p -- "$HOME/.local/bin"
        ln -sfn -- "$project/radminvpn-cli" "$HOME/.local/bin/radminvpn"
        printf '%s\n' 'Added the radminvpn command to ~/.local/bin.'
        exit 0
        ;;
    '') ;;
    *) exit 2 ;;
esac

case $project in
    *[\"\`\$\\%]*|*"
"*)
        printf '%s\n' 'The application path contains characters unsupported by desktop launchers.' >&2
        exit 1
        ;;
esac

data=${XDG_DATA_HOME:-$HOME/.local/share}
app_id=io.github.eyecrasher.RadminVPN
mkdir -p -- "$data/applications"
install -Dm644 "$project/radminvpn/assets/shield.svg" "$data/icons/hicolor/scalable/apps/$app_id.svg"
destination=$data/applications/$app_id.desktop
temporary=$(mktemp -- "$data/applications/.radminvpn.XXXXXX")
trap 'rm -f -- "$temporary"' EXIT HUP INT TERM
while IFS= read -r line; do
    case $line in
        Exec=*) printf 'Exec="%s/radminvpn-linux"\n' "$project" ;;
        *) printf '%s\n' "$line" ;;
    esac
done < "$project/$app_id.desktop" > "$temporary"
chmod 644 "$temporary"
mv -f -- "$temporary" "$destination"
printf '%s\n' 'Added RadminVPN Linux to the application menu.'
sh "$project/install.sh" --cli
