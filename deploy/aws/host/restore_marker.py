"""Write, or verify, the files that prove a snapshot restores.

Runs inside the Gateway container.

  write          prints the sha256 of a new random file
  verify <sha>   checks that file and decrypts the value written with it
"""

import hashlib
import os
import secrets
import sys
from pathlib import Path

from deerflow.config.credentials_key import load_credentials_cipher

HOME = Path(os.environ.get("DEER_FLOW_HOME") or "/app/backend/.deer-flow")
marker, sealed = HOME / "restore-marker.bin", HOME / "restore-marker.enc"
cipher = load_credentials_cipher(base_dir=HOME)

if sys.argv[1] == "write":
    data = secrets.token_bytes(64)
    marker.write_bytes(data)
    sealed.write_text(cipher.encrypt_text(hashlib.sha256(data).hexdigest()), encoding="utf-8")
    print(f"SHA {hashlib.sha256(data).hexdigest()}")
else:
    digest = hashlib.sha256(marker.read_bytes()).hexdigest()
    assert digest == sys.argv[2], "the marker file differs"
    assert cipher.decrypt_text(sealed.read_text(encoding="utf-8")) == digest, "the encrypted value differs"
    print("ok: checksum and decryption match")
