# 0038: A plain manifest entry counts as a skill link

Status: Accepted

This adds one case to the unowned `delete-local` of [0026](0026-resolve-command.md), which names a
link or a marked copy that can provably be restored. It is implemented by #17.

A tool with a skills manifest has no link on disk for a skill: the line in the manifest is what
puts the skill there. A line that the user wrote, or one that a lost ledger no longer owns, could
otherwise never be removed with `resolve`.

## Decision

- An unowned entry whose only key is `path`, and whose path ends in the name of the skill, counts
  as that tool's link for `delete-local`. Only the entry is removed from the manifest. The folder it
  names is never changed or deleted, and undo puts the entry back.
- The action is refused when a matching entry has other keys, when its path names a folder of
  skills, and when the skill is also in the skills folder that the tool reads by itself.
