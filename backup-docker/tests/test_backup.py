import hashlib
import io
import os
import time
from contextlib import nullcontext
from itertools import accumulate
from unittest.mock import DEFAULT, MagicMock

import pytest
from dropbox.exceptions import ApiError, AuthError
from dropbox.files import UploadError, UploadWriteFailed, WriteError, WriteMode

import backup
from backup import calculate_md5, read_checksums, write_checksums


@pytest.fixture
def watch(tmp_path, monkeypatch):
    monkeypatch.setattr(backup, "WATCH_FOLDER", str(tmp_path))
    monkeypatch.setattr(backup, "SETTLE_TIME", 0)  # a test's files are brand new; tests of the wait set it
    return tmp_path


def uploaded_paths(dbx):
    return sorted(c.args[1] for c in dbx.files_upload.call_args_list)


def test_calculate_md5(tmp_path):
    (tmp_path / "f").write_bytes(b"test data")
    assert calculate_md5(tmp_path / "f") == hashlib.md5(b"test data").hexdigest()


def test_read_checksums_legacy_format(tmp_path):
    (tmp_path / "checksums.txt").write_text("file1 abcdef1234567890\nfile2 1234567890abcdef\n")
    assert read_checksums(tmp_path / "checksums.txt") == {"file1": "abcdef1234567890", "file2": "1234567890abcdef"}


def test_checksums_round_trip_with_spaces(tmp_path):
    checksums = {"file1": "a" * 32, "dir/file 2.txt": "b" * 32}
    write_checksums(tmp_path / "checksums.txt", checksums)
    assert (tmp_path / "checksums.txt").read_text() == f"{'b' * 32} dir/file 2.txt\n{'a' * 32} file1\n"
    assert read_checksums(tmp_path / "checksums.txt") == checksums


def test_monitor_and_upload_uploads_new_and_nested_files_only(watch):
    (watch / "file1").write_text("unchanged")
    (watch / "file2").write_text("new")
    (watch / "sub" / "dir").mkdir(parents=True)
    (watch / "sub" / "dir" / "file 3.txt").write_text("nested")
    (watch / "scratch.tmp").write_text("ignored")
    (watch / "ignore.txt").write_text("# comment\n*.tmp\n")
    write_checksums(watch / "checksums.txt", {"file1": calculate_md5(watch / "file1")})
    dbx = MagicMock()

    backup.monitor_and_upload(dbx, "/dropbox_folder")

    assert uploaded_paths(dbx) == ["/dropbox_folder/file2", "/dropbox_folder/sub/dir/file 3.txt"]
    assert dbx.files_upload.call_args.kwargs["mode"] == WriteMode.overwrite
    assert set(read_checksums(watch / "checksums.txt")) == {"file1", "file2", "sub/dir/file 3.txt"}

    dbx.reset_mock()
    backup.monitor_and_upload(dbx, "/dropbox_folder")
    dbx.files_upload.assert_not_called()


def test_failed_upload_is_retried_next_pass(watch):
    (watch / "file").write_text("data")
    dbx = MagicMock()
    dbx.files_upload.side_effect = [ConnectionError("network down"), None]

    backup.monitor_and_upload(dbx, "/dropbox_folder")
    assert read_checksums(watch / "checksums.txt") == {}

    backup.monitor_and_upload(dbx, "/dropbox_folder")
    assert dbx.files_upload.call_count == 2
    assert set(read_checksums(watch / "checksums.txt")) == {"file"}


@pytest.mark.parametrize("reason, fails_the_pass", [
    (WriteError.insufficient_space, True),  # Dropbox is full: a restart shows it
    (WriteError.disallowed_name, False),    # e.g. desktop.ini, which a restart wouldn't fix
])
def test_a_full_dropbox_fails_the_pass_but_one_refused_file_does_not(watch, reason, fails_the_pass):
    (watch / "refused").write_text("x")
    (watch / "fine").write_text("y")
    dbx = MagicMock()

    def files_upload(data, path, mode):
        if path.endswith("/refused"):  # how Dropbox says it won't save an uploaded file
            raise ApiError("req", UploadError.path(UploadWriteFailed(reason=reason, upload_session_id="s1")), None, None)
    dbx.files_upload.side_effect = files_upload

    with pytest.raises(ApiError) if fails_the_pass else nullcontext():
        backup.monitor_and_upload(dbx, "/dropbox_folder")
    assert uploaded_paths(dbx) == ["/dropbox_folder/fine", "/dropbox_folder/refused"]  # every file is tried
    assert set(read_checksums(watch / "checksums.txt")) == {"fine"}  # the refused one is tried again next pass


