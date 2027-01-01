"""Reads the SRD 5.2.1 PDF into `uro_5e/data/*.json` (dev tool; run by hand, output committed).

    uv run python packages/uro-5e/tools/extract.py path/to/SRD_CC_v5.2.1.pdf

Text is kept word for word (CC BY 4.0, see the package's README). What the rules engine does with
it is worked out by `uro_5e.compile`, from this data, so the source and its reading stay apart.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

from srd_lines import SHA256, Joiner, Line, Piece, lines_of, read_pages

DATA = Path(__file__).resolve().parents[1] / "uro_5e" / "data"
ABILITIES = ("str", "dex", "con", "int", "wis", "cha")
SMALL = {"a", "an", "and", "at", "by", "for", "from", "in", "of", "on", "or", "the", "to", "with"}


def proper(name: str) -> str:
    """Small capitals come out of the PDF in mixed case; put a name back in title case."""
    words = re.split(r"(\s+|-|/|\()", re.sub(r"\s+", " ", name.strip()))
    out = []
    for i, w in enumerate(words):
        low = w.lower()
        if re.fullmatch(r"[IVX]+", w) and i:
            out.append(w)
        elif low in SMALL and i:
            out.append(low)
        else:
            out.append(low[:1].upper() + low[1:])
    return "".join(out)


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower().replace("’", "").replace("'", "")).strip("-")


class Srd:
    def __init__(self, pdf: Path) -> None:
        self.pdf = pdf
        self.pages: dict[int, list[Piece]] = read_pages(pdf)
        self.joiner = Joiner(self.pages)

    def lines(self, first: int, last: int) -> list[Line]:
        return [x for n in range(first, last + 1) for x in lines_of(n, self.pages[n])]

    def layout(self, first: int, last: int) -> list[str]:
        out = subprocess.run(
            ["pdftotext", "-layout", "-f", str(first), "-l", str(last), str(self.pdf), "-"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        return out.replace("\u00ad", "").splitlines()

    def paragraphs(self, lines: list[Line]) -> list[str]:
        """Body lines as paragraphs: a run-in name, an indent or a bullet starts one."""
        groups: list[list[str]] = []
        for line in lines:
            new = bool(line.lead) or line.raw.startswith("  ") or line.text.startswith("•")
            if new or not groups:
                groups.append([])
            groups[-1].append(line.text)
        return [self.joiner.join(g) for g in groups]


# ---------------------------------------------------------------- spells


def spells(srd: Srd) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    current: list[Line] = []
    entries: list[tuple[str, list[Line]]] = []
    for line in srd.lines(107, 175):
        if line.heading and line.size == 18:
            current = []
            entries.append((line.text, current))
        else:
            current.append(line)
    for raw_name, lines in entries:
        at = next((i for i, x in enumerate(lines) if x.lead.startswith("Casting Time")), None)
        if at is None:  # a stat block or a table inside the spell before it
            out[-1]["text"] += srd.paragraphs(lines)
            continue
        kind = srd.joiner.join([x.text for x in lines[:at]])
        m = re.match(r"(?:Level (\d) (\w+)|(\w+) Cantrip) \((.+)\)", kind)
        if not m:
            raise SystemExit(f"spell {raw_name!r}: {kind!r}")
        fields: dict[str, list[str]] = {}
        body_at = at
        key = ""
        for i, line in enumerate(lines[at:], at):
            label = re.match(r"(Casting Time|Range|Components?|Duration):", line.lead)
            if label:
                key = label[1].rstrip("s")
                fields[key] = [line.text.split(":", 1)[1]]
            elif key == "Duration" or line.pieces[0].size >= 15:
                body_at = i
                break
            else:
                fields[key].append(line.text)
        paras = srd.paragraphs(lines[body_at:])
        higher = [p for p in paras if re.match(r"Using a Higher-Level|Cantrip Upgrade", p)]
        if higher and not re.search(r"[.)]$", higher[0]):  # it goes on in the next column
            at = paras.index(higher[0])
            paras[at : at + 2] = [" ".join(paras[at : at + 2])]
            higher = [paras[at]]
        out.append(
            {
                "id": slug(raw_name),
                "name": proper(raw_name),
                "level": int(m[1] or 0),
                "school": m[2] or m[3],
                "classes": [c.strip() for c in m[4].split(",")],
                "casting_time": srd.joiner.join(fields["Casting Time"]),
                "range": srd.joiner.join(fields["Range"]),
                "components": srd.joiner.join(fields["Component"]),
                "duration": srd.joiner.join(fields["Duration"]),
                "text": [p for p in paras if p not in higher],
                "higher": higher[0].split(".", 1)[1].strip() if higher else "",
            }
        )
    return out


# ---------------------------------------------------------------- monsters

SECTIONS = {
    "traits": "traits",
    "actions": "actions",
    "bonus actions": "bonus_actions",
    "reactions": "reactions",
    "legendary actions": "legendary_actions",
}


def monsters(srd: Srd) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    lines = srd.lines(258, 364)
    starts = [
        i
        for i, x in enumerate(lines)
        if re.match(r"AC\b", x.lead) and re.search(r"AC\s*\d+", x.text)
    ]
    heads: list[int] = []
    for i in starts:
        j = i - 1
        while not lines[j].heading:
            j -= 1
        heads.append(j)
    for n, (head, ac) in enumerate(zip(heads, starts, strict=True)):
        end = heads[n + 1] if n + 1 < len(heads) else len(lines)
        block = lines[ac:end]
        # a family's own heading ("Bronze Dragons") sits between two blocks
        while block and block[-1].heading:
            block.pop()
        out.append(_monster(srd, lines[head].text, lines[head + 1 : ac], block))
    return out


def _monster(srd: Srd, name: str, kind: list[Line], block: list[Line]) -> dict[str, Any]:
    kind_text = srd.joiner.join([x.text for x in kind])
    m = re.match(r"(.+?) (?=[A-Z][a-z]+(?: \(|,|s,| of))(.+?)(?: \((.+?)\))?, (.+)$", kind_text)
    top: list[Line] = []
    sections: dict[str, list[Line]] = {}
    where = top
    for line in block:
        key = SECTIONS.get(line.text.lower()) if line.heading else None
        if key:
            where = sections.setdefault(key, [])
        elif not line.heading:
            where.append(line)
    text = " ".join(x.text for x in top)
    text = re.sub(r"\s+", " ", text).replace("−", "-").replace("–", "-")
    row: dict[str, Any] = {
        "id": slug(name),
        "name": proper(name),
        "kind": kind_text,
        "size": m[1] if m else kind_text.split()[0],
        "type": m[2] if m else "",
        "tags": m[3] if m and m[3] else "",
        "alignment": m[4] if m else "",
    }

    def grab(pattern: str) -> re.Match[str]:
        found = re.search(pattern, text)
        if not found:
            raise SystemExit(f"monster {name!r}: no {pattern!r} in {text!r}")
        return found

    row["ac"] = int(grab(r"\bAC (\d+)")[1])
    init = grab(r"Initiative ([+-]\d+) \((\d+)\)")
    row["initiative"] = int(init[1])
    hp = grab(r"\bHP (\d+)(?: \(([^)]+)\))?")
    row["hp"], row["hit_dice"] = int(hp[1]), (hp[2] or "").replace(" ", "")
    row["speed"] = grab(r"Speed (.+?) (?:MOD|M ?O ?D)")[1]
    row["abilities"], row["saves"] = {}, {}
    for a in ABILITIES:
        got = re.search(rf"{a}\s*(\d+)\s*([+-]\d+)\s*([+-]\d+)", text, re.I) or re.search(
            rf"{a}\s*(\d+)\s*([+-]\d)\s*(\d+)", text, re.I
        )
        if not got:
            raise SystemExit(f"monster {name!r}: no {a} in {text!r}")
        row["abilities"][a], row["saves"][a] = int(got[1]), int(got[3])
        if got[3][0] not in "+-":  # one stat block prints a save without its minus sign
            row["saves"][a] = int(got[2][0] + got[3])
    tail = srd.joiner.join([x.text for x in top])
    labels = ("Skills", "Vulnerabilities", "Resistances", "Immunities", "Gear", "Senses",
              "Languages", "CR")  # fmt: skip
    marks = [(tail.rfind(f" {x} "), x) for x in labels if f" {x} " in tail]
    marks.sort()
    for (at, label), nxt in zip(marks, [*[p for p, _ in marks[1:]], len(tail)], strict=True):
        row[label.lower()] = tail[at + len(label) + 2 : nxt].strip()
    cr = re.match(r"([\d/]+|None)(?: \((?:XP )?([\d,]+).*?; PB ([+]\d+))?", row.get("cr", ""))
    if not cr:
        raise SystemExit(f"monster {name!r}: CR {row.get('cr')!r}")
    row["cr_text"] = row["cr"]
    row["cr"] = cr[1]
    row["xp"] = int((cr[2] or "0").replace(",", ""))
    row["pb"] = int(cr[3] or 2)
    for key, lines in sections.items():
        row[key] = _features(srd, lines)
    return row


def _features(srd: Srd, lines: list[Line]) -> list[dict[str, str]]:
    """Named features: `{name, note, text}`; what stands before the first has no name."""
    out: list[dict[str, str]] = []
    groups: list[list[Line]] = []
    for line in lines:
        lead = line.pieces[0]
        named = lead.bold and lead.italic and lead.text.strip()
        if named or not groups:
            groups.append([])
        groups[-1].append(line)
    for g in groups:
        paras = srd.paragraphs(g)
        name = ""
        if g[0].pieces[0].bold and g[0].pieces[0].italic:
            full = " ".join(paras)
            # the name may wrap: read bold pieces across lines
            bold = srd.joiner.join(
                [
                    "".join(p.text for p in x.pieces if p.bold and p.italic)
                    for x in g[:3]
                    if x.pieces[0].bold and x.pieces[0].italic
                ]
            )
            name = bold.rstrip(". ")
            if not full.startswith(name):
                name = full.split(".", 1)[0]
            text = full[len(name) :].lstrip(". ")
        else:
            text = "\n".join(paras)
        note = re.search(r"\s*\((.+)\)$", name)
        out.append(
            {
                "name": name[: note.start()] if note else name,
                "note": note[1] if note else "",
                "text": text,
            }
        )
    return out


# ---------------------------------------------------------------- generic headed entries


def entries(
    srd: Srd, first: int, last: int, *, size: int = 18, tables: bool = False
) -> list[dict[str, Any]]:
    """Headings of `size` with their text; `under` is the nearest larger heading."""
    out: list[dict[str, Any]] = []
    under = ""
    body: list[Line] | None = None
    raw: list[tuple[str, str, list[Line]]] = []
    for line in srd.lines(first, last):
        if line.heading and line.size > size:
            under, body = line.text, None
        elif line.heading and line.size == size:
            if raw and body is not None and not body:  # a heading over two lines
                raw[-1] = (f"{raw[-1][0]} {line.text}", raw[-1][1], body)
                continue
            body = []
            raw.append((line.text, under, body))
        elif body is not None and (tables or not line.table):
            body.append(line)
    for name, group, lines in raw:
        out.append({"name": name, "under": group, "text": srd.paragraphs(lines)})
    return out


# ---------------------------------------------------------------- classes

CLASS_PAGES = {
    "Barbarian": (28, 30), "Bard": (31, 35), "Cleric": (36, 40), "Druid": (41, 46),
    "Fighter": (47, 49), "Monk": (49, 52), "Paladin": (53, 57), "Ranger": (57, 61),
    "Rogue": (61, 64), "Sorcerer": (64, 70), "Warlock": (70, 76), "Wizard": (77, 82),
}  # fmt: skip


def classes(srd: Srd) -> list[dict[str, Any]]:
    out = []
    for name, (first, last) in CLASS_PAGES.items():
        lines = srd.lines(first, last)
        a = next(i for i, x in enumerate(lines) if x.heading and x.text == name)
        later = [n for n in CLASS_PAGES if n != name]
        b = next(
            (i for i, x in enumerate(lines[a:], a) if x.heading and x.size >= 27
             and x.text in later),
            len(lines),
        )  # fmt: skip
        lines = lines[a:b]
        out.append(_class(srd, name, lines, srd.layout(first, last)))
    return out


def _class(srd: Srd, name: str, lines: list[Line], layout: list[str]) -> dict[str, Any]:
    traits: dict[str, str] = {}
    at = next(i for i, x in enumerate(lines) if x.text.startswith("Core "))
    label, parts = "", []  # type: ignore[var-annotated]
    for line in lines[at + 1 :]:
        if line.heading or not line.table or line.text == f"{name} Features":
            break
        bold = " ".join(p.text.strip() for p in line.pieces if p.bold).strip()
        rest = "".join(p.text for p in line.pieces if not p.bold).strip()
        if bold and bold != "Proficiencies":
            label, parts = bold, []
            traits[label] = ""
        if rest:
            parts.append(rest)
            traits[label] = srd.joiner.join(parts)
    features: list[dict[str, Any]] = []
    subclass, waiting = "", False
    body: list[Line] | None = None
    keep: list[tuple[dict[str, Any], list[Line]]] = []
    for line in lines:
        if line.heading:
            sub = re.match(rf"{name} Subclass: ?(.*)", line.text)
            if sub:
                subclass, waiting, body = sub[1], True, None
                continue
            m = re.match(r"Level (\d+): (.+)", line.text)
            if m:
                waiting = False
                feature = {"level": int(m[1]), "name": proper(m[2]), "subclass": subclass}
                body = []
                keep.append((feature, body))
            elif line.size >= 18:
                if waiting:
                    subclass, waiting = f"{subclass} {line.text}".strip(), False
                    continue
                body = None
                if re.search(r"Options$|Spell List", line.text):
                    subclass = ""
        elif body is not None and not line.table:
            body.append(line)
    for feature, got in keep:
        features.append({**feature, "text": srd.paragraphs(got)})
    return {
        "id": slug(name),
        "name": name,
        "traits": traits,
        "table": _class_table(name, layout),
        "features": features,
    }


def _class_table(name: str, layout: list[str]) -> list[dict[str, Any]]:
    """The class's features table: level, features and its number columns as printed."""
    at = next(i for i, x in enumerate(layout) if x.strip() == f"{name} Features")
    rows: list[dict[str, Any]] = []
    for text in layout[at + 1 :]:
        m = re.match(r"\s+(\d+)\s+\+(\d)\s+(.+)$", text)
        if m and int(m[1]) == len(rows) + 1:
            cells = re.split(r"\s{2,}", m[3].strip())
            first, rest = cells[0], " ".join(cells[1:]).split()
            rows.append({"level": int(m[1]), "pb": int(m[2]), "features": first, "columns": rest})
            if len(rows) == 20:
                break
        elif rows and text.strip() and len(re.split(r"\s{2,}", text.strip())) == 1:
            rows[-1]["features"] += " " + text.strip()
    if len(rows) != 20:
        raise SystemExit(f"{name}: {len(rows)} rows in its table")
    return rows


