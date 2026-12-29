"""Files are the keys, folders are not; a shared link's files can be read. No credentials
needed: the client is mocked, with the SDK's own metadata and error classes."""

from types import SimpleNamespace as NS
from unittest import mock

import pytest
from dropbox.exceptions import ApiError
from dropbox.files import (
    DeletedMetadata,
    DownloadError,
    FileMetadata,
    FolderMetadata,
    LookupError as DropboxLookupError,
)
from dropbox.sharing import (
    FileLinkMetadata,
    FolderLinkMetadata,
    GetSharedLinkFileError,
    SharedLinkError,
)

import dropboxdol.base as base

URL = "https://www.dropbox.com/sh/abc/def?dl=0"


def _entry(cls, path):
    return cls(name=path.rsplit("/", 1)[-1], path_display=path, path_lower=path.lower())


def _page(*entries):
    return NS(entries=list(entries), cursor="c", has_more=False)


def _error(error):
    return ApiError("rid", error, "msg", None)


def _with_client(mk_store):
    con = mock.Mock()
    with mock.patch.object(base, "get_client", return_value=con):
        return mk_store(), con


def _tree():
    con = mock.Mock()
    con.files_list_folder.return_value = _page(
        _entry(FolderMetadata, "/r/sub"),
        _entry(FileMetadata, "/r/sub/a.txt"),
        _entry(DeletedMetadata, "/r/gone.txt"),
        _entry(FileMetadata, "/r/b.txt"),
    )
    con.files_download.side_effect = lambda path: (
        None,
        NS(status_code=200, content=path.encode()),
    )
    return con


@pytest.mark.parametrize("cls", [base.DropboxPersister, base.DropboxFiles])
def test_folders_are_not_keys_so_items_walks_the_whole_tree(cls):
    with mock.patch.object(base, "get_client", return_value=_tree()):
        s = cls("/r/")
    lead = "/r/" if cls is base.DropboxPersister else ""
    assert dict(s.items()) == {
        f"{lead}sub/a.txt": b"/r/sub/a.txt",
        f"{lead}b.txt": b"/r/b.txt",
    }
    assert len(s) == 2


def test_a_folder_is_not_contained():
    s, con = _with_client(lambda: base.DropboxFiles("/r/"))
    con.files_get_metadata.return_value = _entry(FolderMetadata, "/r/sub")
    assert "sub" not in s
    con.files_get_metadata.return_value = _entry(FileMetadata, "/r/b.txt")
    assert "b.txt" in s


def test_non_downloadable_files_are_not_keys():
    s, con = _with_client(lambda: base.DropboxFiles("/r/"))
    paper = FileMetadata(name="doc", path_display="/r/doc", is_downloadable=False)
    con.files_list_folder.return_value = _page(paper, _entry(FileMetadata, "/r/a"))
    con.files_get_metadata.return_value = paper
    con.files_download.return_value = (None, NS(status_code=200, content=b"A"))

    assert dict(s.items()) == {"a": b"A"}
    con.files_download.assert_called_once_with("/r/a")
    assert "doc" not in s
    with pytest.raises(KeyError):
        del s["doc"]
    con.files_delete_v2.assert_not_called()


def test_a_file_can_be_deleted_and_a_folder_can_not():
    s, con = _with_client(lambda: base.DropboxFiles("/r/"))
    con.files_get_metadata.return_value = _entry(FolderMetadata, "/r/sub")
    with pytest.raises(KeyError):
        del s["sub"]
    con.files_delete_v2.assert_not_called()
    con.files_get_metadata.return_value = _entry(FileMetadata, "/r/b.txt")
    del s["b.txt"]
    assert con.files_delete_v2.call_args.args[0] == "/r/b.txt"


@pytest.mark.parametrize(
    "lookup_error, raised",
    [
        (DropboxLookupError.not_found, KeyError),
        (DropboxLookupError.malformed_path(None), KeyError),
        (DropboxLookupError.not_file, KeyError),
        (DropboxLookupError.restricted_content, ApiError),
    ],
)
def test_only_the_absence_of_a_file_is_a_key_error(lookup_error, raised):
    s, con = _with_client(lambda: base.DropboxFiles("/r/"))
    con.files_download.side_effect = _error(DownloadError.path(lookup_error))
    with pytest.raises(raised):
        s["x"]


def test_a_download_error_that_is_not_about_the_path_comes_through():
    s, con = _with_client(lambda: base.DropboxFiles("/r/"))
    con.files_download.side_effect = _error(DownloadError.unsupported_file)
    with pytest.raises(ApiError):
        s["x"]


class _SharedFolder:
    """The part of the SDK client that serves a shared link's files, by relative path."""

    def __init__(self, files, folders):
        self.files, self.folders = files, folders

    def files_list_folder(self, *, path, shared_link, **_):
        assert shared_link.url == URL
        parent = f"{path}/"
        named = lambda paths: [
            p[len(parent) :]
            for p in paths
            if p.startswith(parent) and "/" not in p[len(parent) :]
        ]
        # not mounted in the account that asks, so without a path
        return _page(
            *(FolderMetadata(name=n) for n in named(self.folders)),
            *(FileMetadata(name=n) for n in named(self.files)),
        )

    def sharing_get_shared_link_file(self, url, path=None):
        assert url == URL
        if path in self.folders:
            raise _error(GetSharedLinkFileError.shared_link_is_directory)
        if path not in self.files:
            raise _error(GetSharedLinkFileError.shared_link_not_found)
        return None, NS(status_code=200, content=self.files[path])

    def sharing_get_shared_link_metadata(self, url, path=None):
        assert url == URL
        if path in self.folders:
            return FolderLinkMetadata(name=path)
        if path not in self.files:
            raise _error(SharedLinkError.shared_link_not_found)
        return FileLinkMetadata(name=path)


def _link_reader(**kwargs):
    client = _SharedFolder({"/a.txt": b"A", "/sub/b.txt": b"B"}, {"/sub"})
    with mock.patch.object(base, "get_client", return_value=client):
        return base.DropboxLinkReaderWithToken(URL, **kwargs)


def test_a_link_reader_reads_the_files_it_lists():
    s = _link_reader()
    assert dict(s.items()) == {"a.txt": b"A"}
    assert "a.txt" in s and "sub" not in s and "nope" not in s and 5 not in s
    assert s["sub/b.txt"] == b"B" and "sub/b.txt" in s


def test_a_link_reader_of_a_subfolder():
    s = _link_reader(path="/sub")
    assert dict(s.items()) == {"b.txt": b"B"} and "b.txt" in s


@pytest.mark.parametrize("key", ["nope", "sub", ""])
def test_a_link_reader_raises_key_error_where_there_is_no_file(key):
    s = _link_reader()
    with pytest.raises(KeyError):
        s[key]
    assert s.get(key, "default") == "default"


def test_a_link_reader_lets_other_errors_through():
    s, con = _with_client(lambda: base.DropboxLinkReaderWithToken(URL))
    denied = _error(GetSharedLinkFileError.shared_link_access_denied)
    con.sharing_get_shared_link_file.side_effect = denied
    con.sharing_get_shared_link_metadata.side_effect = _error(
        SharedLinkError.shared_link_access_denied
    )
    with pytest.raises(ApiError):
        s["a.txt"]
    with pytest.raises(ApiError):
        "a.txt" in s
