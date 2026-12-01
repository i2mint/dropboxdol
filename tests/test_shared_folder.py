"""Tests for the token-free shared-folder reader (i2mint/dropboxdol#8), with a fake
``http`` standing in for Dropbox (no network)."""

import io
import zipfile

import pytest

from dropboxdol import DropboxSharedFolderZip, SharedFolderError, shared_folder_name
from dropboxdol.shared_folder import _DropboxRedirects, download_url

LINK = "https://www.dropbox.com/scl/fo/abc123/xyz?rlkey=k&dl=0"
FILES = {"a.mp3": b"aaa", "sub/b.mp3": b"bb", "sub/notes.txt": b"n"}


def _zip(files, *, extra=()):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr("sub/", b"")  # a folder entry
        for name, data in [*files.items(), *extra]:
            z.writestr(name, data)
    return buf.getvalue()


class _Response:
    def __init__(self, body, headers):
        self._body, self.headers, self.read_calls = io.BytesIO(body), headers, 0

    def read(self, n=-1):
        self.read_calls += 1
        return self._body.read(n)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass


class FakeHttp:
    """Serves one body for the link's download URL and records every request."""

    def __init__(self, body, *, headers=None):
        self.body, self.urls, self.responses = body, [], []
        self.headers = {  # Content-Length is the body's, unless given here
            "Content-Disposition": "attachment; filename=\"My folder.zip\"; "
            "filename*=UTF-8''My%20folder%20%C3%A9.zip",
            **(headers or {}),
        }

    def __call__(self, url):
        self.urls.append(url)
        headers = {"Content-Length": str(len(self.body)), **self.headers}
        response = _Response(self.body, headers)
        self.responses.append(response)
        return response


def test_download_url_sets_dl_1_and_keeps_the_rest():
    assert download_url(LINK) == (
        "https://www.dropbox.com/scl/fo/abc123/xyz?rlkey=k&dl=1"
    )
    assert download_url(" https://dropbox.com/sh/a/b?raw=1 ") == (
        "https://dropbox.com/sh/a/b?dl=1"
    )


@pytest.mark.parametrize(
    "bad",
    [
        "http://www.dropbox.com/scl/fo/abc",  # not https
        "https://evil.example/scl/fo/abc",  # another host
        "https://www.dropbox.com.evil.example/scl/fo/abc",
        "https://www.dropbox.com/s/abc/file.mp3",  # a file link, not a folder
        "",
    ],
)
def test_download_url_refuses_what_is_not_a_shared_folder_link(bad):
    with pytest.raises(SharedFolderError):
        download_url(bad)


def test_shared_folder_name_reads_the_headers_only():
    http = FakeHttp(_zip(FILES))
    assert shared_folder_name(LINK, http=http) == "My folder é"
    assert http.urls == [download_url(LINK)]
    assert http.responses[0].read_calls == 0
    plain = FakeHttp(b"", headers={"Content-Disposition": 'attachment; filename="x.zip"'})
    assert shared_folder_name(LINK, http=plain) == "x"
    nameless = FakeHttp(b"", headers={"Content-Disposition": ""})
    assert shared_folder_name(LINK, http=nameless) == ""


def test_the_folder_as_a_mapping_downloaded_once():
    http = FakeHttp(_zip(FILES))
    s = DropboxSharedFolderZip(LINK, http=http)
    assert http.urls == []  # lazy
    assert list(s) == sorted(FILES)
    assert dict(s) == FILES
    assert len(s) == 3 and "sub/b.mp3" in s and "sub/" not in s and 3 not in s
    with pytest.raises(KeyError):
        s["missing"]
    assert len(http.urls) == 1
    s.close()


def test_paths_that_would_leave_the_folder_are_not_keys():
    unsafe = [("../evil", b"x"), ("sub/../../evil2", b"x"), ("a//b", b"x")]
    s = DropboxSharedFolderZip(LINK, http=FakeHttp(_zip(FILES, extra=unsafe)))
    assert sorted(s) == sorted(FILES)


def test_include_selects_the_keys():
    s = DropboxSharedFolderZip(
        LINK, include=lambda p: p.endswith(".mp3"), http=FakeHttp(_zip(FILES))
    )
    assert list(s) == ["a.mp3", "sub/b.mp3"]
    with pytest.raises(KeyError):
        s["sub/notes.txt"]


def test_max_bytes_refuses_a_declared_a_streamed_and_an_uncompressed_size():
    body = _zip(FILES)
    declared = FakeHttp(body, headers={"Content-Length": str(10**12)})
    with pytest.raises(SharedFolderError, match="download"):
        list(DropboxSharedFolderZip(LINK, http=declared))
    assert declared.responses[0].read_calls == 0  # refused before reading
    undeclared = FakeHttp(body, headers={"Content-Length": ""})
    with pytest.raises(SharedFolderError, match="download"):
        list(DropboxSharedFolderZip(LINK, http=undeclared, max_bytes=len(body) - 1))
    bomb = _zip({"big.bin": b"\0" * 100_000})  # compresses well below max_bytes
    with pytest.raises(SharedFolderError, match="uncompressed"):
        list(DropboxSharedFolderZip(LINK, http=FakeHttp(bomb), max_bytes=50_000))


def test_a_body_that_is_not_a_zip_says_why():
    s = DropboxSharedFolderZip(LINK, http=FakeHttp(b"<html>sign in</html>"))
    with pytest.raises(SharedFolderError, match="shared with anyone"):
        list(s)


