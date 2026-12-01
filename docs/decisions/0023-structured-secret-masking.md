# 0023: Derive secret detection and masking from the same analysis

Status: Accepted

This updates the secret checks in [0015](0015-source-layout-v1.md),
[0018](0018-commands-sync-status-undo.md), and [0021](0021-mcp-source-and-adapter-alignment.md).

Masking expressions used to infer quote and value boundaries from patterns. The planner also
compared rendered arguments with canonical JSON to decide whether a CLI operation could be
journaled. Formatting and detection could diverge, especially when a literal value already
looked like the display marker.

- Scan free text with quote, escape, and line boundaries. Use patterns for credential names and
  token shapes. Analyze argv and JSON structurally while those boundaries are still available.
- Detection and rendering use the same analysis. Plain environment references stay intact.
  Literal values under credential keys and reference fallbacks remain sensitive even when the
  displayed value is already `***`.
- `mask_args` preserves clean JSON bytes. Plan rendering still sorts standalone JSON keys, and
  clean JSON attached to a flag keeps its original format. Duplicate keys, excessive nesting,
  and malformed JSON-shaped string fields fail closed when analyzing an argument.
- The engine checks both the forward and inverse argv before recording the operation. Claude's
  adapter shares the credential classifiers and retains its restrictions on which references and
  header fields it can write. The journal format and byte-exact backup and undo behavior stay
  unchanged.

The compatibility corpus covers existing forms. Focused regressions cover deliberate changes,
including escaped or glued value parts and credential assignments containing spaces in one
argument. Unstructured messages still use best-effort masking because they lack field boundaries.