# ---------------------------------------------------------------- equipment


def weapons(srd: Srd) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    group = ""
    for text in srd.layout(91, 91):
        head = re.match(r"\s+(Simple|Martial) (Melee|Ranged) Weapons", text)
        if head:
            group = f"{head[1]} {head[2]}"
            continue
        m = re.match(
            r"\s+(\S.*?)\s+(\d+(?:d\d+)?) (Bludgeoning|Piercing|Slashing)\s+(.+?)\s{2,}(\w+)\s+"
            r"([\d/]+ lb\.|—)\s+(.+)$",
            text,
        )
        if m:
            out.append(
                {
                    "id": slug(m[1]), "name": m[1], "group": group, "damage": m[2],
                    "type": m[3], "properties": m[4].strip(), "mastery": m[5],
                    "weight": m[6], "cost": m[7].strip(),
                }
            )  # fmt: skip
        elif text.strip() == "Two-Handed":
            out[-1]["properties"] += " Two-Handed"
    return out


def armor(srd: Srd) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    group = ""
    for text in srd.layout(92, 92):
        head = re.match(r"\s+(Light|Medium|Heavy) Armor \(|\s+(Shield) \(", text)
        if head:
            group = head[1] or head[2]
            continue
        m = re.match(
            r"\s+(\S.*?)\s{2,}(\+?\d+)( \+ Dex modifier)?(?: \(max (\d)\))?\s+(?:—|Str (\d+))\s+"
            r"(—|Disadvantage)\s+(\d+) lb\.\s+([\d,]+) GP",
            text,
        )
        if m:
            out.append(
                {
                    "id": slug(m[1]), "name": m[1], "group": group, "ac": int(m[2]),
                    "dex": bool(m[3]), "dex_max": int(m[4]) if m[4] else None,
                    "strength": int(m[5] or 0), "stealth": m[6] == "Disadvantage",
                    "weight": int(m[7]), "cost": f"{m[8]} GP",
                }
            )  # fmt: skip
    return out


