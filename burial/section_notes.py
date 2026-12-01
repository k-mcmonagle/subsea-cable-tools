"""Named section notes and their provenance across interactive boundary edits."""
import json
import re

from . import schema


def note_columns(plan):
    try:
        params = json.loads((plan or {}).get("params_json") or "{}")
    except (TypeError, ValueError):
        return []
    return names_from_settings(params)


def names_from_settings(params):
    names = params.get("section_note_columns") if isinstance(params, dict) else None
    return [s for s in names if isinstance(s, str) and s.strip()] if isinstance(names, list) else []


def values(row):
    try:
        data = json.loads(row.get("user_notes_json") or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def span(row):
    return f"KP {schema.format_kp(row.get('start_kp'))} to {schema.format_kp(row.get('end_kp'))}"


def cell_text(value):
    if isinstance(value, list):
        return "\n".join(f"{source}: {text}" for source, text in value)
    return str(value or "")


def merge_notes(row, parents):
    """Carry distinct comments once. Conflicting named values retain their source ranges."""
    notes = list(dict.fromkeys(p["notes"] for p in parents if p.get("notes")))
    if len(notes) == 1:
        row["notes"] = notes[0]
    elif notes:
        # Split only the planner's bracketed entries. User punctuation and
        # line breaks are part of the note and must survive a merge.
        entries = dict.fromkeys(part for note in notes for part in _AUDIT.split(note) if part)
        row["notes"] = "; ".join(entries)
    columns = {}
    for parent in parents:
        for name, value in values(parent).items():
            if not value:
                continue
            entries = columns.setdefault(name, [])
            entries.extend(value if isinstance(value, list) else [(span(parent), value)])
    if columns:
        merged = {}
        for name, entries in columns.items():
            distinct = list(dict.fromkeys(tuple(entry) for entry in entries))
            texts = {text for _source, text in distinct}
            merged[name] = distinct[0][1] if len(texts) == 1 else distinct
        row["user_notes_json"] = json.dumps(merged, ensure_ascii=False)


# Only recognise the planner's bracketed entries when shortening table display.
_AUDIT = re.compile(
    r"(?:^|; )(\[(?=[^\[\]]*\bKP -?\d)[^\[\]]*"
    r"(?:moved KP | inserted| removed| merged| resolved as | dismissed| deleted| set for KP | split at )"
    r"[^\[\]]*\])"
)


def manual_text(text):
    remaining = _AUDIT.sub("", text)
    # If an author wrote after an automatic entry, its trailing separator
    # belongs to that entry, not to the authored text.
    if remaining.startswith("; ") and _AUDIT.match(text):
        remaining = remaining[2:]
    return remaining


def replace_manual(existing, authored):
    if authored == manual_text(existing) or authored == existing:
        return existing
    supplied = set(_AUDIT.findall(authored))
    retained = [entry for entry in _AUDIT.findall(existing) if entry not in supplied]
    return "; ".join(part for part in [authored, *retained] if part)


def note_summary(text):
    entries = _AUDIT.findall(text)
    if not entries:
        return text
    manual = manual_text(text)
    last = entries[-1][1:-1]
    return " · ".join(s for s in (manual, last, f"({len(entries)} adjustment notes)" if len(entries) > 1 else "") if s)


def note_detail(text):
    return _AUDIT.sub(lambda m: "\n" + m.group(1), text).strip()
