# Changelog: Troubleshooting

- Armada session: `Troubleshooting`
- Branch: `armada/Troubleshooting-f26dca`
- Base branch: `master`
- Started: 2026-11-29 05:18 UTC

Entries are appended newest last, each stamped with the UTC date and time.

## 2026-11-28 23:21 CST
MCP folder permissions now also accept a folder's path, not just its bare name. A token with
`dropbox:folder:/cad-CAM,dropbox:folder:/Apps/altamont-backup/artcamsupport` matched no folder
(the server only accepted `dropbox:folder:cad-CAM` / `dropbox:folder:artcamsupport`), so the caller
saw no folders at all. `dropbox:folder:/<name>` and `dropbox:folder:<full DROPBOX_FOLDER path>` now
work too; naming a parent folder or part of a name still grants nothing.