def gear(srd: Srd) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    cell = r"(\S.*?)\s{2,}(—|Varies|[\d½/]+ lb\.(?: \(full\))?)\s+(Varies|[\d,]+ [CSGP]P)"
    for text in srd.layout(95, 95):
        for m in re.finditer(cell, text):
            name = re.split(r"\s{2,}", m[1].strip())[-1]  # the table's heading may run into it
            out.append({"id": slug(name), "name": name, "weight": m[2], "cost": m[3]})
    return out


def magic_items(srd: Srd) -> list[dict[str, Any]]:
    out = []
    for e in entries(srd, 209, 253, tables=True):
        first = e["text"][0] if e["text"] else ""
        m = re.match(
            r"(Armor|Potion|Ring|Rod|Scroll|Staff|Wand|Weapon|Wondrous Item)\b(?: \(([^)]*)\))?, "
            r"(.*)$",
            first,
        )
        if not m:
            if out:
                out[-1]["text"] += [e["name"], *e["text"]]
            continue
        rarity = re.match(
            r"((?:Common|Uncommon|Rare|Very Rare|Legendary|Artifact|Rarity Varies)"
            r"(?:(?:,? or |, )(?:Common|Uncommon|Rare|Very Rare|Legendary|Artifact))*"
            r"(?: \([^)]*\))?(?:(?:,? or |, )(?:Common|Uncommon|Rare|Very Rare|Legendary)"
            r" \([^)]*\))*)\s*(\(Requires Attunement[^)]*\))?\s*(.*)$",
            m[3],
        )
        out.append(
            {
                "id": slug(e["name"]), "name": proper(e["name"]), "category": m[1],
                "detail": m[2] or "", "rarity": rarity[1] if rarity else m[3],
                "attunement": bool(rarity and rarity[2]) or "Requires Attunement" in first,
                "text": [*([rarity[3]] if rarity and rarity[3] else []), *e["text"][1:]],
            }
        )  # fmt: skip
    # the second column of the Apparatus's levers stands on the page after the armour
    by = {r["id"]: r["text"] for r in out}
    for line in [t for t in by["armor-of-resistance"] if t.startswith("Down Speed to 0")]:
        by["armor-of-resistance"].remove(line)
        by["apparatus-of-the-crab"].append(line)
    return out


