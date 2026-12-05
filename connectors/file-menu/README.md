# File menu

Right-click actions for a file row in the Files sidebar:

- **复制文件名** copies the row's file name (not the path) to the clipboard.
- **重命名…** opens a small dialog with the current name selected (the stem, before the extension, is selected first). Enter confirms, Escape cancels.

## Install (desktop profile)

This plugin is already linked into `~/.dsh/profiles/desktop`:

- `package.json` dependency: `"@local/file-menu": "link:/Users/montxiao/ai_for_ads/connectors/file-menu"`
- `node_modules/@local/file-menu` → this directory
- bundle `@local/file-menu` enabled

After adding it to a profile, refresh the app window once so the browser loads the new client bundle. If the entries still do not appear, restart DeepSeek Harness.

## How it works

- `client.js` registers a `file` context-menu contribution. It adds the two rows and owns the rename dialog.
- `index.js` registers an authenticated Connection RPC channel, `/file-menu`. The browser calls `rename` with `{ sessionId, path, name }`.
- The host resolves the Session's workspace root, checks that the source is a regular file inside that root, refuses an existing destination, then renames the resolved host path. It uses `node:fs.rename` rather than the composed text-only move so images and videos keep their bytes.

The rename never leaves the workspace, never follows a symlink source, and does not overwrite an existing file. It renames only the final path segment; directory rename is not exposed.

## Notes

- The file tree refreshes through its workspace change feed. If a preview of the renamed file is open, close or reopen that tab; its old address is stale.
- Case-only renames (`photo.PNG` → `photo.png`) are recognized and allowed on macOS and Windows.
