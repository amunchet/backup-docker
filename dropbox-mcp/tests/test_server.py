import asyncio
import base64
import importlib
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import dropbox
import pytest
from dropbox.common import PathRoot
from dropbox.files import FileMetadata, FolderMetadata, ListFolderResult
from dropbox.sharing import AccessLevel
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.utilities.types import Image

import server


def file_md(path, size=5):
    return FileMetadata(
        name=path.rsplit("/", 1)[-1], id="id:" + path, path_display=path, path_lower=path.lower(),
        size=size, rev="0123456789", client_modified=datetime(2026, 1, 1), server_modified=datetime(2026, 1, 1),
    )


def ctx(*permissions):
    return SimpleNamespace(headers={"x-auth-user": "google-oauth2|1", "x-auth-permissions": ",".join(permissions)})


@pytest.fixture
def dbx(monkeypatch):
    client = MagicMock()
    client.at = {"42": MagicMock()}  # clients rooted at a shared or team folder, by its namespace ID
    monkeypatch.setattr(server, "dbx", lambda namespace="": client.at[namespace] if namespace else client)
    monkeypatch.setattr(server, "WRITABLE_PATHS", ["/Shared/Team", "ns:42"])
    monkeypatch.setattr(server, "WRITE_PERMISSION", "dropbox:write")
    return client


@pytest.mark.parametrize("raw, expected", [
    ("", ""), ("/", ""), ("//", ""), ("Docs/", "/Docs"), ("/Docs//a/./b.txt", "/Docs/a/b.txt"),
    ("ns:42", "ns:42"), ("ns:42/sub/", "ns:42/sub"), ("id:abc", "id:abc"),
])
def test_clean(raw, expected):
    assert server.clean(raw) == expected


def test_clean_refuses_parent_segments():
    with pytest.raises(ToolError):
        server.clean("/Shared/Team/../../Private/secret.txt")


@pytest.mark.parametrize("path, writable", [
    ("/Shared/Team", True),
    ("/shared/team/Notes.txt", True),  # Dropbox paths are case-insensitive
    ("/Shared/Team/a/b.txt", True),
    ("/Shared/TeamOther/x.txt", False),  # prefix of a name, not a folder
    ("/Shared", False),
    ("/Private/x.txt", False),
    ("ns:42/x.txt", True),
    ("ns:420/x.txt", False),
    ("id:anything", False),
])
def test_is_writable(dbx, path, writable):
    assert server.is_writable(path) == writable


def test_list_folder_pages_and_flags_writable(dbx):
    dbx.files_list_folder.return_value = ListFolderResult(
        entries=[FolderMetadata(name="Team", id="id:t", path_display="/Shared/Team", path_lower="/shared/team",
                                shared_folder_id="42")],
        cursor="c1", has_more=True)
    dbx.files_list_folder_continue.return_value = ListFolderResult(
        entries=[file_md("/Shared/readme.md")], cursor="c2", has_more=False)

    result = server.list_folder("/Shared/")

    dbx.files_list_folder.assert_called_once_with("/Shared", recursive=False, limit=2000)
    assert result["truncated"] is False
    team, readme = result["entries"]
    assert team == {"name": "Team", "path": "/Shared/Team", "id": "id:t", "type": "folder",
                    "shared_folder_id": "42", "writable": True}
    assert readme["type"] == "file" and readme["writable"] is False


