"""Per-section writing requirements (word count, topics to cover, visuals...).

They are stored as JSON next to the section, never inside its text. Older books
had them written into the text; split_legacy_text() separates the two.
"""
import json
import re
from typing import Any, Dict, List, Optional, Tuple

PLACEHOLDER = "[Write section content here...]"

MAX_ITEMS = 40
MAX_ITEM_CHARS = 500
MAX_NOTES_CHARS = 5000
MAX_WORD_BUDGET = 20000

_LIST_FIELDS = ("must_cover", "must_not_cover", "keywords", "learning_outcomes", "prerequisites")


def _text(value: Any, limit: int = MAX_ITEM_CHARS) -> str:
    if value is None or isinstance(value, (bool, dict, list)):
        return ""
    value = str(value).strip()
    return "" if value.lower() in ("none", "null", "n/a", "not specified") else value[:limit]


def _list(value: Any) -> List[str]:
    if not isinstance(value, list):
        value = [value]
    return [t for t in (_text(v) for v in value) if t][:MAX_ITEMS]


def _count(value: Any) -> int:
    """'900', 900, '900 words', True -> int; anything else -> 0."""
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, str):
        m = re.search(r"\d[\d,]*", value)
        if m:
            return int(m.group(0).replace(",", "")[:9])
        return int(value.strip().lower() in ("yes", "true"))
    try:
        return max(0, int(value))
    except (TypeError, ValueError, OverflowError):
        return 0


def normalize(data: Any) -> Dict[str, Any]:
    """One predictable shape, whatever the AI, an uploaded file or the form sent."""
    data = data if isinstance(data, dict) else {}
    result: Dict[str, Any] = {
        "word_budget": min(_count(data.get("word_budget")), MAX_WORD_BUDGET),
        "difficulty": _text(data.get("difficulty"), 30).lower(),
        "exam_weight": _text(data.get("exam_weight"), 30).lower(),
        "notes": _text(data.get("notes"), MAX_NOTES_CHARS),
    }
    for field in _LIST_FIELDS:
        result[field] = _list(data.get(field))
    for field in ("diagram", "table"):
        value = data.get(field)
        detail = value if isinstance(value, dict) else {"required": value}
        result[field] = {
            "required": _count(detail.get("required")) > 0,
            "type": _text(detail.get("type"), 50),
            "title": _text(detail.get("title")),
        }
    value = data.get("examples")
    detail = value if isinstance(value, dict) else {"required": value}
    result["examples"] = {
        "required": min(_count(detail.get("required")), 20),
        "type": _text(detail.get("type"), 100),
        "suggestions": _list(detail.get("suggestions")),
    }
    return result


def is_empty(req: Dict[str, Any]) -> bool:
    return not (
        req["word_budget"] or req["notes"] or any(req[f] for f in _LIST_FIELDS)
        or req["diagram"]["required"] or req["table"]["required"] or req["examples"]["required"]
    )


def name_sections(req: Dict[str, Any], titles: Dict[str, str]) -> Dict[str, Any]:
    """Replaces section ids like "M1C1S2" with the titles authors see."""
    def name(value: str) -> str:
        return re.sub(r"(?:\bSection )?\b(M\d+C\d+S\d+)\b", lambda m: titles.get(m.group(1), m.group(0)), value)
    result = dict(req, notes=name(req["notes"]))
    for field in _LIST_FIELDS:
        result[field] = [name(v) for v in req[field]]
    return result


def loads(stored: Optional[str]) -> Optional[Dict[str, Any]]:
    if not stored:
        return None
    try:
        return normalize(json.loads(stored))
    except ValueError:
        return None


def dumps(req: Dict[str, Any]) -> str:
    return json.dumps(req, ensure_ascii=False)


# --- Older books: requirements written into the section text -----------------

_LIST_HEADINGS = {
    "section metadata": "metadata",
    "learning outcomes": "learning_outcomes",
    "must cover checklist": "must_cover",
    "do not cover (prevents content bleed)": "must_not_cover",
}
_METADATA_KEYS = {
    "difficulty": "difficulty", "exam weight": "exam_weight",
    "word budget": "word_budget", "prerequisites": "prerequisites",
}
_FIELD_RE = re.compile(r"^\s*\*\*(?P<name>[^*]+?):\s*\*\*\s*(?P<value>.*)$")
_BULLET_RE = re.compile(r"^\s*[-*+]\s+(?:\\?\[[ xX]?\\?\]\s*)?(?P<item>.*)$")
_VISUAL_RE = re.compile(r"^required (diagram|table|examples?)(?:\s*\((.*)\))?$")


def _unescape(value: str) -> str:
    return re.sub(r"\\([\\`*_{}\[\]()#+\-.!>~|])", r"\1", value).strip()


def split_legacy_text(markdown: str) -> Optional[Tuple[Dict[str, Any], str]]:
    """Returns (requirements, text without them), or None if there are none.

    Only lines that match the old template are taken out, so an author's own
    words stay. The one exception to watch for is an author's list starting
    directly under a template list, which looks like part of it.
    """
    lines = markdown.replace("\r\n", "\n").split("\n")
    data: Dict[str, Any] = {}
    start = None
    end = 0
    current = None
    for i, line in enumerate(lines):
        field = _FIELD_RE.match(line)
        name = _unescape(field.group("name")).lower() if field else ""
        value = _unescape(field.group("value")) if field else ""
        visual = _VISUAL_RE.match(name)
        bullet = _BULLET_RE.match(line)
        if start is None and name not in ("section metadata", "learning outcomes"):
            continue
        if name in _LIST_HEADINGS:
            current = _LIST_HEADINGS[name]
            if current != "metadata":
                data[current] = _list(value)
        elif name == "keywords":
            current, data["keywords"] = None, [k.strip() for k in value.split(",")]
        elif name == "content guidance":
            current, data["notes"] = None, value
        elif visual:
            current, kind, detail = None, visual.group(1), visual.group(2) or ""
            given = "" if value.lower() == "yes" else value
            if kind.startswith("example"):
                data["examples"] = {
                    "required": int(detail) if detail.isdigit() else 1,
                    "type": "" if detail.isdigit() else detail,
                    "suggestions": [s.strip() for s in given.split(",")],
                }
            else:
                data[kind] = {"required": True, "type": detail, "title": given}
        elif not line.strip():
            continue
        elif bullet and current:
            item = _unescape(bullet.group("item"))
            if current == "metadata":
                label, _, val = item.partition(":")
                key = _METADATA_KEYS.get(label.strip().lower())
                if not key:
                    break
                data[key] = [p.strip() for p in val.split(",")] if key == "prerequisites" else val.strip()
            else:
                data[current].append(item)
        elif current and line.strip().lower() == "none":
            pass
        else:
            break
        start = i if start is None else start
        end = i + 1
    if start is None or "must_cover" not in data:
        return None
    before = "\n".join(lines[:start]).rstrip()
    after = "\n".join(lines[end:]).strip("\n")
    return normalize(data), (before + "\n\n" + after if before else after)


def is_generic(req: Dict[str, Any]) -> bool:
    """The same filler every book without a syllabus used to get."""
    return req["must_cover"] == ["Definitions", "Key principles"] and req["keywords"] == ["Introduction"]