# ---------------------------------------------------------------- prices, travel, crafting

Cells = list[str]


def grid(
    srd: Srd, page: int, title: str, starts: tuple[int, ...], *, skip: int = 1, right: int = 455
) -> list[tuple[int, Cells]]:
    """A table's rows under its title, each with where its first cell stands. `starts` is where
    its columns begin, `right` where it ends; `skip` its heading rows. A row with nothing in the
    first column goes on with the one before it."""
    face = [p for p in srd.pages[page] if "GillSans" in p.family and p.text.strip()]
    top = 40
    if title:
        top = next(p.top for p in face if p.size == 16 and p.text.strip() == title)
    rows: list[list[Piece]] = []
    inside = [
        p
        for p in face
        if (p.size == 14 or p.text == "†") and starts[0] <= p.left < right and p.top > top
    ]
    for p in sorted(inside, key=lambda p: (p.top, p.left)):
        if rows and abs(p.top - rows[-1][0].top) <= 5:
            rows[-1].append(p)
        elif p.top - (rows[-1][0].top if rows else top) > 30:
            break  # what comes after the table
        else:
            rows.append([p])
    out: list[tuple[int, Cells]] = []
    for row in rows[skip:]:
        cells = ["" for _ in starts]
        for p in sorted(row, key=lambda p: p.left):
            at = max(i for i, x in enumerate(starts) if p.left >= x)
            cells[at] += p.text
        if cells[0].strip() or not out:
            out.append((min(p.left for p in row), [c.strip() for c in cells]))
        else:
            out[-1] = (
                out[-1][0],
                [srd.joiner.join([a, b]) for a, b in zip(out[-1][1], cells, strict=True)],
            )
    return out


