"""Encrypt / decrypt a JSON config file with AES-256-GCM + Argon2id.

Usage:
    python config_crypt.py encrypt [configuration.json] [configuration.json.enc]
    python config_crypt.py decrypt [configuration.json.enc] [configuration.json]
    python config_crypt.py encrypt-all [--generate]

encrypt-all encrypts db_access_conf.json, ssl_conf.json and databases.json,
each with its own password (asked for one by one; reusing a password is refused).
With --generate it makes a strong random password per file and prints each ONCE:
save them in your password manager straight away.

Password per file: read from the env var named after the file, e.g.
    db_access_conf.json(.enc) -> DB_ACCESS_CONF_PASSWORD
    ssl_conf.json(.enc)       -> SSL_CONF_PASSWORD
    databases.json(.enc)      -> DATABASES_PASSWORD
    configuration.json(.enc)  -> CONFIGURATION_PASSWORD (or legacy DB_CONFIG_PASSWORD / CONFIG_PASSWORD)
otherwise prompted for (hidden input). Never hard-code it.

Requires: cryptography >= 44
"""
from __future__ import annotations

import base64
import getpass
import json
import os
import secrets
import sys

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.argon2 import Argon2id

# Argon2id parameters (above OWASP minimums): 64 MiB memory, 3 passes, 4 lanes.
KDF_PARAMS = {"memory_cost": 64 * 1024, "iterations": 3, "lanes": 4}
FORMAT_VERSION = 1
SPLIT_FILES = ("db_access_conf.json", "ssl_conf.json", "databases.json")


def _b64e(b: bytes) -> str:
    return base64.b64encode(b).decode("ascii")


def _b64d(s: str) -> bytes:
    return base64.b64decode(s)


def _derive_key(password: str, salt: bytes, params: dict) -> bytes:
    kdf = Argon2id(
        salt=salt,
        length=32,
        iterations=params["iterations"],
        lanes=params["lanes"],
        memory_cost=params["memory_cost"],
    )
    return kdf.derive(password.encode("utf-8"))


def _header_aad(header: dict) -> bytes:
    # Bind the header (algorithm + KDF params + salt) to the ciphertext so it can't be altered.
    return json.dumps(header, sort_keys=True, separators=(",", ":")).encode("utf-8")


def password_env_name(path: str) -> str:
    """db_access_conf.json.enc -> DB_ACCESS_CONF_PASSWORD"""
    name = os.path.basename(path)
    for ext in (".enc", ".json"):
        if name.endswith(ext):
            name = name[: -len(ext)]
    return "".join(c if c.isalnum() else "_" for c in name).upper() + "_PASSWORD"


def _get_password(path: str, confirm: bool) -> str:
    env = password_env_name(path)
    names = [env]
    if env == "CONFIGURATION_PASSWORD":
        names += ["DB_CONFIG_PASSWORD", "CONFIG_PASSWORD"]  # legacy names
    for n in names:
        if os.environ.get(n):
            return os.environ[n]
    pw = getpass.getpass(f"Password for {os.path.basename(path)}: ")
    if confirm and pw != getpass.getpass("Confirm password: "):
        sys.exit("Passwords do not match.")
    if confirm and len(pw) < 16:
        sys.exit("Use a password of at least 16 characters.")
    return pw


def encrypt(src: str, dst: str, password: str | None = None) -> None:
    with open(src, "rb") as f:
        plaintext = f.read()
    json.loads(plaintext)  # refuse to encrypt invalid JSON

    if password is None:
        password = _get_password(src, confirm=True)
    salt = os.urandom(16)
    nonce = os.urandom(12)
    header = {
        "v": FORMAT_VERSION,
        "alg": "AES-256-GCM",
        "kdf": "Argon2id",
        "kdf_params": KDF_PARAMS,
        "salt": _b64e(salt),
    }
    key = _derive_key(password, salt, KDF_PARAMS)
    ciphertext = AESGCM(key).encrypt(nonce, plaintext, _header_aad(header))

    out = {**header, "nonce": _b64e(nonce), "data": _b64e(ciphertext)}
    with open(dst, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=2)
    print(f"Encrypted {src} -> {dst}")


def decrypt(src: str, dst: str | None, password: str | None = None) -> dict:
    with open(src, encoding="utf-8") as f:
        blob = json.load(f)
    if blob.get("v") != FORMAT_VERSION or blob.get("alg") != "AES-256-GCM":
        sys.exit("Unsupported file format.")

    header = {k: blob[k] for k in ("v", "alg", "kdf", "kdf_params", "salt")}
    if password is None:
        password = _get_password(src, confirm=False)
    key = _derive_key(password, _b64d(blob["salt"]), blob["kdf_params"])
    try:
        plaintext = AESGCM(key).decrypt(_b64d(blob["nonce"]), _b64d(blob["data"]), _header_aad(header))
    except InvalidTag:
        sys.exit("Decryption failed: wrong password or file was modified.")

    if dst:
        with open(dst, "wb") as f:
            f.write(plaintext)
        print(f"Decrypted {src} -> {dst}")
    return json.loads(plaintext)


def load_config(path: str = "configuration.json.enc", password: str | None = None) -> dict:
    """Import this in your app to get the config as a dict without writing plaintext to disk.

    The password comes from the argument, else the file's env var (see password_env_name)."""
    return decrypt(path, None, password)


def encrypt_all(generate: bool = False) -> None:
    missing = [f for f in SPLIT_FILES if not os.path.exists(f)]
    if missing:
        sys.exit(f"Missing: {', '.join(missing)}")
    used: set[str] = set()
    generated: list[tuple[str, str]] = []
    for src in SPLIT_FILES:
        if generate:
            pw = secrets.token_urlsafe(24)  # 32 chars, ~192 bits
            generated.append((src, pw))
        else:
            pw = _get_password(src, confirm=True)
        if pw in used:
            sys.exit(f"{src}: password already used for another file. Each file needs its own.")
        used.add(pw)
        encrypt(src, src + ".enc", pw)
        decrypt(src + ".enc", None, pw)  # round-trip check
    if generated:
        print("\nSave these now (shown once). Env var name -> password:")
        for src, pw in generated:
            print(f"  {password_env_name(src):<26} {pw}")
    print("\nAll files encrypted and verified. Delete the plaintext .json files when you're ready.")


if __name__ == "__main__":
    if len(sys.argv) < 2 or sys.argv[1] not in ("encrypt", "decrypt", "encrypt-all"):
        sys.exit(__doc__)
    mode = sys.argv[1]
    if mode == "encrypt-all":
        encrypt_all(generate="--generate" in sys.argv[2:])
    elif mode == "encrypt":
        encrypt(sys.argv[2] if len(sys.argv) > 2 else "configuration.json",
                sys.argv[3] if len(sys.argv) > 3 else "configuration.json.enc")
    else:
        decrypt(sys.argv[2] if len(sys.argv) > 2 else "configuration.json.enc",
                sys.argv[3] if len(sys.argv) > 3 else "configuration.json")