def test_ns_paths_are_reached_from_their_folder_and_come_back_as_ns_paths(dbx):
    """Team folders, and shared folders not added to the account: Dropbox only reaches them rooted at them."""
    no_path = file_md("/Sub/y.txt")
    no_path.path_display = no_path.path_lower = None
    dbx.at["42"].files_list_folder.return_value = ListFolderResult(
        entries=[file_md("/Sub/x.txt"), no_path], cursor="c", has_more=False)

    x, y = server.list_folder("ns:42/Sub/")["entries"]

    dbx.at["42"].files_list_folder.assert_called_once_with("/Sub", recursive=False, limit=2000)
    dbx.files_list_folder.assert_not_called()
    assert (x["path"], y["path"], x["writable"]) == ("ns:42/Sub/x.txt", "ns:42/Sub/y.txt", True)

    dbx.at["42"].files_upload.return_value = file_md("/notes.txt")
    assert server.write_file("ns:42/notes.txt", "hi", ctx("dropbox:write"))["path"] == "ns:42/notes.txt"
    assert dbx.at["42"].files_upload.call_args.args == (b"hi", "/notes.txt")

    dbx.at["42"].files_search_v2.return_value = SimpleNamespace(
        matches=[SimpleNamespace(metadata=SimpleNamespace(get_metadata=lambda: file_md("/Sub/x.txt")))])
    [found] = server.search("x", "ns:42")
    assert found["path"] == "ns:42/Sub/x.txt"
    assert dbx.at["42"].files_search_v2.call_args.kwargs["options"].path is None  # the whole folder


def test_ns_clients_are_rooted_at_their_folder(monkeypatch):
    for name in ("APP_KEY", "APP_SECRET", "DROPBOX_REFRESH_TOKEN"):
        monkeypatch.setattr(server, name, "x")
    monkeypatch.setattr(server.dropbox, "Dropbox", MagicMock())
    server.dbx.cache_clear()
    try:
        assert server.dbx("42") is server.dbx("42")  # kept, so it refreshes its access token only when it expires
        server.dropbox.Dropbox.return_value.with_path_root.assert_called_once_with(PathRoot.namespace_id("42"))
    finally:
        server.dbx.cache_clear()


@pytest.mark.parametrize("folder, namespace, inner", [
    ("/Projects", "", "/Projects"),
    ("ns:42", "42", ""),
    ("ns:42/Drawings", "42", "/Drawings"),
])
def test_with_one_folder_it_is_the_top_level(dbx, monkeypatch, folder, namespace, inner):
    monkeypatch.setattr(server, "DROPBOX_FOLDER", folder)
    monkeypatch.setattr(server, "WRITABLE_PATHS", ["/Outbox"])
    me = ctx("dropbox:write", "dropbox:folder:" + folder.rsplit("/", 1)[-1])
    client = dbx.at[namespace] if namespace else dbx
    client.files_list_folder.return_value = ListFolderResult(
        entries=[FolderMetadata(name="Outbox", id="id:o", path_display=f"{inner}/Outbox", path_lower=f"{inner}/outbox".lower()),
                 file_md(f"{inner}/Outbox/a.txt")], cursor="c", has_more=False)

    outbox, a = server.list_folder("", recursive=True, ctx=me)["entries"]

    client.files_list_folder.assert_called_once_with(inner, recursive=True, limit=2000)
    assert (outbox["path"], a["path"], a["writable"]) == ("/Outbox", "/Outbox/a.txt", True)

    client.files_download.return_value = (file_md(f"{inner}/Outbox/a.txt"), SimpleNamespace(content=b"hi"))
    assert server.read_file("/Outbox/a.txt", ctx=me) == "hi"
    client.files_download.assert_called_once_with(f"{inner}/Outbox/a.txt")

    client.files_search_v2.return_value = SimpleNamespace(
        matches=[SimpleNamespace(metadata=SimpleNamespace(get_metadata=lambda: file_md(f"{inner}/Outbox/a.txt")))])
    assert [found["path"] for found in server.search("a", ctx=me)] == ["/Outbox/a.txt"]
    assert client.files_search_v2.call_args.kwargs["options"].path == (inner or None)  # None: all of ns:42

    client.files_upload.return_value = file_md(f"{inner}/Outbox/b.txt")
    assert server.write_file("/Outbox/b.txt", "hi", me)["path"] == "/Outbox/b.txt"
    assert client.files_upload.call_args.args == (b"hi", f"{inner}/Outbox/b.txt")
    if namespace:
        assert not dbx.mock_calls  # nothing went to the client rooted at your own folder
    assert server.account_info(me)["folder"] == folder


