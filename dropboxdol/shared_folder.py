"""Read a public Dropbox shared-folder link with no token, through its folder download.

A shared-folder link (``https://www.dropbox.com/scl/fo/...``) with ``dl=1`` downloads the
whole folder as one zip, and its ``Content-Disposition`` names the folder. That needs no
app key or access token, unlike :class:`dropboxdol.DropboxLinkReaderWithToken`; the
cost is a whole-folder download per refresh, so for a large folder the token-based
reader stays the better choice (i2mint/dropboxdol#8).

    >>> download_url("https://www.dropbox.com/scl/fo/abc/xyz?rlkey=k&dl=0")
    'https://www.dropbox.com/scl/fo/abc/xyz?rlkey=k&dl=1'

``DropboxSharedFolderZip(url)`` is a ``Mapping[str, bytes]`` of the files in the folder,
keyed by their path inside it; ``shared_folder_name(url)`` is the folder's name.
Every request goes through one ``http(url)`` callable (default: ``urllib``, following
redirects only to Dropbox's own https hosts), so tests and other clients plug in there.
"""

import hashlib
import re
import tempfile
import threading
import urllib.parse
import urllib.request
import zipfile
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path, PurePosixPath
from typing import Optional

#: Hosts a shared-folder link may name.
DROPBOX_HOSTS = ("dropbox.com", "www.dropbox.com")
#: Path prefixes of shared-folder links (``scl/fo`` today, ``sh`` for older links).
DROPBOX_FOLDER_PATHS = ("/scl/fo/", "/sh/")
#: Domains a download may be redirected to (the host itself or a subdomain of it).
DOWNLOAD_DOMAINS = ("dropbox.com", "dropboxusercontent.com")
#: Default ceiling for the download and for the files it holds, uncompressed.
DFLT_MAX_BYTES = 4 * 1024**3
#: Default ceiling for the number of entries in the zip (each costs memory before any read).
DFLT_MAX_MEMBERS = 100_000
HTTP_TIMEOUT_S = 60
CHUNK = 1024 * 1024
USER_AGENT = "dropboxdol"


class SharedFolderError(ValueError):
    """A shared-folder link that cannot be read (not a folder link, not shared, too big)."""


def download_url(url: str) -> str:
    """The shared-folder link with ``dl=1`` (its zip download). Refuses anything but an
    https Dropbox shared-folder link, so a caller cannot be made to fetch another host.

    >>> download_url("https://dropbox.com/sh/abc/def?dl=0&raw=1")
    'https://dropbox.com/sh/abc/def?dl=1'
    >>> download_url("https://example.com/scl/fo/abc")
    Traceback (most recent call last):
    ...
    dropboxdol.shared_folder.SharedFolderError: not a Dropbox shared-folder link (https://www.dropbox.com/scl/fo/...): 'https://example.com/scl/fo/abc'
    """
    parts = urllib.parse.urlsplit((url or "").strip())
    if (
        parts.scheme != "https"
        or parts.netloc.lower() not in DROPBOX_HOSTS  # no user, password or port
        or not parts.path.startswith(DROPBOX_FOLDER_PATHS)
    ):
        raise SharedFolderError(
            "not a Dropbox shared-folder link "
            f"(https://www.dropbox.com/scl/fo/...): {url!r}"
        )
    query = [
        (k, v)
        for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
        if k not in ("dl", "raw")
    ]
    query.append(("dl", "1"))
    return urllib.parse.urlunsplit(
        ("https", parts.netloc, parts.path, urllib.parse.urlencode(query), "")
    )


def _on_download_domain(url: str) -> bool:
    parts = urllib.parse.urlsplit(url)
    host = (parts.hostname or "").lower()
    return parts.scheme == "https" and any(
        host == d or host.endswith(f".{d}") for d in DOWNLOAD_DOMAINS
    )


