"""Whole fights: they end, they never break, and they replay."""

from __future__ import annotations

import json
import random

import pytest
from uro_5e import Fifth
from uro_5e.character import CLASSES
from uro_5e.content import rows
from uro_core.pipeline.encounter import (
    ChoiceRefused,
    TurnChoice,
    open_fight,
    replay_fight,
    run_encounter,
    take_turn,
)
from uro_core.rulesets.base import CharSpec, Combatant
from uro_core.rulesets.rng import Rng

R = Fifth()
MONSTERS = [m["id"] for m in rows("monsters")]


def _sides(i: int, monster: str) -> list[Combatant]:
    r = random.Random(i)
    pc = {"class": CLASSES[i % 12], "level": r.choice([1, 3, 5, 9, 13, 17, 20])}
    foe = {"monster": monster, "count": r.choice([1, 1, 2, 3])}
    return [
        Combatant(
            actor_id="a:pc", team="x", is_pc=True, sheet=R.new_character(CharSpec(data=pc), Rng(i))
        ),
        Combatant(actor_id="a:foe", team="y", sheet=R.new_character(CharSpec(data=foe), Rng(i))),
    ]


def test_every_stat_block_can_fight() -> None:
    for i, monster in enumerate(MONSTERS):
        events, _ = run_encounter(R, _sides(i, monster), Rng(i), encounter_id="e:1")
        assert events[-1].event_type == "EncounterEnded", monster
        assert all(e.payload["trace"] for e in events if e.event_type == "EncounterTurnTaken")


@pytest.mark.parametrize("seed", range(36))
def test_any_legal_choice_can_be_played_and_replays(seed: int) -> None:
    r = random.Random(seed)
    s = open_fight(R, _sides(seed, r.choice(MONSTERS)), Rng(seed), encounter_id="e:1")
    started = json.loads(json.dumps(s.events[0].payload))
    log = [e.payload for e in s.events if e.event_type == "EncounterTurnTaken"]
    for _ in range(25):
        if s.outcome is not None:
            break
        assert s.view is not None and s.legal_actions
        a = r.choice(s.legal_actions)
        choice = TurnChoice(kind=a.kind, target_id=r.choice(a.targets) if a.targets else None)
        try:
            s = take_turn(R, started, log, "a:pc", choice)
        except ChoiceRefused as refused:
            assert len(str(refused)) > 10
            continue
        log += [
            json.loads(json.dumps(e.payload))
            for e in s.events
            if e.event_type == "EncounterTurnTaken"
        ]
        once, _, _ = replay_fight(R, started, log)
        twice, _, _ = replay_fight(R, started, log)
        assert once == twice
        if s.outcome is None:  # and it is the fight that was played, not only the same one twice
            assert R.fight_view(once) == s.view
            assert R.legal_actions(once, "a:pc") == s.legal_actions