def test_with_one_folder_the_folder_itself_is_the_top(monkeypatch):
    """A recursive listing includes the folder itself."""
    monkeypatch.setattr(server, "DROPBOX_FOLDER", "ns:42/Drawings")
    folder = FolderMetadata(name="Drawings", id="id:d", path_display="/Drawings", path_lower="/drawings")
    assert server.describe(folder)["path"] == ""


@pytest.mark.parametrize("path", ["ns:7", "ns:42/Drawings/a.txt", "id:abc", "rev:0123456789"])
def test_with_one_folder_nothing_outside_it_can_be_reached(dbx, monkeypatch, path):
    monkeypatch.setattr(server, "DROPBOX_FOLDER", "ns:42/Drawings")
    monkeypatch.setattr(server, "WRITABLE_PATHS", ["ns:42/Drawings"])  # all of it
    me = ctx("dropbox:write", "dropbox:folder:drawings")
    for tool in (server.list_folder, server.get_metadata, server.read_file, lambda p, ctx: server.search("a", p, ctx=ctx)):
        with pytest.raises(ToolError, match="inside this server's folder"):
            tool(path, ctx=me)
    with pytest.raises(ToolError):
        server.write_file(path, "hi", me)
    assert not dbx.mock_calls and not dbx.at["42"].mock_calls


def test_with_one_folder_writable_paths_may_be_given_in_full(dbx, monkeypatch):
    """With the folder ns:42, clients see ns:42/ai, and write to it, as /ai."""
    monkeypatch.setattr(server, "DROPBOX_FOLDER", "ns:42")
    monkeypatch.setattr(server, "WRITABLE_PATHS", ["ns:42/ai", "/Outbox"])
    me = ctx("dropbox:write", "dropbox:folder:ns:42")
    dbx.at["42"].files_upload.return_value = file_md("/ai/test.txt")

    assert server.write_file("/ai/test.txt", "hi", me)["writable"] is True
    assert dbx.at["42"].files_upload.call_args.args == (b"hi", "/ai/test.txt")
    assert server.account_info(me)["writable_paths"] == ["/ai", "/Outbox"]
    with pytest.raises(ToolError, match=r"Writable paths: /ai, /Outbox\.$"):
        server.write_file("/notes.txt", "hi", me)

    monkeypatch.setattr(server, "WRITABLE_PATHS", ["ns:42/"])  # all of it
    assert server.writable_paths() == [""] and server.is_writable("/any/file.txt")

    monkeypatch.setattr(server, "WRITABLE_PATHS", ["ns:420/x"])  # another folder, so never usable
    with pytest.raises(ToolError, match="ns:420/x isn't inside DROPBOX_FOLDER ns:42"):
        server.account_info(ctx())


def test_with_one_folder_other_folders_are_not_listed(monkeypatch):
    monkeypatch.setenv("DROPBOX_FOLDER", "ns:42/Drawings/")
    try:
        importlib.reload(server)
        assert server.DROPBOX_FOLDER == "ns:42/Drawings"
        assert "list_shared_folders" not in {t.name for t in asyncio.run(server.mcp.list_tools())}
        assert "ns:" not in server.mcp.instructions
    finally:
        monkeypatch.delenv("DROPBOX_FOLDER")
        importlib.reload(server)


