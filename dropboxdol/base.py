"""Base functions for dropboxdol."""

from typing import Union

import unicodedata
import dropbox
from dropbox.exceptions import ApiError, AuthError
from dropbox.stone_validators import ValidationError as _PathValidationError
from dropbox.sharing import SharedLinkSettings, RequestedVisibility
from dropboxdol.util import (
    # get_access_token,
    # DFLT_ACCESS_TOKEN,
    get_local_full_path,
    modify_url_dl,
    compute_dbx_file_path,
)
from dropboxdol.connection import get_client, DFLT_CONFIG_FILE


HTTP_OK = 200


def create_or_get_shared_link(dbx: dropbox.Dropbox, dbx_file_path: str) -> str:
    """
    Create a shared link for the given Dropbox file path.

    If a shared link already exists, list and return the first one.
    Raises an exception with detailed information on authentication errors.
    """
    settings = SharedLinkSettings(requested_visibility=RequestedVisibility.public)
    try:
        link_metadata = dbx.sharing_create_shared_link_with_settings(
            dbx_file_path, settings
        )
        return link_metadata.url
    except ApiError as err:
        # If the error indicates a shared link already exists, retrieve it.
        if err.error.is_shared_link_already_exists():
            try:
                links = dbx.sharing_list_shared_links(
                    path=dbx_file_path, direct_only=True
                ).links
                if links:
                    return links[0].url
                else:
                    raise Exception(
                        "A shared link for the file exists but could not be retrieved."
                    )
            except Exception as list_err:
                raise Exception(
                    f"Failed to list existing shared links for '{dbx_file_path}': {list_err}"
                )
        elif isinstance(err, AuthError):
            raise Exception(
                "Authentication failed. The access token provided (or retrieved from environment variable) appears invalid. "
                "First attempted to fetch the token from os.environ using the provided key; if not found, used the given access token. "
                "Please verify that your access token is correct and has the necessary scopes."
            )
        else:
            raise Exception(
                f"Failed to create shared link for '{dbx_file_path}': {err}"
            )


def dropbox_link(
    path: str,
    *,
    dropbox_local_rootdir: str = None,
    dl: int = 0,
    access_config: str | dict = DFLT_CONFIG_FILE,
) -> str:
    """
    Returns a shareable Dropbox URL for the file at the given local path.

    The function:
      1. Retrieves the access token from os.environ using the given key or uses the provided token.
      2. Determines the absolute local file path (using dropbox_path if needed).
      3. Computes the Dropbox file path relative to the Dropbox folder.
      4. Attempts to create a shared link, or retrieves an existing one if it already exists.
      5. Modifies the URL to include the specified 'dl' parameter (e.g., dl=1 for direct download).

    Parameters:
      path (str): The file path (absolute or relative).
      dropbox_local_rootdir (Optional[str]): The local root Dropbox folder. If not provided, it will be inferred.
      dl (int): The value for the 'dl' parameter in the shared URL (default is 0).
      access_config (str): The access configuration (dict or file path)

    Returns:
      str: The modified shared URL.

    Raises:
      FileNotFoundError: If the file does not exist.
      Exception: For issues with path computation or Dropbox API errors.
    """
    # Get the access token

    # Determine the local full path and Dropbox folder
    local_full_path, dbx_root = get_local_full_path(path, dropbox_local_rootdir)

    # Compute the Dropbox file path
    dbx_file_path = compute_dbx_file_path(local_full_path, dbx_root)

    # Initialize the Dropbox client
    client = get_client(access_config)

    # Create or retrieve the shared link
    shared_url = create_or_get_shared_link(client, dbx_file_path)

    # Modify the URL with the desired dl parameter
    final_url = modify_url_dl(shared_url, dl)

    return final_url


# -----------------------------------------------------------------------------
# Old stuff


from dropbox import Dropbox
from dropbox.files import DownloadError
from dropbox.exceptions import ApiError
from dropbox.files import DeletedMetadata, FolderMetadata, SharedLink, WriteMode
from dropbox.sharing import FolderLinkMetadata

from dol.base import Persister
from dol.mixins import ReadOnlyMixin


def _is_file_not_found_error(error_object) -> bool:
    """Whether a ``files_download`` ApiError means "no file at that path" (nothing there,
    or a folder), as opposed to a file that can't be read (restricted, unsupported...)."""
    err = error_object.error
    if not (isinstance(err, DownloadError) and err.is_path()):
        return False
    path_err = err.get_path()
    return (
        path_err.is_not_found()
        or path_err.is_malformed_path()
        or path_err.is_not_file()
    )


