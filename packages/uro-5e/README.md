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

One step the rules don't allow refuses the turn whole, and says which and why. So does an option
nobody reads. Once dice have fallen in a turn it stands: a later step they made impossible (the foe
is down already) is skipped, and the trace says so, as it does for what a turn never got to because
the fight ended first. A `turn` with no `steps` is played for you.
Actions sent one at a time keep the turn open while there is an action or movement left: send `end`.

The map is on the fight's `view`: squares, walls, areas, who stands where, and how far
you can move.

What a step's `data` may hold:

| For | Options |
|---|---|
| any step | `to` (walk there first; after it for Dash and Disengage) |
| `attack` | `weapon`, `once`, `friend`, `nonlethal`, `smite`, `smite_level`, `reckless`, `brutal` (`forceful`, `hamstring`, `staggering`, `sundering`; two of them from level 17), `cunning`, `mastery`, `stun`, `breath`, `shape` |
| `cast:<spell>` | `level`, `targets`, `at` (a square), `along` (which way a wall runs), `choice` (a damage type, an ability, a curse), `form`, `metamagic`, `overchannel` |
| `use:<feature>` | `amount`, `cure`, `level`, `spell`, `form`, `at`, `technique`, `focus` |
| `item:<thing>` | `spell`, `level`, `at` |

Beside the legal actions, a turn may hold `stand` and `drop-prone`.

Reactions are set beforehand (the standing choice `reactions`): opportunity attacks, Shield,
Counterspell, Uncanny Dodge and the rest happen when they would help.

A feature with a choice takes it in `options`, in a spec or a level's answer: `divine-order`,
`primal-order`, `blessed-strikes`, `elemental-fury`, `hunters-prey`, `defensive-tactics`,
`elemental-affinity`, `fiendish-resilience`, `land`, `spell-mastery`, `magical-discoveries`
(`"counterspell, revivify"`) and `magic-initiate` (`"druid, guidance, shillelagh, goodberry"`).

Spells are prepared when the rules say: after a long rest (all of them for a cleric, druid or wizard,
one for a paladin or ranger) and one with a level for a bard, sorcerer or warlock.

A player may have any item the rules know, in their spec or later (`equipment`, `add`), unless the
world sets `add_items = false`: then they begin with no magic and no armour dearer than a class's own
kit. A player's character is a stat block only where the world sets `play_monsters = true`. A
milestone counts only a fight worth the name for the character's level.

An area cast at someone (`target_id`) is put on them, or off to a side when that would catch its
caster or a friend; send `at` for an exact square. A roll with Advantage or Disadvantage shows both
`dice`, which was `kept`, and `with` what.

Things come in kinds: `spell-scroll@fireball`, `ring-of-resistance@cold`, `weapon-1@longsword`,
`potion-of-giant-strength@fire`, `ioun-stone@protection`, `ring-of-elemental-command@air`.

## Foes

The story sizes a foe up by a word (`harmless`, `weak`, `average`, `strong`, `deadly`), a creature
(`ogre`), or both (`deadly ogre`). A pack's actor may carry the same as its `threat`.

- **A stranger** who is strong or deadly is worth a moderate or a high fight by the SRD's budget, for the
  levels of those they face, shared among the foes there. The others are a commoner, a bandit, a guard.
  Who already has a sheet keeps it.
- **A named creature** is its stat block. With a word, its numbers move: weaker ones down a challenge
  rating or two, strong and deadly ones up to the budget, never below what they were.
- `foe_levels`: `"creature"` (the default: a tougher sort of person), `"numbers"` (the same sort with
  other numbers) or `"fixed"` (the same whoever they meet).

A world can say what its own are. What it writes is used as written, at any level. A word it leaves out
starts from its `average`, when it wrote one:

```toml
[ruleset.config.foes.ogre.weak]
looks = "skin and bone"
hp = 0.5                      # times the stat block's; every other number is added to it
damage = -4

[ruleset.config.foes.ogre.strong]
name = "Red ogre"
looks = "red-skinned and thick with muscle"
hp = 1.5
traits = [{ name = "Mindless Rage", like = "berserker/Bloodied Frenzy" }]

[ruleset.config.foes.ogre.deadly]
name = "Purple ogre"
abilities = { dex = 10 }
ac = 4
cr = "5"                      # what it is worth in XP

[ruleset.config.foes.marsh-ogre]   # a kind of your own, on a block of the SRD's
stat_block = "ogre"
average = { looks = "hung with weed" }
```