def test_with_several_folders_each_is_at_the_top_by_its_name(dbx, monkeypatch):
    monkeypatch.setattr(server, "DROPBOX_FOLDER", "/Work/Projects, ns:42/Drawings/")
    monkeypatch.setattr(server, "WRITABLE_PATHS", ["ns:42/Drawings/Outbox"])
    me = ctx("dropbox:write", "dropbox:folder:*")
    drawings = dbx.at["42"]

    assert server.list_folder("", ctx=me)["entries"] == [
        {"name": "Projects", "path": "/Projects", "type": "folder", "writable": False},
        {"name": "Drawings", "path": "/Drawings", "type": "folder", "writable": False}]

    drawings.files_list_folder.return_value = ListFolderResult(
        entries=[file_md("/Drawings/Outbox/a.txt")], cursor="c", has_more=False)
    [a] = server.list_folder("/drawings/Outbox", ctx=me)["entries"]
    drawings.files_list_folder.assert_called_once_with("/Drawings/Outbox", recursive=False, limit=2000)
    assert (a["path"], a["writable"]) == ("/Drawings/Outbox/a.txt", True)

    dbx.files_download.return_value = (file_md("/Work/Projects/plan.txt"), SimpleNamespace(content=b"hi"))
    assert server.read_file("/Projects/plan.txt", ctx=me) == "hi"
    dbx.files_download.assert_called_once_with("/Work/Projects/plan.txt")

    dbx.files_list_folder.return_value = ListFolderResult(
        entries=[file_md("/Work/Projects/plan.txt")], cursor="c", has_more=False)
    assert [e["path"] for e in server.list_folder("", recursive=True, ctx=me)["entries"]] == [
        "/Projects/plan.txt", "/Drawings/Outbox/a.txt"]

    for client, path in ((dbx, "/Work/Projects/plan.txt"), (drawings, "/Drawings/plan.pdf")):
        client.files_search_v2.return_value = SimpleNamespace(
            matches=[SimpleNamespace(metadata=SimpleNamespace(get_metadata=lambda path=path: file_md(path)))])
    assert [found["path"] for found in server.search("plan", ctx=me)] == ["/Projects/plan.txt", "/Drawings/plan.pdf"]

    drawings.files_upload.return_value = file_md("/Drawings/Outbox/b.txt")
    assert server.write_file("/Drawings/Outbox/b.txt", "hi", me)["path"] == "/Drawings/Outbox/b.txt"
    assert drawings.files_upload.call_args.args == (b"hi", "/Drawings/Outbox/b.txt")
    info = server.account_info(me)
    assert info["folders"] == {"/Projects": "/Work/Projects", "/Drawings": "ns:42/Drawings"}
    assert info["writable_paths"] == ["/Drawings/Outbox"]


@pytest.mark.parametrize("path", ["", "/Work/Projects/plan.txt", "/Other", "ns:42/Drawings/a.txt", "id:abc"])
def test_with_several_folders_nothing_outside_them_can_be_reached(dbx, monkeypatch, path):
    monkeypatch.setattr(server, "DROPBOX_FOLDER", "/Work/Projects,ns:42/Drawings")
    me = ctx("dropbox:folder:Projects", "dropbox:folder:Drawings")
    for tool in (server.get_metadata, server.read_file):
        with pytest.raises(ToolError, match=r"inside the folders you may read \(/Projects, /Drawings\)"):
            tool(path, ctx=me)
    if path:
        with pytest.raises(ToolError):
            server.list_folder(path, ctx=me)
    assert not dbx.mock_calls and not dbx.at["42"].mock_calls


def test_with_several_folders_names_and_writable_paths_must_fit(dbx, monkeypatch):
    monkeypatch.setattr(server, "DROPBOX_FOLDER", "/Work/Projects,ns:42/Drawings")
    monkeypatch.setattr(server, "WRITABLE_PATHS", ["/Outbox"])  # in neither folder
    with pytest.raises(ToolError, match="/Outbox isn't inside DROPBOX_FOLDER"):
        server.account_info(ctx())
    monkeypatch.setattr(server, "DROPBOX_FOLDER", "/Work/Projects,/Old/projects")
    with pytest.raises(ToolError, match="two folders of the same name"):
        server.folders()


