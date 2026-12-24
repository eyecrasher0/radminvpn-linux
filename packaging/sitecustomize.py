import os
from pathlib import Path
import ssl
import sys

root = Path(os.environ["APPDIR"])
for name in ("LD_LIBRARY_PATH", "PYTHONHOME", "PYTHONPATH"):
    os.environ.pop(name, None)
sys.executable = str(root / "usr/bin/python3")
if "SSL_CERT_FILE" not in os.environ and not Path(ssl.get_default_verify_paths().openssl_cafile).is_file():
    for bundle in ("/etc/ssl/certs/ca-certificates.crt", "/etc/pki/tls/certs/ca-bundle.crt", "/etc/ssl/ca-bundle.pem"):
        if Path(bundle).is_file():
            os.environ["SSL_CERT_FILE"] = bundle
            break
