"""Pack templates come from strangers (D-137): they render in a sandbox, and one that can't work is
refused where it enters instead of at the first beat."""

from pathlib import Path

import pytest
from jinja2.exceptions import SecurityError
from uro_core.adapters.postgres.store import PostgresEventStore
from uro_core.errors import ExportError, PackError
from uro_core.export import stamp_chain
from uro_core.pipeline.prompts import PromptEnv
from uro_core.worldpack.parse import parse_pack

REACHES_OS = "{{ cycler.__init__.__globals__.os.getpid() }}"


@pytest.mark.parametrize(
    "source",
    [
        REACHES_OS,
        "{{ ''.__class__.__mro__ }}",
        "{% for c in [].__class__.__base__.__subclasses__() %}x{% endfor %}",
    ],
)
def test_a_pack_template_cant_reach_python(source: str) -> None:
    for name in ("narrator.system.j2", "narrator.system.append.j2"):
        with pytest.raises(SecurityError):
            PromptEnv({name: source}).render("narrator.system.j2", style="")


def test_a_pack_template_cant_change_what_it_is_given() -> None:
    words = ["a"]
    with pytest.raises(SecurityError):
        PromptEnv({"narrator.system.j2": "{{ words.append('b') }}"}).render(
            "narrator.system.j2", words=words
        )
    assert words == ["a"]


def _pack(tmp_path: Path, name: str, source: str) -> Path:
    (tmp_path / "world.toml").write_text('[world]\nname = "T"\n')
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts" / name).write_text(source)
    return tmp_path


def test_a_template_that_doesnt_compile_is_refused_at_parse(tmp_path: Path) -> None:
    with pytest.raises(PackError, match=r"narrator\.system\.j2 is not a valid template.*line 2"):
        parse_pack(_pack(tmp_path, "narrator.system.j2", "Hello\n{% if %}"))


def test_a_misspelt_template_name_is_refused_at_parse(tmp_path: Path) -> None:
    with pytest.raises(PackError, match="replaces no template the engine has"):
        parse_pack(_pack(tmp_path, "narator.system.j2", "Hello"))


async def test_a_bundle_or_a_world_with_a_broken_template_is_refused(
    store: PostgresEventStore,
) -> None:
    with pytest.raises(ValueError, match="not a valid template"):
        await store.create_world("broken", prompt_overrides={"narrator.system.j2": "{{"})
    world = await store.create_world("fine", prompt_overrides={"narrator.system.j2": "Hi"})
    bundle = await store.export_world(world.world_id)
    bundle.commits[0].events[0].payload["prompt_overrides"] = {"narrator.system.j2": "{{"}
    stamp_chain(bundle)  # a forger's chain is self-consistent: the template check stands alone
    with pytest.raises(ExportError, match="not a valid template"):
        await store.import_world(bundle)