def priced(
    kind: str, rows: list[tuple[int, Cells]], *keys: str, group: str = ""
) -> list[dict[str, Any]]:
    """Table rows as things with a cost, which is the last column. One with no cost names the
    indented ones after it: a Saddle that is Exotic."""
    out: list[dict[str, Any]] = []
    edge = rows[0][0] - 8 if group else 0  # `group` when a table begins in the middle of one
    for left, (name, *rest) in rows:
        if not rest[-1]:
            group, edge = name, left
            continue
        if group and left < edge + 8:
            group = ""
        full = f"{group}, {name}" if group else name
        row = {"id": slug(full), "name": full, "kind": kind, "cost": rest[-1]}
        out.append({**row, **dict(zip(keys, rest[:-1], strict=True))})
    return out


def _tools(srd: Srd) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    body: list[Line] | None = None
    found: list[tuple[str, str, list[Line]]] = []
    for line in srd.lines(93, 94):
        if line.heading:
            m = re.match(r"(.+) \((.+)\)$", line.text) if line.size == 18 else None
            body = [] if m else None
            if m and body is not None:
                found.append((m[1], m[2], body))
        elif body is not None and line.table:
            body.append(line)
    for name, cost, lines in found:
        if not lines:
            continue  # the gear after the tools, whose text is set in the book's own face
        groups: list[list[str]] = []
        for line in lines:
            if line.lead.startswith(("Ability", "Utilize", "Craft", "Variants")) or not groups:
                groups.append([])
            groups[-1].append(line.text)
        first, *text = [srd.joiner.join(g) for g in groups]
        m = re.match(r"Ability: *(\w+) *Weight: *(.+)$", first)
        if not m:
            raise SystemExit(f"tool {name!r}: {first!r}")
        row = {"id": slug(name), "name": name, "kind": "Tools", "cost": cost}
        out.append({**row, "weight": m[2], "ability": m[1], "text": text})
        for v in [t for t in text if t.startswith("Variants:")]:
            for what, detail in re.findall(r"([\w -]+?) \(([^)]+)\)", v.split(":", 1)[1]):
                price, _, weight = detail.partition(", ")
                what = what.strip().capitalize()
                row = {"id": slug(what), "name": what, "kind": name, "cost": price}
                out.append({**row, **({"weight": weight} if weight else {})})
    return out