Also `attack` (attack rolls and save DCs), `speed`, `actions`, `bonus_actions`, `reactions`, and
`stat_block` to use another block for one word. `like` gives a creature something an SRD creature
has; `text` is your own words, which must read as a stat block's do to be played by numbers. An action
that can't be played is refused. A trait in your own words may be told and do nothing.

## Between fights

- **Named powers.** "I cast Detect Magic", "I give Tobin my potion", "I lay hands on her": the spell,
  thing or feature is found by name, paid for and done, or refused with its reason and free. One that
  would hurt someone is an attack, and starts a fight; one they may resist (Charm Person) is saved
  against and told.
- **A friend** who is there can be healed or warded, in words or from the sheet (`cast` and `use` take a
  `target`). One who falls beside a player's character is left wounded with 1 hit point.
- **Danger** costs hit points by the character's level, as the SRD's example traps do, in two sizes. It
  never kills: at 0 they come round later that day with 1.
- **Rest.** A long rest is a night, and the companions have it too. A short one is an hour.
- **Coin and belongings** follow the story (`story_loot = false` turns it off). The standing choice
  `found` takes back the last of it, while nothing has moved since. A magic item rarer than the level
  usually has is kept as a plain thing until they reach it.
- **Levels** come from won fights and from plots seen to their end, each worth the same. A plot
  the story began ends when it is settled, and so does one the world's author marked `ends_in_play`;
  any other ends by the pack's own rules.

## What is played by numbers

- **Characters:** 12 classes with their open subclass to level 20, any multiclass, 9 species, 4
  backgrounds, feats, weapon mastery, rests.
- **Fights:** a grid with walls, cover, difficult ground, reach and range, opportunity attacks,
  grapples, conditions, concentration, death saves, areas that stay, legendary actions, recharge,
  summons.
- **Content:** every spell can be cast and every stat block fought. 623 of 763 stat block actions do
  all they say in numbers; 228 of 339 spells and 148 of 258 magic items do their part in a fight.

## To look up

`catalogue(kind, entry)` (and `GET /rulesets/uro-5e/catalogue`) has the SRD's own words: spells,
classes, feats, magic items with what they are worth, equipment, conditions, creatures, and

- `prices`: tools, ammunition, mounts, saddles, carts and ships, food and lodging, living costs,
  hirelings and paid spellcasting.
- `rules`: travel, mounted and underwater combat, buying and selling, and crafting.

These are for reading. A price isn't charged by itself: what the story says was paid is.

## What is left to the narrator

A rule this package doesn't turn into numbers is never dropped: its own words go to the narrator with
the turn. That is most of what isn't about a fight (Teleport, Wish, Speak with Dead), and parts of
some stat blocks. `uv run python packages/uro-5e/tools/coverage.py -v` lists every such sentence.

Not here:

- **On the map:** height (a flying creature is over a square), light and darkness beyond a spell's,
  mounted combat.
- **On a turn:** Ready, surprise, and asking a player mid-turn whether to react.
- **Things:** ammunition and thrown weapons aren't counted, and curses on items are told. A spell's
  costly materials are paid in gold outside a fight (`costly_materials`), and not in one.
- **Between fights:** Bardic Inspiration is given in a fight only, and a spell that raises the dead
  works on a fallen companion only while the story has them as fallen, not dead.
- **Creatures:** trolls die at 0 hit points, and nothing splits in two or changes its shape by itself.
- **Features:** some high-level ones, such as Quivering Palm, Countercharm, Holy Nimbus and Thief's
  Reflexes; a wizard's spellbook and its rituals (a wizard prepares from the whole list); Remarkable
  Athlete's move after a critical hit; Horde Breaker and Multiattack Defense; the boons of
  Dimensional Travel, Fate and the Night Spirit beyond the point they give.

## Licence

The code is MIT. The rules text in `uro_5e/data/` and the rules themselves:

> This work includes material from the System Reference Document 5.2.1 (“SRD 5.2.1”) by Wizards of
> the Coast LLC, available at https://www.dndbeyond.com/srd. The SRD 5.2.1 is licensed under the
> Creative Commons Attribution 4.0 International License, available at
> https://creativecommons.org/licenses/by/4.0/legalcode.

A client that shows this text shows that statement too (`Fifth.credits`).
