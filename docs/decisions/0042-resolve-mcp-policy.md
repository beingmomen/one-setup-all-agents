# 0042: MCP policy in resolve

Status: Accepted. Refines [0026](0026-resolve-command.md),
[0028](0028-source-schema-disable-and-shared-skills.md) and
[0039](0039-resolve-propagation-scope.md).

An explicitly named readable shared server can change policy even when both sides agree
or both are absent. Ordinary discovery and status still report only their own findings.
Here changes only the selected target's exclusion. Clearing an unsupported exclusion here
changes the source alone. Global enable restores the default and retains every exclusion.

Global disable needs a separate answer for each registered switchless MCP target, even
when inactive. All remove preserves exclusions under global false. All keep leaves the
server globally enabled, clears only the consenting switchless exclusions and appends
missing capable targets in stable order. Mixed answers cannot be stored in version 1.
Unknown membership on an active switchless target prevents choosing removal.

Only global transitions enter the optional propagation question. Within confirmed scope
use prospective ordinary sync with real ownership and baselines. An existing member
can change only with proof that the final native change is exactly its effective switch,
or for a safe owned switchless withdrawal. Installation and proven baseline work follow
ordinary sync. Consent grants no override, adoption, disowning or deletion authority.

Check membership, duplicate keys, relevant ledger rows and storage identities again under
lock, including deferred effects. Refuse shared MCP write destinations, including aliases
of source storage and hard links for CLI writes. Atomic replacement splits hard links.
A future sync needs fresh evidence. The [0027](0027-engine-v1-1.md) transaction still
runs CLI steps first, then source and tool files, with one journal and one undo.