def _is_path_lookup_miss(error_object) -> bool:
    """Whether a ``files_get_metadata`` ApiError means "no such path"."""
    err = error_object.error
    if not (hasattr(err, "is_path") and err.is_path()):
        return False
    path_err = err.get_path()
    return path_err.is_not_found() or path_err.is_malformed_path()


def _is_file_entry(entry) -> bool:
    """Only include files that Dropbox can download without an export."""
    return (
        not isinstance(entry, (FolderMetadata, DeletedMetadata))
        and getattr(entry, "is_downloadable", True) is not False
    )


def _downloaded_bytes(k, response) -> bytes:
    if response.status_code != HTTP_OK:
        raise ValueError(
            f"Download of {k!r} answered HTTP {response.status_code}, "
            f"not {HTTP_OK} (yet the file seems to exist)."
        )
    return response.content


class DropboxPersister(Persister):
    """
    A persister for dropbox. Its keys are the paths of the files; folders are not keys.
    You need to have the python connector (if you don't: pip install dropbox)
    You also need to have a token for your dropbox app. If you don't it's a google away.
    Finally, for the test below, you need to put this token in ~/.py2store_configs.json' under key
    dropbox.__init__kwargs, and have a folder named /py2store_data/test/ in your app space.

    >>> from dropboxdol.tests.test_dropbox import test_config
    >>> from dropboxdol import DropboxPersister
    >>> s = DropboxPersister('/py2store_data/test/', connection_config=test_config)
    >>> if '/py2store_data/test/_can_remove' in s:
    ...     del s['/py2store_data/test/_can_remove']
    ...
    >>>
    >>> n = len(s)
    >>> if n == 1:
    ...     assert list(s) == ['/py2store_data/test/_can_remove']
    ...
    >>> s['/py2store_data/test/_can_remove'] = b'this is a test'
    >>> assert len(s) == n + 1
    >>> assert s['/py2store_data/test/_can_remove'] == b'this is a test'
    >>> '/py2store_data/test/_can_remove' in s
    True
    >>> del s['/py2store_data/test/_can_remove']
    """

    def __init__(
        self,
        rootdir="",
        *,
        connection_config=DFLT_CONFIG_FILE,
        files_upload_kwargs=None,
        files_list_folder_kwargs=None,
        rev=None,
    ):

        if connection_config is None:
            connection_config = {}
        if files_upload_kwargs is None:
            files_upload_kwargs = {"mode": WriteMode.overwrite}
        if files_list_folder_kwargs is None:
            files_list_folder_kwargs = {
                "recursive": True,
                "include_non_downloadable_files": False,
            }

        self._prefix = rootdir
        self._con = get_client(connection_config)
        self._connection_config = connection_config
        self._files_upload_kwargs = files_upload_kwargs
        self._files_list_folder_kwargs = files_list_folder_kwargs
        self._rev = rev

    # TODO: __len__ is taken from Persister, which iterates and counts. Not efficient. Find direct api for this!

    def __iter__(self):
        r = self._con.files_list_folder(self._prefix, **self._files_list_folder_kwargs)
        while True:
            # ``path_display`` is null for entries that aren't mounted: they have no
            # path to address them by, so they can't be keys.
            yield from (
                x.path_display
                for x in r.entries
                if x.path_display is not None and _is_file_entry(x)
            )
            if not r.has_more:
                break
            r = self._con.files_list_folder_continue(r.cursor)

    def __contains__(self, k):
        # Dropbox paths are case-insensitive: ask the server instead of scanning the
        # listing (which is case-sensitive, and costs a full listing).
        if not isinstance(k, str):
            return False
        try:
            metadata = self._con.files_get_metadata(k)
        except _PathValidationError:
            # the SDK rejects, before any request, a key that isn't a valid path
            # (e.g. 'a.txt' under the default rootdir ''): it can't be in the store
            return False
        except ApiError as e:
            if _is_path_lookup_miss(e):
                return False
            raise
        return _is_file_entry(metadata)

    def __getitem__(self, k):
        try:
            metadata, contents_response = self._con.files_download(k)
        except ApiError as e:
            if _is_file_not_found_error(e):
                raise KeyError(f"Key doesn't exist: {k}")
            raise

        return _downloaded_bytes(k, contents_response)

    def __setitem__(self, k, v):
        return self._con.files_upload(v, k, **self._files_upload_kwargs)

    def __delitem__(self, k):
        if k not in self:  # a folder isn't a key: deleting it would delete all it holds
            raise KeyError(k)
        return self._con.files_delete_v2(k, self._rev)


