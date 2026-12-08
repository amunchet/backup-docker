# Changelog: Hammy: job 26 backup-docker payload_too_large

- Armada session: `Hammy: job 26 backup-docker payload_too_large`
- Branch: `armada/Hammy--job-26-backup-docker-payload_too_large-a9894d`
- Base branch: `master`
- Started: 2026-12-08 22:01 UTC

Entries are appended newest last, each stamped with the date and time.

## 2026-12-08 16:11 CST
Backups no longer fail with `payload_too_large` on database dumps that are still being written, and no longer leave Dropbox with a half-written dump that looks up to date.
- **What Graylog South showed:** in 7 days, 118 `UploadSessionFinishError('payload_too_large')` on medusa (`chetenri_ipn_backup.sql`, which is dumped every 15 minutes, with the upload starting within seconds of the dump) and 4 on jupiter (`blsdata.sql`, about a minute after its dump job writes it). On jupiter the next pass twice failed a minute later with *Connection reset by peer*.
- **Cause:** `upload()` read the file's size once, sent 4 MB pieces up to that size, then sent everything left in one final request. A dump still growing had gained far more by then, and Dropbox refuses any request over 150 MiB. The checksum saved was of the file as hashed before the upload, not of what was sent. A file truncated mid-upload (a new dump starting with `> file`) made the loop send empty pieces forever.
- **Now, chunks:** every request carries at most 4 MB. The upload reads to the end of the file, however much it grows, and the last piece finishes it.
- **Now, checksums:** `upload()` returns the MD5 of exactly what was sent, and that is what `checksums.txt` keeps. A copy caught mid-change no longer matches the finished file, so the next pass uploads it again.
- **Now, settling:** a changed file waits until it has been left alone for `SETTLE_TIME` seconds (default 60), or if it changed while it was being hashed. Each pass logs *Not uploading … yet* at INFO and tries again on the next one. A far-future timestamp, e.g. from an archive, doesn't hold a file back. `SETTLE_TIME=0` uploads whatever is there, as before, for files that are never left alone.
- **Testing:** new tests for a file growing during its upload (no request over a chunk, every byte sent once at the right offset), for a dump rewritten mid-upload (the saved checksum is of what Dropbox got, and the next pass re-uploads), and for the settle wait (fresh, settled, slightly and far in the future, turned off, changed while hashed). Each fails on the old code. A run with the real 4 MiB chunk and a file growing by 160 MiB mid-upload sent 43 requests of at most 4 MiB, where the old code finished with one 24 MiB request.
- **Docs:** the README and `.env.sample` describe `SETTLE_TIME`, and what each `DEBUG_LEVEL` logs: only `INFO` or `DEBUG` log *Backup pass done*.