def test_cache_dir_is_reused_until_refresh(tmp_path):
    http = FakeHttp(_zip(FILES))
    with DropboxSharedFolderZip(LINK, cache_dir=tmp_path, http=http) as s:
        assert dict(s) == FILES
    cached = s.cache_path
    assert cached.parent == tmp_path and cached.is_file()
    assert [p.name for p in tmp_path.iterdir()] == [cached.name]  # no temp left
    again = DropboxSharedFolderZip(LINK, cache_dir=tmp_path, http=http)
    assert dict(again) == FILES
    assert len(http.urls) == 1  # read from the cache
    http.body = _zip({"new.mp3": b"n"})
    again.refresh()
    assert list(again) == ["new.mp3"] and len(http.urls) == 2
    again.close()


def test_a_failed_download_leaves_the_cached_zip(tmp_path):
    http = FakeHttp(_zip(FILES))
    s = DropboxSharedFolderZip(LINK, cache_dir=tmp_path, http=http, max_bytes=10_000)
    assert dict(s) == FILES
    http.headers["Content-Length"] = str(10**9)
    with pytest.raises(SharedFolderError):
        s.refresh()
    assert dict(DropboxSharedFolderZip(LINK, cache_dir=tmp_path, http=http)) == FILES


def test_a_bad_link_is_refused_before_any_request():
    http = FakeHttp(b"")
    with pytest.raises(SharedFolderError):
        DropboxSharedFolderZip("https://example.com/scl/fo/x", http=http)
    assert http.urls == []


@pytest.mark.parametrize(
    "target, allowed",
    [
        ("https://uc123.dl.dropboxusercontent.com/zip_download_get/x", True),
        ("https://www.dropbox.com/scl/fo/abc?dl=1", True),
        ("https://169.254.169.254/latest/meta-data", False),
        ("http://uc123.dl.dropboxusercontent.com/x", False),
        ("https://dropboxusercontent.com.evil.example/x", False),
    ],
)
def test_redirects_go_only_to_dropbox_https_hosts(target, allowed):
    import urllib.request

    handler = _DropboxRedirects()
    req = urllib.request.Request("https://www.dropbox.com/scl/fo/abc?dl=1")
    if allowed:
        assert handler.redirect_request(req, None, 302, "Found", {}, target)
    else:
        with pytest.raises(SharedFolderError):
            handler.redirect_request(req, None, 302, "Found", {}, target)


# review fixes ------------------------------------------------------------------


def test_a_bad_body_never_reaches_the_cache(tmp_path):
    html = FakeHttp(b"<html>too many requests</html>")
    with pytest.raises(SharedFolderError, match="zip"):
        list(DropboxSharedFolderZip(LINK, cache_dir=tmp_path, http=html))
    assert list(tmp_path.iterdir()) == []  # nothing cached, so the next run retries
    good = FakeHttp(_zip(FILES))
    assert dict(DropboxSharedFolderZip(LINK, cache_dir=tmp_path, http=good)) == FILES


def test_a_truncated_download_is_refused_and_not_cached(tmp_path):
    body = _zip(FILES)
    short = FakeHttp(body[: len(body) // 2], headers={"Content-Length": str(len(body))})
    with pytest.raises(SharedFolderError, match="stopped"):
        list(DropboxSharedFolderZip(LINK, cache_dir=tmp_path, http=short))
    assert list(tmp_path.iterdir()) == []


def test_a_refresh_that_gets_a_bad_body_keeps_the_good_cache(tmp_path):
    http = FakeHttp(_zip(FILES))
    s = DropboxSharedFolderZip(LINK, cache_dir=tmp_path, http=http)
    assert dict(s) == FILES
    http.body = b"<html>sign in</html>"
    with pytest.raises(SharedFolderError):
        s.refresh()
    assert dict(s) == FILES  # reopened from the cache, which was kept
    assert dict(DropboxSharedFolderZip(LINK, cache_dir=tmp_path, http=http)) == FILES


@pytest.mark.parametrize(
    "bad",
    [
        "https://evil@www.dropbox.com/scl/fo/x",
        "https://user:pw@www.dropbox.com/scl/fo/x",
        "https://www.dropbox.com:8443/scl/fo/x",
    ],
)
def test_a_user_or_port_in_the_link_is_refused(bad):
    with pytest.raises(SharedFolderError):
        download_url(bad)


def test_the_first_of_entries_naming_one_path_wins():
    s = DropboxSharedFolderZip(
        LINK, http=FakeHttp(_zip({"a.mp3": b"first"}, extra=[("/a.mp3", b"second")]))
    )
    assert dict(s) == {"a.mp3": b"first"}


def test_max_members_refuses_a_zip_of_too_many_entries():
    many = {f"f{i}": b"" for i in range(20)}
    with pytest.raises(SharedFolderError, match="entries"):
        list(DropboxSharedFolderZip(LINK, http=FakeHttp(_zip(many)), max_members=10))


def test_the_folder_name_is_a_plain_name():
    for header, expected in [
        ('attachment; filename="../../etc/passwd.zip"', "passwd"),
        ("attachment; filename*=UTF-8''a%2Fb%5Cc.zip", "c"),
        ('attachment; filename="...zip"', ""),
    ]:
        http = FakeHttp(b"", headers={"Content-Disposition": header})
        assert shared_folder_name(LINK, http=http) == expected


def test_an_include_that_reads_the_store_is_refused_not_hung():
    holder = {}
    s = DropboxSharedFolderZip(
        LINK, include=lambda path: path in holder["s"], http=FakeHttp(_zip(FILES))
    )
    holder["s"] = s
    with pytest.raises(RuntimeError, match="include"):
        len(s)
