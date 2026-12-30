"""Listing, downloading and uploading the workspace's files."""

from __future__ import annotations

import errno
import os
import socket
import stat
import sys

import pytest

from seawall.server.files import UPLOAD_PREFIX
from tests.test_server.conftest import create_session

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX files")


def upload(client, path: str, data: bytes = b"data", **params):
    return client.put("/v1/files/content", params={"path": path, **params}, content=data)


def download(client, path: str):
    return client.get("/v1/files/content", params={"path": path})


def listing(client, path: str = "") -> dict:
    response = client.get("/v1/files", params={"path": path})
    assert response.status_code == 200, response.text
    return response.json()


def names(client, path: str = "") -> list[str]:
    return [entry["name"] for entry in listing(client, path)["entries"]]


def code(response) -> tuple[int, str]:
    return response.status_code, response.json()["error"]["code"]


def leftovers(workspace) -> list[str]:
    return [p.name for p in workspace.rglob("*") if p.name.startswith(UPLOAD_PREFIX)]


# --- the ordinary round trip --------------------------------------------------------------------


def test_a_file_goes_up_and_comes_back_byte_for_byte(client, workspace):
    data = bytes(range(256)) * 9000  # binary, and larger than one write
    created = upload(client, "demo/src/data.bin", data)
    assert created.status_code == 201, created.text
    entry = created.json()
    assert (entry["path"], entry["type"], entry["size"]) == ("demo/src/data.bin", "file", len(data))
    assert (workspace / "demo/src/data.bin").read_bytes() == data

    back = download(client, "demo/src/data.bin")
    assert back.status_code == 200 and back.content == data
    assert not leftovers(workspace)


def test_an_uploaded_project_can_be_a_sessions_directory(client, workspace):
    upload(client, "demo/main.py", b"print('hi')\n")
    assert create_session(client, cwd="demo")["cwd"] == str((workspace / "demo").resolve())


def test_an_empty_file_and_an_awkward_name_work(client):
    assert upload(client, "空 目录/a&b #1.txt", b"").status_code == 201
    assert download(client, "空 目录/a&b #1.txt").content == b""
    assert names(client, "空 目录") == ["a&b #1.txt"]


def test_a_listing_puts_directories_first_and_gives_paths_to_open_next(client, workspace):
    (workspace / "b.txt").write_text("12345")
    (workspace / "a.txt").write_text("")
    (workspace / "zdir" / "inner").mkdir(parents=True)
    top = listing(client)
    assert top["path"] == "" and top["truncated"] is False
    assert [(e["name"], e["type"], e["size"]) for e in top["entries"]] == [
        ("zdir", "directory", None), ("a.txt", "file", 0), ("b.txt", "file", 5),
    ]
    assert listing(client, "zdir")["entries"][0]["path"] == "zdir/inner"
    assert client.get("/v1/files").json() == top  # the root is the default


def test_a_long_listing_is_cut_and_says_so(client, workspace, monkeypatch):
    monkeypatch.setattr("seawall.server.files.MAX_LISTED", 3)
    for index in range(5):
        (workspace / f"{index}.txt").touch()
    result = listing(client)
    assert len(result["entries"]) == 3 and result["truncated"] is True


def test_a_download_is_an_attachment_a_browser_will_not_render(client):
    upload(client, "page.html", b"<script>alert(1)</script>")
    headers = download(client, "page.html").headers
    assert headers["content-disposition"].startswith("attachment")
    assert headers["content-type"] == "application/octet-stream"
    assert headers["x-content-type-options"] == "nosniff"
    assert headers["cache-control"] == "no-store"


# --- replacing ----------------------------------------------------------------------------------


def test_replacing_a_file_must_be_asked_for(client, workspace):
    upload(client, "a.txt", b"old")
    assert code(upload(client, "a.txt", b"new")) == (409, "file_exists")
    assert (workspace / "a.txt").read_bytes() == b"old"
    replaced = upload(client, "a.txt", b"new", overwrite="1")
    assert replaced.status_code == 200 and (workspace / "a.txt").read_bytes() == b"new"
    assert not leftovers(workspace)


