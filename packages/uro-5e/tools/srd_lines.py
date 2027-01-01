"""The SRD PDF as styled lines in reading order (dev tool; needs poppler's `pdftohtml`).

The PDF's fonts say what a line is (a chapter, an entry, a run-in name), which its plain text
doesn't. Everything the extractor reads comes through here.
"""

from __future__ import annotations

import html
import re
import subprocess
import tempfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

SHA256 = "8974902d109d6e63672d7c490bde9ccf052410503d9cfa768237154fbc5e3d87"

_FONT = re.compile(r'<fontspec\s+id="(\d+)" size="(-?\d+)" family="([^"]*)" color="([^"]*)"')
_TEXT = re.compile(
    r'<text top="(-?\d+)" left="(-?\d+)" width="(-?\d+)" height="(-?\d+)" font="(\d+)">(.*?)</text>'
)
_TAG = re.compile(r"</?[a-z][^>]*>")


@dataclass
class Piece:
    top: int
    left: int
    width: int
    text: str
    bold: bool
    italic: bool
    size: int
    color: str
    family: str = ""


@dataclass
class Line:
    page: int
    column: int
    top: int
    left: int
    pieces: list[Piece] = field(default_factory=list)

    @property
    def text(self) -> str:
        return "".join(p.text for p in self.pieces).strip()

    @property
    def raw(self) -> str:
        return "".join(p.text for p in self.pieces)

    @property
    def table(self) -> bool:
        """A line in the face tables and sidebars are set in."""
        return not self.heading and all(
            "GillSans" in p.family for p in self.pieces if p.text.strip()
        )

    @property
    def size(self) -> int:
        return max((p.size for p in self.pieces if p.text.strip()), default=0)

    @property
    def heading(self) -> bool:
        """A line of nothing but a coloured heading face."""
        return all(p.color == "#88191f" for p in self.pieces if p.text.strip())

    @property
    def lead(self) -> str:
        """The bold run a line opens with (`Casting Time:`, `Multiattack.`), or ''."""
        out = ""
        for p in self.pieces:
            if not p.bold and p.text.strip():
                break
            out += p.text
        return out.strip()

    @property
    def italic(self) -> bool:
        return all(p.italic for p in self.pieces if p.text.strip())


def _pieces(raw: str) -> list[tuple[str, bool, bool]]:
    out: list[tuple[str, bool, bool]] = []
    bold = italic = False
    for part in re.split(r"(</?[bi]>)", raw):
        if part in ("<b>", "</b>"):
            bold = part == "<b>"
        elif part in ("<i>", "</i>"):
            italic = part == "<i>"
        elif part:
            out.append((html.unescape(_TAG.sub("", part)), bold, italic))
    return out


def read_pages(pdf: Path) -> dict[int, list[Piece]]:
    """Every page's pieces, footers left out."""
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "x.xml"
        subprocess.run(
            ["pdftohtml", "-xml", "-i", "-hidden", str(pdf), str(out)],
            check=True,
            capture_output=True,
        )
        xml = out.read_text(encoding="utf-8")
    fonts = {m[1]: (int(m[2]), m[3], m[4]) for m in _FONT.finditer(xml)}
    pages: dict[int, list[Piece]] = {}
    for chunk in xml.split('<page number="')[1:]:
        number = int(chunk.split('"', 1)[0])
        page = pages.setdefault(number, [])
        for top, left, width, _h, font, raw in _TEXT.findall(chunk):
            if int(top) > 1100:
                continue
            size, family, color = fonts[font]
            for text, bold, italic in _pieces(raw):
                page.append(
                    Piece(int(top), int(left), int(width), text, bold, italic, size, color, family)
                )
    return pages


def lines_of(page: int, pieces: list[Piece], split: int = 455) -> list[Line]:
    """A page's lines, left column then right."""
    lines: list[Line] = []
    for column in (0, 1):
        mine = [p for p in pieces if (p.left >= split) == bool(column)]
        rows: list[Line] = []
        for p in mine:  # the file keeps a row's pieces in order; rows may come out of order
            row = next((r for r in reversed(rows[-6:]) if abs(r.top - p.top) <= 5), None)
            if row is None:
                rows.append(Line(page, column, p.top, p.left, [p]))
            else:
                row.pieces.append(p)
        for row in rows:
            row.pieces.sort(key=lambda p: p.left)
            row.left = row.pieces[0].left
        lines += sorted((r for r in rows if r.text), key=lambda r: r.top)
    return lines


class Joiner:
    """Puts wrapped lines back together. A line broken at a hyphen is one word or a hyphenated
    one; how the rest of the document writes it decides."""

    def __init__(self, pages: dict[int, list[Piece]]) -> None:
        self.words: Counter[str] = Counter()
        for pieces in pages.values():
            for p in pieces:
                text = p.text.strip()
                self.words.update(re.findall(r"[A-Za-z]+(?:-[A-Za-z]+)*(?!-)", text.lower()))

    def join(self, texts: list[str]) -> str:
        out = ""
        for text in (t.strip() for t in texts):
            if not text:
                continue
            tail = re.search(r"([A-Za-z0-9]+(?:-[A-Za-z]+)*)-$", out)
            head = re.match(r"([A-Za-z]+)", text)
            if tail and head:
                a, b = tail[1].lower(), head[1].lower()
                whole = self.words[a + b]
                hyphenated = self.words[f"{a}-{b}"]
                keep = a[0].isdigit() or hyphenated > whole  # "5-foot-wide"
                out = (out if keep else out[:-1]) + text
            elif out.endswith(("—", "–")):
                out += text
            else:
                out = f"{out} {text}" if out else text
        return re.sub(r"\s+", " ", out).strip()
