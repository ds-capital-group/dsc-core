"""Tests for turning keys into safe folder names."""

import pytest

from dsc_datalake.storage.folder_names import (
    NO_KEY_FOLDER,
    from_folder_name,
    key_to_folder_name,
    to_folder_name,
)


@pytest.mark.parametrize(
    ("key", "folder"),
    [
        ("NSE:RELIANCE", "NSE%3ARELIANCE"),
        ("NSE:M&M", "NSE%3AM%26M"),
        ("NSE:BAJAJ-AUTO", "NSE%3ABAJAJ-AUTO"),
        ("abc", "%61%62%63"),
        ("CON", "%43ON"),
        ("nul", "%6E%75%6C"),
    ],
)
def test_folder_names(key, folder):
    assert to_folder_name(key) == folder
    assert from_folder_name(folder) == key


def test_keys_that_differ_only_in_letter_case_get_different_folders_even_on_windows():
    # Windows treats "ABC" and "abc" as the same folder, so compare the names in lowercase.
    keys = ["ABC", "abc", "Abc", "M&M", "M_M", "M-M", "COM1", "com1"]
    folders = [to_folder_name(key).lower() for key in keys]
    assert len(set(folders)) == len(keys)


def test_folder_names_only_use_safe_characters():
    folder = to_folder_name("Tata Motors (DVR) / ₹ \\ ..")
    assert set(folder) <= set("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-%")
    assert from_folder_name(folder) == "Tata Motors (DVR) / ₹ \\ .."


def test_empty_keys_are_refused():
    with pytest.raises(ValueError):
        to_folder_name("")


def test_whole_keys():
    assert key_to_folder_name({"symbol": "NSE:TCS"}, ["symbol"]) == "NSE%3ATCS"
    assert key_to_folder_name({"a": "X", "b": "Y_Z"}, ["a", "b"]) == "X_Y%5FZ"
    assert key_to_folder_name({}, []) == NO_KEY_FOLDER
