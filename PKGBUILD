pkgname=radminvpn-linux
pkgver=0.3.0
pkgrel=1
pkgdesc='Native Linux client for Radmin VPN networks'
arch=('any')
url='https://github.com/eyecrasher0/radminvpn-linux'
license=('GPL-3.0-only')
depends=('gtk4' 'iproute2' 'iputils' 'polkit' 'python' 'python-cairo' 'python-gobject' 'python-pycurl' 'python-pycryptodomex')
optdepends=('polkit-gnome: authorization agent for standalone window managers'
            'gvfs-smb: Windows shares in GIO file managers')

package() {
    install -Dm755 "$startdir/radminvpn-linux" "$pkgdir/usr/bin/radminvpn-linux"
    install -Dm755 "$startdir/radminvpn-cli" "$pkgdir/usr/bin/radminvpn"
    install -Dm755 "$startdir/radminvpn/_tap_helper.py" "$pkgdir/usr/libexec/radminvpn-tap"
    install -Dm644 "$startdir/io.github.eyecrasher.RadminVPN.desktop" "$pkgdir/usr/share/applications/io.github.eyecrasher.RadminVPN.desktop"
    install -Dm644 "$startdir/radminvpn/assets/shield.svg" "$pkgdir/usr/share/icons/hicolor/scalable/apps/io.github.eyecrasher.RadminVPN.svg"
    install -Dm644 -t "$pkgdir/usr/lib/radminvpn-linux/radminvpn" "$startdir"/radminvpn/*.py "$startdir"/radminvpn/*.css
    install -Dm644 -t "$pkgdir/usr/lib/radminvpn-linux/radminvpn/assets" "$startdir"/radminvpn/assets/*.svg
}
