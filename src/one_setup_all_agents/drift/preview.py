"""The text of `resolve`: what was found, and exactly what a confirmed run does. Pure.

Everything is for a person who does not know the words of this program. Names and values are masked
here before a line is put together, and `ui` masks every finished line again.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

from .._core.mask import mask_name, mask_text, printable
from .._core.named import Apart
from .._core.secret_text import masked_lines
from ..model import ItemRef, Kind
from . import report
from .model import Record, State, item_id
from .resolve import (
    LINKED,
    NO_DELETE,
    POLICY,
    SAME_FILE,
    SECRET_WARNING,
    SKILL_LINK,
    SKILL_NO_PROMOTE,
    SKILL_SAME,
    TAKES_LOCAL,
    Choice,
    Decision,
    Finding,
    Link,
    SecretWarning,
    Shared,
    about_tools,
    form_changes,
)

_KINDS = {"instructions": "instructions", "mcp": "MCP server", "skills": "skill"}

#: What each action does, in the list of actions. `{tool}` is the label of the selected tool.
MEANING = {
    Choice.DISABLE: "change the shared disable policy",
    Choice.ENABLE: "lift a shared disable policy",
    Choice.INSTALL: "write the shared version into {tool}",
    Choice.IMPORT: "add it to the shared config, for all tools",
    Choice.APPLY_SHARED: "replace the version in {tool} with the shared one",
    Choice.PROMOTE: "put the version of {tool} into the shared config, for all tools",
    Choice.DELETE_LOCAL: "delete it from {tool}",
    Choice.EXCLUDE_SKILL_GROUP: "exclude it for all active tools that share this skills folder",
    Choice.REMOVE_SHARED: "remove it from the shared config, for all tools",
    Choice.SKIP: "leave it as it is",
}
#: The same for the instructions, which are one text and never removed.
_TEXT_MEANING = {
    Choice.IMPORT: "make it the shared instructions, for all tools",
    Choice.APPLY_SHARED: "replace the instructions of {tool} with the shared ones",
    Choice.PROMOTE: "make the version of {tool} the shared instructions, for all tools",
}
_TEXT_WRITES = "write the shared instructions into {tool}"
#: The same for a skill, which is a folder.
_SKILL_MEANING = {
    Choice.INSTALL: "link the shared skill into {tool}",
    Choice.IMPORT: "copy it into the shared config, for all tools; {tool} keeps its own folder",
    Choice.APPLY_SHARED: "point {tool} at the shared skill again",
    Choice.DELETE_LOCAL: "remove it from {tool}",
}
HIDDEN_VALUE = "the change is inside a value that is hidden here"
WARNING_LINES = 20  # enough to look at; the rest are counted
#: Heads the change of another tool that the run changes too.
ALSO_NOW = "also now in {label}:"
LOOKS_AFTER = (
    "From now on all-agents looks after it in {label}: `sync` keeps it equal to the shared config."
)
GIVEN_UP = "{label} has it no more, so all-agents stops looking after it there."
#: For a tool that holds the new shared version already.
RECORD_ONLY = (
    "Nothing in {label} is written: it has this version already, and only the record of all-agents "
    "changes."
)
_REMOVES = "remove it from {tool}, because the shared config does not have it for this tool"
_REMOVES_OLD = "remove it from {tool}, because {tool} cannot hold the shared version"


def meaning(choice: Choice, finding: Finding, label: str) -> str:
    text = MEANING[choice]
    if finding.record.kind is Kind.SKILLS:
        text = _SKILL_MEANING.get(choice, text)
    elif finding.record.kind is Kind.INSTRUCTIONS:
        text = _TEXT_MEANING.get(choice, text)
        if choice is Choice.APPLY_SHARED and finding.record.state is State.SHARED_ONLY:
            text = _TEXT_WRITES
    elif choice is Choice.APPLY_SHARED and finding.record.state is State.LOCAL_ONLY:
        text = _REMOVES_OLD if finding.shared is Shared.NOT_STORABLE else _REMOVES
    return f"{choice.value}: {text.format(tool=label)}"


def settled_line(ref: ItemRef, label: str, *, is_left_out: bool) -> str:
    """A named item for which there is nothing to decide."""
    name = title(Record(ref.tool, ref.kind, ref))
    if is_left_out:
        return f"{name}: the shared config has it, but not for {label}, so nothing is compared."
    return f"{name}: {label} and the shared config are equal."


def title(record: Record) -> str:
    kind = _KINDS[record.kind.value]
    name = report.shown_name(record)
    if name is None:
        return f"all {record.kind.value}"
    return kind if kind == "instructions" else f"{kind} {printable(name)}"


_WHERE = {
    Shared.NO: "only in {tool}, not in the shared config",
    Shared.NOT_HERE: "in {tool}, but the shared config does not have it for this tool",
    Shared.NOT_STORABLE: "in {tool}, but {tool} cannot hold the version of the shared config",
}


def _state(finding: Finding, label: str) -> str:
    record = finding.record
    if record.disable_blocked and record.state is not State.UNREADABLE:
        return "per-tool disable is blocked"
    if record.state is State.LOCAL_ONLY:
        by = "all-agents looks after it" if record.owned else "all-agents does not look after it"
        return f"{_WHERE[finding.shared].format(tool=label)} ({by})"
    if record.state is State.SHARED_ONLY:
        return f"in the shared config, but not in {label}"
    if record.state is State.DIFFERENT:
        return f"{label} and the shared config have different versions"
    if record.state is State.UNREADABLE:
        return "cannot be read"
    if finding.policy and not record.blockers:
        if finding.policy["absent"]:
            return "absent on both sides under the current policy"
        return f"{label} and the shared config are equal."
    return "equal as far as all-agents compares it, but something is in the way"


def finding_lines(
    finding: Finding, details: report.Details, label: str, *, with_choices: bool
) -> list[str]:
    """One item with its places, its difference and what stands in the way of a choice. Without
    `with_choices` the possible ones are left out, for a run that asks about them next."""
    record = finding.record
    lines = [f"{title(record)}: {_state(finding, label)}"]
    if record.ref is not None:
        lines.append(f"  id: {item_id(record.ref)}")
    lines += [f"  file: {printable(path)}" for path in details.paths]
    lines += [f"  {text}" for text in link_lines(finding.link, record.kind)]
    lines += [f"  | {printable(line)}" for line in details.diff]
    if finding.policy:
        p = finding.policy
        lines.append(
            f"  globally enabled: {p['enabled']}; "
            f"disabled_for: {', '.join(p['disabled_for']) or 'none'}"
        )
        lines.append(f"  effectively disabled: {', '.join(p['effective_disabled']) or 'none'}")
        for action, scopes in p["scopes"].items():
            lines.append(f"  {action}: {', '.join(scopes)}")
        if p["required_switchless"]:
            lines.append(
                "  global disable needs individual consent: " + ", ".join(p["required_switchless"])
            )
        for branch, reasons in p["blockers"].items():
            lines.extend(f"  {branch}: {_reason(reason)}" for reason in reasons)
    if finding.choices and with_choices:
        lines.append("  you can choose:")
        lines += [f"    {meaning(c, finding, label)}" for c in (*finding.choices, Choice.SKIP)]
    lines += _behind_lines(finding.stays_behind, label)
    for choice, reasons in finding.refused.items():
        lines += [f"  {choice.value} is not possible: {_reason(reason)}" for reason in reasons]
    lines += [f"  not possible here: {_reason(reason)}" for reason in finding.blockers]
    if record.kind is Kind.INSTRUCTIONS:
        lines.append(f"  {NO_DELETE}")
    elif record.kind is Kind.SKILLS:
        lines.append(f"  {SKILL_NO_PROMOTE}")
    return lines


def link_lines(link: Link | None, kind: Kind, *, is_effect: bool = False) -> list[str]:
    """What else a write reaches. For the preview of a skill, the changes and the notes name
    the link itself and the other readers already."""
    if link is None:
        return []
    lines = []
    if link.real is not None and not (is_effect and link.is_entry):
        words = SKILL_LINK if link.is_entry else LINKED
        lines.append(words.format(file=link.file, real=link.real))
    if link.readers and not (is_effect and kind is Kind.SKILLS):
        tools = ", ".join(label for _tool, label in link.readers)
        words = SKILL_SAME if kind is Kind.SKILLS else SAME_FILE
        lines.append(words.format(tools=tools))
    return [printable(line) for line in lines]


def _behind_lines(names: Sequence[str], label: str) -> list[str]:
    if not names:
        return []
    what = printable(mask_text(", ".join(names)))
    return [f"  the shared config does not get these settings of {label}: {what}"]


def comment_lines(comments: Sequence[str], place: str) -> list[str]:
    """The comments in the file of `place` that go away with the value they are in."""
    if not comments:
        return []
    texts = [text for comment in comments for text in report.text_lines(comment)]
    lines = [f"  | {printable(text)}" for text in texts]
    return [f"These comments in {place} are lost:", *lines]


def warning_lines(warnings: Sequence[SecretWarning]) -> list[str]:
    """The lines that go into the shared config and look a little like secrets."""
    if not warnings:
        return []
    lines = [SECRET_WARNING]
    lines += [
        f"  {printable(warning.file)} line {warning.line}: {printable(warning.text)}"
        for warning in warnings[:WARNING_LINES]
    ]
    if len(warnings) > WARNING_LINES:
        lines.append(f"  ... and {len(warnings) - WARNING_LINES} more line(s)")
    return lines


def _reason(text: str) -> str:
    return printable(mask_text(text))


# -- what changes in a file with instructions ------------------------------------------------------


def text_change(
    old: bytes | None,
    new: bytes | None,
    sides: tuple[str, str],
    clean: Callable[[str], str],
    file: str,
    apart: Apart | None = None,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """`(the diff of the lines, what else changes in words)` between two contents of `file`. A
    change is never left out: lines that look the same when masked are numbered, and what no line
    shows is said. `apart` is shared by texts that the person compares."""
    if old == new:
        return (), ()
    apart = apart or Apart()
    before, after = (_shown_lines(data, clean, apart) for data in (old, new))
    diff = report.diff_lines(before, after, sides)
    diff = () if diff == [report.HIDDEN_DIFFERENCE] else tuple(diff)
    words = () if old is None or new is None else form_changes(old, new, file)
    return diff, words or (() if diff else (HIDDEN_VALUE,))


def _shown_lines(data: bytes | None, clean: Callable[[str], str], apart: Apart) -> list[str]:
    if not data:
        return []
    body = data.decode("utf-8-sig", "replace").replace("\r\n", "\n").rstrip("\n")
    raw = body.split("\n")
    return [
        str(apart(line, clean(masked)))
        for line, masked in zip(raw, masked_lines(raw), strict=True)
    ]


# -- the exact preview ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ItemEffect:
    """What a confirmed run does for one chosen item."""

    finding: Finding
    decision: Decision
    in_source: tuple[str, ...] = ()  # the diff of the shared entry; empty when it is not written
    in_tool: tuple[str, ...] = ()  # the diff of the tool's own entry; empty when it is not written
    is_given_up: bool = False  # all-agents looks after it, but the tool has it no more
    stays_behind: tuple[str, ...] = ()  # what the shared config does not get of the version
    later: tuple[str, ...] = ()  # what this means for the other tools
    source_words: tuple[str, ...] = ()  # changes of the shared config that no diff line shows
    tool_words: tuple[str, ...] = ()  # the same for the tool
    notes: tuple[str, ...] = ()
    kept_by: tuple[str, ...] = ()  # who still uses a skill entry that only stops counting
    #: `(name, lines)` of each other tool that the run changes too.
    also: tuple[tuple[str, tuple[str, ...]], ...] = ()


def _text_outcome(effect: ItemEffect, origin: str, label: str) -> str:
    choice = effect.decision.choice
    if choice is Choice.IMPORT:
        text = f"the instructions of {origin} become the shared instructions."
    elif choice is Choice.PROMOTE:
        text = f"the instructions of {origin} replace the shared ones."
    elif effect.finding.record.state is State.SHARED_ONLY:
        text = f"{label} gets the shared instructions."
    else:
        text = f"the instructions of {label} are replaced by the shared ones."
    writes = effect.in_tool or effect.tool_words
    return text if writes else f"{text} {label} itself is not changed."


def _skill_outcome(effect: ItemEffect, label: str) -> str:
    choice = effect.decision.choice
    if choice is Choice.INSTALL:
        return f"{label} gets the shared skill."
    if choice is Choice.EXCLUDE_SKILL_GROUP:
        return "the skill stays in the shared config and is excluded for the tools in this group."
    if choice is Choice.APPLY_SHARED:
        return f"the entry in {label} leads to the shared skill again."
    if choice is Choice.IMPORT:
        return (
            f"the skill of {label} is copied into the shared config. {label} itself is not "
            "changed."
        )
    if effect.kept_by:
        stays = about_tools("{labels} still {use} it.", effect.kept_by)
        return f"{label} no longer counts it as its own; the entry stays because {stays}"
    return f"it is removed from {label}. The shared config does not change."


def _outcome(effect: ItemEffect, labels: Mapping[str, str], label: str) -> str:
    record, choice = effect.finding.record, effect.decision.choice
    origin = labels.get(effect.decision.origin or "", label)
    if record.kind is Kind.INSTRUCTIONS:
        return _text_outcome(effect, origin, label)
    if record.kind is Kind.SKILLS:
        return _skill_outcome(effect, label)
    if choice in POLICY:
        return f"Shared policy change ({effect.decision.scope}). See actual effects below."
    if choice is Choice.INSTALL:
        return f"{label} gets it from the shared config."
    if choice is Choice.APPLY_SHARED:
        if record.state is State.LOCAL_ONLY:
            return f"it is removed from {label}. The shared config does not change."
        return f"the version in {label} is replaced by the shared one."
    if choice is Choice.DELETE_LOCAL:
        return f"it is deleted from {label}. The shared config does not change."
    if choice is Choice.REMOVE_SHARED:
        if effect.in_tool:
            return f"it is removed from the shared config and from {label}."
        if effect.is_given_up:
            return f"it is removed from the shared config. {GIVEN_UP.format(label=label)}"
        return f"it is removed from the shared config. {label} is not changed."
    verb = "is added to" if choice is Choice.IMPORT else "replaces the one in"
    text = f"the version of {origin} {verb} the shared config."
    return text if effect.in_tool else f"{text} {label} itself is not changed."


def effect_lines(effect: ItemEffect, labels: Mapping[str, str], label: str) -> list[str]:
    record, choice = effect.finding.record, effect.decision.choice
    lines = [f"{title(record)}: {choice.value}", f"  {_outcome(effect, labels, label)}"]
    removes = choice is Choice.APPLY_SHARED and record.state is State.LOCAL_ONLY
    leaves = choice in (Choice.DELETE_LOCAL, Choice.REMOVE_SHARED) or removes
    # an imported skill is not claimed: the folder of the tool stays as it is
    is_copy = record.kind is Kind.SKILLS and choice is Choice.IMPORT
    if choice not in POLICY and not record.owned and not leaves and not is_copy:
        lines.append(f"  {LOOKS_AFTER.format(label=label)}")
    lines += [f"  {printable(note)}" for note in effect.notes]
    if effect.in_tool or effect.tool_words:  # the file is written
        links = link_lines(effect.finding.link, record.kind, is_effect=True)
        lines += [f"  {text}" for text in links]
    changes = (
        ("shared config", effect.in_source, effect.source_words),
        (label, effect.in_tool, effect.tool_words),
    )
    for heading, diff, words in changes:
        if diff or words:
            lines.append(f"  change in {heading}:")
            lines += [f"  | {printable(line)}" for line in diff]
            lines += [f"  {printable(word)}" for word in words]
    for other, changed in effect.also:
        lines.append(f"  {ALSO_NOW.format(label=other)}")
        lines += [f"    {printable(line)}" for line in changed]
    lines += _behind_lines(effect.stays_behind, labels.get(effect.decision.origin or "", label))
    if effect.later:
        lines.append("  policy effects:" if choice in POLICY else "  other tools:")
        lines += [f"    {printable(mask_text(line))}" for line in effect.later]
    return lines


def preview_lines(
    effects: Sequence[ItemEffect],
    steps: Sequence[str],
    gaps: Sequence[tuple[str, str]],  # `(tool, what it cannot store)`
    labels: Mapping[str, str],
    label: str,
) -> list[str]:
    lines = ["", "This is what will happen:", ""]
    for effect in effects:
        lines += [*effect_lines(effect, labels, label), ""]
    lines += [f"{labels[tool]} cannot store everything: {_reason(gap)}" for tool, gap in gaps]
    lines.append("Files and commands, in this order:")
    lines += [f"  {step}" for step in steps]
    return lines


# -- JSON ----------------------------------------------------------------------------------------


def size_text(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KiB"
    return f"{size / (1024 * 1024):.1f} MiB"


def file_count(count: int) -> str:
    return f"{count} file" if count == 1 else f"{count} files"


def copy_lines(name: str, place: str, files: Sequence[tuple[str, int]]) -> list[str]:
    """What an import writes: every file, with its size. `name`, `place` and the paths are
    masked."""
    total = size_text(sum(size for _rel, size in files))
    head = f"the skill {name} is copied into {place}: {file_count(len(files))}, {total}"
    return [head, *(f"  {rel} ({size_text(size)})" for rel, size in files)]


def choice_json(finding: Finding, details: report.Details) -> dict:
    """One member of `choices`: the item as `status --json` has it, and its actions."""
    actions = [choice.value for choice in (*finding.choices, Choice.SKIP)]
    document = {
        **report.to_json(finding.record, details),
        "actions": actions,
        "not_taken_over": [mask_text(name) for name in finding.stays_behind],
    }
    if finding.policy:
        document["policy"] = finding.policy
    is_text = finding.record.kind is Kind.INSTRUCTIONS
    if is_text and any(choice in TAKES_LOCAL for choice in finding.choices):
        document["secret_warnings"] = [  # no text: a caller can read the line itself
            {"file": warning.file, "line": warning.line} for warning in finding.secret_warnings
        ]
    if finding.record.kind is Kind.SKILLS and Choice.IMPORT in finding.choices:
        document["content_checked"] = False  # the scan runs once the import is chosen
    if finding.link is not None:
        real = None if finding.link.is_entry else finding.link.real  # a link is not written
        document["linked_file"] = {
            "changes": real or finding.link.file,
            "also_read_by": [tool for tool, _label in finding.link.readers],
        }
    return document


def blockers_json(finding: Finding) -> list[dict]:
    """Every reason why something cannot be chosen for one item."""
    reasons = [(None, reason) for reason in finding.blockers]
    reasons += [(c.value, reason) for c, texts in finding.refused.items() for reason in texts]
    return [blocker_json(reason, finding.record, action) for action, reason in reasons]


def blocker_json(reason: str, record: Record | None = None, action: str | None = None) -> dict:
    ref = None if record is None else record.ref
    return {
        "id": None if ref is None else item_id(ref),
        "kind": None if record is None else record.kind.value,
        "name": None if ref is None else mask_name(mask_text(ref.key)),
        "action": action,
        "reason": mask_text(reason),
    }