def _entry_is_dir(entry):
    return not hasattr(entry, "is_downloadable")


def _entry_is_file(entry):
    return hasattr(entry, "is_downloadable")


def _is_link_miss(error_object) -> bool:
    """Whether an ApiError of a shared-link endpoint means "no file there" (nothing
    there, or a folder)."""
    err = error_object.error
    return any(
        getattr(err, is_miss, lambda: False)()
        for is_miss in ("is_shared_link_not_found", "is_shared_link_is_directory")
    )


class DropboxLinkReaderWithToken(ReadOnlyMixin, DropboxPersister):
    """Read the files of a shared folder, given its link (and a token to ask with).

    The keys are the names of the files directly in the folder (or in its subfolder
    ``path``). Subfolders are not keys, but a file in one can be read, by its path
    relative to the folder (``s["inner_folder/a.txt"]``).
    """

    def __init__(
        self,
        url,
        connection_config=DFLT_CONFIG_FILE,
        *,
        # copied from DropboxBase.files_list_folder
        path="",
        recursive=False,
        include_media_info=False,
        include_deleted=False,
        include_has_explicit_shared_members=False,
        include_mounted_folders=True,
        limit=None,
        include_property_groups=None,
        include_non_downloadable_files=True,
    ):
        self._con = get_client(connection_config)
        self.url = url
        self.shared_link = SharedLink(url=url)
        self.files_list_folder_kwargs = dict(
            path=path,
            recursive=recursive,
            include_media_info=include_media_info,
            include_deleted=include_deleted,
            include_has_explicit_shared_members=include_has_explicit_shared_members,
            include_mounted_folders=include_mounted_folders,
            limit=limit,
            include_property_groups=include_property_groups,
            include_non_downloadable_files=include_non_downloadable_files,
        )

    def __iter__(self):
        return (x.name for x in self._raw_iter() if _is_file_entry(x))

    def _path_in_link(self, k) -> str:
        """The path of key ``k`` relative to the shared folder, as the API takes it."""
        folder = self.files_list_folder_kwargs["path"].strip("/")
        return "/" + "/".join(filter(None, [folder, k.strip("/")]))

    def __contains__(self, k):
        if not isinstance(k, str) or not k.strip("/"):
            return False
        try:
            metadata = self._con.sharing_get_shared_link_metadata(
                self.url, path=self._path_in_link(k)
            )
        except ApiError as e:
            if _is_link_miss(e):
                return False
            raise
        return not isinstance(metadata, FolderLinkMetadata)

    def __getitem__(self, k):
        if not isinstance(k, str) or not k.strip("/"):
            raise KeyError(k)
        try:
            _, response = self._con.sharing_get_shared_link_file(
                self.url, path=self._path_in_link(k)
            )
        except ApiError as e:
            if _is_link_miss(e):
                raise KeyError(f"No file {k!r} at {self.url} (or no such link)") from e
            raise
        return _downloaded_bytes(k, response)

    def _raw_iter(self):
        client = self._con

        result = client.files_list_folder(
            shared_link=self.shared_link, **self.files_list_folder_kwargs
        )

        yield from result.entries

        while result.has_more:
            result = client.files_list_folder_continue(result.cursor)
            yield from result.entries

    # TODO: Old. Delete when sure not needed

    # def _yield_from_files_list_folder(self, path, path_gen):
    #     """
    #     yield paths from path_gen, which can be a files_list_folder or a files_list_folder_continue,
    #     in a depth search manner.
    #     """
    #     for x in path_gen.entries:
    #         if _entry_is_file(x):
    #             yield x.path_display
    #         else:
    #             folder_path = _extend_path(path, x.name)
    #             yield from self._get_path_gen_from_path(path=folder_path)

    #     if path_gen.has_more:
    #         yield from self._get_path_gen_from_cursor(path_gen.cursor, path=path)

    # def _get_path_gen_from_path(self, path):
    #     path_gen = self._con.files_list_folder(
    #         path=path, recursive=False, shared_link=self.shared_link
    #     )
    #     yield from self._yield_from_files_list_folder(path, path_gen)

    # def _get_path_gen_from_cursor(self, cursor, path):
    #     path_gen = self._con.files_list_folder_continue(cursor)
    #     yield from self._yield_from_files_list_folder(path, path_gen)

    # def __iter__(self):
    #     yield from self._get_path_gen_from_path(path="")