def prices(srd: Srd) -> list[dict[str, Any]]:
    """What the book puts a price on beside weapons, armour and adventuring gear."""
    out = _tools(srd)
    ammunition = []
    for left, cells in grid(srd, 96, "Ammunition", (95, 200, 265, 335)):
        m = re.match(r"(.+ lb\.) ?(.+)$", cells.pop())  # two cells the PDF runs together
        if not m:
            raise SystemExit(f"ammunition: {cells}")
        ammunition.append((left, [*cells, m[1], m[2]]))
    out += priced("Ammunition", ammunition, "amount", "storage", "weight")
    for page, title, kind, starts, right in (
        (96, "Arcane Focuses", "Arcane Focus", (95, 330, 390), 455),
        (97, "Druidic Focuses", "Druidic Focus", (95, 350, 399), 455),
        (97, "Holy Symbols", "Holy Symbol", (470, 725, 770), 900),
    ):
        rows = []
        for left, (name, weight, cost) in grid(srd, page, title, starts, right=right):
            m = re.match(r"(.+ lb\.) (.+)$", weight)
            rows.append((left, [name, m[1], m[2]] if m and not cost else [name, weight, cost]))
        out += priced(kind, rows, "weight")
    mounts = grid(srd, 100, "Mounts and Other Animals", (470, 600, 750), right=900)
    out += priced("Mounts and Other Animals", mounts, "carries")
    tack = grid(srd, 100, "Tack, Harness, and Drawn Vehicles", (470, 670, 755), right=900)
    out += priced("Tack, Harness, and Drawn Vehicles", tack, "weight")
    ships = (95, 190, 260, 320, 400, 500, 550, 600, 735)
    out += priced(
        "Airborne and Waterborne Vehicles",
        grid(srd, 101, "Airborne and Waterborne Vehicles", ships, right=900),
        "speed", "crew", "passengers", "cargo_tons", "ac", "hp", "damage_threshold",
    )  # fmt: skip
    for line in srd.lines(101, 101):
        if line.heading and (m := re.match(r"(\w+) \((Free|.+ per Day)\)$", line.text)):
            name = f"Lifestyle, {m[1]}"
            out.append({"id": slug(name), "name": name, "kind": "Lifestyle Expenses", "cost": m[2]})
    title = "Food, Drink, and Lodging"
    out += priced(title, grid(srd, 101, title, (470, 595), right=648))
    # it goes on in the table's second half, and then over the page, in the middle of a group
    beside = grid(srd, 101, title, (470, 595, 650, 765), right=900)
    stay = [(662, c[2:]) for _, c in beside[:3]]
    out += priced(title, stay, group="Inn Stay per Day")
    out += priced(title, [(650 if c[2] == "Meal" else 662, c[2:]) for _, c in beside[3:]])
    out += priced(title, grid(srd, 102, "", (95, 220), right=270), group="Meal")
    wine = [(286 if c[3] else 274, c[2:]) for _, c in grid(srd, 102, "", (95, 220, 270, 390))]
    out += priced(title, wine)
    out += priced("Hirelings", grid(srd, 102, "Hirelings", (95, 300)))
    spells_cast = []
    for left, (level, *rest) in grid(srd, 102, "Spellcasting Services", (95, 195, 355)):
        name = level if level == "Cantrip" else f"Level {level}"
        spells_cast.append((left, [f"Spellcasting, {name}", *rest]))
    out += priced("Spellcasting Services", spells_cast, "where")
    values = grid(srd, 206, "Magic Item Rarities and Values", (95, 190, 270, 350))
    for half in (0, 2):
        for _, cells in values:
            name = f"Magic Item, {cells[half]}"
            cost = cells[half + 1]
            out.append({"id": slug(name), "name": name, "kind": "Magic Items", "cost": cost})
    return out