@posix_only
def test_a_replaced_file_keeps_its_mode_and_a_new_one_follows_the_umask(client, workspace):
    script = workspace / "run.sh"
    script.write_text("old")
    script.chmod(0o755)
    upload(client, "run.sh", b"new", overwrite="1")
    assert stat.S_IMODE(script.stat().st_mode) == 0o755

    umask = os.umask(0)
    os.umask(umask)
    upload(client, "fresh.txt")
    assert stat.S_IMODE((workspace / "fresh.txt").stat().st_mode) == 0o666 & ~umask


# --- staying inside -----------------------------------------------------------------------------


@pytest.mark.parametrize("path", ["../secret.txt", "a/../../secret.txt", "/etc/hosts", "{outside}/secret.txt"])
def test_paths_that_leave_the_workspace_are_refused(client, tmp_path, path):
    secret = tmp_path / "secret.txt"
    secret.write_text("private")
    path = path.replace("{outside}", str(tmp_path))
    assert code(download(client, path)) == (403, "path_outside_workspace")
    assert code(upload(client, path, b"x", overwrite="1")) == (403, "path_outside_workspace")
    assert code(client.get("/v1/files", params={"path": path})) == (403, "path_outside_workspace")
    assert secret.read_text() == "private"


@posix_only
def test_a_link_that_leads_out_is_refused_and_not_listed(client, tmp_path, workspace):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("private")
    (workspace / "dirlink").symlink_to(outside)
    (workspace / "filelink").symlink_to(outside / "secret.txt")
    (workspace / "loop").symlink_to(workspace / "loop")
    (workspace / "real.txt").write_text("ok")
    (workspace / "inside").symlink_to(workspace / "real.txt")

    assert names(client) == ["inside", "real.txt"]
    assert download(client, "inside").content == b"ok"
    assert code(download(client, "filelink")) == (403, "path_outside_workspace")
    assert code(download(client, "dirlink/secret.txt")) == (403, "path_outside_workspace")
    assert code(upload(client, "dirlink/new.txt")) == (403, "path_outside_workspace")
    assert code(upload(client, "filelink", b"x", overwrite="1")) == (403, "path_outside_workspace")
    assert (outside / "secret.txt").read_text() == "private"
    assert sorted(p.name for p in outside.iterdir()) == ["secret.txt"]


def test_credentials_and_the_servers_own_files_are_refused_inside_the_workspace(client, workspace, monkeypatch):
    state = workspace / "state"
    monkeypatch.setenv("SEAWALL_CONFIG_DIR", str(state))
    monkeypatch.setenv("SEAWALL_DATA_DIR", str(workspace / "data"))
    (workspace / ".ssh").mkdir()
    (workspace / ".ssh" / "id_rsa").write_text("key")
    state.mkdir()
    (state / "settings.json").write_text("{}")

    for path in (".ssh/id_rsa", "state/settings.json", "data/server/sessions.db"):
        assert code(download(client, path)) == (403, "path_protected"), path
        assert code(upload(client, path, b"x", overwrite="1")) == (403, "path_protected"), path
    assert code(client.get("/v1/files", params={"path": ".ssh"})) == (403, "path_protected")
    assert names(client) == []  # not even named
    assert (state / "settings.json").read_text() == "{}"


def test_files_need_the_token_too(client):
    for method, path in (("GET", "/v1/files"), ("GET", "/v1/files/content?path=a"), ("PUT", "/v1/files/content?path=a")):
        assert client.request(method, path, headers={"Authorization": "Bearer wrong"}).status_code == 401


# --- things that are not files ------------------------------------------------------------------


