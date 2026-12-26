# 0040: Entries that lead through another entry

Status: Accepted. Refines [0027](0027-engine-v1-1.md)

The skill entry of one tool can be a link to the entry of another tool, which is a link to the
shared folder. The engine settled each entry on its own, so it did not see that a change of the
second entry also changes where the first one leads (#18).

## Context

`E` is the entry of one tool, `C` the entry of another and `S` the skill folder in the shared config.

- `E` leads to `C`, `C` to `S`, and the shared config withdraws the skill from the tool of `C` and
  from one of the two tools of `E`: the removal of `C` ran first, the transfer at `E` then found a
  broken entry, the run reverted, and every `sync` did the same.
- The same in scoped runs (`--tool`) ended with `E` leading nowhere, without a warning.
- `C` leads to `E`, and `E` is withdrawn: `C` led nowhere until the next `sync`, or for good when
  `all-agents` had not made it.

## Decision

**Which entries are looked at.** Every entry that an enabled and installed tool wants, taken from the
full desired state, whose way to its folder goes through an entry that the plan removes or points at
another folder, also for tools that are not selected. The way is followed as the operating system
follows it, up to 40 links, also through links that stand in the middle of a target.

**Repair or block.** Such an entry is pointed straight at its folder, in the same run and before the
op it depends on. One entry gets one repair; in a longer chain the entry farthest from the folder is
repaired first. That op is blocked with a `Conflict` instead when:

- the entry does not reach the wanted folder now, or the tools want different folders there;
- a tool that keeps the entry has an item there that may not change (0027);
- no tool that wants it owns it, and no withdrawal there hands it over. The entry is never taken over;
- an undo could not put the entry back;
- it cannot be told where its way leads; then every such change of the same skill name is blocked;
- the command may not write that tool: `resolve` repairs only entries of the tools that it writes
  (0039), and names `sync` when `sync` would settle it.

A repair rewrites the route of an owned skill entry (never its destination folder) without a matching
baseline, and only when: the entry reaches the wanted folder now (`links.unmet` is `None`); the run
removes or re-points the entry it currently leads through, so the entry would otherwise no longer
reach that folder after the run; and the new view is recorded as the baseline in the same operation.
The destination the owner sees is unchanged, and in the common case the repair restores the entry to
its recorded baseline.

**Ownership.** Where the plan would only move the ownership of the entry, the repair takes those
claims and releases. Otherwise only the tools that own the entry claim it.

**Checked again.** Under the lock and right before the op, a repair must still have its way and reach
its folder, and no entry may have come to lead through an entry that is about to change.

**Link targets in recorded states** are compared by the entry that they name, not by the folder that
they end at. So replacing a link to `C` by a link to `S` is a write that is verified, journaled and
undone, and a link that somebody points at the same folder by another path after a run counts as
changed for `undo`.

## Limits

- Antigravity lists skills in a manifest. A manifest entry whose path goes through an entry that is
  removed is not looked at.
- A link that no enabled and installed tool wants is not protected, also when it leads through an
  entry that is removed.
- Hard links are not seen (0027).
- Windows: a relative symlink that is met below a junction inside the target of another link may be
  followed from another folder than the system follows it.