def test_with_several_folders_other_folders_are_not_listed(monkeypatch):
    monkeypatch.setenv("DROPBOX_FOLDER", "/Projects,ns:42/Drawings")
    try:
        importlib.reload(server)
        assert "list_shared_folders" not in {t.name for t in asyncio.run(server.mcp.list_tools())}
        assert "Projects" not in server.mcp.instructions  # only callers granted a folder learn its name
    finally:
        monkeypatch.delenv("DROPBOX_FOLDER")
        importlib.reload(server)


def test_folder_permissions_choose_which_folders_a_caller_sees(dbx, monkeypatch):
    monkeypatch.setattr(server, "DROPBOX_FOLDER", "/Work/Projects,ns:42/Team Docs")
    monkeypatch.setattr(server, "WRITABLE_PATHS", ["/Projects/Outbox", "/Team Docs/Outbox"])
    docs = ctx("dropbox:write", "dropbox:folder:team_docs")  # case-insensitive, spaces as '_'

    assert [e["path"] for e in server.list_folder("", ctx=docs)["entries"]] == ["/Team Docs"]
    info = server.account_info(docs)
    assert (info["folders"], info["writable_paths"]) == ({"/Team Docs": "ns:42/Team Docs"}, ["/Team Docs/Outbox"])
    dbx.at["42"].files_download.return_value = (file_md("/Team Docs/a.txt"), SimpleNamespace(content=b"hi"))
    assert server.read_file("/Team Docs/a.txt", ctx=docs) == "hi"

    with pytest.raises(ToolError, match=r"inside the folders you may read \(/Team Docs\)"):
        server.read_file("/Projects/plan.txt", ctx=docs)
    with pytest.raises(ToolError, match=r"inside the folders you may read"):
        server.write_file("/Projects/Outbox/b.txt", "hi", docs)
    with pytest.raises(ToolError, match=r"Writable paths: /Team Docs/Outbox\.$"):  # not the other folder's
        server.write_file("/Projects/b.txt", "hi", docs)
    dbx.at["42"].files_search_v2.return_value = SimpleNamespace(matches=[])
    assert server.search("plan", ctx=docs) == [] and not dbx.files_search_v2.called
    assert not dbx.files_download.called and not dbx.files_upload.called


@pytest.mark.parametrize("folder", ["/Projects", "/Projects,ns:42/Drawings"])
def test_without_folder_permissions_a_caller_sees_no_folders(dbx, monkeypatch, folder):
    monkeypatch.setattr(server, "DROPBOX_FOLDER", folder)
    monkeypatch.setattr(server, "WRITABLE_PATHS", ["/Projects" if "," in folder else "/Outbox"])
    nobody = ctx("dropbox:write", "dropbox:folder:Other")
    for tool in (server.get_metadata, server.read_file):
        with pytest.raises(ToolError, match="You may read no folders here: that needs a 'dropbox:folder:<folder name>'"):
            tool("/Projects/a.txt", ctx=nobody)
    with pytest.raises(ToolError, match="no folders|Writable paths: none"):
        server.write_file("/Projects/a.txt", "hi", nobody)
    info = server.account_info(nobody)
    assert (info["writable_paths"], info["caller_can_write"]) == ([], False)
    if "," in folder:
        assert info["folders"] == {} and server.list_folder("", ctx=nobody)["entries"] == []
    else:
        assert info["folder"] is None
    assert not dbx.files_download.called and not dbx.files_upload.called and not dbx.at["42"].mock_calls


def test_read_file_text_image_and_binary(dbx):
    dbx.files_download.return_value = (file_md("/a.txt"), SimpleNamespace(content="héllo".encode()))
    assert server.read_file("/a.txt") == "héllo"

    dbx.files_download.return_value = (file_md("/p.png"), SimpleNamespace(content=b"\x89PNG"))
    image = server.read_file("/p.png")
    assert isinstance(image, Image) and image.to_image_content().mime_type == "image/png"

    dbx.files_download.return_value = (file_md("/b.bin"), SimpleNamespace(content=b"\xff\xfe\x00"))
    with pytest.raises(ToolError, match="base64"):
        server.read_file("/b.bin")
    assert base64.b64decode(server.read_file("/b.bin", encoding="base64")) == b"\xff\xfe\x00"


