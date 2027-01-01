"""Who a foe is and how much of a match (D-163): a stranger sized to those they face, a named
creature that stays itself, and a world's own weak and deadly ones."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from test_rules import hero
from uro_5e import foes
from uro_5e.bodies import from_monster
from uro_5e.content import cr_value, rows, table
from uro_5e.fight import bodies_for
from uro_5e.ruleset import Fifth
from uro_core.pipeline.encounter import run_encounter
from uro_core.rulesets.base import CharSpec, Combatant, build_character, looks_of, threat_problem
from uro_core.rulesets.rng import Rng

OGRES: dict[str, Any] = {
    "ogre": {
        "weak": {"looks": "skin and bone", "hp": 0.5, "damage": -4, "abilities": {"str": -6}},
        "strong": {
            "name": "Red ogre",
            "looks": "red-skinned and thick with muscle",
            "hp": 1.5,
            "traits": [{"name": "Mindless Rage", "like": "berserker/Bloodied Frenzy"}],
        },
        "deadly": {
            "name": "Purple ogre",
            "abilities": {"dex": 10},
            "ac": 4,
            "attack": 2,
            "cr": "5",
            "actions": [
                {
                    "name": "Ground Slam",
                    "text": "Dexterity Saving Throw: DC 14, each creature in a 10-foot Emanation "
                    "originating from the ogre. Failure: 10 (3d6) Bludgeoning damage. "
                    "Success: Half damage.",
                }
            ],
        },
    },
    "marsh-ogre": {"stat_block": "ogre", "average": {"looks": "hung with weed"}},
}


def made(
    threat: str, *facing: dict[str, Any], side: int = 1, count: int = 1, **config: Any
) -> dict[str, Any]:
    spec = CharSpec(threat=threat, facing=list(facing), side=side, count=count)
    return build_character(Fifth(config), spec, Rng(0))


def row(sheet: dict[str, Any]) -> dict[str, Any]:
    return foes.block(sheet["monster"], sheet.get("change"))


@pytest.mark.parametrize("level", [1, 5, 15])
@pytest.mark.parametrize("how", ["creature", "numbers"])
def test_a_stranger_is_worth_the_fight_they_are_called(level: int, how: str) -> None:
    me = hero("fighter", level)
    for word, column in (("strong", "moderate"), ("deadly", "high")):
        worth = row(made(word, me, foe_levels=how))["xp"]
        assert worth <= table("budget")[str(level)][column]
        above = [x for x in foes.worth().values() if x > worth]
        assert min(above) > table("budget")[str(level)][column]  # and no less than it could be


def test_everyday_people_and_named_creatures_stay_themselves() -> None:
    for level in (1, 20):
        for word, who in (("harmless", "commoner"), ("weak", "bandit"), ("average", "guard")):
            assert made(word, hero("fighter", level)) == made(word)
            assert made(word)["monster"] == who
        ogre = made("ogre", hero("fighter", level))
        assert ogre["monster"] == "ogre" and "change" not in ogre
        assert made("average ogre", hero("fighter", level)) == ogre


def test_many_share_one_budget_and_friends_add_to_it() -> None:
    me, friend = hero("fighter", 5), hero("cleric", 5)
    alone = row(made("deadly", me))["xp"]
    assert row(made("deadly", me, count=4, side=4))["xp"] < alone
    assert row(made("deadly", me, side=4))["xp"] < alone  # the others made on their own sheets
    assert row(made("deadly", me, friend))["xp"] > alone
    assert row(made("deadly", me, made("warrior-veteran")))["xp"] >= alone  # a friend with a block
    assert len(made("deadly", me, count=4, side=4)["hps"]) == 4


def test_a_world_may_keep_foes_as_they_are() -> None:
    for level in (1, 20):
        me = hero("fighter", level)
        assert made("deadly", me, foe_levels="fixed")["monster"] == "gladiator"
        assert made("strong", me, foe_levels="fixed") == made("strong")
    assert made("deadly")["monster"] == "gladiator"  # nobody known to size them up against


def test_a_word_moves_a_named_creature() -> None:
    plain, weak = row(made("ogre")), row(made("weak ogre"))
    assert weak["hp"] < plain["hp"] and weak["xp"] < plain["xp"]
    low, high = hero("fighter", 1), hero("fighter", 12)
    # already more than a match at level 1: no more is added
    assert "change" not in made("deadly ogre", low)
    strong, deadly = row(made("strong ogre", high)), row(made("deadly ogre", high))
    assert plain["hp"] < strong["hp"] < deadly["hp"]
    assert cr_value(plain["cr"]) < cr_value(strong["cr"]) < cr_value(deadly["cr"])
    assert deadly["name"] == "Ogre"


def test_a_worlds_own_ogres() -> None:
    game = Fifth({"foes": OGRES})
    me = hero("fighter", 5)
    weak, strong, deadly = (made(f"{w} ogre", me, foes=OGRES) for w in ("weak", "strong", "deadly"))
    assert weak["max_hp"] == 34 and strong["max_hp"] == 102
    assert looks_of(game, weak) == "skin and bone"
    assert looks_of(game, strong) == "Red ogre, red-skinned and thick with muscle"
    assert "Hit: 9 (2d8) Bludgeoning" in row(weak)["actions"][0]["text"]

    def body(sheet: dict[str, Any]) -> Any:
        return bodies_for(Combatant(actor_id="a:o", team="t", sheet=sheet))[0]

    plain = from_monster("ogre", "x", "x", "t")
    assert {"k": "adv", "on": "attack", "if": "bloodied"} in body(strong).passive
    assert {"k": "adv", "on": "attack", "if": "bloodied"} not in plain.passive
    quick = body(deadly)
    assert quick.abilities["dex"] == 18 and quick.saves["dex"] == plain.saves["dex"] + 5
    assert quick.init_bonus == plain.init_bonus + 5 and quick.ac == 15
    assert [a.name for a in quick.stat.actions] == ["Greatclub", "Javelin", "Ground Slam"]
    assert quick.stat.actions[0].attack["bonus"] == 8
    assert quick.stat.actions[2].save["dc"] == 14  # its own words are played as written
    assert row(deadly)["xp"] == 1800
    # and another kind altogether, on a block of the SRD's
    marsh = made("marsh-ogre", me, foes=OGRES)
    assert marsh["monster"] == "ogre" and looks_of(game, marsh) == "hung with weed"
    assert threat_problem(game, "deadly marsh-ogre") is None
    assert threat_problem(Fifth(), "marsh-ogre") is not None


def test_what_sets_it_apart_lasts_through_a_fight() -> None:
    game, me = Fifth({"foes": OGRES}), hero("fighter", 5)
    foe = made("deadly ogre", me, foes=OGRES)
    sides = [
        Combatant(actor_id="a:me", team="a", sheet=me, is_pc=True),
        Combatant(actor_id="a:o", team="b", sheet=foe),
    ]
    events, _ = run_encounter(game, sides, Rng(3), encounter_id="e:1")
    after = next(
        e.payload["sheet"]
        for e in events
        if e.event_type == "SheetUpdated" and e.payload["actor_id"] == "a:o"
    )
    assert after["change"] == foe["change"] and after["max_hp"] == foe["max_hp"]
    assert game.sheet_reads(after)["block"]["name"]["reads"] == "Purple ogre"


def test_every_stat_block_can_be_moved() -> None:
    for r in rows("monsters"):
        for cr in (foes.ladder()[0], "5", foes.ladder()[-1]):
            b = from_monster(r["id"], "x", "x", "t", change=foes.moved(r["id"], cr))
            assert b.max_hp >= 1 and b.ac >= 1
            plain = from_monster(r["id"], "x", "x", "t")
            assert [a.name for a in b.stat.actions] == [a.name for a in plain.stat.actions]
            assert [bool(a.attack) for a in b.stat.actions] == [
                bool(a.attack) for a in plain.stat.actions
            ]
            assert [len(a.hit) for a in b.stat.actions] == [len(a.hit) for a in plain.stat.actions]


@pytest.mark.parametrize(
    ("config", "says"),
    [
        ({"cave-ogre": {}}, "say which `stat_block`"),
        ({"ogre": {"stat_block": "no-such"}}, "no stat block"),
        ({"deadly": {"stat_block": "ogre"}}, "plain lowercase id"),
        ({"Ogre King": {"stat_block": "ogre"}}, "plain lowercase id"),
        ({"ogre": {"deadly": {"traits": [{"name": "Rage"}]}}}, "say what it does"),
        ({"ogre": {"deadly": {"traits": [{"name": "Rage", "like": "ogre/Rage"}]}}}, "own; write"),
        ({"ogre": {"deadly": {"actions": [{"name": "Roar", "text": "It roars."}]}}}, "be played"),
        ({"ogre": {"deadly": {"abilities": {"luck": 2}}}}, "luck"),
        ({"ogre": {"deadly": {"cr": "99"}}}, "cr '99'"),
    ],
)
def test_a_kind_that_cannot_be_is_refused(config: dict[str, Any], says: str) -> None:
    with pytest.raises(ValidationError, match=says):
        Fifth({"foes": config})


def test_a_deadly_stranger_can_be_beaten_at_level_one() -> None:
    """Before D-163 a deadly one was a gladiator, whom no level 1 character ever beat."""
    me = hero("fighter", 1)

    def won(how: str) -> int:
        foe = made("deadly", me, foe_levels=how)
        sides = [
            Combatant(actor_id="a:me", team="a", sheet=me, is_pc=True),
            Combatant(actor_id="a:f", team="b", sheet=foe),
        ]
        return sum(
            run_encounter(Fifth(), sides, Rng(s), encounter_id="e:1")[1].winner_team == "a"
            for s in range(30)
        )

    assert won("fixed") == 0 and won("creature") > 10


def test_the_readmes_ogres_load() -> None:
    text = (Path(__file__).parents[1] / "README.md").read_text(encoding="utf-8")
    block = next(b for b in re.findall(r"```toml\n(.*?)```", text, re.S) if "foes.ogre" in b)
    config = tomllib.loads(block)["ruleset"]["config"]
    assert made("deadly ogre", **config)["change"]["name"] == "Purple ogre"
    assert made("marsh-ogre", **config)["monster"] == "ogre"


@pytest.mark.parametrize(
    "threat", ["strong", "deadly", "strong goblin-warrior", "deadly goblin-warrior", "deadly ogre"]
)
def test_a_crowd_can_be_met_at_level_one(threat: str) -> None:
    """A share of the budget under the least any creature is worth is still somebody."""
    assert len(made(threat, hero("fighter", 1), side=20, count=20)["hps"]) == 20


def test_a_casters_spell_attack_moves_with_its_dc() -> None:
    told = 0
    for r in rows("monsters"):
        was = from_monster(r["id"], "x", "x", "t").stat.casting
        if not was or not was["bonus"]:
            continue
        told += 1
        for n in (2, -3, -12):
            now = from_monster(r["id"], "x", "x", "t", change={"attack": n}).stat.casting
            assert now["bonus"] == was["bonus"] + n, r["id"]
            assert now["dc"] == max(1, was["dc"] + n)
    assert told > 10


def test_a_word_left_out_starts_from_the_kinds_own_average() -> None:
    config = {
        "marsh-ogre": {
            "stat_block": "ogre",
            "average": {
                "looks": "hung with weed", "hp": 3, "ac": 4, "attack": 3, "damage": 8, "cr": "8",
            },
            "strong": {"hp": 2},
        }
    }  # fmt: skip
    game, me = Fifth({"foes": config}), hero("fighter", 20)
    weak, plain, deadly = (
        made(w, me, foes=config) for w in ("weak marsh-ogre", "marsh-ogre", "deadly marsh-ogre")
    )
    assert {looks_of(game, x) for x in (weak, plain, deadly)} == {"hung with weed"}
    assert weak["max_hp"] < plain["max_hp"] < deadly["max_hp"]
    assert row(weak)["xp"] < row(plain)["xp"] < row(deadly)["xp"]
    assert row(deadly)["ac"] >= row(plain)["ac"]
    # no match for it at level 1: no less than it is
    assert made("deadly marsh-ogre", hero("fighter", 1), foes=config) == plain
    # a word that is written is used as written
    assert made("strong marsh-ogre", me, foes=config)["change"] == {"hp": 2}


@pytest.mark.parametrize("cr", ["8", "19"])
def test_a_small_creature_has_the_hit_points_it_is_worth(cr: str) -> None:
    for who in ("kobold-warrior", "goblin-warrior", "noble", "skeleton"):
        own = table("monsters")[who]
        want = own["hp"] * foes.usual()[cr][0] / foes.usual()[own["cr"]][0]
        assert foes.block(who, foes.moved(who, cr))["hp"] == pytest.approx(want, abs=1)


def test_a_world_may_give_a_foe_another_creatures_spells() -> None:
    config = {"ogre": {"deadly": {"actions": [{"name": "Magic", "like": "mage/Spellcasting"}]}}}
    shaman = made("deadly ogre", hero("fighter", 5), foes=config)
    body = bodies_for(Combatant(actor_id="a:o", team="t", sheet=shaman))[0]
    assert "fireball" in body.stat.casting["spells"]


def test_a_changed_ability_moves_the_skills_it_is_behind() -> None:
    def stealth(**abilities: int) -> int:
        change = {"abilities": abilities}
        return from_monster("goblin-warrior", "x", "x", "t", change=change).skills["stealth"]

    plain = from_monster("goblin-warrior", "x", "x", "t").skills["stealth"]
    assert (stealth(dex=10), stealth(wis=10), stealth(dex=-14)) == (plain + 5, plain, plain - 7)
