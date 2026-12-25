# 0039: Which other tools `resolve` can write

Status: Accepted. Refines [0026](0026-resolve-command.md)

[0026](0026-resolve-command.md) says that propagation is off by default and expands the batch to the
eligible confirmed consumers. This says who is eligible, how it is asked and what is written. It is
implemented by #17 and adds no flag.

## Decision

**Who is eligible.** Another enabled and installed tool gets a chosen item only when a plain `sync`
of that tool, run after this one, would change the item: it would write it, remove it or record it.
So propagation never takes over an entry that `all-agents` did not write and never replaces an edit.
Its reading of that kind must have no problem. One case is added: after `remove-shared`, an owned
entry that is proven absent is only released from the record.

The actions that can reach another tool are `install`, `apply-shared`, `import`, `promote` and
`remove-shared` for MCP servers, `import`, `promote` and `apply-shared` for instructions, and
`install` and `apply-shared` for skills. `delete-local`, a skill `import` and anything that needs a
delete authority never do.

A setting that a tool cannot store does not make it ineligible when `sync` would write the rest; the
preview names it under that tool. A tool that cannot take the item at all is listed with the reason,
as is one with a conflict, together with the command that settles it.

**The question.** One question, after the actions are chosen and only when a tool is eligible: which
other tools get these items now. Enter, or an answer that is not understood, means none. A tool is
listed with the number of items it can get. A tool that cannot be written after all is named with
the reason and the question comes again without it. A clash that no other tool is to blame for alone
is said and the question comes again with the same options. The whole batch is written or none of
it: the run is one operation, and one `undo` reverses it.

**The version of another tool.** When `import` or `promote` takes the version of another tool and
that tool is chosen, nothing is written to it: its record and baseline are set to the new shared
version. Outside the chosen tools nothing is recorded.

**One file for two tools.** Tools that read one instructions file are planned as one write that
counts for each of them. They must need the same text. A tool whose file is that of the named tool
is not planned again.

**Confirmation.** The preview shows the change under each tool. Under the lock, the run stops with
nothing written when an item of any tool in it changed since it was shown.

## Limits

- `--preview` and `--preview --json` do not say which tools could be chosen. This can be added later
  as a new key, without changing the schema number.
- A skill `import` does not offer other tools: the next `sync` gives them the skill.
- Hard links are not detected as one file. Writing replaces one name, so the other keeps its
  content.