def ranged_download(content: bytes, name: str = "/big.txt"):
    """A files_download fake that serves `content`, honoring Range headers like Dropbox."""
    def download(path, extra_headers=None):
        data = content
        if extra_headers:
            start, end = extra_headers["Range"].removeprefix("bytes=").split("-")
            data = content[int(start):int(end) + 1]
        return file_md(name, size=len(content)), MagicMock(content=data)
    return download


def test_read_file_reads_large_files_in_pieces(dbx, monkeypatch):
    monkeypatch.setattr(server, "MAX_READ_BYTES", 4)
    dbx.files_download.side_effect = ranged_download(b"abcdefghij")

    first = server.read_file("/big.txt")
    assert first == {"content": "abcd", "encoding": "text", "size": 10, "offset": 0, "next_offset": 4, "more": True}
    assert dbx.files_download.call_args.kwargs == {"extra_headers": {"Range": "bytes=0-3"}}
    second = server.read_file("/big.txt", offset=4)
    last = server.read_file("/big.txt", offset=second["next_offset"])
    assert (second["content"], last["content"], last["more"]) == ("efgh", "ij", False)

    assert server.read_file("/big.txt", offset=10) == {
        "content": "", "encoding": "text", "size": 10, "offset": 10, "next_offset": 10, "more": False}
    with pytest.raises(ToolError, match="offset"):
        server.read_file("/big.txt", offset=11)


def test_read_file_pieces_of_small_files_and_base64(dbx, monkeypatch):
    dbx.files_download.side_effect = ranged_download(b"\xff\x00abc", "/b.bin")
    piece = server.read_file("/b.bin", encoding="base64", offset=1, length=2)
    assert base64.b64decode(piece["content"]) == b"\x00a"
    assert (piece["encoding"], piece["next_offset"], piece["more"]) == ("base64", 3, True)
    with pytest.raises(ToolError, match="base64"):
        server.read_file("/b.bin", length=2)


def test_read_file_pieces_never_split_a_character(dbx, monkeypatch):
    monkeypatch.setattr(server, "MAX_READ_BYTES", 4)
    dbx.files_download.side_effect = ranged_download("abcé".encode())  # é is 2 bytes, 4th and 5th
    first = server.read_file("/big.txt")
    assert (first["content"], first["next_offset"]) == ("abc", 3)
    assert server.read_file("/big.txt", offset=3)["content"] == "é"
    with pytest.raises(ToolError, match="one character"):
        server.read_file("/big.txt", offset=3, length=1)


def test_read_file_closes_the_whole_download_of_a_large_file(dbx, monkeypatch):
    monkeypatch.setattr(server, "MAX_READ_BYTES", 4)
    whole, piece = MagicMock(), MagicMock(content=b"abcd")
    dbx.files_download.side_effect = [(file_md("/big.txt", size=5), whole), (file_md("/big.txt", size=5), piece)]
    server.read_file("/big.txt")
    whole.close.assert_called_once()


def test_write_file_inside_writable_path(dbx):
    dbx.files_upload.return_value = file_md("/Shared/Team/notes.txt")
    result = server.write_file("/Shared/Team/notes.txt", "hi", ctx("dropbox:write"))

    data, path = dbx.files_upload.call_args.args
    assert (data, path) == (b"hi", "/Shared/Team/notes.txt")
    assert dbx.files_upload.call_args.kwargs["mode"] == server.WriteMode.add
    assert result["writable"] is True


@pytest.mark.parametrize("path, permissions, message", [
    ("/Private/notes.txt", ["dropbox:write"], "read-only"),
    ("/Shared/Team/../Private/x.txt", ["dropbox:write"], r"'\.\.'"),
    ("id:abc", ["dropbox:write"], "full path"),
    ("/Shared/Team/notes.txt", ["read"], "permission"),
])
def test_write_file_refusals(dbx, path, permissions, message):
    with pytest.raises(ToolError, match=message):
        server.write_file(path, "hi", ctx(*permissions))
    dbx.files_upload.assert_not_called()


