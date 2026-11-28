"""Protect saved secrets with Windows DPAPI.

Provider keys and account tokens are written to JSON files in the data
directory, which the agents' own commands can read. On Windows those values are
encrypted with ``CryptProtectData`` under the current user account, so another
user on the machine (or a copy of the file taken elsewhere) cannot read them.

Values are stored as ``dpapi:v1:<base64>``. A value without that prefix is a
plain-text secret from an older registry, and is still accepted on load so
existing installs keep working; the next save rewrites it encrypted.

Only Windows has DPAPI. Elsewhere secrets stay as they are, which keeps the
suite and the web API usable on other platforms.
"""

from __future__ import annotations

import base64
import ctypes
import sys

PREFIX = "dpapi:v1:"

# Extra entropy binds the ciphertext to this app: another program running as the
# same user cannot unwrap these values with a bare CryptUnprotectData call.
_ENTROPY = b"coopagents.secrets.v1"


def available() -> bool:
    """True when this machine can encrypt secrets at rest."""
    return sys.platform == "win32"


def _dpapi(data: bytes, protect: bool) -> bytes:
    """Run CryptProtectData / CryptUnprotectData as the current user."""
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [
            ("cbData", wintypes.DWORD),
            ("pbData", ctypes.POINTER(ctypes.c_char)),
        ]

    def blob(raw: bytes) -> tuple[DATA_BLOB, ctypes.Array]:
        buffer = ctypes.create_string_buffer(raw, len(raw))
        return DATA_BLOB(len(raw), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char))), buffer

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    for func in (crypt32.CryptProtectData, crypt32.CryptUnprotectData):
        func.argtypes = [
            ctypes.POINTER(DATA_BLOB),  # data in
            ctypes.POINTER(wintypes.LPWSTR),  # description (unused on protect)
            ctypes.POINTER(DATA_BLOB),  # optional entropy
            ctypes.c_void_p,  # reserved
            ctypes.c_void_p,  # prompt struct
            wintypes.DWORD,  # flags
            ctypes.POINTER(DATA_BLOB),  # data out
        ]
        func.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    data_in, data_buffer = blob(data)
    entropy, entropy_buffer = blob(_ENTROPY)
    data_out = DATA_BLOB()
    flags = 0x1  # CRYPTPROTECT_UI_FORBIDDEN: never show a Windows prompt
    func = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    ok = func(
        ctypes.byref(data_in),
        None,
        ctypes.byref(entropy),
        None,
        None,
        flags,
        ctypes.byref(data_out),
    )
    # Keep the input buffers alive until the call has returned.
    del data_buffer, entropy_buffer
    if not ok:
        raise OSError(ctypes.get_last_error(), "DPAPI call failed")
    try:
        return ctypes.string_at(data_out.pbData, data_out.cbData)
    finally:
        kernel32.LocalFree(ctypes.cast(data_out.pbData, ctypes.c_void_p))


def protect(value: str) -> str:
    """Return the on-disk form of a secret: encrypted where DPAPI exists."""
    value = str(value or "")
    if not value or not available():
        return value
    try:
        sealed = _dpapi(value.encode("utf-8"), True)
    except OSError:
        return value
    return PREFIX + base64.b64encode(sealed).decode("ascii")


def unprotect(value: str) -> str:
    """Return the usable secret, decrypting a ``dpapi:v1:`` envelope.

    A plain-text value (an older registry, or a non-Windows install) is returned
    unchanged. An envelope that cannot be opened -- a different user's profile,
    a file copied from another machine, a damaged value -- reads as empty so the
    app starts and asks for the key again instead of crashing.
    """
    value = str(value or "")
    if not value:
        return ""
    if not value.startswith(PREFIX):
        return value
    if not available():
        return ""
    try:
        sealed = base64.b64decode(value[len(PREFIX):].encode("ascii"), validate=True)
        return _dpapi(sealed, False).decode("utf-8")
    except (OSError, ValueError, UnicodeDecodeError):
        return ""
