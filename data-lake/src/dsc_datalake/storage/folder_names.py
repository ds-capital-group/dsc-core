"""Turn keys such as "NSE:M&M" into folder names that are safe everywhere.

Only capital letters, digits and "-" are kept as they are. Every other character is written
as %XX (its UTF-8 bytes in hex), so "NSE:M&M" becomes "NSE%3AM%26M". Because lowercase
letters are also escaped, two keys that differ only in letter case still get different
folders on Windows, which ignores letter case in file names.
"""

from __future__ import annotations

from urllib.parse import unquote

SAFE_CHARACTERS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-")

# Windows refuses to create files or folders with these names.
WINDOWS_RESERVED_NAMES = frozenset(
    ["CON", "PRN", "AUX", "NUL"]
    + [f"COM{number}" for number in range(1, 10)]
    + [f"LPT{number}" for number in range(1, 10)]
)

NO_KEY_FOLDER = "all"
"""Folder name for datasets without keys. It can't clash with a key, because lowercase letters
are always escaped in key folder names."""


def to_folder_name(value: str) -> str:
    """Turn one key value into a safe folder name, e.g. "NSE:M&M" into "NSE%3AM%26M"."""
    if not value:
        raise ValueError("A key value can't be empty")
    parts = []
    for byte in value.encode("utf-8"):
        character = chr(byte)
        parts.append(character if character in SAFE_CHARACTERS else f"%{byte:02X}")
    name = "".join(parts)
    if name in WINDOWS_RESERVED_NAMES:
        # Escape the first letter, e.g. "CON" becomes "%43ON".
        name = f"%{ord(name[0]):02X}{name[1:]}"
    return name


def from_folder_name(name: str) -> str:
    """Undo `to_folder_name`."""
    return unquote(name, errors="strict")


def key_to_folder_name(key: dict[str, str], key_columns: list[str]) -> str:
    """The folder name for a whole key. A key with several parts joins them with "_"."""
    if not key_columns:
        return NO_KEY_FOLDER
    # "_" is always escaped inside a part, so it can safely separate the parts.
    return "_".join(to_folder_name(key[column]) for column in key_columns)
