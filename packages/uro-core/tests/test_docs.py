"""What the code cites is in the repo: a `D-n` has a row, a `docs/NN` a file, a link a target."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
DOCS = ROOT / "docs"
_CODE = ("packages", "scripts", "examples", "worlds")
_KINDS = {".py", ".sql", ".j2", ".toml", ".yaml", ".sh", ".md"}
_SKIP = {".venv", "node_modules", "__pycache__", "dist", "notes"}


def _files(*tops: str) -> list[Path]:
    return [
        p
        for top in tops
        for p in (ROOT / top).rglob("*")
        if p.is_file() and p.suffix in _KINDS and not _SKIP & set(p.relative_to(ROOT).parts)
    ]


def test_every_decision_cited_has_its_row() -> None:
    log = (DOCS / "internal" / "decisions.md").read_text()
    rows = [int(n) for n in re.findall(r"^\| D-(\d+) \|", log, re.M)]
    assert len(rows) == len(set(rows)), "two decisions share a number"
    missing = {
        f"D-{n} in {p.relative_to(ROOT)}"
        for p in _files(*_CODE)
        for n in re.findall(r"\bD-(\d+)\b", p.read_text())
        if int(n) not in rows
    }
    assert not missing, sorted(missing)


def test_every_doc_cited_and_linked_is_there() -> None:
    here = [*DOCS.glob("*.md"), *(DOCS / "internal").glob("*.md")]
    names = {p.name[:2] for p in here}
    missing = {
        f"docs/{n} in {p.relative_to(ROOT)}"
        for p in _files(*_CODE)
        for n in re.findall(r"\bdocs/(\d\d)\b", p.read_text())
        if n not in names
    }
    for page in [*here, *ROOT.glob("*.md")]:
        for target in re.findall(r"\]\(([^)#\s]+)(?:#[^)]*)?\)", page.read_text()):
            outside = "://" in target or target.startswith("mailto:")
            if not outside and not (page.parent / target).exists():
                missing.add(f"{target} linked from {page.relative_to(ROOT)}")
    assert not missing, sorted(missing)