def test_big_files_are_written_in_pieces(dbx):
    """A file too big for one call goes up in several, held at Dropbox until the last one saves it."""
    dbx.files_upload_session_start.return_value = SimpleNamespace(session_id="s1")
    dbx.files_upload_session_finish.return_value = file_md("/Shared/Team/big.bin", size=9)
    piece = lambda data: base64.b64encode(data).decode()
    write = lambda data, **kw: server.write_file("/Shared/Team/big.bin", piece(data), ctx("dropbox:write"), encoding="base64", **kw)

    assert write(b"abc", more=True) == {"upload_id": "s1", "offset": 3}
    assert write(b"def", more=True, upload_id="s1", offset=3) == {"upload_id": "s1", "offset": 6}
    result = write(b"ghi", upload_id="s1", offset=6, overwrite=True)

    dbx.files_upload_session_start.assert_called_once_with(b"abc")
    data, cursor = dbx.files_upload_session_append_v2.call_args.args
    assert (data, cursor.session_id, cursor.offset) == (b"def", "s1", 3)
    data, cursor, commit = dbx.files_upload_session_finish.call_args.args
    assert (data, cursor.offset, commit.path, commit.mode) == (b"ghi", 6, "/Shared/Team/big.bin", server.WriteMode.overwrite)
    assert result["path"] == "/Shared/Team/big.bin" and result["size"] == 9
    dbx.files_upload.assert_not_called()


def test_pieces_are_checked_like_whole_files(dbx):
    """Every piece, not just the first, must be writable by this caller, so a finish can't land elsewhere."""
    with pytest.raises(ToolError, match="read-only"):
        server.write_file("/Private/big.bin", "x", ctx("dropbox:write"), upload_id="s1", offset=3)
    with pytest.raises(ToolError, match="permission"):
        server.write_file("/Shared/Team/big.bin", "x", ctx(), more=True, upload_id="s1", offset=3)
    with pytest.raises(ToolError, match="offset 0"):
        server.write_file("/Shared/Team/big.bin", "x", ctx("dropbox:write"), more=True, offset=3)
    dbx.files_upload_session_finish.assert_not_called()
    dbx.files_upload_session_append_v2.assert_not_called()
    dbx.files_upload_session_start.assert_not_called()


def test_write_file_refuses_pieces_over_the_limit(dbx, monkeypatch):
    monkeypatch.setattr(server, "MAX_WRITE_BYTES", 4)
    with pytest.raises(ToolError, match="more=True"):
        server.write_file("/Shared/Team/a.txt", "hello", ctx("dropbox:write"))
    dbx.files_upload.assert_not_called()


@pytest.mark.parametrize("value", ["0", str(150 * 1024 * 1024 + 1)])
def test_max_write_bytes_beyond_what_dropbox_takes_stops_the_server(monkeypatch, value):
    monkeypatch.setenv("MAX_WRITE_BYTES", value)
    try:
        with pytest.raises(SystemExit, match="MAX_WRITE_BYTES"):
            importlib.reload(server)
    finally:
        monkeypatch.delenv("MAX_WRITE_BYTES")
        importlib.reload(server)


def test_write_file_without_caddy_headers_is_refused(dbx):
    with pytest.raises(ToolError, match="permission"):
        server.write_file("/Shared/Team/notes.txt", "hi", SimpleNamespace(headers=None))


