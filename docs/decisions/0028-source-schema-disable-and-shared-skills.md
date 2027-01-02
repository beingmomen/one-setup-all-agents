# 0028: Source schema for per-tool disable, the hook switch, and shared skill folders

Status: Accepted

This updates the source layout of [0015](0015-source-layout-v1.md) and
[0021](0021-mcp-source-and-adapter-alignment.md), the disable behaviour of the Claude Code adapter
in [0011](0011-claude-code-adapter.md), the shared skill links of
[0012](0012-codex-adapter-and-shared-links.md), and adds a capability flag to the adapter interface
of [0009](0009-adapter-interface-v1.md). It is implemented by #18, except `drift_warning`, which is
accepted by #19. Manual per-tool MCP disable, adapter capabilities and global-disable reporting are implemented. MCP disable and enable in resolve are implemented in [0042](0042-resolve-mcp-policy.md). Shared skill folders and drift warnings remain pending.

## Context

`enabled: false` in `mcp.jsonc` disables a server everywhere. A tool without a native per-server
switch (Claude Code) can only express that by removing the entry, as 0011 decided. Users also need
to disable a server in one tool only, and to know when a per-tool skill exclusion has no effect
because several tools read the same skills folder. The schema is fixed now so that #17 does not
write anything the loader will later read differently.

## Decision

**`disabled_for`.** A `ServerEntry` in `mcp.jsonc` may have `disabled_for`: a list of tool ids.

- Every id is a registered tool, appears once, and is in the entry's `tools` when `tools` is set.
  An empty list equals an absent key.
- `desired_for(T)` yields `enabled = false` for a tool `T` in `disabled_for`.
- A global `enabled: false` wins over `disabled_for`. Enabling one tool cannot override a global
  disable.
- The source format version does not change. Older versions refuse the key, as they refuse every
  unknown field.

**Capability.** `ToolAdapter.mcp_disable_supported: ClassVar[bool] = False`. Codex, OpenCode and
Antigravity declare `True`; Claude Code stays `False`. A drop-in adapter that says nothing cannot
disable, which is the safe side.

**`disabled_for` on a tool without a switch.** While the server is globally enabled
(`enabled: true`), a structurally valid
`disabled_for` that names such a tool is a `Conflict` for that item and tool. The existing local
member and its ownership stay; an absent member stays absent. The item is never passed to the
planner in a way that reads as an owned withdrawal. An MCP `sync` that includes that enabled and
installed tool exits 3, with today's behaviour for independent eligible work. `status` exits 2 and
gives the capability reason in details, even with no data difference. The message says that
removing the tool from `disabled_for` clears the request, and that leaving the tool out of `tools`
withdraws an owned entry there, with the normal deletion and baseline guards
([0027](0027-engine-v1-1.md)).

**Global disable keeps 0011.** A global `enabled: false` wins over `disabled_for`, so the conflict
above does not apply. On Claude Code it still means: do not install, guarded withdrawal of a safe
owned member (the baseline rule of 0027), foreign members kept, and the actual effect shown in
details with one `Unsupported` line.

**Disable in `resolve` (#18).** `resolve` ([0026](0026-resolve-command.md)) gains `disable` and
`enable`, global and per tool. A per-tool disable is not offered for a tool without a switch. A
global disable shows every applicable switchless tool, also those outside the immediate
propagation, and needs explicit consent for its removal policy before `enabled: false` is written.
The preview separates removals in this batch from removals that a later `sync` would make. For
each such tool it asks:

- **remove there:** write `enabled: false`; the preview shows the actual effect for that tool; or
- **keep active there:** keep `enabled: true` and write `disabled_for` listing only the applicable
  switch-capable tools in scope.

A mixed per-tool result that the schema cannot express is refused. Choosing a global disable gives
no authority over a foreign member.

**Before #18.** The loader keeps refusing `disabled_for`. #17 never writes it and edits
`mcp.jsonc` surgically. The loader refuses unknown server fields, so nothing unknown is preserved
or written.

**`drift_warning`.** `[tools.<id>].drift_warning` is an optional boolean, default `false`, also on
upgrade. The loader refuses it until #19 ships, so a value written early cannot install a hook. Its
behaviour (the hook that `sync` installs) is defined in
[0025](0025-session-notice-and-host-surfaces.md). There is no second hook key.

**Shared skill folders.** Tools that read the same physical skills folder form a group.

- The whole skills directory path is resolved first, a final symlink or junction included, because
  one adapter's folder can be an alias of another's. Each skill is then identified by its physical
  parent plus entry name. The grouping stays tool-neutral (`tests/test_tool_boundary.py`).
- Skill actions on a grouped tool are shown for the whole group in previews.
- Codex honours `[[skills.config]]` on the shared `~/.agents/skills` folder, in the form verified
  by #14 ([host surfaces, H7](../verification/host-surfaces.md#skills-h7-local)). Its `plan_skills`
  plans the folder entry. The adapter plans the native table separately through the TOML editor.
  The journal tracks the table independently of the link, and the composition of 0027 combines
  it with MCP edits to the same `config.toml`.
- The effective Codex switch is checked apart from the discovery of the shared entry. User-written
  `[[skills.config]]` tables are kept. If a foreign setting for the same skill already gives the
  requested result, it is left alone; if it conflicts or precedence is ambiguous, the managed
  setting is blocked with the reason. Lifting a managed exclusion removes only its owned switch, and
  the common physical entry stays while another consumer needs it.
- A tool without a verified per-skill switch reports a per-tool `skills_exclude` on a shared folder
  as `ineffective: folder shared with <tools>` in `status --details`, never in the session notice.
  The exclusion is ineffective only when another consumer still needs the physical path. `resolve`
  offers a group-level exclude or `skip`.
- Antigravity's manifest membership is not a shared link claim.

## Limits

- The Codex switch was verified on Windows with Codex 0.174.0. On Linux, the Codex 0.172.0-alpha.2
  app server listed an isolated symlinked skill as enabled, then as disabled when its
  `[[skills.config]]` setting named the linked `SKILL.md`. Two entries pointing to the same
  `SKILL.md` appeared as one skill, and disabling one alias disabled that skill. All-agents
  reports a conflict if the aliases request different settings. Other versions and platforms
  have not been checked.
- A per-tool disable on Claude Code is not possible; the only per-tool choices there are "active"
  and "not in `tools`".