from functools import wraps

from dol.base import Store
from dol.paths import PrefixRelativizationMixin


def _fold(text):
    """Case-insensitive, normalisation-insensitive form of a path (``ß`` ~ ``SS``, NFD ~ NFC)."""
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", text).casefold())


def _folded_prefix_length(_id, prefix):
    """How many characters of ``_id`` the (differently cased or normalised) ``prefix``
    covers, or ``None`` if ``_id`` is not under it.

    Folding can change lengths (``ß`` folds to ``ss``), so ``_id`` is not sliced by
    ``len(prefix)``: try each cut until the folded heads agree.
    """
    wanted = _fold(prefix)
    for n in range(1, len(_id) + 1):
        head = _fold(_id[:n])
        if head == wanted:
            return n
        if len(head) > len(wanted):
            break
    return None


class DropboxFiles(PrefixRelativizationMixin, Store, DropboxPersister):
    # def __init__(
    #     self,
    #     rootdir='',
    #     *,
    #     connection_config=DFLT_CONFIG_FILE,
    #     files_upload_kwargs=None,
    #     files_list_folder_kwargs=None,
    #     rev=None,
    # ):
    #     kwargs = {k: v for k, v in locals().items() if k != "self"}
    #     super().__init__(store=DropboxPersister(**kwargs))
    #     self._prefix = self.store._prefix

    @wraps(DropboxPersister.__init__)
    def __init__(self, *args, **kwargs):
        super().__init__(store=DropboxPersister(*args, **kwargs))
        self._prefix = self.store._prefix

    # Rootdirs that name a folder by id or namespace instead of by path.
    _ID_ROOTDIR_PREFIXES = ("id:", "ns:")

    @property
    def _display_prefix(self):
        """The prefix of the ids (``path_display``) that listing yields.

        Same as the rootdir, except for ``id:``/``ns:`` rootdirs, which are accepted
        by the API but never appear in ``path_display``: those are resolved, once,
        to the folder's display path.
        """
        prefix = self._prefix
        if not prefix.startswith(self._ID_ROOTDIR_PREFIXES):
            return prefix
        try:
            return self._resolved_display_prefix
        except AttributeError:
            pass
        folder = prefix.rstrip("/")
        path_display = getattr(
            self.store._con.files_get_metadata(folder), "path_display", None
        )
        if path_display is None:
            raise ValueError(
                f"Can't resolve rootdir {prefix!r} to a path: Dropbox returned no "
                "path_display for it. Use a path rootdir (e.g. '/MyFolder/') instead."
            )
        self._resolved_display_prefix = path_display.rstrip("/") + (
            "/" if prefix.endswith("/") else ""
        )
        return self._resolved_display_prefix

    def _key_of_id(self, _id):
        # Dropbox paths are case-insensitive, and ``path_display`` may be cased
        # differently from the rootdir as typed ('/MyFolder/' vs '/myfolder/a.txt').
        # Match the prefix case-insensitively (slicing by its length), and leave truly
        # out-of-scope ids to dol, which raises OutOfScopeKeyError (i2mint/dol#82).
        prefix = self._display_prefix
        if prefix and (n := _folded_prefix_length(_id, prefix)) is not None:
            return _id[n:]
        return super()._key_of_id(_id)

    def _id_of_key(self, k):
        # Listing strips the rootdir, including its trailing slash if present.
        # Exactly one of the rootdir and the key must supply the separator.
        needs_slash = not self._prefix.endswith("/")
        if not isinstance(k, str) or k.startswith("/") != needs_slash:
            raise KeyError(k)
        if not k or k.endswith("/") or "//" in k:
            raise KeyError(k)
        return super()._id_of_key(k)

    def __contains__(self, k):
        try:
            path = self._id_of_key(k)
        except KeyError:
            return False
        return path in self.store


DropboxBinaryStore = DropboxFiles  # backwards compatibility


class DropboxTextFiles(DropboxFiles):
    def _obj_of_data(self, data):
        return data.decode()

    def _data_of_obj(self, obj):
        return obj.encode()


DropboxTextStore = DropboxTextFiles  # backwards compatibility