def test_list_shared_folders_merges_mounted_and_unmounted(dbx):
    def shared(name, sid, path):
        return SimpleNamespace(name=name, shared_folder_id=sid, path_lower=path and path.lower(), path_display=path,
                               access_type=AccessLevel.editor, is_team_folder=False)
    dbx.sharing_list_folders.return_value = SimpleNamespace(entries=[shared("Team", "1", "/Shared/Team")], cursor="c")
    dbx.sharing_list_folders_continue.return_value = SimpleNamespace(entries=[shared("Old", "7", None)], cursor=None)
    dbx.sharing_list_mountable_folders.return_value = SimpleNamespace(
        entries=[shared("Old", "7", None), shared("Clients", "42", None)], cursor=None)

    folders = server.list_shared_folders()

    assert [(f["name"], f["path"], f["in_my_dropbox"], f["writable"]) for f in folders] == [
        ("Clients", "ns:42", False, True),
        ("Old", "ns:7", False, False),
        ("Team", "/Shared/Team", True, True),
    ]
    assert folders[0]["access"] == "editor"


@pytest.mark.parametrize("method, call", [
    ("users_get_current_account", lambda: server.account_info(ctx())),
    ("files_list_folder", lambda: server.list_folder("/a")),
    ("files_search_v2", lambda: server.search("a")),
    ("files_get_metadata", lambda: server.get_metadata("/a")),
    ("files_download", lambda: server.read_file("/a")),
    ("sharing_list_folders", lambda: server.list_shared_folders()),
    ("files_upload", lambda: server.write_file("/Shared/Team/a.txt", "hi", ctx("dropbox:write"))),
    ("files_upload_session_append_v2",
     lambda: server.write_file("/Shared/Team/a.txt", "hi", ctx("dropbox:write"), more=True, upload_id="s", offset=2)),
])
def test_every_tool_passes_on_dropbox_errors(dbx, method, call):
    getattr(dbx, method).side_effect = dropbox.exceptions.ApiError("rid", "path/no_write_permission", None, None)
    with pytest.raises(ToolError, match="Dropbox said: path/no_write_permission"):
        call()


def test_dropbox_errors_get_past_the_mcp_library(dbx):
    """It hides any other error's text, so the model would only hear that the tool failed."""
    dbx.files_download.side_effect = dropbox.exceptions.AuthError("rid", "missing_scope")
    with pytest.raises(ToolError, match="^Error executing tool read_file: Dropbox said: missing_scope$"):
        asyncio.run(server.mcp.call_tool("read_file", {"path": "/a"}))


def test_tools_are_registered_with_read_only_hints():
    tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
    assert set(tools) == {"account_info", "list_folder", "search", "get_metadata", "read_file",
                          "list_shared_folders", "write_file"}
    assert all(t.annotations.read_only_hint for name, t in tools.items() if name != "write_file")
    assert tools["write_file"].annotations.read_only_hint is False


def test_empty_write_permission_still_requires_the_default(monkeypatch):
    monkeypatch.setenv("WRITE_PERMISSION", "")
    importlib.reload(server)
    assert server.WRITE_PERMISSION == "dropbox:write"


@pytest.mark.parametrize("perm", [
    "dropbox:folder:artcamsupport", "dropbox:folder:/artcamsupport",
    "dropbox:folder:/Apps/altamont-backup/artcamsupport", "dropbox:folder:/apps/altamont-backup/ArtCAMsupport/",
])
def test_folder_permissions_may_name_a_folder_by_its_path(dbx, monkeypatch, perm):
    monkeypatch.setattr(server, "DROPBOX_FOLDER", "/cad-CAM,/Apps/altamont-backup/artcamsupport")
    me = ctx("mcp:dropbox", perm)
    assert server.granted(me) == {"/artcamsupport": "/Apps/altamont-backup/artcamsupport"}


@pytest.mark.parametrize("perm", ["dropbox:folder:/Apps", "dropbox:folder:/Apps/altamont-backup",
                                  "dropbox:folder:support", "dropbox:folder:/cad"])
def test_folder_permissions_naming_part_of_a_path_grant_nothing(dbx, monkeypatch, perm):
    monkeypatch.setattr(server, "DROPBOX_FOLDER", "/cad-CAM,/Apps/altamont-backup/artcamsupport")
    assert server.granted(ctx(perm)) == {}
