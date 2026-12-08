"""
Backup: uploads new and changed files from WATCH_FOLDER, subfolders included, to
the same place under the Dropbox folder.

- Remembers each file's MD5 in WATCH_FOLDER/checksums.txt and uploads only changes
- Skips anything matching a pattern in WATCH_FOLDER/ignore.txt (e.g. "*.tmp", "cache/*")
- Waits until a file has stopped changing for SETTLE_TIME seconds, so a dump still being written isn't uploaded
- Never deletes anything in Dropbox
"""
import hashlib
import os
import time
from pathlib import Path

from dropbox.exceptions import AuthError
from dropbox.files import CommitInfo, UploadSessionCursor, WriteMode

from common import WATCH_FOLDER, is_ignored, load_ignore_patterns, logger

CHUNK_SIZE = 4 * 1024 * 1024  # the most one request carries; bigger files go up in pieces
SETTLE_TIME = int(os.getenv("SETTLE_TIME") or 60)  # 0 uploads files even while they're being written


def upload(dbx, file_path: Path, dropbox_path: str) -> str:
    """
    Upload a file, replacing what's in Dropbox, and return the MD5 of exactly what was sent.
    Dropbox creates any missing folders. No request carries more than CHUNK_SIZE, however much
    the file grows meanwhile: Dropbox refuses one over 150 MiB with payload_too_large.
    """
    md5 = hashlib.md5()
    cursor = None
    with open(file_path, "rb") as f:
        chunk = f.read(CHUNK_SIZE)
        while True:  # each chunk goes up once the next is read, so the last one can finish the upload
            md5.update(chunk)
            following = f.read(CHUNK_SIZE)
            if not following:
                break
            if cursor:
                dbx.files_upload_session_append_v2(chunk, cursor)
            else:
                cursor = UploadSessionCursor(session_id=dbx.files_upload_session_start(chunk).session_id, offset=0)
            cursor.offset += len(chunk)
            chunk = following
    if cursor:
        dbx.files_upload_session_finish(chunk, cursor, CommitInfo(path=dropbox_path, mode=WriteMode.overwrite))
    else:
        dbx.files_upload(chunk, dropbox_path, mode=WriteMode.overwrite)
    return md5.hexdigest()


def calculate_md5(file_path: Path) -> str:
    """MD5 of a file's contents, as hex."""
    hash_md5 = hashlib.md5()
    with open(file_path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            hash_md5.update(chunk)
    return hash_md5.hexdigest()


def read_checksums(file_path) -> dict:
    """
    Reads checksums where each line is either:
      <md5> <space> <relpath>        (new format; preferred)
    or  <relpath> <space> <md5>      (legacy format; still supported)

    Returns: { relpath_posix: md5 }
    """
    checksums = {}
    if not os.path.exists(file_path):
        return checksums

    with open(file_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.rstrip("\n")
            if not line.strip():
                continue

            # Try new format first: md5 path
            parts = line.split(" ", 1)
            if len(parts) == 2 and len(parts[0]) == 32 and all(c in "0123456789abcdef" for c in parts[0].lower()):
                file_md5, relpath = parts[0], parts[1]
            else:
                # Fallback: treat last token as md5
                tokens = line.split()
                file_md5 = tokens[-1]
                relpath = line[: line.rfind(file_md5)].strip()

            checksums[relpath] = file_md5

    return checksums


def write_checksums(file_path, checksums: dict) -> None:
    """Writes checksums in the robust 'md5 path' format (safe for spaces)."""
    os.makedirs(os.path.dirname(file_path), exist_ok=True)
    with open(file_path, "w", encoding="utf-8") as f:
        for relpath, file_md5 in sorted(checksums.items()):
            f.write(f"{file_md5} {relpath}\n")


def monitor_and_upload(dbx, folder: str) -> None:
    """Upload every file under WATCH_FOLDER that changed since the last pass, to the same place under `folder`."""
    root = Path(WATCH_FOLDER).resolve()
    checksums_file = root / "checksums.txt"
    old_checksums = read_checksums(checksums_file)
    new_checksums = {}
    ignore_patterns = load_ignore_patterns(root)
    uploaded = failed = 0
    full = None  # the last upload Dropbox refused for lack of space

    for path in root.rglob("*"):
        if not path.is_file():
            continue
        relpath = path.relative_to(root).as_posix()
        if is_ignored(relpath, ignore_patterns):
            logger.debug(f"Ignored by pattern: {relpath}")
            continue

        before = path.stat()
        file_md5 = calculate_md5(path)
        if old_checksums.get(relpath) == file_md5:
            new_checksums[relpath] = file_md5
            continue

        # A file that changed while it was hashed, or lately, may still be being written, e.g. a
        # database dump. abs() keeps a file stamped in the future, e.g. from an archive, from waiting forever.
        after = path.stat()
        if SETTLE_TIME and ((after.st_size, after.st_mtime_ns) != (before.st_size, before.st_mtime_ns)
                            or abs(time.time() - after.st_mtime) < SETTLE_TIME):
            # Leaving its checksum out means the file is tried again next pass.
            logger.info(f"Not uploading {relpath} yet: it changed in the last {SETTLE_TIME}s, so it may still be "
                        "being written. Trying again next pass.")
            continue

        try:
            logger.info(f"Uploading changed file: {relpath}")
            sent_md5 = upload(dbx, path, f"{folder}/{relpath}")
        except AuthError:
            raise  # Dropbox refused the credentials, so no other file would upload either, and main.py stops
        except Exception as e:
            # Leaving its checksum out means the file is tried again next pass.
            logger.error(f"Failed to upload {relpath}: {e}")
            failed += 1
            if "insufficient_space" in str(e):
                full = e
            continue
        if sent_md5 != file_md5:
            logger.info(f"{relpath} changed during its upload. The next pass uploads it again if it differs from what was sent.")
        # The checksum of what Dropbox got, not of what was hashed: a copy caught mid-change goes up again.
        new_checksums[relpath] = sent_md5
        uploaded += 1

    write_checksums(checksums_file, new_checksums)
    logger.info(f"Backup pass done: {uploaded} uploaded, {failed} failed, {len(new_checksums) - uploaded} unchanged.")
    if full:
        # Smaller files may still have fitted, but failing the pass means a full Dropbox ends in a restart.
        raise full