def test_what_is_missing_or_of_the_wrong_kind_gets_a_clear_error(client, workspace):
    (workspace / "dir").mkdir()
    (workspace / "file").write_text("x")
    assert code(download(client, "nope")) == (404, "not_found")
    assert code(download(client, "file/below")) == (404, "not_found")
    assert code(download(client, "dir")) == (422, "not_a_file")
    assert code(client.get("/v1/files", params={"path": "nope"})) == (404, "not_found")
    assert code(client.get("/v1/files", params={"path": "file"})) == (422, "not_a_directory")
    assert code(upload(client, "dir", overwrite="1")) == (409, "is_a_directory")
    assert code(upload(client, "file/below")) == (422, "not_a_directory")
    assert code(upload(client, "a" * 5000)) == (422, "bad_path")
    assert code(upload(client, "a\0b")) == (422, "bad_path")
    for method in ("GET", "PUT"):
        assert code(client.request(method, "/v1/files/content")) == (400, "bad_parameter")
    assert not leftovers(workspace)


@posix_only
def test_a_pipe_or_socket_is_neither_listed_nor_opened(client, workspace, monkeypatch):
    os.mkfifo(workspace / "pipe")
    monkeypatch.chdir(workspace)  # a socket's path has a short length limit
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind("sock")
        assert names(client) == []
        for name in ("pipe", "sock"):
            assert code(download(client, name)) == (422, "not_a_file")  # and does not hang
            assert code(upload(client, name, overwrite="1")) == (422, "not_a_file")


# --- limits and failures ------------------------------------------------------------------------


def test_a_file_that_is_too_large_is_refused_and_leaves_nothing(make_client, workspace):
    with make_client(max_file_bytes=1000) as client:
        assert upload(client, "ok.bin", b"x" * 1000).status_code == 201
        assert code(upload(client, "big.bin", b"x" * 1001)) == (413, "file_too_large")

        def undeclared():  # sent in chunks, without a Content-Length to refuse it by
            for _ in range(3):
                yield b"x" * 500

        assert code(client.put("/v1/files/content?path=big.bin", content=undeclared())) == (413, "file_too_large")
    assert [p.name for p in workspace.iterdir()] == ["ok.bin"]


def test_a_full_disk_is_reported_and_the_old_file_survives(client, workspace, monkeypatch):
    upload(client, "a.txt", b"old")

    def full(fd):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr("seawall.server.files.os.fsync", full)
    assert code(upload(client, "a.txt", b"new", overwrite="1")) == (507, "disk_full")
    assert (workspace / "a.txt").read_bytes() == b"old"
    assert not leftovers(workspace)


def test_an_upload_that_is_cut_off_changes_nothing(live, workspace):
    import http.client
    from urllib.parse import urlsplit

    from tests.test_server.conftest import AUTH, wait_for

    (workspace / "a.txt").write_text("old")
    connection = http.client.HTTPConnection(urlsplit(live.url).netloc)
    connection.putrequest("PUT", "/v1/files/content?path=a.txt&overwrite=1")
    connection.putheader("Authorization", AUTH["Authorization"])
    connection.putheader("Content-Length", "1000")
    connection.endheaders()
    connection.send(b"half of it")
    wait_for(lambda: leftovers(workspace), what="the upload to begin")
    connection.close()
    wait_for(lambda: not leftovers(workspace), what="the partial file to be removed")
    assert (workspace / "a.txt").read_text() == "old"


@posix_only
def test_a_directory_swapped_for_a_link_during_the_upload_does_not_let_it_out(live, tmp_path, workspace):
    """The agent can change the workspace while a client is still sending."""
    import http.client
    from urllib.parse import urlsplit

    from tests.test_server.conftest import AUTH, wait_for

    outside = tmp_path / "outside"
    outside.mkdir()
    (workspace / "dir").mkdir()
    connection = http.client.HTTPConnection(urlsplit(live.url).netloc)
    connection.putrequest("PUT", "/v1/files/content?path=dir/a.txt")
    connection.putheader("Authorization", AUTH["Authorization"])
    connection.putheader("Content-Length", "4")
    connection.endheaders()
    connection.send(b"da")
    wait_for(lambda: leftovers(workspace), what="the upload to begin")
    (workspace / "dir").rename(workspace / "moved")
    (workspace / "dir").symlink_to(outside)
    connection.send(b"ta")
    assert connection.getresponse().status in (403, 409)
    connection.close()
    assert list(outside.iterdir()) == []