# where each run of rules starts and what comes after it
RULES = (
    (12, 12, "Travel", ""),
    (15, 16, "Mounted Combat", "Damage and Healing"),
    (89, 89, "Coins", "Weapons"),
    (100, 101, "Mounts and Vehicles", "Lifestyle Expenses"),
    (101, 102, "Lifestyle Expenses", "Magic Items"),
    (103, 103, "Crafting Nonmagical Items", ""),
    (192, 192, "Travel Pace", "Creating a Background"),
    (205, 206, "Magic Item Rarity", "Activating a Magic Item"),
    (206, 207, "Crafting Magic Items", "Sentient Magic Items"),
)


def rules(srd: Srd) -> list[dict[str, Any]]:
    """Travel, mounts, trade, hiring and crafting: each heading's text, with its tables. One under
    a larger heading has that in its id, since "Tools" and "Vehicles" are there twice."""
    raw: list[tuple[str, str, list[Line]]] = []
    for first, last, start, end in RULES:
        over: list[tuple[int, str]] = []
        on = False
        for line in srd.lines(first, last):
            if line.heading:
                on = (on or line.text == start) and line.text != end
                if on:
                    over = [x for x in over if x[0] > line.size]
                    raw.append((line.text, over[-1][1] if over else "", []))
                    over.append((line.size, line.text))
                elif raw and line.text == end:
                    break
            elif on and not line.table:
                raw[-1][2].append(line)
    out = [
        {
            "id": slug(f"{under} {name}"), "name": name, "under": under,
            "text": srd.paragraphs(lines),
        }
        for name, under, lines in raw
    ]  # fmt: skip
    by = {r["id"]: r for r in out}
    # a paragraph back at the margin after a block of formulas
    special = by["travel-pace-special-movement"]
    cut = "(round down) If the characters"
    special["text"] = [
        part
        for t in special["text"]
        for part in t.replace(cut, cut.replace(") ", ")\n")).split("\n")
    ]
    # a sidebar, whose heading is in small capitals
    sold = [x.text for x in srd.lines(89, 89) if x.table and x.left == 108 and x.size == 14]
    out.append(
        {
            "id": "selling-equipment", "name": "Selling Equipment", "under": "Coins",
            "text": [srd.joiner.join(sold)],
        }
    )  # fmt: skip

    def put(id_: str, title: str, columns: Cells, rows: list[tuple[int, Cells]]) -> None:
        by[id_]["table"] = {"name": title, "columns": columns, "rows": [c for _, c in rows]}

    put("travel-travel-pace", "Travel Pace", ["Pace", "Minute", "Hour", "Day"],
        grid(srd, 12, "Travel Pace", (470, 550, 640, 720), skip=2, right=900))  # fmt: skip
    put("coins", "Coin Values", ["Coin", "Value in GP"], grid(srd, 89, "Coin Values", (95, 270)))
    put("travel-pace", "Travel Terrain",
        ["Terrain", "Maximum Pace", "Encounter Distance", "Foraging DC", "Navigation DC",
         "Search DC"],
        grid(srd, 192, "Travel Terrain", (95, 200, 340, 500, 600, 715), right=900))  # fmt: skip
    put("scribing-spell-scrolls-time-and-cost", "Spell Scroll Costs",
        ["Spell Level", "Time", "Cost"],
        grid(srd, 103, "Spell Scroll Costs", (470, 570, 670), right=900))  # fmt: skip
    put("crafting-magic-items-tools", "Magic Item Tools", ["Item Category", "Required Tool"],
        grid(srd, 207, "Magic Item Tools", (95, 210)))  # fmt: skip
    put("crafting-magic-items-time-and-cost", "Magic Item Crafting Time and Cost",
        ["Item Rarity", "Time*", "Cost*"],
        grid(srd, 207, "Magic Item Crafting Time and Cost", (470, 570, 670),
             right=900))  # fmt: skip
    # the small print under three tables
    for page, id_ in (
        (192, "travel-pace"),
        (206, "magic-item-rarity-magic-item-values-by-rarity"),
        (207, "crafting-magic-items-time-and-cost"),
    ):
        small = [x.text for x in srd.lines(page, page) if x.table and x.size == 12]
        notes: list[list[str]] = []
        for text in small:
            if text[0] in "*†" or not notes or notes[-1][-1].endswith("."):
                notes.append([])
            notes[-1].append(text)
        by[id_]["text"] += [srd.joiner.join(n) for n in notes]
    return out


