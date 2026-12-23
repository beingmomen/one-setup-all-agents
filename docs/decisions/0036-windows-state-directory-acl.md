# 0036: Private permissions for the state directory on Windows

Status: Accepted

This updates the Windows part of the state directory rules in [0010](0010-engine-v1.md) and
resolves its open point "Windows ACLs on the state directory are not set". It extends the POSIX
rule of [0002](0002-config-and-state-locations.md), which does not change.

## Context

The state directory holds exact copies of the tools' config files, and those can contain secrets.
On POSIX it is `0700`. On Windows it inherited the permissions of its parent. On a PC with Codex
installed, the default location inherited read access for a local group
([host surfaces, H5.1](../verification/host-surfaces.md#state-directory-access-at-the-default-location-h51)).

## Decision

**The ACL.** On Windows, every folder that `fsops.ensure_private_dir` receives gets a protected
DACL (inheritance off) with exactly three entries: the user of the current process, SYSTEM
(`S-1-5-18`) and Administrators (`S-1-5-32-544`). Each has full control, inherited by the files and
folders created inside. The user is the SID in the process token. No account name is used, because
names are localized. The code is `engine/winacl.py`, which uses `ctypes` and is imported on Windows
only. No administrator rights are needed for a folder the user owns.

**Check first.** The DACL is read before anything else. If it is already right, nothing is written
and the content is not visited.

**What is already in the folder.** When the DACL is not right, every file and folder below that
gives access to anyone else gets the same private DACL. The walk covers inherited entries, explicit
entries and entries with a protected DACL of their own. Links, junctions and mount points are
skipped, and so is what they point at. The folder itself is written last. Its DACL therefore also
records that the walk is complete, and a run that was interrupted or that failed on one file is
repeated by the next command.

**A chosen directory.** `ALL_AGENTS_STATE_DIR` follows the same rule, as on POSIX. The folder should
be dedicated to all-agents: its own permissions are replaced. Only the entries that all-agents
creates in it (`ledger.json`, `lock`, `ops`) are visited, so other files in it keep the permissions
they have.

**When the ACL cannot be set.**

| Situation | Result |
|---|---|
| The file system stores no ACLs (no `FILE_PERSISTENT_ACLS`, for example exFAT) | The command continues, with one warning |
| Setting fails, or has no effect, and others may have access | The command stops with `StateDirError` before it writes a backup |
| Setting fails, but only the three have access now | The command continues, with one warning |

The check runs when the engine lock is taken, before the operation is opened. If a later folder of
the same operation fails, the apply fails and is reverted as in 0010.

**Runs with nothing to do.** After an upgrade the usual `sync` has nothing to apply, and old backups
must not stay readable until something changes. So `sync` with nothing to apply, `undo` with nothing to
undo and `init` with no tool installed also correct a state directory that exists, with the same
warning or error (exit code 1). They do not create the directory, take the lock or open an operation.
No lock is needed: a run that holds it has already corrected the directory, and two corrections at
once set the same permissions. POSIX is left out, because every version made the directory `0700`.

**Commands that change no permissions.** `status`, `undo --list`, dry runs, a declined confirmation, a
non-interactive `sync` or `init` without `--yes` (it counts as a dry run), and a command that stops
with an error before it starts, for example `init` when the source already exists.

**Private copies of folders.** `copy_tree(private=True)` no longer uses `os.mkdir(path, 0o700)` on
Windows. Newer Python versions turn that mode into a protected DACL for SYSTEM, Administrators and
OWNER RIGHTS. The owner is not always the user (an elevated process can create folders owned by
Administrators), so the copy now inherits the three entries from its parent.

## Reason

- `SetNamedSecurityInfo` updates the children by itself, but not enough. In a test on Windows 11
  with Python 3.12 and 3.14 it replaced inherited entries and did not follow a junction, but it kept
  explicit entries and skipped children with a protected DACL, which includes folders made with mode
  `0700`. It would also rewrite unrelated files in a chosen directory. `SetKernelObjectSecurity`
  changes one object per call, so the walk decides what is touched.
- `icacls` would start a program for each check, and its output is localized.
- A file system without ACLs cannot be corrected by the user, so refusing would only block them. A
  failure on a file system with ACLs is unexpected, and continuing would write secrets where others
  can read them.

## Limits

- Administrators and SYSTEM can read the backups, and so can any program that runs as the user.
- The owner of a file can always change its permissions. all-agents does not change the owner, so a
  state directory that another account created stays under that account's control.
- Removing an entry does not close a file that another program already holds open.
- An entry added by hand to the state directory is removed by the next real run. One added only
  to a file inside is not noticed, because the check reads the folder.
- Unverified: network shares, a real exFAT volume (the tests simulate the missing ACL support), and a
  hook started by Codex reading the state directory, because no hook exists yet.
