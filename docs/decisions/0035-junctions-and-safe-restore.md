# 0035: Junctions without a target, and a restore that never loses the current entry

Status: Accepted

This updates the junction method, the restore and the crash recovery of
[0010](0010-engine-v1.md) (#27).

A restore removed the entry at the path before it knew that it could make the old one again. When
that failed (a junction whose target is gone, a damaged or missing backup), the path was left
empty, and the next `undo` refused because the path had changed. `_winapi.CreateJunction` needs an
existing target, and the `mklink /J` fallback failed or used a wrong path for folder names with
`&`, `%` or `^`.

## Decision

**Junctions.**

- `engine/junction.py` creates the folder and sets its reparse point with
  `FSCTL_SET_REPARSE_POINT` through `ctypes`. It replaces both `_winapi.CreateJunction` and
  `mklink /J`. The reparse data is the same as `_winapi.CreateJunction` writes. No administrator
  rights are needed, and the target does not have to exist.
- If the reparse point cannot be set, the new folder is removed and the error is raised. Something
  that already exists at the link path is an error and is not touched.
- The target must be an absolute path on a drive. A network target is now an error, so the copy
  fallback applies. Before, a junction that could not be opened was made.
- Only a restore may create a link to a missing folder. A new link still needs an existing target:
  `links.check` refuses the op, and `fsops.create_dir_link` checks again.
- Links, and the folders that hold them, may have paths longer than 260 characters, also when
  Windows long paths are off.

**Restore.** The order for every kind of entry, on every OS:

1. Check the backup: it exists and matches the recorded hash.
2. Build the wanted entry next to the path and check it against the recorded state. File content
   still goes through the atomic write of [0006](0006-atomic-writes.md).
3. Put it in place. One rename replaces a file with a file and, on Linux and macOS, any mix of
   files and links. In the other cases the current entry is renamed aside first, then the new one
   is renamed into place. A path that was absent before is unlinked in one step, or renamed aside
   if it is a folder.
4. Check the path, then delete the entry that was moved aside.

If a step up to the last check fails, the current entry is still there or is put back, and the
temporary entries and any new parent folders are removed. If the entry cannot be put back, the
error names where it is kept. If only the final delete fails, the restore is done but the undo
reports an error, and the next `undo` deletes the rest.

**A killed process.** The two temporary names, `.all-agents-tmp-<name>-<key>.new` and `.old`,
depend only on the operation and the path, so the next run finds them. `.old` always holds the
whole previous entry; `.new` can always be deleted. Recovery settles them before the drift
preflight:

- The path has the recorded state: the `.old` entry is deleted.
- The path is absent: the `.old` entry is put back, and the revert starts again.
- The path has something else, made after the kill: recovery refuses, also with `--force`, names
  the `.old` entry and changes nothing.

**Matching.** On Linux and macOS a symlink does not record that it is meant for a folder, so a
recorded folder link was read back as another kind once its target was gone. Two symlinks with the
same target now match there. On Windows the kind is read from the link itself.

## Limits

- When two renames are needed, there is a moment without an entry at the path. A process killed
  there leaves the path missing until the next `undo`; `sync` and `status` report the unfinished
  operation. Nothing is lost.
- A power failure is not covered: copied folders and Windows renames are not flushed to disk.
- Another program that changes the path between the last check and the rename is not noticed, as in
  0006.
- `sync` still replaces a link in two steps (remove, then create). A failure there is put back by
  this restore.
- A backup that stays damaged or missing keeps the operation unfinished. Nothing is changed, and
  `--force` does not skip it.
- Tested on Windows with CPython 3.12 and 3.14. CI runs 3.11 and 3.13 on Windows, Linux and macOS.
  Network file systems are not tested.
