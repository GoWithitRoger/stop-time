"""Credential helpers that have nothing to do with any particular bus service.

- Reading a password or API key from an owner-only file.
- Storing the user's own portal password and Google Routes API key in the macOS
  Keychain, so unattended runs never put them in config, logs or arguments.
"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import List, Optional

from stoptime.errors import StopTimeError

KEYCHAIN_SERVICE = "stop-time"
GOOGLE_KEYCHAIN_SERVICE = "stop-time-google-routes"
GOOGLE_KEYCHAIN_ACCOUNT = "api-key"
SECURITY_BIN = "/usr/bin/security"


def read_password_file(path: Path) -> str:
    """Read an explicitly configured owner-only password file safely.

    The file must be an absolute path outside the runtime source directory,
    owned by the current user, mode 0400 or 0600, and contain one UTF-8 line.
    Errors are deliberately generic so paths and file contents stay private.
    """
    try:
        candidate = Path(path)
        if not candidate.is_absolute():
            raise ValueError
        resolved = candidate.resolve(strict=True)
        runtime_root = Path(__file__).resolve().parent.parent
        if resolved == runtime_root or runtime_root in resolved.parents:
            raise ValueError
        flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        descriptor = os.open(candidate, flags)
        try:
            info = os.fstat(descriptor)
            mode = stat.S_IMODE(info.st_mode)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or mode not in {0o400, 0o600}
                or info.st_size > 4096
            ):
                raise ValueError
            chunks = bytearray()
            while len(chunks) <= 4096:
                block = os.read(descriptor, min(4097 - len(chunks), 1024))
                if not block:
                    break
                chunks.extend(block)
            if len(chunks) > 4096:
                raise ValueError
        finally:
            os.close(descriptor)
        if b"\x00" in chunks:
            raise ValueError
        text = bytes(chunks).decode("utf-8", "strict")
        if text.endswith("\r\n"):
            text = text[:-2]
        elif text.endswith("\n"):
            text = text[:-1]
        if not text or "\n" in text or "\r" in text:
            raise ValueError
        return text
    except (OSError, RuntimeError, UnicodeError, ValueError, TypeError):
        raise StopTimeError("Configured password file is unavailable or unsafe.") from None


def read_google_api_key_file(path: Path) -> str:
    """Read an explicitly configured owner-only Google Routes key file safely."""
    try:
        return read_password_file(path)
    except StopTimeError:
        raise StopTimeError(
            "Configured Google Routes API key file is unavailable or unsafe."
        ) from None


def keychain_available() -> bool:
    return sys.platform == "darwin" and Path(SECURITY_BIN).is_file()


def _keychain_run(args: List[str], *, input_text: Optional[str] = None) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            [SECURITY_BIN, *args],
            input=input_text,
            text=True,
            capture_output=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise StopTimeError(f"macOS Keychain command failed: {exc}") from None


def keychain_get_password(email: str) -> Optional[str]:
    if not keychain_available():
        return None
    result = _keychain_run(
        ["find-generic-password", "-a", email, "-s", KEYCHAIN_SERVICE, "-w"]
    )
    if result.returncode == 0:
        password = result.stdout.rstrip("\r\n")
        return password or None
    detail = result.stderr.casefold()
    if "could not be found" in detail or result.returncode == 44:
        return None
    raise StopTimeError("Could not read the portal password from macOS Keychain.")


def keychain_save_password(email: str, password: str) -> None:
    if not keychain_available():
        raise StopTimeError("macOS Keychain is not available on this system.")
    if "\n" in password or "\r" in password:
        raise StopTimeError("A password containing a line break cannot be saved through macOS Keychain CLI.")
    result = _keychain_run(
        [
            "add-generic-password",
            "-a",
            email,
            "-s",
            KEYCHAIN_SERVICE,
            "-l",
            "Stop Time portal password",
            "-U",
            "-w",
        ],
        # With -w as the final option, security prompts for the value twice.
        # Supplying both responses over stdin keeps the secret out of argv.
        input_text=password + "\n" + password + "\n",
    )
    if result.returncode != 0:
        raise StopTimeError("Could not save the portal password to macOS Keychain.")


def keychain_delete_password(email: str) -> bool:
    if not keychain_available():
        raise StopTimeError("macOS Keychain is not available on this system.")
    result = _keychain_run(
        ["delete-generic-password", "-a", email, "-s", KEYCHAIN_SERVICE]
    )
    if result.returncode == 0:
        return True
    detail = result.stderr.casefold()
    if "could not be found" in detail or result.returncode == 44:
        return False
    raise StopTimeError("Could not remove the portal password from macOS Keychain.")


def keychain_get_google_api_key() -> Optional[str]:
    if not keychain_available():
        return None
    result = _keychain_run(
        [
            "find-generic-password",
            "-a",
            GOOGLE_KEYCHAIN_ACCOUNT,
            "-s",
            GOOGLE_KEYCHAIN_SERVICE,
            "-w",
        ]
    )
    if result.returncode == 0:
        api_key = result.stdout.rstrip("\r\n")
        return api_key or None
    detail = result.stderr.casefold()
    if "could not be found" in detail or result.returncode == 44:
        return None
    raise StopTimeError("Could not read the Google Routes API key from macOS Keychain.")


def keychain_save_google_api_key(api_key: str) -> None:
    if not keychain_available():
        raise StopTimeError("macOS Keychain is not available on this system.")
    if not api_key or "\n" in api_key or "\r" in api_key:
        raise StopTimeError("The Google Routes API key must be one non-empty line.")
    result = _keychain_run(
        [
            "add-generic-password",
            "-a",
            GOOGLE_KEYCHAIN_ACCOUNT,
            "-s",
            GOOGLE_KEYCHAIN_SERVICE,
            "-l",
            "Stop Time Google Routes API",
            "-U",
            "-w",
        ],
        input_text=api_key + "\n" + api_key + "\n",
    )
    if result.returncode != 0:
        raise StopTimeError("Could not save the Google Routes API key to macOS Keychain.")


def keychain_delete_google_api_key() -> bool:
    if not keychain_available():
        raise StopTimeError("macOS Keychain is not available on this system.")
    result = _keychain_run(
        [
            "delete-generic-password",
            "-a",
            GOOGLE_KEYCHAIN_ACCOUNT,
            "-s",
            GOOGLE_KEYCHAIN_SERVICE,
        ]
    )
    if result.returncode == 0:
        return True
    detail = result.stderr.casefold()
    if "could not be found" in detail or result.returncode == 44:
        return False
    raise StopTimeError("Could not remove the Google Routes API key from macOS Keychain.")
