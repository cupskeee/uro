# uro-5e

Fifth edition rules for [Uro](https://github.com/cupskeee/uro), from the System Reference Document
5.2.1 (the 2024 rules). 5E compatible.

```
pip install uro-5e
```

A world plays by them with `[ruleset] id = "uro-5e"`; a campaign can name them at its start. For
fights a player steers, start the campaign with `encounters: "turns"`.

## Making a character

A spec needs only a class; everything else has a usual choice.

```json
{"class": "wizard", "level": 5, "species": "elf", "lineage": "high-elf", "background": "sage",
 "spells": ["fireball", "misty-step", "shield"]}
```

`{"monster": "goblin-warrior", "count": 3}` is a stat block instead: three goblins that act as one
person in the world. With no spec at all someone is a commoner, and a player's commoner is offered a
class.

## A turn

Each legal action can be sent alone, or a whole turn at once, so the story is told once per turn:

```json
{"kind": "turn", "data": {"steps": [
  {"kind": "move", "data": {"to": [12, 7]}},
  {"kind": "attack", "target_id": "a:guard", "data": {"smite": "divine-smite"}},
  {"kind": "use:lay-on-hands", "target_id": "a:me", "data": {"amount": 10}},
  {"kind": "end"}]}}
```

One step the rules don't allow refuses the turn whole, and says which and why. The map is on the
fight's `view`: squares, walls, areas, who stands where, and how far you can move.

Reactions are set beforehand (the standing choice `reactions`): opportunity attacks, Shield,
Counterspell, Uncanny Dodge and the rest happen when they would help.

## What is played by numbers

- **Characters:** 12 classes with their open subclass to level 20, multiclassing, 9 species, 4
  backgrounds, feats, weapon mastery, rests.
- **Fights:** a grid with walls, cover, difficult ground, reach and range, opportunity attacks,
  conditions, concentration, death saves, areas that stay, legendary actions, recharge, summons.
- **Content:** all 339 spells and 330 stat blocks of the SRD can be cast and fought. Weapons, armour
  and most magic items.

## What is left to the narrator

A rule this package doesn't turn into numbers is never dropped: its own words go to the narrator with
the turn. That is most of what isn't about a fight (Teleport, Wish, Speak with Dead), and parts of
some stat blocks. `uv run python packages/uro-5e/tools/coverage.py` lists every such sentence.

Not here: height (a flying creature is over a square), mounted combat, and asking a player mid-turn
whether to react.

## Licence

The code is MIT. The rules text in `uro_5e/data/` and the rules themselves:

> This work includes material from the System Reference Document 5.2.1 (“SRD 5.2.1”) by Wizards of
> the Coast LLC, available at https://www.dndbeyond.com/srd. The SRD 5.2.1 is licensed under the
> Creative Commons Attribution 4.0 International License, available at
> https://creativecommons.org/licenses/by/4.0/legalcode.

A client that shows this text shows that statement too (`Fifth.credits`).