def test_refused_credentials_stop_the_pass_at_once(watch):
    """No other file would upload either, so the error goes to main.py, which stops with a hint."""
    for name in ("a", "b"):
        (watch / name).write_text(name)
    dbx = MagicMock()
    dbx.files_upload.side_effect = AuthError("req", "missing_scope")
    with pytest.raises(AuthError):
        backup.monitor_and_upload(dbx, "/dropbox_folder")
    assert dbx.files_upload.call_count == 1


@pytest.mark.parametrize("data, appends", [
    (b"0123456789", [(b"4567", 4)]),  # start, one append, finish with the rest
    (b"01234567", []),                # exactly two chunks: start, then finish
])
def test_large_files_upload_in_chunks(tmp_path, monkeypatch, data, appends):
    monkeypatch.setattr(backup, "CHUNK_SIZE", 4)
    (tmp_path / "big").write_bytes(data)
    dbx = MagicMock()
    dbx.files_upload_session_start.return_value.session_id = "s1"
    calls = []
    dbx.files_upload_session_append_v2.side_effect = lambda chunk, cursor: calls.append((chunk, cursor.offset))
    dbx.files_upload_session_finish.side_effect = lambda chunk, cursor, commit: calls.append(
        (chunk, cursor.offset, commit.path))

    backup.upload(dbx, tmp_path / "big", "/x/big")

    dbx.files_upload.assert_not_called()
    dbx.files_upload_session_start.assert_called_once_with(b"0123")
    last = 4 + 4 * len(appends)
    assert calls == appends + [(data[last:], last, "/x/big")]


def test_a_file_growing_during_its_upload_never_sends_more_than_a_chunk(tmp_path, monkeypatch):
    """
    The final request used to carry everything a dump still being written gained since its upload
    began, and Dropbox refuses one over 150 MiB: payload_too_large.
    """
    monkeypatch.setattr(backup, "CHUNK_SIZE", 4)
    dump = tmp_path / "dump.sql"
    dump.write_bytes(b"0123456789")
    dbx = MagicMock()
    dbx.files_upload_session_start.return_value.session_id = "s1"
    sent = []  # each append's and the finish's bytes, and the offset each says they start at

    def append(chunk, cursor):
        if not sent:  # meanwhile the dump goes on, by far more than the upload had left
            with open(dump, "ab") as f:
                f.write(b"abcdefghijklmnopqrstuvwxyz")
        sent.append((chunk, cursor.offset))
    dbx.files_upload_session_append_v2.side_effect = append
    dbx.files_upload_session_finish.side_effect = lambda chunk, cursor, commit: sent.append((chunk, cursor.offset))

    sent_md5 = backup.upload(dbx, dump, "/x/dump.sql")

    chunks = [dbx.files_upload_session_start.call_args.args[0]] + [chunk for chunk, _ in sent]
    assert max(map(len, chunks)) <= 4
    assert b"".join(chunks) == dump.read_bytes()  # all of it, in order
    assert [offset for _, offset in sent] == list(accumulate(map(len, chunks[:-1])))
    assert sent_md5 == hashlib.md5(dump.read_bytes()).hexdigest()


