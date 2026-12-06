"""DropboxFiles must accept a rootdir typed in a different case than Dropbox reports
(Dropbox paths are case-insensitive) -- no credentials needed: the client is mocked
(i2mint/dropboxdol#1)."""

from types import SimpleNamespace as NS
from unittest import mock

import pytest

import dropboxdol.base as base


def _store(rootdir, displayed_paths):
    con = mock.Mock()
    con.files_list_folder.return_value = NS(
        entries=[NS(path_display=p) for p in displayed_paths],
        cursor="c",
        has_more=False,
    )
    with mock.patch.object(base, "get_client", return_value=con):
        return base.DropboxFiles(rootdir)


@pytest.mark.parametrize("rootdir", ["/MyFolder/", "/myfolder/", "/MYFOLDER/"])
def test_rootdir_case_mismatch_lists_relative_keys(rootdir):
    s = _store(rootdir, ["/myfolder/a.txt", "/myfolder/sub/b.txt"])
    assert list(s) == ["a.txt", "sub/b.txt"]


def test_out_of_scope_ids_never_become_keys():
    """An id outside the rootdir yields no (corrupted) key: dol >= the #82 fix raises
    OutOfScopeKeyError on ``_key_of_id``, and iteration skips such ids (newer dol)."""
    from dol.errors import OutOfScopeKeyError

    s = _store("/MyFolder/", ["/elsewhere/a.txt", "/myfolder/b.txt"])
    with pytest.raises(OutOfScopeKeyError):
        s._key_of_id("/elsewhere/a.txt")
    try:
        keys = list(s)
    except OutOfScopeKeyError:  # dol that still raises from iteration
        return
    assert keys == ["b.txt"]


@pytest.mark.parametrize(
    "rootdir, displayed",
    [
        ("/STRASSE/", "/Straße/a.txt"),  # ß folds to ss: the prefix grows by one char
        ("/Straße/", "/STRASSE/a.txt"),  # ...and shrinks
        ("/café/", "/café/a.txt"),  # NFC rootdir, NFD display
        ("/café/", "/CAFÉ/a.txt"),  # NFD rootdir, NFC display
    ],
)
def test_unicode_case_and_normalisation_folding(rootdir, displayed):
    assert list(_store(rootdir, [displayed])) == ["a.txt"]


def test_a_look_alike_outside_the_rootdir_is_still_out_of_scope():
    from dol.errors import OutOfScopeKeyError

    s = _store("/Straße/", ["/Strasse2/a.txt"])
    with pytest.raises(OutOfScopeKeyError):
        s._key_of_id("/Strasse2/a.txt")


@pytest.mark.parametrize("key", [5, None, b"a.txt", ("a",)])
def test_non_string_keys_are_not_contained(key):
    s = _store("/r/", [])
    assert (key in s) is False