class _DropboxRedirects(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only to https on Dropbox's own domains."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _on_download_domain(newurl):
            raise SharedFolderError(
                f"Dropbox redirected to a host this reader does not fetch from: {newurl!r}"
            )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_opener = urllib.request.build_opener(_DropboxRedirects)


def urlopen_dropbox(url: str, *, timeout: float = HTTP_TIMEOUT_S):
    """GET ``url`` (a response: a context manager with ``.headers`` and ``.read(n)``),
    following redirects only to Dropbox's https hosts. The default ``http`` here."""
    if not _on_download_domain(url):
        raise SharedFolderError(f"not a Dropbox https URL: {url!r}")
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    return _opener.open(request, timeout=timeout)


def _filename_of(headers) -> str:
    """The file name a ``Content-Disposition`` header gives (``filename*`` first)."""
    cd = headers.get("Content-Disposition") or headers.get("content-disposition") or ""
    m = re.search(r"filename\*=UTF-8''([^;]+)", cd, re.IGNORECASE)
    if m:
        return urllib.parse.unquote(m.group(1).strip().strip('"'))
    m = re.search(r'filename="?([^";]+)"?', cd, re.IGNORECASE)
    return m.group(1).strip() if m else ""


def shared_folder_name(url: str, *, http: Callable = urlopen_dropbox) -> str:
    """The shared folder's name: its download's file name without ``.zip``. Only the
    response headers are read, not the body. ``""`` when Dropbox names none. The name
    comes from the server: it is reduced to a plain name (no folder part), but treat
    it as untrusted text."""
    with http(download_url(url)) as response:
        name = _filename_of(response.headers)
    name = re.split(r"[/\\]", name)[-1].strip()
    name = name[:-4] if name.lower().endswith(".zip") else name
    return "" if name in (".", "..") else name


def _member_path(name: str) -> Optional[str]:
    """A zip member's path inside the folder (``"sub/a.mp3"``), or ``None`` for a
    folder entry or a path that would leave the folder (``..``, empty segments).

    >>> _member_path("sub/a.mp3"), _member_path("sub/"), _member_path("../x")
    ('sub/a.mp3', None, None)
    """
    if name.endswith("/") or "\\" in name:
        return None
    p = PurePosixPath(name.lstrip("/"))
    if not p.parts or any(
        part in ("..", ".", "") for part in name.lstrip("/").split("/")
    ):
        return None
    return str(p)


class DropboxSharedFolderZip(Mapping):
    """The files of a public Dropbox shared folder, ``{path inside the folder: bytes}``,
    read from the folder's zip download, with no token.

    The zip is downloaded once, on first use: into ``cache_dir`` (then reused by later
    instances, until :meth:`refresh`), or into an anonymous temporary file that goes
    away with the object. Folder entries and paths that would leave the folder are not
    keys. The download, and the files it holds once uncompressed, may not exceed
    ``max_bytes`` (:class:`SharedFolderError` otherwise).

    :param url: The shared-folder link (``https://www.dropbox.com/scl/fo/...``).
    :param include: ``include(path) -> bool``: which files are keys (default: all),
        e.g. ``lambda p: p.endswith(".mp3")``. It may not read this store. Excluded files do not count toward
        ``max_bytes`` once the zip is here.
    :param cache_dir: A folder to keep the zip in, named from the link's hash.
    :param max_bytes: Ceiling for the download and for the included files' total size.
    :param max_members: Ceiling for the number of entries in the zip.
    :param http: ``http(url)`` returning a response (a context manager with
        ``.headers`` and ``.read(n)``). Default :func:`urlopen_dropbox`.

    Use it as a context manager (or call :meth:`close`) to release the open zip.
    Reads are thread-safe; iterating while another thread calls :meth:`refresh` is not
    (the keys may come from one download and the values from the next).
    """

    def __init__(
        self,
        url: str,
        *,
        include: Optional[Callable[[str], bool]] = None,
        cache_dir=None,
        max_bytes: int = DFLT_MAX_BYTES,
        max_members: int = DFLT_MAX_MEMBERS,
        http: Callable = urlopen_dropbox,
    ):
        self.url = url
        self.download_url = download_url(url)  # refuses a bad link before any request
        self.include = include
        self.cache_dir = None if cache_dir is None else Path(cache_dir)
        self.max_bytes = max_bytes
        self.max_members = max_members
        self.http = http
        self._lock = threading.RLock()  # re-entrant, so a re-entry is refused, not hung
        self._opening = False
        self._file = None  # the open zip's file object
        self._zip = None
        self._members = None  # {path: ZipInfo}

    def __repr__(self):
        return f"{type(self).__name__}({self.url!r})"

    @property
    def cache_path(self) -> Optional[Path]:
        """Where the zip is kept, when ``cache_dir`` is given."""
        if self.cache_dir is None:
            return None
        digest = hashlib.sha256(self.download_url.encode()).hexdigest()[:16]
        return self.cache_dir / f"dropbox-folder-{digest}.zip"

    # Mapping -------------------------------------------------------------------

    def __getitem__(self, path: str) -> bytes:
        with self._lock:  # one reader of the zip at a time, never a closed one
            self._ensure_open()
            info = self._members.get(path) if isinstance(path, str) else None
            if info is None:
                raise KeyError(path)
            return self._zip.read(info)

    def __iter__(self) -> Iterator[str]:
        return iter(self._loaded())

    def __len__(self) -> int:
        return len(self._loaded())

    def __contains__(self, path) -> bool:
        return isinstance(path, str) and path in self._loaded()

    # Download --------------------------------------------------------------------

    def refresh(self) -> None:
        """Download the folder again (the cached zip is replaced)."""
        with self._lock:
            self._close_zip()
            self._open(download=True)

    def close(self) -> None:
        """Release the open zip (it is reopened, from the cache or a new download, on
        next use)."""
        with self._lock:
            self._close_zip()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _loaded(self) -> dict:
        with self._lock:
            self._ensure_open()
            return self._members

    def _ensure_open(self) -> None:
        """Open the zip if it is not (holding ``_lock``): the cached one, else a
        download."""
        if self._members is None:
            if self._opening:
                raise RuntimeError(
                    "include() read the store it is choosing the keys of"
                )
            cached = self.cache_path
            self._opening = True
            try:
                self._open(download=not (cached and cached.is_file()))
            finally:
                self._opening = False

    def _open(self, *, download: bool) -> None:
        cached = self.cache_path
        fh = self._download() if download else open(cached, "rb")
        try:
            if not zipfile.is_zipfile(fh):
                raise SharedFolderError(
                    "Dropbox did not send the folder as a zip "
                    f"(is the link shared with anyone who has it?): {self.url!r}"
                )
            z = zipfile.ZipFile(fh)
            members = self._chosen_members(z)
            if download and cached is not None:
                # only a download that checked out replaces the cached zip
                from dol import atomic_write  # a crash leaves the old zip, or none

                cached.parent.mkdir(parents=True, exist_ok=True)
                fh.seek(0)
                atomic_write(cached, iter(lambda: fh.read(CHUNK), b""))
        except BaseException:
            fh.close()
            raise
        self._file, self._zip, self._members = fh, z, members

    def _download(self):
        """The folder's zip in an anonymous temporary file, positioned at its start."""
        fh = tempfile.TemporaryFile()
        try:
            for chunk in self._download_chunks():
                fh.write(chunk)
            fh.seek(0)
        except BaseException:
            fh.close()
            raise
        return fh

    def _download_chunks(self):
        too_big = lambda n: SharedFolderError(
            f"the folder's download is {n} bytes or more; max_bytes={self.max_bytes}"
        )
        with self.http(self.download_url) as response:
            declared = int(response.headers.get("Content-Length") or 0)
            if declared > self.max_bytes:
                raise too_big(declared)
            got = 0
            while chunk := response.read(CHUNK):
                got += len(chunk)
                if got > self.max_bytes:
                    raise too_big(got)
                yield chunk
        if declared and got != declared:
            raise SharedFolderError(
                f"the download stopped at {got} of {declared} bytes: try again"
            )

    def _chosen_members(self, z: zipfile.ZipFile) -> dict:
        keep = self.include or (lambda path: True)
        infos = z.infolist()
        if len(infos) > self.max_members:
            raise SharedFolderError(
                f"the folder's zip has {len(infos)} entries; max_members={self.max_members}"
            )
        members = {}
        for info in infos:
            path = _member_path(info.filename)
            if path is not None and path not in members and keep(path):
                members[path] = info  # the first of entries that name one path
        total = sum(info.file_size for info in members.values())
        if total > self.max_bytes:
            raise SharedFolderError(
                f"the folder's files take {total} bytes uncompressed; "
                f"max_bytes={self.max_bytes}"
            )
        return dict(sorted(members.items()))

    def _close_zip(self) -> None:
        z, fh = self._zip, self._file
        self._zip = self._file = self._members = None
        if z is not None:
            z.close()
        if fh is not None:
            fh.close()