def test_the_saved_checksum_is_of_what_dropbox_got(watch, monkeypatch, caplog):
    """
    A dump rewritten while it uploads leaves Dropbox a mixed copy. If the saved checksum were of the
    file as hashed, a rewrite that ends up the same would match it, and the mixed copy would stay.
    """
    chunk_size = io.DEFAULT_BUFFER_SIZE  # bigger reads than Python's buffer, as in real use, see the rewrite
    monkeypatch.setattr(backup, "CHUNK_SIZE", chunk_size)
    first, second = b"1" * chunk_size * 3, b"2" * chunk_size * 3
    dump = watch / "dump.sql"
    dump.write_bytes(first)
    dbx = MagicMock()
    dbx.files_upload_session_start.return_value.session_id = "s1"
    sent = []
    rewrites = [second]

    def start(chunk):
        sent.append(chunk)
        if rewrites:  # the next dump starts, writing over this one
            dump.write_bytes(rewrites.pop())
        return DEFAULT
    dbx.files_upload_session_start.side_effect = start
    dbx.files_upload_session_append_v2.side_effect = lambda chunk, cursor: sent.append(chunk)
    dbx.files_upload_session_finish.side_effect = lambda chunk, cursor, commit: sent.append(chunk)

    backup.monitor_and_upload(dbx, "/dropbox_folder")
    assert b"".join(sent) not in (first, second)  # a mix of both
    assert read_checksums(watch / "checksums.txt") == {"dump.sql": hashlib.md5(b"".join(sent)).hexdigest()}
    assert "dump.sql changed during its upload" in caplog.text

    dump.write_bytes(first)  # the new dump turns out the same as the last
    sent.clear()
    backup.monitor_and_upload(dbx, "/dropbox_folder")
    assert b"".join(sent) == first  # so it goes up again, whole
    assert read_checksums(watch / "checksums.txt") == {"dump.sql": hashlib.md5(first).hexdigest()}


def test_a_file_still_being_written_goes_up_on_a_later_pass(watch, monkeypatch, caplog):
    monkeypatch.setattr(backup, "SETTLE_TIME", 60)
    settled = time.time() - 61
    (watch / "old.txt").write_text("settled")
    os.utime(watch / "old.txt", (settled, settled))
    (watch / "dump.sql").write_text("half")
    dbx = MagicMock()

    backup.monitor_and_upload(dbx, "/dropbox_folder")
    assert uploaded_paths(dbx) == ["/dropbox_folder/old.txt"]
    assert set(read_checksums(watch / "checksums.txt")) == {"old.txt"}
    assert [r.levelname for r in caplog.records if r.message.startswith("Not uploading dump.sql yet")] == ["INFO"]

    (watch / "dump.sql").write_text("whole")
    os.utime(watch / "dump.sql", (settled, settled))
    dbx.reset_mock()
    backup.monitor_and_upload(dbx, "/dropbox_folder")
    assert uploaded_paths(dbx) == ["/dropbox_folder/dump.sql"]
    assert set(read_checksums(watch / "checksums.txt")) == {"old.txt", "dump.sql"}


@pytest.mark.parametrize("settle_time, age, waits", [
    (60, 0, True),         # just written
    (60, 61, False),       # left alone long enough
    (60, -30, True),       # a little in the future: the writer's clock is ahead of this one's
    (60, -86400, False),   # far in the future, e.g. from an archive, which must not wait forever
    (0, 0, False),         # SETTLE_TIME=0 turns the wait off
])
def test_settle_time(watch, monkeypatch, settle_time, age, waits):
    monkeypatch.setattr(backup, "SETTLE_TIME", settle_time)
    (watch / "f").write_text("x")
    os.utime(watch / "f", (time.time() - age, time.time() - age))
    dbx = MagicMock()
    backup.monitor_and_upload(dbx, "/dropbox_folder")
    assert dbx.files_upload.called is not waits


def test_a_file_that_changes_while_it_is_hashed_waits_however_old_its_timestamp(watch, monkeypatch):
    """E.g. on a network share whose clock is behind, a file being written can look long untouched."""
    monkeypatch.setattr(backup, "SETTLE_TIME", 60)
    dump = watch / "dump.sql"
    dump.write_text("half")
    old = time.time() - 3600
    os.utime(dump, (old, old))
    hash_file = backup.calculate_md5

    def hashed_while_written(path):
        file_md5 = hash_file(path)
        with open(path, "a") as f:
            f.write(", and more")
        os.utime(path, (old, old))
        return file_md5
    monkeypatch.setattr(backup, "calculate_md5", hashed_while_written)
    dbx = MagicMock()

    backup.monitor_and_upload(dbx, "/dropbox_folder")
    dbx.files_upload.assert_not_called()
