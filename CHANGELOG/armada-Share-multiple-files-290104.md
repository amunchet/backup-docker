# Changelog: Share multiple files

- Armada session: `Share multiple files`
- Branch: `armada/Share-multiple-files-290104`
- Base branch: `master`
- Started: 2026-11-28 17:38 UTC

Entries are appended newest last, each stamped with the UTC date and time.

## 2026-11-28 11:44 CT
dropbox-mcp's `DROPBOX_FOLDER` now takes several comma-separated folders. One folder behaves as before (it is the clients' top level). With several, each appears at the top by its own name (`/Work/Projects,ns:42/Drawings` shows `/Projects` and `/Drawings`), `""` lists them, and recursive listings and searches from `""` cover all of them. Nothing outside them is reachable, two folders with the same name are refused, and `WRITABLE_PATHS` are given as clients see them (`/Drawings/Outbox`) or in full. `account_info` reports `folders` instead of `folder` in this mode. `./setup.py mcp` and `./setup.py check` accept and check each folder; README and `.env.sample` updated.