def budget(srd: Srd) -> list[dict[str, Any]]:
    """XP Budget per Character: what a low, moderate and high fight is worth at each level."""
    face = [x for x in srd.pages[202] if "GillSans" in x.family and x.text.strip()]
    title = next(x for x in face if x.text.strip().startswith("XP Budget per"))
    lines: dict[int, list[Piece]] = {}
    for x in face:
        if x.top > title.top and abs(x.left - title.left) < 360:
            at = next((t for t in lines if abs(t - x.top) <= 5), x.top)
            lines.setdefault(at, []).append(x)
    out = []
    for at in sorted(lines):
        words = " ".join(x.text for x in sorted(lines[at], key=lambda x: x.left)).split()
        if len(words) == 4 and all(re.fullmatch(r"[\d,]+", w) for w in words):
            level, low, moderate, high = (int(w.replace(",", "")) for w in words)
            out.append({"id": str(level), "low": low, "moderate": moderate, "high": high})
    if [r["id"] for r in out] != [str(n) for n in range(1, 21)]:
        raise SystemExit(f"XP Budget per Character: levels {[r['id'] for r in out]}")
    return out


def main() -> None:
    pdf = Path(sys.argv[1])
    digest = hashlib.sha256(pdf.read_bytes()).hexdigest()
    if digest != SHA256:
        raise SystemExit(f"not the SRD 5.2.1 this was written for: sha256 {digest}")
    srd = Srd(pdf)
    DATA.mkdir(exist_ok=True)
    made = {
        "spells": spells(srd),
        "monsters": monsters(srd),
        "classes": classes(srd),
        "weapons": weapons(srd),
        "armor": armor(srd),
        "gear": gear(srd),
        "magic_items": magic_items(srd),
        "origins": entries(srd, 83, 86, tables=True),
        "feats": entries(srd, 87, 88),
        "glossary": entries(srd, 176, 191),
        "equipment_text": entries(srd, 89, 103),
        "toolbox": entries(srd, 192, 203),
        "prices": prices(srd),
        "rules": rules(srd),
        "budget": budget(srd),
    }
    for name, rows in made.items():
        text = json.dumps(rows, ensure_ascii=False, indent=1)
        (DATA / f"{name}.json").write_text(text + "\n", encoding="utf-8")
        print(f"{name}: {len(rows)}")


if __name__ == "__main__":
    main()
