"""Small, forgiving markdown helpers shared by the WMV parsers (headings, tables, cleanup)."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

_ROW_SPLIT = re.compile(r"(?<!\\)\|")
_SEPARATOR = re.compile(r"^\s*\|?[\s:|-]+\|?\s*$")
_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_TAG = re.compile(r"<[^>]+>")


def clean(text: str) -> str:
    """Strip markdown emphasis, links, code ticks and HTML tags; collapse whitespace."""
    text = _LINK.sub(r"\1", text or "")
    text = _TAG.sub("", text)
    text = text.replace("**", "").replace("`", "").replace("\\|", "|")
    text = re.sub(r"(?<!\w)\*(?!\s)|(?<!\s)\*(?!\w)", "", text)
    return re.sub(r"\s+", " ", text).strip()


def slug(text: str) -> str:
    """GitHub-style heading anchor."""
    text = clean(text).lower()
    text = re.sub(r"[^\w\s-]", "", text)
    return re.sub(r"\s", "-", text.strip())


def split_row(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|") and not s.endswith("\\|"):
        s = s[:-1]
    return [c.strip() for c in _ROW_SPLIT.split(s)]


@dataclass
class Table:
    heading: str
    header: list[str]
    rows: list[tuple[int, list[str]]] = field(default_factory=list)  # (1-based line no, cells)
    line: int = 0

    def col(self, *names: str) -> int | None:
        lowered = [clean(h).lower() for h in self.header]
        for name in names:
            for i, h in enumerate(lowered):
                if h == name.lower() or h.startswith(name.lower()):
                    return i
        return None


def iter_tables(text: str) -> list[Table]:
    lines = text.splitlines()
    tables: list[Table] = []
    heading = ""
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("#"):
            heading = line.lstrip("#").strip()
        if (line.strip().startswith("|") and i + 1 < len(lines)
                and _SEPARATOR.match(lines[i + 1]) and "-" in lines[i + 1]):
            table = Table(heading=heading, header=split_row(line), line=i + 1)
            j = i + 2
            while j < len(lines) and lines[j].strip().startswith("|"):
                table.rows.append((j + 1, split_row(lines[j])))
                j += 1
            tables.append(table)
            i = j
            continue
        i += 1
    return tables


def find_table(text: str, heading_contains: str) -> Table | None:
    for table in iter_tables(text):
        if heading_contains.lower() in table.heading.lower():
            return table
    return None


@dataclass
class Section:
    heading: str
    body: str
    line: int
    match: re.Match | None = None


def sections(text: str, pattern: str, level: int) -> list[Section]:
    """Split on headings matching `pattern` (anchored regex for the full heading line).

    A section ends at the next heading of level <= `level`.
    """
    heading_re = re.compile(pattern)
    stop_re = re.compile(r"^#{1,%d}\s" % level)
    lines = text.splitlines()
    out: list[Section] = []
    i = 0
    while i < len(lines):
        m = heading_re.match(lines[i])
        if not m:
            i += 1
            continue
        j = i + 1
        while j < len(lines) and not stop_re.match(lines[j]):
            j += 1
        out.append(Section(heading=lines[i].lstrip("#").strip(), body="\n".join(lines[i + 1:j]),
                           line=i + 1, match=m))
        i = j
    return out


def region(text: str, start_heading: str, level: int) -> str:
    """Text under the first heading containing `start_heading`, until the next heading of level <= level."""
    lines = text.splitlines()
    stop_re = re.compile(r"^#{1,%d}\s" % level)
    for i, line in enumerate(lines):
        if line.startswith("#") and start_heading.lower() in line.lower():
            j = i + 1
            while j < len(lines) and not stop_re.match(lines[j]):
                j += 1
            return "\n".join(lines[i + 1:j])
    return ""


def first_paragraph(body: str) -> str:
    paras: list[str] = []
    for line in body.splitlines():
        stripped = line.strip()
        if not stripped:
            if paras:
                break
            continue
        if stripped.startswith(("-", "|", "#", "*", ">")) and not stripped.startswith("**"):
            if paras:
                break
            continue
        paras.append(stripped)
    return clean(" ".join(paras))


def bullet_fields(body: str) -> dict[str, str]:
    """`- **Key:** value` / `- **Key**: value` bullets → {key_lower: value}."""
    out: dict[str, str] = {}
    for m in re.finditer(r"^\s*[-*]\s+\*\*([^*]+?):?\*\*:?\s*(.+)$", body, re.M):
        out[m.group(1).strip().rstrip(":").lower()] = m.group(2).strip()
    return out


def quoted(text: str) -> list[str]:
    """Double-quoted phrases (straight or curly)."""
    return [q.strip() for q in re.findall(r"[\"“]([^\"“”]{3,}?)[\"”]", text)]
