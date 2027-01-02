# Changelog

All notable changes to Uro Engine are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project follows
[Semantic Versioning](https://semver.org/) (pre-1.0: `0.MINOR.PATCH`, where a MINOR bump is a
notable or breaking change and a PATCH is a fix; see [docs/14](docs/14-development-guide.md)).
Why things are the way they are is in [`docs/internal/decisions.md`](docs/internal/decisions.md).

## [Unreleased]

## [0.30.2] - 2027-01-02

No migration.

### Fixed
- **A foe looks the same before a fight as in it (D-166).** The narrator was told a ruleset's `looks` only as a
  fight broke out, so an ogre told as grey turned purple when attacked. It now knows as soon as the story has
  noted what someone is, or how dangerous.

## [0.30.1] - 2027-01-02

No migration.

### Fixed
- **A local embedding model can have any name (D-165).** Binding `embedder` on a `local` or `openai_compat`
  connection refused a model without "embed" in its name, such as `bge-m3`. Uro now asks it for one embedding.
- **A fighter Uro plays by itself uses what a foe is weak to (`uro-5e`).** It chose by damage alone, so it cast
  Magic Missile at a troll, which healed it back. It now counts double damage to the Vulnerable, and the
  healing that fire or acid keeps from a creature that regenerates until burned. Foes choose the same way.

## [0.30.0] - 2027-01-02

No migration. If you change the model bound as `embedder`, run `uro memory reembed --switched` once.

### Added
- **A foe is both what it is and how dangerous (D-163).** A ruleset's threat scale may list `kinds` beside
  its words, so the story can have a weak ogre and a deadly one, and a pack may write `threat: deadly ogre`.
  The ruleset is told who a new foe faces (`CharSpec.facing`, `side`), and may say how it looks (`looks`).
  The engine knows nothing of levels or of ogres: what the words do is each game's.
  An attack on someone known by name may say how dangerous they are, as one on a stranger could.
- **A world's own weak and deadly foes.** In `uro-5e`, `[ruleset.config.foes]` says what each word makes of a
  kind: numbers, abilities, traits and actions, looks, another stat block. In `uro-composable`, a foe tier
  may have a `kind`, `ratings`, `tags`, `looks`, and `against = "facing"` to keep up with the characters.
- **Prices, travel and crafting to look up in `uro-5e`.** The catalogue (D-158) has two more kinds from
  the SRD: `prices` (tools, mounts, carts and ships, food and lodging, living costs, hirelings, paid
  spellcasting) and `rules` (travel, mounted and underwater combat, trade, crafting). Each magic item
  says its `value`. They are for reading: nothing is charged by itself.
- **Changing the embedder keeps the memories (D-164).** Bind the new model, then run
  `uro memory reembed --switched` once: every memory is embedded again with it, all or nothing. Before,
  memories of another vector size were skipped, and older turns were no longer recalled.

### Changed
- **Strong and deadly foes in `uro-5e` suit the character's level.** They come from the SRD's fight budget for
  those they face and how many they are. Before, a deadly stranger was always a gladiator, whom no level 1
  character could beat. Everyday people and named creatures stay as they are. `foe_levels = "numbers"` moves a
  stranger's numbers instead of picking a tougher sort of person, and `"fixed"` is as before. Someone with a
  sheet already keeps it.

## [0.29.0] - 2027-01-01

Migration 033: run `uro db migrate`.

### Added
- **A world's author can let the story finish a plot they wrote (D-162):** `ends_in_play: true` on it in
  `threads.yaml`. Off by default, and a plot then ends only by the world's rules or the game, as before.
- **Fifth edition rules, as a plugin (D-150).** `uro-5e` (`packages/uro-5e`, installed on its own)
  plays the open 2024 rules, SRD 5.2.1: the twelve classes to level 20 and any two together, every
  spell, every stat block, magic items, and fights on a grid. What it does by numbers and what it
  leaves to the narrator is in its README. Played through the engine and the server with a scripted
  narrator, and through the engine with a real model (five short stories, four of them with a fight).
- **A ruleset can refuse an action in its own words (D-149):** raise `ActionRefused` from
  `resolve_action`, and the player is told why with nothing committed.
- **A ruleset knows a player's own build from an author's (D-151):** `CharSpec.player`.
- **Levels from the story (D-157).** With `uro-5e`, a plot seen to its end counts as a won fight
  (one the story began, or one its author marked `ends_in_play`).
  Whoever runs the game can give growth too: `POST /campaigns/{c}/character/award`, `uro character award`.
- **Rules to look up (D-158).** `GET /rulesets/{id}/catalogue` lists a ruleset's spells, items,
  conditions and so on, each with its full text, and `GET /rulesets` carries the credit to show with them.
- **What the story gives and takes (D-156).** With `uro-5e`, coin, weapons, potions and odd things found,
  bought, sold or lost go on and off the sheet with the turn, and the last of it can be taken back. Any
  ruleset can do the same with the cues it declares (`on_cues`).
- **Traps and hardship cost hit points in `uro-5e`,** by the SRD's example traps and the character's
  level. They never kill: at 0 hit points a character comes round later that day with 1.
- **Spells, potions and features by name (D-153).** With `uro-5e`, "I cast Detect Magic" spends the
  slot and does what the spell does, outside a fight too, or says why it can't. Any ruleset can read
  what a check is for in `CheckRequest.context`.
- **Helping a friend outside a fight (D-154).** A check or an answered choice may change the sheet of
  someone it is for: a healing spell, a potion handed over.
- **A night's rest takes a night (D-155).** A rest taken from the sheet or said in the story moves the
  clock a day, and the companions rest too.
- **Fights with more than two (D-152).** An attack may be on several (`foes`) with friends beside the
  player's character (`allies`), as the planner reads the scene. The narrator is told that a fight's
  opening move has not been made yet, so it no longer tells your first blow before the dice.

### Fixed
- **The one you attack is counted once (D-152).** Two bruisers could become three when the planner named the
  nearer one apart from the two it listed.
- **Only those in a fight are told as fighting (D-161).** A friend the player's words put in a fight, who
  wasn't in the scene, was told as felling a foe.
- **Help goes to whom it was meant for, or nowhere (D-160).** A check says whom it is for even when they
  can't be reached, so a potion for an absent friend is refused and not drunk. Foes in an attack are no
  longer doubled, dropped, or joined by the beaten and the dead, and a night's rest before a fight passes
  its day.
- **A passed check gets what it was for (D-159).** The narrator was told only that, say, a persuasion
  succeeded, and could tell a refusal. It is now told what was being tried.
- **The roll arrives when it is rolled (D-148).** `beat_checks` was held until the narrator's first
  words, so a client could not show the dice while the player waits. It now leaves as soon as the
  rules have decided, and `uro play` prints it then. A program that streams beats itself can read
  them through `rules_first` (`uro_core.pipeline.engine`).

## [0.28.0] - 2026-12-31

What three independent reviews of the engine found. Run `uro db migrate` (032, one column).

**Before you upgrade.** A player's token now reaches only campaigns it has a character in; an
outcome report, and any web page on another origin than the server's, needs an `--admin-token` and
a `--cors-origin`. A request body or a pack with a field nothing reads is refused. Nothing a
running operator client sends should change.

### Security
- **A world pack can no longer run code.** Its prompt templates were rendered without a sandbox; a
  pack or bundle from someone else could reach Python. They are sandboxed now, and a broken or
  misnamed one is refused at import (D-137). If you imported packs you didn't write, upgrade.
- **A campaign is for who plays in it (D-141).** Every campaign read, the dry-run, notes and the
  play socket need a character there, a token minted for it, or an operator. Reporting an outcome is
  operator-only. The socket refuses pages from other origins. A player whose character was released
  can read the story, and no longer plays whoever joined after them.
- **A dry-run no longer shows the roll to come (D-140).**
- `uro serve` takes its tokens from `URO_TOKENS` and `URO_ADMIN_TOKENS` too, out of sight of `ps`.

### Fixed
- **A change to a character made while a turn was being told is no longer erased (D-139).** The turn
  is refused instead, and says so. The world's counters, joins and endings are checked the same way.
- **One rate limit no longer costs a turn what it established (D-143).** Passing failures are tried
  again, and a turn that still lost something says so in `degraded`.
- **Long stories are fast again.** Reading a branch back scanned every commit at each step: a turn at
  1,500 commits spent about 550 ms in the database, now about 85.
- A malformed or unknown frame on the play socket gets an `error` frame instead of a dropped
  connection or silence, and an empty intent is `intent_rejected` with a `reason`. One frame with
  half a surrogate pair no longer silences every socket on the campaign.
- A time-skip or a marker that loses to a removal is a 404, not a 500.
- Texts a player sends are at most 8,000 characters.
- `/openapi.json` says the server's real version.

### Added
- **The narrator knows the player's character (D-144)**: their name, what they carry, how they stand,
  through a ruleset's optional `sheet_lines(sheet)`.
- **Who is really there (D-145)** and **the story so far, a sentence a turn (D-146)**: `scene` and
  `synopsis` on each saved beat, written in the extractor's one call.
- `uro world verify <world>` recomputes its commit hashes (D-138).
- `uro db trim-calls --days N` drops what models answered in older calls and keeps their counts.
- `error: {status, message, problems}` on every refused request, beside `detail` (D-142).

### Changed
- The narrator's prompt is fuller, and the planner is asked for less, in the bound game's own words;
  it no longer waits for the memory search (D-147). A world that replaces `narrator.system.j2` keeps
  its own.
- Exported bundles are `v: 2`; older ones still import.
- A pack that names a place, faction or entity it doesn't have is refused.
- DB tests fail instead of skipping in CI or when `URO_DATABASE_URL` is set; any test stops at 60 s.
- `examples/hello_uro` uses `URO_DATABASE_URL` when it is set, instead of always the local `uro`.
- Two of the four example games, the one-off scripts and the live-run notes left the repo.

## [0.27.1] - 2026-12-30

Run `uro db migrate` (031, three indexes).

### Fixed
- **Listing worlds no longer slows with everything else in the database.** A world's commits and
  campaigns had no index, so `GET /worlds` read every commit once per world: 29 s at 31,000
  worlds, now 0.3 s.

### Changed
- **The docs are the guides; the rest moved.** `docs/` keeps what using Uro needs, `docs/internal/`
  what the code cites, and plans, open questions and the proven-features ledger left the repo.

## [0.27.0] - 2026-12-30

No migration.

### Added
- **A fight that waits says how many acts the turn has (D-135).** `acts: {left, of}` on the
  waiting fight (`beat_committed.encounter`, `GET /campaigns/{c}/encounter`), from the ruleset's
  optional `turn_acts(state, actor_id)`; `uro-composable` answers it. Absent for a ruleset
  that says nothing.
- **A fight may show its own picture (D-136).** `view` on the waiting fight, from the ruleset's
  optional `fight_view(state)`: where everyone stands, or whatever its game has, as a JSON
  object of at most 32 KiB that the engine doesn't read. No built-in ruleset has one yet.

### Changed
- Dependencies: `uvicorn[standard]` 0.54 and eleven others (#168, #203).

## [0.26.0] - 2026-12-01

No migration.

### Added
- **A seed with no name is named by the model (D-129).** A place, faction or actor seeded with
  an empty `name` is named by backfill, in one call for all of them, before any gap is filled;
  the seed keeps everything else and its provenance. `POST /worlds/backfill` returns `names` (id
  to name) and takes `?only=` (for example `only=names`); `uro world backfill` takes `--only`;
  `backfill_gaps` takes `only=`.

- **A game may hand the acting character's checks its own modifiers (D-130).** `run_beat` and
  `run_beat_stream` take `modifiers`, a small flat object the bound ruleset reads as
  `CheckRequest.modifiers`; a check that was handed some records them on its `CheckResolved`. On
  the play socket an `intent` may carry `modifiers` from an operator's connection only; anyone
  else's, or a malformed one, gets `intent_rejected` with a `reason`.

- **A roll says where its step comes from (D-131).** In `uro-composable`, a check's
  `player_view` carries `parts` when more than the rating made its step: the rating, then each
  modifier that counted with its source (`rule`, `gear`, `worn`, `lent`, or `foe`) and `step`
  (a place on the scale; the rating's part also says how the dice read it, `reads`). A roll in
  a fight is now its own fighter's to see (`viewer`), so a round where all commit never shows
  a player a foe's roll.
- **A rating reads as it stands with what is in use (D-132).** `reads.ratings.<key>.with` on
  `GET /campaigns/{c}/character` gives the rating's `step`, `word` and `reads` with standing
  modifiers counted, and the `parts` that make the difference. `sheet_reads` may take the
  character's holdings as a second argument.
- **The beat that ends a fight offers suggestions (D-133).** It runs the extractor for them
  alone; nothing else the extractor reads there is kept. One more extractor run on that beat
  (with its usual re-asks when the answer does not parse). A character who leaves a fight that
  goes on gets none: only the beat that decides the fight does.
- **Removing a note (D-134).** `DELETE /campaigns/{c}/codex/{key}` and `uro codex remove`
  (`uro codex list` now shows each note's key);
  `participant_forget` on the participant-memory port.

### Changed
- **Breaking:** importing a pack that still has a seed with an empty name is refused, naming the
  ids. Before, it imported and the thing was called "".

## [0.25.0] - 2026-11-30

No migration.

### Added

- **An attack on someone the story showed makes that foe (D-127).** The planner is shown the
  last narration and may name a `foe` (and `foe_threat`) on a mechanic when the one attacked is
  not on stage; the engine then makes that actor (`provenance: foe`) and opens the fight,
  unless the extraction policy bars play from making people. Before, such an attack fell back
  to narration.
- **Suggestions are written after the narration and kept with the turn (D-128).** The extractor
  offers them in its existing call; they replace the planner's when there are any.
  `BeatResolved.suggestions` (and so each chronicle beat's) carries what was offered.
- **Lent until ended, and a use that costs nothing (D-126).** In `uro-composable`, a `lend` may
  last `until_ended`: its holder ends it with `{do: "end", lent}` or, in a fight, the legal
  action `end:<lent id>`. `kept: true` on a ware or on a thing a player makes means a use spends
  neither one of them nor a charge. In a fight, ending something lent and a use that only lends
  until ended take no act. A thing's option in the `pack` choice carries `kept` and `lent`.

## [0.24.0] - 2026-11-29

No migration.

### Added

- **A game may keep what its characters carry (D-120).** `uro-composable` takes an optional
  `pack` in its definition: `slots` a carried thing may be in use in (`key`, `label`, `fits`,
  `room`), how many different things fit (`room`), and the tags a player may give a thing they
  add (`claim`). The sheet then carries `pack: [{id, name, tags, count, slot}]`; what a pick
  gives to hold goes there (and `starting_holdings` gives the engine nothing), and a thing's
  tags reach the `gear` rules only while it is in a slot. A player manages it by answering the
  standing choice `pack` with `{do: add | ready | stow | use | drop, …}`. A definition without
  `pack` plays as before.
- **A ruleset may ask to be told what the story showed: cues (D-122).** An optional port hook,
  `cues()`, returns `[Cue(key, describes)]`; `uro-composable` takes `cues` in a definition. The
  extractor is asked, in its existing call, which of them the narration showed happening to the
  acting character, and the fenced answer rides the beat: `BeatResolved.cues`,
  `BeatResult.cues`, `beat_committed.cues` and the chronicle's beats, each `{key, text, count}`.
  The engine changes nothing because of one.
- **A thing in a pack may be one the game knows, and do something of its own (D-121).**
  `pack.wares` lists things by name with their words, tags, the `modifiers` their holder has
  while they are in use, and what using one up does (`use`: tracks moved by a number). A carried
  thing keeps `text`, `does` and `ware`; `{do: "add", ware}` adds a known one and `{do:
  "describe", …}` changes its words. `pack.craft` (`step`, `count`) bounds the modifiers a thing
  a player adds may carry of its own. A pick's option may give `wares`.
- **Things that are used, charges, and things a player makes (D-123).** A ware's `use` may
  lend its user modifiers for a while (`{lend, acts?, lasts: check | encounter | <days>,
  label?}`), add or remove a tag, and, on a target in a fight, move a track (dice too). What is
  lent is kept in the sheet's `lent`. `charges` (`max`, `renew`) make a thing one that is used
  without being used up. `pack.craft` goes up to `step` 5 and `count` 8 and gains `use` and
  `acts`; `{do: "add", …, use?, charges?, acts?, weight?, labels?}` and `{do: "craft", thing,
  …}` make and remake a thing of a player's own. Each thing's option in the `pack` choice also
  carries `modifiers`, `use`, `usable`, `charges`, `acts`, `weight` and `labels`.
- **Several acts a turn, and a carried thing as a fight's move (D-124).** `encounter.acts`
  (default 1) sets how many acts a fighter takes on its turn; a thing in use, or something
  lent, may add more, and `hold` passes the rest. Each carried thing with a use left is the
  legal action `use:<thing id>`; it rolls no check and its effect's kind is `used` (a turn
  that puts its target out reads `out`).
- **A pack may weigh something (D-125).** `pack.load` (`limit`, `over`) and a `weight` on
  things: past the limit the carrier wears the tag `over`.
- **`Choice.standing`** (and `ChoiceOut.standing`): a choice that is always there to be made,
  never waiting to be settled. The CLI lists it with the character and no longer announces it
  after every beat.

### Changed

- A `uro-composable` sheet dump carries a `pack` key (empty in a game without one) and a `lent`
  key (empty until something is lent).
- `{do: "use"}` on a thing with a use takes one use an answer names (a charge, or one of
  them), refuses a thing with none left, and refuses a thing whose use is aimed at someone:
  that one is a fight's move.

## [0.23.0] - 2026-11-22

No migration.

For a ruleset plugin: one that reads `CharSpec.threat` now declares `threat_scale()`, or it is
handed no word. For a pack: an actor's `threat` is checked against the pack's ruleset at validate
and import, no longer at parse. `uro_core.rulesets.base.THREAT_LEVELS` is gone
(`uro_core.rulesets.five_words.FIVE_WORDS` holds the built-ins' five).

### Added

- **A campaign's state as its story has shown it** (D-117). `GET /campaigns/{c}/state?scope=story`
  and `uro state <campaign> --story` narrow people, places and factions to those a beat has named
  or made (plus every actor with a player binding), and plots to those not dormant. It works with a
  player's token, so a client no longer reads the whole world to hide most of it. The response
  says its `scope`. By name, so someone the story hasn't named isn't listed.

### Fixed

- **A fight is told by name** (D-118, found live). The narrator was given each fight turn's bare
  dice string, so it gave a foe's blows to the player, wrote damage as "points" and never said a
  character had fallen. Each turn now says who acted, on whom and who it left out of the fight;
  the end names who prevailed; and numbers stay out of the prose.

### Changed

- **A player's own fight turn carries its roll** (D-118). It arrives among a beat's `checks`
  (`{affordance: the action, outcome, player_view}`) live and in the chronicle, for all four
  built-ins. `uro-pool` resolves a round at once, so `Effect.viewer` says whose roll each is
  and `EncounterTurnTaken.views` keeps the others' (D-119).
- **A character in play says how it reads** (D-119). `GET /campaigns/{c}/character` gains
  `reads`: for `uro-composable`, each rating's step, word and reading ("+3"), the same values a
  creation preview gives. A ruleset offers it through the optional `sheet_reads(sheet)`. A ruleset sets `Effect.player_view` to offer one. `EncounterTurnTaken`
  gains optional `target_id`, `out` and `player_view`.
- **The threat scale is the ruleset's** (D-116). The five danger words left the ruleset port and
  the default extractor prompt. A ruleset declares its own words and what they measure
  (`threat_scale()`); the extractor is asked in those words, and not at all without a ruleset or
  a scale. The three dice built-ins keep the same five words and prompt wording.
  `uro-composable` takes its scale from the definition's foe tiers: the standard five as before,
  or any words of its own (with optional `threat_measures` and `threat_examples`). A word from
  another game's scale is no hint at play time rather than an error. A pack under a definition
  with no foe tiers that gives an actor a `threat` is now refused at validate (it was accepted
  and ignored). `Engine(threat=)` gives an engine with no ruleset bound a scale, which
  `uro play --no-mechanics` uses.

## [0.22.1] - 2026-11-22

No migration, and nothing to change for embedders or clients.

### Fixed

- A client that drops the play socket during the handshake or while a frame is on its way to it
  (a page navigating away, a dev build mounting twice) no longer leaves a traceback in the
  server log. Nothing else changed: the socket was already gone.
- `uro-composable` refuses an action keyed `hold`: that is a fight's own move, and the two
  would have shared a name.

## [0.22.0] - 2026-11-22

Upgrading: finish or abandon any fight still open in a campaign that plays fights turn by turn
(v0.21.0's `encounters: "turns"`) before upgrading. `flee`, `defend` and `keep_cool` now do
something, so a fight with one of them already recorded no longer replays; it can only be closed
(`uro campaign encounter <campaign> --abandon`, after the upgrade too).

For embedders: an `EventStore`/`EngineStore` of your own returns joins in `open_encounters`' log
(an `EncounterJoined` payload among the turns), `append_fight_beat`'s `turns_seen` counts that
whole log, and the store gains `beat_records`. A ruleset plugin needs no change: the five new
hooks are optional.

Changed: `uro serve` runs one beat at a time per campaign. In a campaign playing fights turn by
turn, a second player attacking someone already in a fight joins it (it used to play as
free-roam), and the table's turn passes on from a holder whose fight waits on someone else.

### Added (D-115; Uro Loom request 24)

- **The chronicle says what each saved beat's commit said:** `commit_id`, `mode`, `checks` (a
  roll's `player_view` on the acting player's own character only), `created` and
  `threads_changed`, on `GET /campaigns/{c}/chronicle`, the world chronicle and `uro chronicle`.
  A reload, a reconnect or a What if no longer loses the rolls.
- **The table's turn moves on by itself** from a holder whose fight waits on another player.
- A world says which game it was written for: `ruleset_id` and `ruleset_config` on `GET /worlds`.
- `uro-composable`: a preview's `guidance` reads each rating (`ratings.<key>`: `step`, `word`,
  `reads`, `can_raise`, `can_lower`), and the `d20` resolver takes a `base`.

### Added (D-114; Uro Loom request 23)

- **A way out of a fight.** Each built-in offers a leaving action that can fail (`flee`,
  `get_clear`, `withdraw`), and one who gets away is neither wounded nor looted
  (`EncounterOutcome.fled`). `defend` and `keep_cool` now do something. A game can close a fight
  undecided: `Engine.abandon_fight`, `POST /campaigns/{c}/encounter/abandon` (operator),
  `uro campaign encounter --abandon`, the `encounter_abandoned` frame.
- **A known NPC without a sheet rolls its free-roam check** on a first sheet built from its hint
  (it used to be skipped). The sheet is for the roll; it isn't stored.
- **More than one player character in a fight** played turn by turn: a player joins by attacking
  someone in it (`EncounterJoined`); the fight says whose player it waits on
  (`encounter.participant_id`), that player acts whoever holds the table's turn, and a character
  who leaves a fight that goes on plays on. Optional ruleset hooks `join_encounter`, `standing`
  and `leave_encounter`.
- **`uro-composable`**, a fourth built-in ruleset whose whole game is its settings: a definition
  (ratings on a step scale, tracks, tags, modifiers, actions, choices, gear, encounter, foes) and a
  resolver (`d20`, `2d6` or `pool`). Examples in `examples/definitions/`; docs/06.
- **A ruleset described under given settings:** `POST /rulesets/describe`, `uro ruleset describe`;
  `GET /rulesets` entries list affordances.
- **A character preview says what is left** (`guidance`), and a build can give its character
  things to hold (a picked kit, kind `granted`). Optional ruleset hooks `creation_guidance` and
  `starting_holdings`.

## [0.21.0] - 2026-11-21

Upgrading: migrations 029 and 030 (`uro db migrate`). For embedders: an `EventStore`/`EngineStore`
of your own gains `inherited_ruleset_pin`, `character_frozen`, `amend_character`, `amend_sheet`,
`append_fight_beat`, `holdings`, `actor_spec`, `open_encounters` and `world_characters`;
`start_campaign` takes `ruleset_config` and `encounters`, and `create_world` takes `characters`.
Breaking: the built-in rulesets now refuse a character spec past a cap or with an unknown key
(they used to clamp or ignore it).

### Fixed

- A danger word the narration shows for an already-known person is recorded (`ActorThreatNoted`);
  before, only a brand-new person could take one, and people are usually named first (live pass).
- A proposed character's spec no longer carries `null` for the fields the model left out.

### Added (D-113, Uro Loom requests 20–22)

- Things a character holds from the start: `holdings` on campaign start and join (and a rebuild
  before the first beat), beside the world's starting gear; a ruleset may check them.
- Choices a ruleset leaves for a player (optional `pending_choices`/`answer_choice` port hooks):
  on the character view and `beat_committed.choices`; answered by
  `POST /campaigns/{c}/character/choices/{id}`, the socket's `choose` frame, `uro character choose`
  or `/choose`. Uro Basic's opt-in `ability_choice_on_level` setting uses it.
- Suggested characters in a world pack (`entities/characters.yaml`, `POST /worlds` `characters`),
  checked by the pack's ruleset, listed by `GET /worlds/{w}/characters` and `uro world characters`;
  start or join as one with `character: <id>`; backfill suggests three when a pack has none.

### Added (D-112, Uro Loom requests 11–19)

- A campaign may name its own ruleset and settings at start (validated, pinned for good); a
  campaign on a fork plays the game of the story it came from.
- Characters built from a spec at campaign start and join, refused with the ruleset's located
  problems; previews (`POST /worlds/{w}/character-preview`, `POST /campaigns/{c}/character/preview`);
  a build and name that can change until the first beat (`PATCH /campaigns/{c}/character`, then
  409); a player's own character and holdings (`GET /campaigns/{c}/character`); each ruleset's
  `spec_schema` on `GET /rulesets`. CLI: `--spec`, `--ruleset`, `--ruleset-config`, `uro character
  show|preview|propose|rebuild`.
- A character proposed by the model from a description (operator routes
  `.../character-proposal`), checked like a preview, saved nowhere.
- Actors may carry a spec and a danger word (`threat`) that their first sheet is built from: from a
  pack (checked against its ruleset) or, for a new person, from the extractor.
- Checks and fights see what each actor holds; starting gear may carry data.
- A check's player-safe part (`player_view`) on `beat_checks` and `beat_committed`, for the acting
  player's own character only.
- Fights played turn by turn for a campaign started with `encounters: "turns"`: an intent's
  `action`, `encounter_action_refused`, `beat_committed.encounter`, `GET /campaigns/{c}/encounter`,
  `/act` in `uro play` and `uro connect`. A fork taken mid-fight carries it.
- Optional ruleset port hooks: `spec_schema`, refusing a spec (`CharSpecError`), `CharSpec.threat`,
  holdings on checks and combatants, `CheckResult.player_view`. A ruleset without them still loads.

### Added

- Anthropic structured outputs (D-111): the planner and extractor send their JSON Schema, and the
  Anthropic adapter passes it as `output_config.format` to the models that take it. A schema the
  API refuses falls back once to plain JSON mode, and that connection stops sending one. For
  embedders: `CompletionRequest.json_schema` and `ProviderRouter.complete(json_schema=)`.
- `/openapi.json` declares every route's query parameters, JSON request bodies and the two token
  schemes (bearer header or `?token=`), so a generated client gets typed inputs (D-111).
- Every `branch` input takes a branch name or a branch id (`/log`, `/events`, `/state`, `/diff`,
  `/chronicle`, markers, campaigns, branch removal); `/log` replies with `branch_id` (D-111).

### Changed

- Anthropic models that think by default (every 5.x) get 12,000 more `max_tokens` on each call,
  so thinking can't truncate a stage's answer (D-111). Only tokens produced are billed.
- Places, actors and factions the extractor makes in play have `provenance: "emergent"`, like its
  threads (D-111). Rows made before stay `""`.
- `uro serve` no longer prints its tokens: each startup line shows a masked token and marks
  operator tokens (D-111).

## [0.20.0] - 2026-11-08

Upgrading: no migration. Current Anthropic models (Opus 4.7 and later, Sonnet 5 and 5.5, Haiku
5.5, Fable) now work as any role. For embedders, `ProviderError` gains `detail`, and
`POST /providers/{id}/test` replies with `model`.

### Fixed

- Current Anthropic models work (D-110): the adapter no longer sends `temperature` or a JSON
  prefill to models that refuse them (Opus 4.7 and later, Sonnet 5 and 5.5, Haiku 5.5, Fable;
  the prefill also on the 4.6 models). Older models still get both.
- A connection test with no model probes a model the connection is used with (the one bound to
  `default`, else another bound chat model, else a cheap model it lists, never simply the first
  in its list) and says which in `model` (D-110). A test that fails without an HTTP response says
  what failed (a dropped connection reads `ConnectError`).
- A failed provider call says why (D-110): the test's `detail`, and a failed call's recorded
  error, carry the HTTP status and the provider's own error type and message, never the key.

### Added

- An Anthropic role binding takes a reasoning effort (`low`…`max`), sent as
  `output_config.effort` (D-110).

## [0.19.0] - 2026-11-08

Upgrading: run `uro db migrate` (028: who made a place, a person or a faction). Existing rows read
`provenance` `""`, not recorded; no rebuild is needed. `uro serve` now refuses to start until it
has run. For embedders, an `EngineStore` implements `world_manifest`, and `create_world` takes
`description`, `content` and `manifest`.

### Added

- A world says what it is (D-104): `GET /worlds` returns each world's `description`, `tone` and
  `content` declaration. A pack's `[world]` takes an optional `description`, and `POST /worlds`
  takes `description` and `content`. The five shipped packs have a pitch each.
- A pack read without importing it (D-105): `POST /worlds/parse` and `uro world parse <pack>`
  return it as Uro reads it, as JSON.
- The world-rules grammar as data (D-105): `GET /rules/schema` and `uro rules schema` serve its
  JSON Schema, and `POST /rules/validate` and `uro rules validate` check a rule pack on its own.
- A pack can add to a prompt template instead of replacing it (D-106):
  `prompts/<template>.append.j2` renders after the default with the same context.
- A world keeps the manifest it was made from (D-104), so `POST /worlds/{w}/seed` and
  `uro world seed <world>` need no pack. A world made before this still takes its own pack.
- Backfill fills every gap (D-108): places, a faction, people, a conflict, tone and a past, one
  call per gap. Everything it invents is tagged `ai_backfill`: places, actors and factions now
  carry `provenance` on their events and state rows, a backfilled fact's claim has
  `origin=ai_backfill`, and the manifest's `backfilled` lists the dimensions filled. The
  preview returns every kind it made, and `create --backfill` tries an insufficient pack too.
  Run `uro db migrate` (028).

### Fixed

- A refused play socket's close code (4401, 4403, 4404) now reaches the client (D-107). Uro closed
  before accepting, so browsers saw 1006 and `uro connect` a handshake error. `uro connect` now
  says why it was refused.

### Changed

- `uro serve` refuses to start while the database is missing a migration this code ships
  (D-109), naming each one, instead of failing at the first write that needs it.
- For embedders (D-104): `create_world` takes `description`, `content` and `manifest`, and an
  `EngineStore` implements `world_manifest`. `World` has `description`, `tone` and `content`.

## [0.18.0] - 2026-11-04
Upgrading: run `uro db migrate` (027: two thread counters), then `uro db rebuild-projections` so
campaigns played before it count their past (it replays each branch and drops the snapshot cache;
run it while nothing is being played). For embedders, a `ThreadView` has `developments` and
`beats_live`, and a custom `ServerDeps.run_beat` may yield a `BeatMechanics` before its narration.

### Added
- **A new game in one call** (D-100): `POST /worlds/{w}/campaigns` with `own_branch: true` (and
  `uro campaign new --own-branch`) forks the world and starts the campaign on its own branch, so it
  can later be removed alone (`from` picks a marker or commit, `branch_name` the name).
- **The rules' answer before the story** (D-100): a `beat_checks` frame carries each check's
  outcome and whether a fight happened as soon as they resolve, before the narration.
- **A plot's lifecycle, for every game** (D-102): each thread counts the beats that brought it
  into play (`developments`) and the beats it has been live (`beats_live`), in the `threads` state
  section and `uro campaign pacing`. A game sets a plot's state itself:
  `POST /campaigns/{c}/threads/{t}/state` or `uro campaign thread-state`, and the world's rules
  react. Migration 027. Beats played before v0.16.0 record no threads, so they add no developments
  (they do count as beats live).
- **World rules can read a plot's counts** (D-103): a `thread_life` condition (`developments` or
  `beats_live`, compared to a number), so a world pack can wake a finale once a plot has run long
  enough. Guard such a rule with the finale's state: the counts only grow. Rule grammar v8; older
  packs are unchanged. A rule setting a thread to the state it already has now emits nothing.
- **A beat reports the plots it moved** (D-103): `beat_committed`, `uro play` and `uro connect` list
  `threads_changed`: every plot whose state moved during the beat (by the narration, the world's
  rules or the days passed), including a dormant plot a rule created.

### Changed
- **Snapshots are versioned** (D-102): one taken before this release lacks the new thread counts,
  so it is skipped and replay covers it (`uro db rebuild-projections` drops them; new ones form as
  play goes on). A branch diff no longer compares the counts.
- **English only, for now** (D-101): what is English-bound and what a game can already change is
  recorded; nothing changed.

### Fixed
- **CLI help keeps bracketed names**: `uro campaign pacing`, `uro world seed` and `uro ruleset
  list` showed `` where `[pacing]`, `[history.vocabulary]` and `[ruleset.config]` belonged (the help
  renderer read them as formatting tags).

## [0.17.0] - 2026-11-04
Upgrading: no database migration. For pack authors, `uro world seed` needs a `[history.vocabulary]`
and a fresh PC gets only the `[world] starting_gear` the pack names. For API clients, the seed
response says `groups`, not `dynasties`. For embedders, the store gains `delete_world`,
`delete_branch` and `world_starting_gear`, and `create_world` takes `starting_gear`. A custom
`ServerDeps.run_beat` may yield a `BeatResult` after its narration.

### Added
- **A non-fantasy example world, `worlds/halcyon`** (a 2091 deep-sea research station), and a
  live check that the engine holds the genre there (D-97): 0 of 58 narrations out of the setting.
- **A committed beat says what it did** (D-98): `beat_committed` now carries each check's outcome
  (the ruleset's grade, not its trace), the acting player's suggestions, the beat's mode (a fight
  or not), the in-fiction day, and the people, places, factions and plots it made. `uro play` and `uro connect` print them;
  `Engine.run_beat_stream(on_result=…)` hands an embedder the result.
- **Removal, for privacy** (D-99): `uro world delete`, `uro branch delete`, `uro campaign delete`
  (each needs `--yes`) and `DELETE /worlds/{w}`, `/worlds/{w}/branches/{name}`, `/campaigns/{c}`
  (operator-only). A world goes with everything it holds, including its metered model calls and
  its players' codex notes; a branch takes only the history it alone reaches; a campaign on
  `main` is refused.

### Changed
- **History seeding takes its words from the pack** (D-97; breaking for pack authors): a pack's
  `[history.vocabulary]` names the groups, leaders and calamities its past is made of. The engine
  ships none, so a pack without one can't be `uro world seed`ed. The shipped packs have theirs
  (Ashfall's seeding is unchanged). `/worlds/{w}/seed` returns `groups`, not `dynasties`.
- **More packs are runnable** (D-97): geography needs one place of any kind (a world may be one
  ship or one house), and power is a faction or an actor of tier 2+ (no ruler role words, so a
  tier-1 "ruler" with no faction no longer counts).
- **A fresh PC's starting gear is the world's** (D-97): `[world] starting_gear`, none if a pack
  names none (every PC used to get "a traveler's knife"; Ashfall still gives one).
- **A capitalized job title is never minted as a person** (D-97): "Operations supervisor" is a
  role, like "the guard". Place and faction names are unaffected.
- **`uro world new` takes `--pc`** (default "Player", was "Adventurer").

## [0.16.0] - 2026-11-03
Upgrading: no database migration. The pacing director is off unless a world turns it on, so a
game's narration is unchanged by upgrading (`worlds/ashfall` opts in). For embedders and pack
authors: an embedder's own store gains `world_pacing` (without it, the defaults) and
`create_world(pacing=)`; a reaction rule that filters `where` on a list or dict field is refused
at parse (it could never match); an imported bundle with an invalid `[pacing]` is refused.

### Added
- **Which plots went quiet, for every game** (D-95): the extractor now also reports which KNOWN
  threads a narration developed (`develops`, no extra model call), and each `BeatResolved` records
  them (`threads`). Read each live thread's beats since it came up with
  `uro campaign pacing <campaign>` or `GET /campaigns/{c}/pacing`.
- **An opt-in pacing director** (D-95, D-96; OQ-2's director half). A world that sets
  `[pacing] quiet_after = 25` (and optionally `every`, default 10) has the quietest plot named to
  the narrator in one line beside the player's action once it hasn't come up for that many beats,
  at most once every `every` beats; the beat records it (`paced_thread`). In a live A/B the
  narrator brought the plot back 44/80 times with the line and 0/80 without, and never overrode
  the player's action. Off by default: steering the story is the game's choice. The line is the
  prompt-pack template `pacing.j2`, so a world can reword or translate it; `Engine(pacing=…)` sets
  it per engine. `worlds/ashfall` opts in.
- **A primer for building a client on Uro** (`docs/22-building-a-client.md`): running it locally,
  the play loop over WebSocket, the bring-your-own-model settings screen, and what to design for.

### Changed
- **A world that opts in to the pacing director, with a campaign played before this release:**
  its older beats record no threads, so every live thread reads as quiet until new beats record
  them, and the first eligible beat names one.
- **For an embedder's own store:** `create_world` takes a `pacing` dict and `ProjectionQueries`
  has `world_pacing(branch_id)`. A store without `world_pacing` gets the defaults.
- **A reaction rule may no longer filter `where` on a list or dict field** (`BeatResolved.threads`,
  `ClaimRecorded.subject_refs`, …): it could never match, so it is refused when the pack is parsed.
- **An imported world bundle with an invalid `[pacing]` is refused**, as `create_world` refuses it.

### Fixed
- **`uro serve --admin-token` alone no longer also opens the default `local` token** (D-94). Two
  tokens for one player no longer pick the party arbiter, and an admin token alone may serve a
  public bind.

## [0.15.0] - 2026-11-03
Upgrading: no database migration. Two breaking changes. `uro serve` on any address other than
127.0.0.1 now needs `--token` (the default `local` token is guessable). An embedder that stamped
`external_cause` or `module_cause` on events those tiers can't make now gets a `ProvenanceError`:
commit them under its own (`system`) cause. A game that drives its own clock can now set `[clock]
from_intent = false` in `world.toml` and call `Engine.pass_time`. If you embed the engine with your
own `EventStore`, it gains `days_since_last_beat`, and `advance_day` takes `based_on_day=None`.

### Added
- **The narrator is told when days went by off-screen** (D-84). On the first beat after a time-skip,
  a game's `pass_time` or a time-skip fork, a line beside the intent says how many days passed since
  the turns it's shown. In a live A/B the narration treated the gap as passed 43/60 times with it,
  18/60 without, and never overrode the player's action.
- **Closed-tier provenance is checked** (D-89; breaking for embedders). The store and `import_world`
  refuse an event stamped `external` that Chronicler distillation can't make, or `module` that the
  rules gauntlet can't make. An embedder that stamped `external_cause` on its own events now gets a
  `ProvenanceError`: use its own (`system`) cause. A world whose log already holds such an event
  (committed before this) still exports, but this version won't import it.
- **A container image, published only when the owner runs it** (D-94). `docker build -t uro-server
  .` builds `uro serve`; the `image` workflow pushes it to ghcr on demand.
- **A game decides what moves its world's day** (D-80). `Engine.pass_time(campaign, days)` passes
  time in play: its own `TimeAdvanced`, the world's rules and agendas react, nothing rests. It's
  also `POST /campaigns/{c}/time-skip` with `"downtime": false` and `uro campaign time-skip
  --no-downtime`. A pack can set `[clock] from_intent = false` in `world.toml` so a player's words
  never move the day (the D-77 default stays on).

### Fixed
- **`uro serve` refuses a public bind without `--token`** (D-94; breaking for a public bind with no
  `--token`). With no `--token` it binds the guessable token `local`, fine on 127.0.0.1 and nowhere
  else.
- **Probes read the judge's verdict from its first word** (D-92). "not refused" counted as a
  refusal; each distinct planner/extractor model, and a separately bound dialogue model, is now
  probed, and a judge grading its own model is labelled self-judged.
- **Old facts aren't recorded again when a narration brings them back** (D-82). The extractor's
  KNOWN lists were built from the player's intent alone, so someone only the narration named had
  none of their facts there, and the extractor re-recorded them in new words: 14 restatements over
  60 callback narrations in a replay. Recall now covers the intent and the narration: 2.
- **`generate_population = true` is honest** (D-81). It means the world's people are made in play,
  so it now counts only while the instance's extraction policy lets play create actors; with that
  off, a pack that relies on it is refused as insufficient, saying why.
- **`scripts/extraction_replay.py` replays the campaign, not a longer fork.** It took the branch
  with the most beats, so a fork that played on past the campaign became the source; it now takes
  the played campaign's branch, and `--branch` picks one.
- **Rules triggered on `TimeAdvanced` fire** (D-80). No engine path that moved the clock ran them;
  now a time-skip, an intent's days and `pass_time` do, and a rule tells them apart by `reason`
  (`time-skip`, `play`, `game`, `operator`). A rule and an agenda can no longer share an id.

## [0.14.0] - 2026-11-02

Upgrading: no database migration. If you embed the engine with your own `EventStore`, implement
the new `advance_day` (compare-and-set on the branch's day; see the Postgres store). A custom
provider that reads the narrator's last user message as the player's intent should read the text
after the first `PLAYER_ACTION` (`uro_core.providers.base`).

### Added
- **The clock follows solo play** (D-77). An intent that passes whole days ("I sleep until
  morning", "I ride for two days", at most 3) moves the branch's day by its own `TimeAdvanced`
  commit after the beat, caused by the player, and the world's agendas fire on the days it crosses;
  a dry run shows it. It reads the intent with a closed English grammar, no model call: quoted or
  reported speech, plans, wishes, questions, a fight, a party's beat, a participant without a seat
  and `--bare` pass no day, and a skip or another advance during the beat wins.

### Changed
- **The narrator gets what it recalls beside the player's action** (D-78). The recalled earlier
  beats and the beat's direction now come in the final user message, before `PLAYER'S ACTION:`,
  under a header that asks for the specific name, object or words a callback refers to. The intent
  always follows the marker, so nothing a player types can pass for engine text. In a live A/B the
  narrator used the planted detail in 88% of callbacks against 58%. It is built in code, so a pack
  overriding `narrator.system.j2` gets it too.

### Fixed
- **A time-skip's agendas see the days it committed** (D-77). `agenda_tick` read the day before the
  skip took the branch lock, so an advance landing in between shifted the window its agendas saw.

## [0.13.0] - 2026-11-01

Upgrading: no database migration. Run `uro memory reembed` once (cents of embeddings), on the
worlds you play with the registry's embedder (`--world` to pick them): beat memories are now
embedded with the player's intent, and memories from earlier versions are recalled worse until
re-embedded. A world whose memories have another dimension is skipped and reported.

### Fixed
- **A rule file's misplaced section is refused instead of ignored** (D-76). `rules.yaml` reads only
  `rules` and `agendas.yaml` only `agendas`; an `agendas:` list written into `rules.yaml` was
  accepted and never ran. Any key a file doesn't read is now an error naming where it goes; if both
  files declare a `rules_api_version`, they must agree.
- **Semantic recall no longer loses its slots to recent beats** (D-75). It took the 4 nearest
  memories and then dropped the ones still in the recency window, so mid-scene it brought back 0–2
  older beats instead of 4.

### Added
- **Who knows whom, in a world pack** (D-76). An actor seed may list `knows: [...]`; import
  commits a `knows` edge each way, the relation rumors travel along. A ref to no actor is refused.
- **Ashfall's world moves while you're away** (D-76). A second region along the salt road, three
  actors, a rumor and two weekly agendas: across a time-skip the Saltborn feud heats up, a new
  plot surfaces, and word of a burned wagon travels two hops inland, into the next region, reaching
  a roadhouse as a rumor.

### Changed
- **Memories remember what the player did** (D-75). Each beat's memory is embedded as the
  player's intent with the narration, and still shown to the narrator as the narration alone. On
  a callback benchmark (7 planted facts, 21 callbacks, 172 memories), recall went from 18/21 to
  20/21. `uro memory reembed [--world W]` re-embeds older memories.

## [0.12.0] - 2026-11-01

Upgrading: no database migration. A client of `POST /campaigns/{c}/dry-run` now reads the history
pass as `caused_by.pass` (it was `history_pass`), and `GET /providers` writes a credential's
`last_refresh` as `…Z`. An embedder calling `run_gauntlet` directly passes `narration=` to get the
quoted-speech check.

### Added
- **Typed API responses** (D-74). Every HTTP route publishes its response shape in
  `/openapi.json`, so a client can generate its types (for TypeScript, `openapi-typescript`). The
  server validates each response against that schema, and every shape a handler builds by hand is
  strict, so the published shapes can't drift from the real ones. The wire is unchanged except for
  the fix below and one detail: a credential's `last_refresh` in `GET /providers` is now written
  `…Z` for UTC (it was `…+00:00`), like the token list.

### Fixed
- **Dry-run events spell the history pass `pass`** (D-74), as the stored event log and docs/12
  do; `POST /campaigns/{c}/dry-run` sent `caused_by.history_pass`.
- **A character's line is no longer recorded as fact** (D-73). When the extractor labels a claim
  as the narrator's but its words come from a character's quoted speech in the narration, the
  claim is recorded as testimony (`truth=unknown`), not canon. Seen with `gpt-4o-mini` as the
  extractor: "Old Weck knows the channels better than any living man", said by Mera, became fact.
  Only double quotes count, a short title-case quote is a name, and a fact the narrator's own text
  supports stays the narrator's.
- **Less atmosphere recorded as fact by small extractor models** (D-73). The extractor's prompt
  now ends with a short check: drop what only describes this moment, keep what would still be true
  in a month, and keep new news and plans a character reports (a retelling of a known claim is
  still left out). On replayed sessions, `gpt-4o-mini`'s atmosphere claims fell from ~24 to ~4–6;
  `gpt-5.6-luna` already recorded none, and still does with the check. Embedders calling
  `run_gauntlet` directly must pass `narration=` to get the quoted-speech check.

## [0.11.0] - 2026-11-01

Upgrading: run `uro db migrate` (migration 026 adds `reasoning_effort` to role bindings).

### Added
- **Play on your Claude or ChatGPT subscription through their CLIs** (D-72). Two new connection
  kinds, `claude_cli` (`claude -p`) and `codex_cli` (`codex exec`), run the installed, logged-in
  CLI once per call: no API key is stored, and `--base-url` may point at the `claude`/`codex`
  executable if it isn't on `PATH`. Every call runs with the agent's tools off (Claude Code's tool
  set emptied; each Codex tool feature disabled, checked against the installed Codex first), in a
  fresh empty directory, with the prompt on stdin and none of Uro's environment beyond what the CLI
  needs to find its login. A live check had an unlocked `codex exec` read a file outside its
  directory, so this is enforced rather than optional. Chat only; `codex_cli` doesn't stream.
  Measured live, a beat takes about twice as long as with the HTTP providers.
- **A reasoning effort per role** (D-71). `uro provider bind <role> <conn> <model>
  --reasoning-effort low`, or `reasoning_effort` on `PUT /providers/roles/{role}`. Measured on
  replayed sessions, the extractor at `low` was about 40% faster and kept the same key news; we
  recommend it there. Check a model accepts an effort with `uro provider test <conn> --model <m>
  --reasoning-effort low`. Sent by the Codex and OpenAI-style adapters (which then send no
  `temperature`); other kinds refuse it.
- **`beat_narrated`** (D-71). `uro serve` tells clients when a beat's story is complete, before it
  is extracted and saved, and `uro connect` gives the prompt back then. Live, the player could type
  again after ~6 s instead of ~14 s. An intent typed early waits until the beat is saved.
  Embedders: `Engine.run_beat_stream(..., mark_narrated=True)` yields `NARRATION_DONE` there.

## [0.10.0] - 2026-10-31

Upgrading: no database migration. The extractor can now retire a fact the narrator established
when the narration changes it (D-70); a custom store or embedder needs no changes.

Found in the third live pass (docs/16, "the third live pass").

### Fixed
- **The world can change state** (D-70). When narration changes something already established
  ("the seal snaps open"), the extractor marks the old claim as superseded: a fact the narrator
  itself established is retired to false and the new state recorded true. Before, the new fact
  was downgraded as a contradiction and the old one kept, so the next beats narrated a broken seal
  as intact. Authored, mechanical, external and rule-made facts can't be overturned this way.
- **Retracted claims are no longer narrated.** A claim marked false, including a rumor a world
  rule's `expire_claims` retired, used to reach the narrator as an "unverified rumor", or as
  something an on-stage character still believed.
- **`uro consistency`** no longer counts a fact a later change superseded as a failure.

## [0.9.0] - 2026-10-31

Upgrading: no database migration. Built-in rulesets gain a `danger` affordance each, and the
extractor no longer splits a known character seen somewhere new (D-68, D-69).

Found in the second live pass (docs/16, "the second live pass").

### Added
- **Every built-in ruleset rolls for physical danger** (D-69). A new `danger` trigger with one
  affordance each: Uro Basic `athletics` (STR), Uro Pool `endure` (might, normal), PbtA
  `act_under_pressure` (quick). Climbing, swimming, forcing a lock or rowing through a storm used to
  go unrolled, leaving the outcome to the narrator.
- **Ashfall talks about a failed check.** Its new rule turns a failed check into a rumor at the
  Brinehouse that the next scene there can bring up (`rules_api_version` 7).

### Changed
- **A place is not identity** (D-68, narrowing D-50). Two same-named people are distinct only when
  their factions differ. Someone seen somewhere new is the same person; before, an authored
  character placed in a different inn was created a second time. Among namesakes whose factions
  agree, a stated place still picks the one who is there. The same faction-only test applies to
  partial-name links.

### Fixed
- **A rumor recorded several times is shown once.** The narrator and the extractor list each
  statement once, however many copies a world rule has recorded.
- **Placeholders and common nouns never become entities.** A model's `"unknown"` or `"n/a"` is no
  longer stored as a place, faction or role, and a lowercase common noun ("the tavern") no longer
  creates a place or faction (it still links to a known one).

## [0.8.0] - 2026-10-31

Upgrading: run `uro db migrate` (migration 025 adds an `error` column to `llm_calls`).

Found in the first live run of v0.7.0 (docs/16, "the v0.7 live run").

### Added
- **Why a model call failed.** A failed call now records its exception types and any HTTP
  status, e.g. `ProviderError ← HTTPStatusError (HTTP 429)`, never the exception text (it can
  carry a credential). A cancelled call records `CancelledError`. `uro calls` marks it
  `FAILED:`, `GET /llm-calls` returns it, and `uro usage` and `GET /usage` count failures per
  stage.

### Changed
- **The extractor's instructions:**
  - News a character reports and stated plans are kept as testimony ("a woman came asking after
    you"); they used to be dropped as passing events.
  - Sayings and advice ("there's a kernel of truth in every rumor") are no longer recorded as
    claims, and a place needs a name ("the tavern" is not one).
  - `confidence` now means how sure the speaker sounds, so a hedged rumor is recorded as one.
  - News that raises a plot is also recorded as a plot thread, not only as a claim.
  - A claim names who or what it is about by the name the world already uses.
- **The extractor sees the latest claims** (the last 15 on the branch) as known, whatever they're
  about, so a fact said in new words a beat later isn't recorded again.
- **Backfill** writes a conflict in the world's own voice; it used to address "the players".
- **WebSocket (`/campaigns/{c}/play`):** an `intent` frame may carry an `id`; the frames that
  settle it (`beat_started`, `beat_committed`, `beat_failed`, `not_your_turn`, `proposal_opened`,
  `intent_rejected`) echo it as `intent_id`. Clients that send no `id` see no change.
- **Embedders of `uro-server`:** `create_app` now runs a lifespan and takes `startup=` and
  `shutdown=` async callables (that is how `uro serve` opens and closes its store). `on_event`
  hooks attached to the returned app still run, after `startup` and before `shutdown`.
- **Custom stores:** the store interface gains `recent_claims(branch_id, limit,
  exclude_origins=())`.
- **An in-place time-skip's `AdaptationApplied` scope** is `timeskip`; a fork's stays
  `fork-timeskip`.

### Fixed
- **A retold rumor no longer becomes fact.** The extractor now sees what the characters on stage
  already believe, as the narrator does. Before, a character retelling a third-hand rumor created
  a new claim they believed outright, beside the rumor and its trail back to the witness. Only an
  exact restatement is deduplicated structurally; skipping a reworded retelling is up to the model
  (it did, in the replayed live run).
- **`uro connect` waits for each beat** before prompting again. The prompt used to come back
  above the streaming narration, so it was easy to send an intent twice. Each intent carries an
  `id` the server echoes as `intent_id` on the frames that settle it, so another player's identical
  intent never releases yours. It also prints a rejected
  intent, which it used to ignore.
- **An in-place time-skip** (`uro campaign time-skip`, `POST /campaigns/{c}/time-skip`) records
  its reason as `time-skip`, not `time-skip on fork`.

## [0.7.0] - 2026-10-31

Upgrading: run `uro db migrate` (migration 024 adds three columns to `llm_calls`).

### Added
- **Live commits from anywhere (D-67).** `uro serve --nats URL` subscribes to what `uro outbox relay`
  publishes. It pushes every commit on a campaign's branch to that campaign's WebSocket clients, so
  a beat played through the CLI, another server or an embedder appears live, and so does a
  time-skip.
  - The new `commit` frame carries only the commit and its beats' narration, never raw events.
  - A server never echoes a beat to the campaign that played it; `beat_committed` now includes
    `commit_id`.
  - The server pushes only commits its own database made, read from that database. A message on
    NATS is never trusted, and the compose file now publishes NATS on localhost only.
  - The subscription reconnects after a NATS outage.
  - `uro connect` prints these commits.
- **Token counts, per-world usage, and the raw output of every structured call (D-66).**
  - **Tokens:** every LLM call is now recorded with the tokens its provider reported. The OpenAI,
    Anthropic and Codex adapters report them, and a custom provider that doesn't still works,
    metered without tokens.
  - **Per-world usage:** each call records the world and branch it served, so `uro usage` and
    `GET /usage` filter by `--world` / `--campaign`. The server used to answer that filter with a
    400.
  - **Raw output:** a structured call (extractor, planner, judge, backfill) stores its full response,
    readable with `uro calls --stage extractor` or `GET /llm-calls` (operator-only). A beat that
    committed less than its narration said can be diagnosed afterwards.
  - **Coverage:** metering moved into the provider router, so backfill, probe and `provider test`
    calls are metered for the first time (from the CLI whenever the database is reachable). A
    truncated Anthropic response stores the text that came back.

## [0.6.0] - 2026-10-31

Upgrading: no database migration this release. Worth knowing before you upgrade:
- **Custom rulesets (breaking).** If you embed Uro with your own ruleset, the ruleset interface
  changed; see Changed. An old ruleset is refused with the missing pieces named.
- **d20 worlds.** A player character who wins a fight now gains a level, which restores hit points.
  Set `[ruleset.config] levels_per_win = 0` to keep the old behaviour.
- **Free-roam checks.** They now commit their outcome (`CheckResolved`) and any change to the
  acting character's sheet.
- **Commit ids.** The CLI prints them in full.

This release closes the gaps between the CLI and the server (D-60) and makes rulesets customizable
per game: settings, fight and downtime rules, check events, and plugin rulesets (D-61 to D-65).

### Added
- **Ruleset plugins (D-65).** A game can install its own ruleset as a Python package that declares
  an entry point in the `uro.rulesets` group; the CLI and `uro serve` then play worlds that declare
  it. Each plugin is checked against the port's contract (its id, the new `RULESET_API_VERSION`,
  every method). One that fails is listed by `uro ruleset list` and `GET /rulesets` with the reason
  and refused, and it can never replace a built-in. `examples/plugins/uro-coinflip` is a complete
  example; docs/06 has "Writing a ruleset plugin".
- **Check outcomes are events, so world rules can react to them (D-64).** Every free-roam check now
  commits `CheckResolved` (the actor, the affordance, the outcome in the ruleset's own words, the
  roll's trace). A pack's `rules.yaml` can trigger on it: "every failed check raises the heat" is
  `trigger: {event: CheckResolved, where: {outcome: failure}, per_event: true}` plus
  `adjust_counter`. Without `per_event` a rule fires once per beat, however many checks failed. This
  was the missing half of Seventh Vault's heist alarm.
- **Characters advance from fights and rest in downtime (D-63).** The ruleset gains two hooks: a
  fight's end and a stretch of downtime. Each built-in applies its own rules, sized by the world's
  settings:
  - **d20:** a PC still standing on the winning side gains a level, which restores hit points
    (`levels_per_win`, `heal_on_level`);
  - **Uro Pool:** a PC still standing earns a milestone (`milestones_per_fight`), and a day of
    downtime clears strain (`rest_days`);
  - **PbtA:** each move a PC missed in a fight marks XP (`xp_on_conflict_miss`).

  Only player characters advance. Every time-skip, on the server or the CLI, for a campaign or a
  fork, now runs under the campaign's own ruleset and settings.
- **Per-game ruleset settings (D-62).** A world pack's `[ruleset.config]` used to be parsed and then
  silently dropped. Now it is stored with the world and reaches every ruleset built for its
  campaigns, on the CLI and the server. Each built-in's numbers are settings that default to the
  rules as written: Uro Pool's push strain, strain limit, triumph marks, milestones per advance and
  trait cap; PbtA's XP on a miss, XP per advance and stat cap; Uro Basic's level cap. An unknown or
  invalid key fails `uro world validate`, import and world creation, naming the ruleset.
  `uro ruleset list` and `GET /rulesets` show every setting and its default, and `POST /worlds`
  takes `ruleset_config`.
- **Free-roam checks change character sheets (D-61).** A check that changes its actor's sheet now
  commits the change as `SheetUpdated` in the beat. A pushed Uro Pool check costs +1 strain, which
  the trace had always claimed while the sheet never moved. A PbtA miss marks XP (advance by
  failing), so enough misses raise the weakest stat. A d20 check changes nothing. The port's
  `CheckResult` gains an optional `sheet`, and each ruleset applies its own rules. A second check in
  the same beat sees the first one's result, and a fight in the same beat starts from the checked
  sheet. Only the acting player character's sheet takes a check's consequences: another player's
  character is never rolled for in your beat, and an NPC's check is reported but changes nothing.
  Fights and downtime got their own rules in D-63.
- **The server can start a campaign on any branch.** `POST /worlds/{w}/campaigns` takes an optional
  `branch` (a name or id, default `main`), like `uro campaign new --branch`. Before, every REST
  campaign started on `main`, so a branch forked over the API could not be played.
- **CLI read commands matching the server's reads.** The CLI could list neither worlds nor campaigns,
  and showed no state; a campaign id was visible only when it was created. New: `uro world list`,
  `uro campaign list [--world]`, `uro campaign show`, `uro state <campaign> [--sections]`,
  `uro chronicle <campaign>` (or `--world W --branch B`), `uro events <world>`,
  `uro show <world> <commit>`, `uro usage` and `uro ruleset list`. These read the database directly,
  like `uro log`, so they show every section, including the operator-only ones.
- **Branch diff on both surfaces.** `diff_branches` (docs/18 B5) had no CLI command or endpoint.
  New: `uro branch diff <world> <a> <b>` and `GET /worlds/{w}/diff?a=&b=` (operator-only, D-45,
  since the rows include claim truth values and sheets).
- **Operators can list tokens and revoke a player's access.** Revoking needed the raw token, which only
  the player holds (the server stores a hash), and nothing listed tokens. New:
  `GET /campaigns/{c}/tokens` and `uro token list` (metadata only; a player sees only their own),
  and revoke by participant (`{participant}` on `/tokens/revoke`, `uro token revoke --participant`).
  A revoke closes the revoked player's open sockets at once, so they leave the turn ring. Their PC
  stays seated, and a launch `--token` can't be revoked.
- **CLI commands for the server's admin writes.** The CLI now covers:
  - `uro extraction-policy show|set` (D-49);
  - `uro provider enable|disable|refresh|test`;
  - `uro provider credential add`;
  - `uro provider reload`, which asks a running server to pick up registry edits;
  - `uro campaign time-skip`, which advances the campaign's own branch (the CLI could only skip time
    by forking);
  - `uro campaign outcome <bundle.json>`, which records a Chronicler outcome through the same gate as
    the endpoint.

  Connection refresh and test moved from the server into core (`refresh_connection_models`,
  `probe_connection`), so both surfaces run one implementation.
- **API keys can be rotated, and a connection relinked.** No layer could change a connection's key:
  you had to add a new connection and rebind every role. New:
  - `PATCH /providers/credentials/{id}` and `uro provider credential rotate` replace a key in place,
    and every linked connection uses the new one;
  - `PATCH /providers/{id}` with `auth_id` (`null` to unlink), and `uro provider link|unlink`, change
    which credential a connection uses.

  A running server picks either change up on reload.
- **World state at any past commit.** `GET /worlds/{w}/state?at=<commit|marker|prefix>` (or
  `?branch=` for a head) and `uro state --world W --at REF` show the projections as they stood
  then. `store.state_at` runs the same materialization a fork uses, in a transaction that is always
  rolled back, so it writes nothing and matches what a fork at that commit would start from.
- **One server hosts every ruleset.** `uro serve` played only the ruleset it was started with and
  refused other campaigns. Each campaign now plays under the ruleset it pinned, as with `uro play`;
  `--ruleset` only sets the default for unpinned campaigns. Other rulesets run on sibling engines
  (`Engine.with_ruleset`) that share the router, so a reload reaches them, and the per-branch react
  locks, so counter writes stay serialized (D-34).
- **The server can import a world pack and seed its history.** `POST /worlds/create` (a `.zip` of the
  pack, `?backfill=true` to AI-fill gaps first) and `POST /worlds/{w}/seed?seed=N`, both
  operator-only. Before, only the CLI could import a pack: over the API a world couldn't come from a
  pack, carry its ruleset, or get a history. Both surfaces now share one core path,
  `uro_core.worldpack.create`. Seeding checks that the pack is the world's own (by name), so
  another pack's history can't be layered onto it.
- **A world created without a pack can choose its ruleset.** `POST /worlds` takes `ruleset` (and an
  optional `ruleset_version`), and `uro world new` takes `--ruleset`. Unknown ids are refused. Before,
  only an imported pack could pick a ruleset.
- **`GET /version`** reports the server's `uro-server` and `uro-core` versions, so a client knows what
  it's talking to. It requires a token; `/healthz` still reveals nothing.
- **A commit reference can be a unique id prefix.** Anything that takes a commit (fork `--at`,
  `uro show`, the fork endpoint) accepts a prefix of 6 or more characters. An ambiguous prefix is an
  error, never a guess.
- **`uro provider credential rm <id>`.** Deleting a connection keeps its credential (one credential
  can back several connections), and the CLI had no way to remove one; only the operator API did.
  The command refuses a credential that a connection still uses, naming those connections. With
  `--force` it deletes the credential anyway, and those connections become unauthenticated rather
  than deleted. `uro provider rm` now says the credential stays.

### Changed
- **For embedders with their own ruleset (breaking).** The ruleset port changed:
  - a registry factory now receives the world's settings, `factory(config)` (D-62);
  - a ruleset declares `api_version = RULESET_API_VERSION` (D-65);
  - it implements `config_schema`, `conclude_encounter` and `downtime` (D-62, D-63);
  - its `id` must equal the id it is registered under.

  `registry.resolve` and the `Engine` both check this, so an old ruleset fails at construction with
  the missing pieces named, never mid-fight.
- **`uro serve --ruleset`** sets the ruleset only for campaigns that name none. Those are legacy
  campaigns, since a campaign started today pins its world's ruleset; every pinned campaign plays
  its own.

### Fixed
- **A PC seated over the server now gets the same starting gear as one seated by the CLI** (a
  traveler's knife, which a lost fight can loot). REST-created and REST-joined PCs started with
  nothing. The default lives in one place, `uro_core.timeline.models.STARTING_GEAR`.
- **A revoked token stops acting on an open socket.** Auth was checked once, before the WebSocket
  was accepted, so a revoked player kept playing until they disconnected (a residual D-39 named).
  The revoke now closes the socket, and every message re-checks the token as well.
- **A campaign can't adopt another player's live PC.** `start_campaign` had no guard against
  adopting an actor that is an active PC of another campaign on the same branch (`bind_pc` did).
  The server's new `branch` parameter widened this to every branch. A binding a fork copied in is
  history on the fork and stays adoptable, which is how the meteor test's "continue" leg works.
- **Smaller fixes from the review:**
  - a broken YAML file in a pack is a pack error (a 400), not a 500;
  - `GET /worlds/{w}/commits/{ref}` takes a prefix or marker, like `uro show`;
  - the CLI refuses an ambiguous world name and lists the ids; `uro world seed` gains `--world`;
  - an OAuth credential can't be rotated with an access token alone, since its old refresh token
    would restore the old login;
  - `uro state <campaign> --at` is refused instead of silently ignored;
  - a missing `campaign outcome` bundle is a usage error, not a traceback.
- **Backfill and probe use the reloaded provider.** After `POST /providers/reload` the engine
  switched to the new connections, but the server's backfill and probe kept the router captured at
  startup. They now read the engine's current router, via the new `Engine.router` property.
- **The admin PATCH endpoints no longer turn `"false"` into true.** `PATCH /providers/{id}` and
  `PATCH /extraction-policy` coerced values with `bool()`, so the string `"false"` enabled a
  connection or turned a category on. A non-boolean is now a 400.
- **The CLI prints full commit ids.** `uro log`, `uro branch list`, `branch mark`, `campaign end` and
  `world seed` printed 8 characters. Commit ids are ULIDs, whose first 10 characters are a
  millisecond timestamp, so 8 characters matched every commit made in the same second: the printed id
  was often ambiguous and couldn't be used to fork from.

## [0.5.0] - 2026-10-30

Upgrading: run `uro db migrate` (migration 023 adds the outbox table; commits made before it are not
queued). Existing rule packs keep working — the new grammar is `rules_api_version: 7`, opt-in. The
NATS relay is an optional extra: `pip install 'uro-core[nats]'`. Extraction behaves differently in
ways you may notice in play (fewer duplicate threads and claims; partial names link to the entity
they mean) — see Changed and Fixed below.

### Added
- **Play can resolve the plots it created (D-52).** A thread play created (emergent) used to stay
  open forever, even after the story answered it — Solara's "fleeing figure" stayed live after it
  turned out to be Tavi. The extractor now sees each known thread's id and may list in `resolves`
  the threads the narration settles; the gauntlet moves a live (`active`/`offered`) EMERGENT thread
  to `resolved` and drops anything else — authored threads (which can drive pack rules) stay with
  their author and the Reaction Layer. A resolved thread stops being shown as known. Live: a
  scripted session resolved its missing-girl thread at exactly the beat she was found, and
  replaying three recorded stories resolved nothing. `scripts/relational_live.py --scenario
  resolution` reproduces it.
- **Computed counter writes in rule packs (D-53).** `set_counter.value` and `adjust_counter.delta`
  can now be an integer expression over other counters, so a pack can author an economy
  (`gold += holdings * 5 - upkeep * strength`) on engine-owned state that forks with the world,
  instead of in game code that doesn't. An expression is structured data — a literal, a counter
  read, or `add`/`sub`/`mul`/`div`/`mod`/`min`/`max` — capped at 32 nodes and depth 6; a zero
  divisor or an oversized value drops the write (audited) rather than guessing. Reads see earlier
  writes in the same pass. `rules_api_version: 6`; older packs are unchanged.
- **Counter thresholds react in the same pass (D-54).** A rule can now trigger on
  `CounterChanged`, so "when tension reaches 2, the war starts" fires in the same reaction pass
  (or downtime tick) that raised the tension, instead of a beat later. Such rules run in a bounded
  cascade — at most 3 extra hops, after which further firing is dropped and logged — and only
  CounterChanged-triggered rules take part, so existing packs behave exactly as before.
  `rules_api_version: 7`.
- **A third built-in ruleset, Uro Pool (D-55).** An original d6 dice-pool system: roll a trait's
  dice against a difficulty-set target and count marks (fail / success / triumph), push a failed
  roll once at the cost of strain, take wounds that shrink every pool, and fight in simultaneous
  exchanges where everyone commits before the round resolves. Bind it with `ruleset = "uro-pool"`;
  `worlds/brinehold` is an example pack. (Checks don't change sheets in any ruleset yet, so a
  check-time push is recorded but its strain isn't kept; in encounters it is.)
- **Partial names resolve to the entity they mean (D-56).** "Aldren" now links to an existing
  "Ser Aldren Voss", "Captain Tobin" to "Tobin Reave", "the Veyrs" to "House Veyr", instead of
  minting a duplicate — but only when exactly one entity matches and stated affiliations agree, so
  "Hessa" with two Hessas around stays unlinked, and "Iron Order" never merges with "Iron Fist". An
  actor link is recorded as an alias (`EntityAliasAdded`, now implemented), which recall also uses.
  The planned embedding index was measured first and dropped: name embeddings scored two
  different people higher than one person's own name variants.
- **Committed beats can be published to other processes (D-57).** Every commit now also writes a row
  to a transactional outbox (migration 023) in the same transaction, and `uro outbox relay --nats
  URL` publishes pending commits — with their events — to NATS JetStream on `uro.<world>.<branch>`
  (install `uro-core[nats]`; `docker compose --profile nats up -d` runs a local server). Delivery is
  at-least-once, and JetStream drops a re-sent commit. `uro outbox status` shows what's pending.

### Changed
- **The extractor stops re-recording what it already knows (D-51, live-tuned).** In the two
  post-D-50 live sessions, the same plot became a new thread almost every beat (14 emergent threads
  for ~3 real plots — "something beneath the canoe" ×8) and known facts were re-committed verbatim
  ("Tavi has a bracelet." 4 times verbatim, plus once reworded). The extractor now also receives
  **KNOWN FACTIONS** and **KNOWN THREADS** alongside the known actors/places/claims; the prompt
  forbids restating any of them, narrows a thread to a story-level plot (a passing scare counts only
  once the characters act on it), treats a scene event ("a figure fled") like a passing moment
  unless it leaves a lasting change, and captures a self-introduction by naming the actor rather
  than as a claim. As a structural backstop the gauntlet drops an **exact** restatement — a claim
  with the same wording (case, spacing, trailing punctuation folded), subjects, and truth as an
  existing one, or an identical thread; same-beat repeats collapse too. A dialogue restatement still
  records the speaker's belief (in the existing claim), and a narrator confirming a rumor still
  commits. Reworded restatements are only prompt-guarded — there is deliberately no similarity
  merge. Replaying the recorded Solara narration through the tuned extractor on the same model:
  threads 10 → 0–1 (its one borderline plot varies run to run), claims 17 → 5, exact claim
  repeats 3 → 0 (Tamriel: threads 4 → 1). The new `scripts/extraction_replay.py` runs such a
  replay for any played world.
- **Role nouns are never minted as actors (D-51).** A live session that names factions and places
  (`scripts/relational_live.py`) showed the model creating actors from descriptions ("the guard",
  "the barkeep" — 3 of 4 actors) despite the prompt; under D-50's relational identity a
  description becomes a name key, so a different Riverwarden merged into "guard" and took a
  wrong location. The gauntlet now refuses to MINT an actor whose name is all-lowercase once its
  article is stripped ("the Duke" and scripts without letter case pass; an existing actor known
  by that alias still links). Facts about such a figure still record as claims; an unnamed
  dialogue speaker's testimony keeps its claim but no longer gets a belief. The prompt also sets a
  place's `parent` only when the prose states it. On replay that session's edges went from 5
  (2 wrong) to 2 (both right).

### Fixed
- **One `null` field no longer discards a whole beat's extraction (D-51).** The extractor's
  response was validated as a single object, and the D-50 affiliation fields (`member_of`,
  `located_in`, `parent`) plus `role`/`description` rejected `null` — exactly what a model writes for
  a key the prompt marks "(optional)", and unchecked on providers without structured output (e.g.
  Codex). One such null silently dropped every actor, place, thread, and claim for that beat.
  Parsing now salvages per item: a null takes the field's default and a malformed item is dropped
  on its own (logged); only a response with no JSON object at all triggers a re-ask.
- **LLM-call metering records the model.** `llm_calls.model` was never filled in, so `GET /usage`
  grouped every call under a null model. Each metered call now records the model serving its
  stage (the provider adapters expose it; a custom provider without a `model` attribute still
  records null). Token counts are still not recorded.
- **Extraction failures say what came back.** A narration-only fallback (an extractor response
  still unparseable after re-asks) now logs the first 500 characters of the last response, and a
  dropped malformed item logs its content — previously a lost beat couldn't be diagnosed. The docs
  (07/08/13) no longer claim `llm_calls` stores responses or tokens.
- **Extraction fails closed on trust fields (D-58).** Per-item salvage (D-51) had let a `null`
  `provenance` take its default, so an NPC's line with `"provenance": null` committed as narrator
  canon. A null provenance now means dialogue when a speaker is named (otherwise the claim is
  dropped), and a null `durable` means not durable.
- **Partial names no longer fuse relatives into a known character (D-58).** "Mira's mother" was
  linking to Mira — even a player character — and "Vel Market" to Vel. A mention now links only to
  a longer known name containing all its words, a possessive or a conflicting title ("Lady Crowe"
  vs "Lord Haldane Crowe") never links, and honorifics count only as leading titles. Trade-off:
  "Riverkeep fortress" now becomes its own place.
- **Restatements no longer erase or launder (D-58).** A character repeating a known rumor kept
  overwriting their belief, losing who they heard it from and how unsure they were; repeating a
  fact minted a duplicate claim; repeating a module rumor folded the claim into it, so rumor expiry
  could retract it. All three are fixed, and a plot that ended may now recur in the same words.
- **Rule-pack counter fixes (D-59).** A counter write that doesn't change the value no longer
  emits an event, so a rule that caps a counter can't re-fire itself until the cascade limit; a
  plain number in `set_counter`/`adjust_counter` clamps again as it did before computed writes
  (only expressions fail closed); and `$trigger.<field>` outside a `for_each` — where it was never
  substituted and silently became a literal reference — is now rejected when the pack loads.
- **Encounters report every strike, and a double knockout has consequences.** The encounter
  runner kept only the first effect's description per turn, so in Uro Pool's simultaneous rounds
  the other fighters' strikes never reached the narrator; it now keeps them all. A fight where both
  sides go down (now possible) wounds everyone who fell and loots nothing, and narrates "both sides
  fall". Uro Pool's checks now use their difficulty (investigating is hard, holding firm easy) —
  before, every check rolled against the same 4+.
- **The outbox relay keeps running (D-57 follow-up).** `uro outbox relay` exited on its first
  publish error, stranding every world's commits; it now logs, backs off (up to 30s) and retries
  (`--once` still exits non-zero). `--batch 0` is rejected instead of spinning, and a JetStream stream
  that doesn't capture the subject prefix is refused at connect rather than failing every publish.
  The docs no longer promise global ordering: a single relay keeps each branch in commit order.

## [0.4.0] - 2026-10-30

0.3.0 was cut as a GitHub Release but never published to PyPI, so on PyPI this release follows
0.2.0 directly — see the [0.3.0 release notes](https://github.com/cupskeee/uro/releases/tag/v0.3.0)
for everything else it brings (the HTTP management surface and the D-47 model-connection registry).

### Added
- **Emergent world-building is now RELATIONAL (D-50).** Extending D-49: the extractor also proposes
  **factions** and **threads**, and — the core idea — actors/places carry **affiliations** (an actor
  is `member_of` a faction and `located_in` a place; a place has a `parent`). The gauntlet
  **cascade-creates** any named faction/place that doesn't exist yet and wires the `member_of`/
  `located_in` **edges** (populating the graph from play). Dedup is now **relationship-aware**: two
  same-named actors of *different* houses stay **distinct** (fixing the false-merge in name-only
  dedup), while a bare later mention links and *enriches*; factions dedup by name; **threads never
  dedup**. The extraction policy gains `extract_factions` + `extract_threads` (migration 022, default
  on — `extract_factions` also gates the actor→faction cascade). Structural whitelist unchanged
  (only creations + `member_of`/`located_in` edges, never a mutation/death). ⚠️ This widens what the
  model invents most — expect a prompt-tuning pass against live play.
- **Opt-in NPC-speech routing via the `dialogue` role (D-48).** Previously the beat pipeline only
  ever called the `narrator` — it wrote the whole scene including NPC quoted speech, and the
  bindable `dialogue` role was never invoked. Now a beat the planner classifies as `dialogue`
  routes its narration through the **`dialogue` model when that role is explicitly bound** (so you
  can point NPC conversation at a character-voice model); unbound → the narrator does everything
  (feature off by default). Combat and no-plan beats always stay on the narrator, and dialogue beats
  now show up in usage telemetry under the `dialogue` stage.
- **Router announces whether semantic memory is on (review).** `build_router_from_registry` now logs
  at serve-start/reload whether the `embedder` role resolves to an embedding-capable provider — and
  **warns loudly** ("semantic memory is OFF") when it resolves to a chat-only provider (codex/
  anthropic, directly or via the `default` fallback), instead of embeddings failing silently every
  beat. Bind `embedder` to an openai/local connection to turn long-range recall back on.
- **Emergent Place extraction (D-49).** The extractor now proposes **places** as well as actors +
  claims: a named, standing location the scene is set in or travels to (a tavern, a town, a ruin)
  becomes a `PlaceCreated` entity in `proj_places`, deduped by canonical name against existing
  places and within the beat — exactly like emergent actors. Previously places only came from an
  authored world pack, so a blank `uro world new` world left `proj_places` empty even as the fiction
  named locations. The whitelist stays structural (actors/places/claims only — no damage/death); a
  place is a benign `site` creation.
- **Per-category extraction policy (D-49).** An instance-level, DB-backed policy (migration 021,
  off the event/branch axis; operator-only `GET`/`PATCH /extraction-policy`) gates which EMERGENT
  categories play may create — **Actors / Places / Claims** — default all-on (a pre-existing instance
  is unchanged). The gauntlet enforces it structurally: a disabled category commits nothing even if
  the model proposes it. Disabling `extract_claims` also drops beliefs and degrades recall (the
  engine relies on them) — the forthcoming Loom toggle UI disclaims this. Threads/Factions remain
  authored-only (from world packs); no emergent extractor, so no toggle.
- **Codex (ChatGPT-subscription) provider — engine (D-47).** A new `codex` provider kind that
  authenticates via OpenAI's OAuth **device-authorization** flow (a consumer ChatGPT login, not an
  API key) and does inference against the ChatGPT backend's **Responses API**
  (`chatgpt.com/backend-api/codex`). `providers/codex_auth.py` implements the device-code request →
  poll → token exchange → refresh lifecycle (PKCE is server-managed; the verifier returns from the
  poll); `providers/adapters/codex.py` translates uro's message list into the Responses
  `instructions`+`input` shape and parses its SSE, with a forced-refresh retry on 401. The registry
  gains a refresh-capable `CodexTokenSource` (persists rotated tokens via a new
  `update_credential_tokens`) for the router path. Codex can back chat roles (narrator/planner/
  extractor/default) but NOT the embedder (the backend has no embedding endpoint). ⚠️ Unofficial:
  this uses Codex's public client id against a consumer subscription and may breach OpenAI's terms;
  endpoints/client-id/User-Agents are env-overridable (`URO_CODEX_*`). The server device-flow
  endpoints and the CLI login ship in this release too (below).
- **Codex provider — server device-flow endpoints (D-47).** Two operator-only routes drive the
  OAuth login over the API: `POST /providers/codex/start` (optional `{name}`) mints a device code
  and returns `{login_id, user_code, verification_uri, interval, expires_in}` to display; `POST
  /providers/codex/poll {login_id}` returns `{status:"pending"}` until the user approves, then
  exchanges the grant and creates a codex credential (`auth_mode=oauth_device`) + connection (with
  discovered models; a failed connection insert rolls the credential back), returning
  `{status:"connected", connection_id, ...}`. Pending
  logins live in an in-memory store keyed by an unguessable handle (single-process; a multi-worker
  deploy would need shared state). No token is ever returned to the client.
- **Codex provider — `uro provider codex-login` CLI (D-47).** Connects a Codex provider from the
  command line via the OAuth device flow: prints the code to enter on the authorization page (and
  opens it in a browser unless `--no-browser`), polls until you approve, then stores the encrypted
  credential + a `codex` connection (with discovered models) directly in the registry — no running
  server needed. `--name` labels the connection.
- **`.env` support.** The `uro` CLI auto-loads a `.env` from the working directory at startup
  (via `python-dotenv`, `usecwd=True`), so `URO_SECRET_KEY` / provider keys / `URO_DATABASE_URL`
  need only live in `.env` rather than be exported by hand. An already-exported env var still wins
  (dotenv never overrides). A committed `.env.example` documents the vars (incl. the Fernet-key
  one-liner for `URO_SECRET_KEY`).

### Changed
- **Raised dependency floors.** `uro-core` now requires `pydantic>=2.13.5`, `uro-server`
  `fastapi>=0.141.1`, and `uro-cli` `typer>=0.27.2` plus the new `python-dotenv>=1.0` (for `.env`
  support). Tooling moved to ruff 0.16 (its formatter now skips Markdown, so docs keep their
  hand-aligned code samples).

### Fixed
- **Codex inference: drop parameters the restricted backend rejects (D-47).** The live test surfaced
  `HTTP 400 — {"detail":"Unsupported parameter: max_output_tokens"}` — the codex `/responses`
  endpoint is a *subset* of the standard Responses API and 400s on parameters it accepts. The adapter
  now sends only the working-reference fields (model + instructions + input + stream + store): the
  `max_output_tokens` output cap is dropped, and json_mode no longer sends a `response_format`/
  `text.format` (structured output for the planner/extractor rides the prompt + parse-salvage).
- **Codex inference: send `chatgpt-account-id` + surface backend errors (D-47).** The first live
  Codex test (`✗ codex:gpt-5.6-terra failed (ProviderError)`) exposed two gaps. (1) The modern
  ChatGPT Codex backend requires a `chatgpt-account-id` header to route the request to the
  subscription's account; it's now derived from the access token's `https://api.openai.com/auth`
  claim and sent (omitted if the token doesn't carry it). (2) A rejected Responses call was opaque —
  the adapter now reads the backend's **error body** (safe — the token is only in the request
  header) and includes it in the `ProviderError`, and the `test` probe surfaces that detail for
  codex (its adapter builds the message token-free), so a failure says *why* (`HTTP 400 — …`) instead
  of a bare `ProviderError`.
- **OpenAI o-series reasoning models (o1/o3/o4-mini/…) were rejected by the adapter.** The
  `openai_compat` adapter hardcoded `temperature` and `max_tokens` in every request, but o-series
  reasoning models 400 on both (they require `max_completion_tokens` and accept only the default
  temperature). Binding e.g. `default → o4-mini` failed its `test` probe — and would have failed
  real beats — on a perfectly valid key. The adapter now detects reasoning models by the `o<digit>`
  naming convention (including gateway-namespaced ids like `openai/o4-mini`) and, for them, sends
  `max_completion_tokens` and omits `temperature`; ordinary chat models (gpt-4o, local, etc.) are
  unchanged. The `test` probe's output cap is also raised from 1 to 256 (a ceiling — free on a chat
  model, but a reasoning model spends the budget on hidden reasoning before any output). Caveats:
  gpt-5 variants are not matched (their chat variants share the name; contract unverified); a
  reasoning model bound to a low-temperature role (extractor/planner) runs at the model's default
  temperature since the role temperature can't be honored; and the oldest o1-preview/o1-mini also
  reject the `system` role and json-mode `response_format`, which is not yet remediated (so those
  two on the extractor/planner can still 400 — o3-mini/o4-mini accept both).
- **Provider `test` picked a bad canary model (D-47).** The connection-level `POST /providers/{id}/test`
  probe, when given no model, no longer implicitly uses the head of the discovered list — that list
  is returned SORTED, so an OpenAI connection led with `babbage-002`, a legacy base-completion model
  the chat-probe can't call, giving a spurious `✗ failed (ProviderError)` on a perfectly good key.
  A new `_default_probe_model` prefers the provider's known-good chat default (`gpt-4o-mini` etc.);
  `local`/`openai_compat` (no reliable pinned default) fall back to their own first discovered model.

## [0.3.0] - 2026-07-21

### Fixed
- **D-47 pre-release holistic-review hardening (2 HIGH + 3 more).** A system-wide adversarial review
  of the whole model-connection registry (slices 1–4 + Loom) found: **(HIGH) a plaintext key could
  leak** — a stored credential with an embedded CR/LF makes httpx raise `Illegal header value
  b'Bearer sk-…'`, whose text was interpolated into the `refresh` 502 detail and the `test` 200 body
  (rendered in the browser); now credentials are sanitized at ingestion (surrounding whitespace
  stripped, an embedded CR/LF → 400) and the refresh/test error surfaces report only the exception
  *type*, never raw provider text. **(HIGH) a defaultless router crashed every beat** — binding a
  role but not `default` built a router with `default=None`, so any unbound engine role hit a
  `KeyError` mid-beat; now `build_router_from_registry` refuses it loudly (`uro serve` won't start,
  `reload` returns `reloaded:false` with an actionable message, dry-run maps the residual to a 400).
  Also: `PUT /providers/roles` rejects an empty model (400); the `uro provider add` hint now steers
  to `default`; the reload-race docstring is corrected (the per-beat router snapshot is a named,
  low-impact deferral). +6 tests; live-verified.

### Added
- **Model-connection registry — slice 1 (D-47, docs/20).** LLM provider config can now live in the
  DB as an instance-level registry, resolved into the provider router at `uro serve` startup: three
  operational tables (migration 020, off the event/branch axis) — `model_connections`,
  `provider_credentials` (API keys **encrypted at rest** with Fernet under an env KEK `URO_SECRET_KEY`
  that must live outside the DB), and `role_bindings` (role → connection+model; the `default` role is
  the router fallback). New `uro provider add | list | rm | bind | unbind` CLI. `uro serve` resolves
  the router from the registry when it has bindings, else falls back to the existing
  `uro.toml`/`--provider`/stub seed (so nothing existing changes). Adds `cryptography` to the
  `uro-core[postgres]` extra.
- **Model-connection registry — slice 2 (D-47, docs/20): the `/providers` HTTP surface.** The
  registry is now configurable over the API (so uro-loom / any client drives it), **operator-only**
  (D-44): `GET /providers` (snapshot — connections + roles + credential *metadata*), `POST`/`PATCH`/
  `DELETE /providers[/{id}]`, `POST`/`DELETE /providers/credentials[/{id}]`, `PUT`/`DELETE
  /providers/roles/{role}`. A credential's key arrives as plaintext over the operator-only wire and
  is encrypted at rest; **no read returns a secret**. `EngineStore` gains the `ModelRegistry` port;
  the role vocabulary is a shared `ROLES` constant.
- **Model-connection registry — slices 3 + 4 (D-47): discovery, validation, reload.** `POST
  /providers/{id}/refresh` lists a connection's models (a live provider call) and caches them with
  their **modality**; binding the **`embedder`** role now **validates** the model is an embedding
  model (rejects a chat model, allows an unclassifiable one). `POST /providers/{id}/test` probes a
  connection with a 1-token call → `{ok, detail}`. `POST /providers/reload` rebuilds the instance
  provider router **without a restart** (new `Engine.rebind_router`). All operator-only. The
  provider-building + `build_router_from_registry` + discovery logic moved to
  `uro_core.providers.registry` (adapter layer) so the server and CLI share it.
- **Timeline + inspection HTTP surface (BE-1…BE-5, #33–#37)** — the branch-graph, event-log, and
  dry-run/consistency endpoints, epic #44:
  - `GET /worlds/{w}/branches` (BE-1) — branch tree + markers + each branch's in-fiction day.
  - `GET /worlds/{w}/log[?branch=&limit=]` (BE-3) — commit lineage, git-log style.
  - `POST /worlds/{w}/branches {from_ref, name, time_skip_days?}` (BE-2) — fork from a commit/marker,
    with optional downtime-agenda time-skip (parity with `uro branch fork`).
  - `POST /worlds/{w}/markers {name, branch?}` (BE-3) — name a branch head.
  - `GET /worlds/{w}/events[?branch=&type=&entity_ref=&caused_by=&limit=]` (BE-4) — the raw event
    log along a branch, filterable; and `GET /worlds/{w}/commits/{id}` (BE-4) — one commit's events.
  - `POST /campaigns/{c}/dry-run {intent}` (BE-5) — preview the events a beat would commit, writing
    nothing (mirrors `uro dry-run`); any-authed, **intent-only** (no client `plan=`, D-37). And
    `GET /campaigns/{c}/consistency` (BE-5) — the narrator contradiction-survival proxy (T2).
  - **Authority:** the summary reads (`/branches`, `/log`) are any-authed; the structural writes
    (fork, marker-create) are **operator-only** (D-44) via a new `_require_operator` gate on the
    existing `is_admin` choke point; and the **raw event log** (`/events`, `/commits/{id}`) is
    **operator-only** (D-45 — it carries omniscient truth: `ClaimRecorded` truth-values, hidden
    beliefs, `caused_by`; never a player read). A new `advance_branch_time` server dep runs the
    fork's `--time-skip-days` via `engine.agenda_tick`.

- **Browser access for the web console — `uro serve --cors-origin` (fix).** The server shipped with
  no CORS headers, so a browser SPA (uro-loom) on a different origin (e.g. `http://localhost:5173`)
  had every cross-origin call blocked by the browser — the console reported "Unreachable" / an
  all-red network log against a perfectly healthy server (`curl` worked; the browser didn't).
  `create_app` now attaches FastAPI `CORSMiddleware` when one or more `--cors-origin` values are
  passed (repeatable; `*` = dev allow-any, which drops `allow-credentials` per the CORS spec). Off
  by default — CLI/embedded use needs none. This settles the "how does a browser reach the server"
  decision docs/08 had deferred to first real-instance contact.

- **Pack validate over HTTP (BE-6, #38)** — `POST /worlds/validate` accepts a **multipart `.zip`**
  of a world-pack directory, extracts it zip-slip-safely to a temp dir, and returns the sufficiency
  grade + per-dimension detail + gaps + ruleset check (mirrors `uro world validate`). Parse-only —
  nothing is imported, no world state is touched — so it's any-authed, guarded by a 20 MB size cap
  and a path-traversal check. Adds `python-multipart` to `uro-server` (FastAPI file parsing). The
  pack-upload *create* (a structural write, operator-only per D-44) is a follow-up.

- **Campaign end + codex over HTTP (BE-9, #41)** — `POST /campaigns/{c}/end {marker, outcome?}`
  ends a campaign (releases its PCs, marks + snapshots the closing commit as a fork root; mirrors
  `uro campaign end`) — **operator-only** (D-44, a timeline lifecycle write). And the **codex**
  (participant memory, D-36): `GET /campaigns/{c}/codex[?participant=]` + `POST …/codex {text,
  participant?, key?, pinned?, refs?}` — out-of-world player notes that survive a fork, **self-or-
  admin** scoped (D-39: a caller reads/writes their own; an operator may act for another). Closes
  the gap the uro-loom console's M3 explicitly deferred (campaign end had no endpoint).
- **World export/import over HTTP (BE-8, #40)** — `GET /worlds/{w}/export` returns the whole world
  as a portable, SHA-256 hash-chained `WorldBundle` JSON (the `.uwp` content; mirrors `uro world
  export`); `POST /worlds/import` recomputes that chain and rejects a tampered bundle with `400`
  (`ExportError`) **before** any write, else re-instantiates a fresh world with remapped ids and
  projections rebuilt by replay (mirrors `uro world import`). Both **operator-only**: export is bulk
  omniscient disclosure (D-45), import a structural write (D-44). `export_world`/`import_world` were
  promoted onto the `EventStore` port (they lived only on the concrete store). Seeding is **not** in
  this slice — `seed_history` needs the pack's `manifest.history`, which the world doesn't persist,
  so `POST /worlds/{w}/seed` belongs with the pack-upload create endpoint, not a `{seed}`-only body.
- **Usage telemetry + ruleset registry + world-scoped chronicle over HTTP (BE-10, #42)** —
  `GET /usage[?stage=]` aggregates the `llm_calls` metering by engine stage (call count, token sums,
  avg latency) — **operator-only** (D-44: it reveals model/token/latency cost; the engine *exposes*
  metering, never bills). `?world=`/`?campaign=` return `400`, not a silent no-op — the metering rows
  aren't keyed by world/campaign yet (a forward-only migration + `_meter` threading; deferred).
  `GET /rulesets` lists each built-in ruleset's `id`, `version`, and sheet schema (any-authed —
  public capability info; wired via a new `ServerDeps.list_rulesets` composition closure so request
  handlers never import concrete rulesets). `GET /worlds/{w}/chronicle[?branch=&limit=]` is the
  world-scoped twin of the campaign chronicle — any named branch's recent beats — **operator-only**
  (it reads sibling what-if forks; same timeline-inspection family as `/log`/`/events`). Adds
  `usage_by_stage` to the `EventStore` port. The world-scoped **`state?branch=&at=`**
  (materialize-at-commit) is deferred to its own slice — it's a new read-only materialize primitive
  (nearest-snapshot + replay), not the head-only `query_across` the campaign `/state` uses.
- **AI world-authoring stages (backfill + probe) over HTTP (BE-7, #39)** — `POST /worlds/backfill`
  previews a thin pack's AI gap-fill (the augmented seeds, each tagged `provenance=ai_backfill`, +
  before/after sufficiency grade; mirrors `uro world backfill` — commits nothing) and `POST
  /worlds/probe[?tries=]` returns the judge-scored model-capability report (structured-output gate +
  content-rating). Both are **operator-only** (D-44 — they make live, uncapped LLM calls; the engine
  exposes cost, never caps it) and **pack-upload-shaped** (multipart `.zip`, like `/worlds/validate`)
  rather than `/worlds/{w}/`: backfill's gaps read `manifest.generate_population`/`history`/lore and
  probe reads `manifest.content`, none of which a stored world persists — so the pack is re-supplied.
  Probe is **warn-not-fail** (D-24): a weak/refusing model yields `status=warn|fail` in a `200`
  report (`ok` is the machine verdict), never an HTTP error; a provider transport failure → `502`, a
  malformed pack → `400`, an unwired provider → `501`. `engine_deps` gains an optional `router`
  (threaded from `serve`, which already builds it) and wires the `ServerDeps.backfill`/`probe`
  closures over the same process provider the Engine uses. CI never makes live calls — the stub
  provider drives the deterministic path; the live pass is the operator's. Committing the backfilled
  seeds (`ai_backfill` `ThreadCreated` at genesis via `create --backfill`) rides the deferred
  pack-upload create endpoint.

### Fixed
- **BE-1…BE-11 holistic-review hardening (D-46)** — a system-wide cross-phase seam hunt over the
  merged management surface (the project's phase-end discipline, which the BE epic had not yet had)
  found and fixed:
  - **Epistemic leak (HIGH, D-45 now enforced):** `GET /campaigns/{c}/state?sections=claims,beliefs`
    let a **player** token read claim `truth` values + every NPC's hidden beliefs (also
    sheets/items/edges/counters) — the omniscient ground truth the engine exists to hide. The read is
    now restricted to a scene-safe allowlist `{actors,threads,places,factions,pcs}` for a player;
    omniscient sections require an operator token. D-45's "by construction" claim held only for the
    *default* sections; it is now enforced against an explicit override.
  - **Authority consistency (D-46, refines D-44):** `POST /worlds` (create) and `POST
    /campaigns/{c}/time-skip` were any-authed but are the same structural timeline write as their
    operator-only siblings (`import` / fork time-skip / `end`) — both are now operator-only; time-skip
    also caps `days`. `start_campaign` gains the self-or-admin scope check (a player can no longer
    bind a PC naming another participant); `time-skip`/`dry-run` gain the minted-token campaign-scope
    check the WS/outcome paths already enforced.
  - **Error contract:** a negative `?limit` (parsed fine, then `LIMIT -1` → Postgres 500) and a
    non-int `seed` (a JSON array → `TypeError` escaping the catch → 500) now return `400`; `GET
    /campaigns/{c}/roster` returns `404` for an unknown campaign (was `200`).
  - **Resource / disclosure:** pack upload now caps *decompressed* size (a zip-bomb slipped the
    compressed-byte cap); `beat_failed` broadcasts a generic reason instead of the raw exception
    string (info disclosure across participants); the mechanics RNG `seed` is stripped from a
    player-facing campaign read (predictable combat); the Content-Length middleware docstring no
    longer overclaims (the decompressed cap is the real bound). All covered by new tests.
- **WS play-channel wire contract reconciled with `docs/08` (BE-11, #43)** — `docs/08` advertised
  server frames the handler never emits (`scene_update`/`mode_change`/`mechanics_result`/
  `suggestions`), client frames it doesn't accept (`encounter_action`/`pin_actor`), and a universal
  `campaign_id`/`beat_id` envelope that no frame carries. Corrected to the **real** contract,
  frame-for-frame: a table of the 3 accepted client frames + the 14 broadcast server frames (incl.
  the previously-undocumented `outcome_recorded` Chronicler frame) with their exact fields, and the
  non-emitted frames moved to an explicit "future GROW" note (scene/mode is the highest-value add but
  needs the pipeline to surface within-beat mode state; `suggestions`/`beat_id` need `run_beat` to
  yield structured frames, not only narration strings). Added transport tests asserting each frame's
  exact shape + that unknown client frames are silently ignored. No behavior change — the frames were
  always these; only the docs were wrong. (The uro-loom console's `docs/02` wire-drift note can now
  be dropped.)
- **PyPI publish workflow** — split into one job per package, each in its own GitHub environment
  (`pypi-core` / `pypi-server` / `pypi-cli`). A PyPI *pending* trusted publisher must be unique on
  `(owner, repo, workflow, environment)`, so all three sharing `environment: pypi` collided on setup.
  Owner setup updated in `docs/14` → "Publishing to PyPI". (D-43)

## [0.2.0] - 2026-07-19

### Added
- **Quantified/relational reaction triggers (RL-6, #25)** — a reaction rule can now react to "ANY
  member of faction X dying" (and the whole `$trigger`-bound predicate family): a `when` condition's
  entity-ref slots may be `$trigger.<field>`, bound from the triggering event's payload
  (`edge_exists(src="$trigger.actor_id", rel=member_of, dst=f:red-band)`). `when` is evaluated **per
  matching trigger event**, so it is a true existential over a multi-death beat — the naive
  "bind the first event" shape (which a design-check adversary showed misfires when a non-member dies
  first) is avoided. `trigger.per_event: true` fires the rule once **per** matching event (the
  count-each shape — e.g. `adjust_counter` per dead member; event-sourced, so it rides `fork_branch`,
  unlike a shadow game-code counter). Fences: `$trigger` is legal only in a ref slot of a rule (never
  a literal value slot or an agenda rule) and its field is validated against the event catalog at
  parse (the same check that fences `trigger.where`, and it must be a *string* field, not a list);
  an unbound-or-null ref fails the **whole** `when` closed. Read-only, so the action fence is
  untouched. `per_event` fan-out is bounded by the existing per-pass action cap (over-cap actions
  are audited). `RULES_API_VERSION` 4→5 (v1–v4 packs byte-identical). Resolves Ironwake's
  quantified-trigger gap-report row. (D-42)
- **Participant memory (B8, #7)** — a player's out-of-world notes that **survive a fork** (time-loop /
  roguelike / NG+): a caller-owned `ParticipantMemory` lane keyed on `(participant_id, world_ref)`,
  deliberately outside the branch/projection axis so `fork_branch` never resets it. Surfaces to the
  narrator as the player's private recollection (never canon / never an NPC belief, by direct
  construction); `uro codex add/list`; migration 017. The event-sourced journal is reserved (D-36).
- **Client-supplied plan (B9, #8)** — `Engine.run_beat/run_beat_stream/preview_beat(..., plan=BeatPlan)`
  drives the planner→mechanics gate **deterministically, with no LLM** (CI mechanics coverage + keyless
  consumers): free-roam checks *and* full encounters resolve from an injected plan. The supplied plan is
  fenced by the same `validate_plan` as an LLM plan (unknown affordance → `PlannerError`) and is a
  **trusted in-process input** — no D-32 ceiling (that fences the external Chronicler POST); a future
  network-exposed `plan=` must add it (D-37). `BeatResult` gains `check_traces` (per-check detail — incl.
  a resolved fight's rounds). Library API only for now (not wired to `serve`/CLI).
- **Arbiter shapes beyond round-robin (B7, #9)** — two new multiplayer turn shapes behind the same
  `TurnArbiter` port, plus a **non-canon coordination lane**: `uro serve --arbiter proposal` (a
  non-holder's intent is surfaced to the table as a proposal via the now-live `AdmitDecision.QUEUED`,
  not a silent refusal) and `--arbiter vote` (a session-only consensus tally). `uro connect` gains
  `/say <text>` (table-talk) and `/vote <choice>` — both **non-canon by construction** (broadcast via
  the session hub, never reaching a commit), so no proposal/debate/vote burns a canonical beat. New WS
  frames: `table_talk`, `proposal_opened`, `vote_tally`, `vote_decided`, `vote_unsupported`. All
  session-only (D-31), zero events/migrations. Consensual-PvP / simultaneous / reactive-interrupt stay
  reserved behind the same port (D-38).
- **Computation layer C3/C4/C5 — `for_each`, `roll_table`, `expire_claims` (#13)** — the reaction-layer
  rule grammar (`RULES_API_VERSION` 3→4; v1–v3 packs stay valid) gains: **`for_each`** (one bounded loop
  over a ref's edge-neighbors, with `$trigger.<field>` binding + `as`-var substitution, each neighbor
  scope-fenced); **`roll_table`** (a seeded, deterministic weighted pick → a chosen outcome's nested
  actions, baked so replay re-picks identically); and **`expire_claims`** (rumor decay — retract a stale
  module rumor to `truth=false`, migration 019 adds `created_day` to claims). All recursion is
  bounded (nested lists capped at parse; a shared per-pass node budget). Trust fences: a rule can never
  retract canon or reach a ref outside its scope through a binding. C6 (cascade) + computed-delta
  arithmetic stay staged (docs/19). (D-34)
- **Chronicler trusted-embedder ingestion tier + untrusted-path hardening (B6, #12)** — a Posture-A
  library embedder (which already holds root via `append_beat`) can now reuse outcome distillation
  *without* the D-32 protection ceiling via `uro_core.authored.distill_authored_outcome`, so an
  authored protected (T2+/PC) death commits as **real canon** and fires succession rules — unblocking
  assassination/succession games. **Trust is which module you import, never a wire flag**: an
  import-linter fence forbids the server from importing the ceiling-off path, and `OutcomeBundle` is
  now `extra='forbid'` + version-pinned (a forged `{trust:…}` field or unknown `v` → a loud 400).
  Untrusted-path hardening: an out-of-cast casualty now **drops** (was a public rumor); loot `to_ref`
  is protected (a bundle can't make a PC/named actor the recipient); the outcome endpoint enforces
  the D-39 campaign-scoped token. The untrusted parked-encounter registry stays reserved. (D-41)
- **Reaction-layer multi-ref scopes + dropped-action audit (B11, #11)** — a rule `scope` may now name
  several entities of one category (`factions: [a, b]` unions their members), the least-privilege
  middle ground between a single faction and the whole-`world` scope; a validator enforces exactly one
  jurisdiction. The action fence is unchanged (jurisdiction widened only). The rule gauntlet now
  produces a **dropped-action audit**: every refused action (out of scope, nonexistent target, a
  partial subject/witness filter, or over the per-pass cap) is recorded with a reason and logged —
  before, a fenced action vanished silently and an author couldn't tell a working rule from a no-op.
  `rules_api_version` bumped 2→3 (v1/v2 packs stay valid; a multi-ref pack declares v3). (D-40)
- **Session lifecycle: durable turn order + runtime tokens (B10, #10)** — refines D-31 (does not
  reverse it). Multiplayer **turn order is now reconnect/restart-stable**: the arbiter ring is seeded
  from durable PC-binding order (`store.pc_seats`, recovered from the `PCBound`/`PCReleased` log) — the
  turn cursor stays session-only (a durable cursor would ride `fork_branch`). **Runtime auth**: a
  durable, hashed (`sha256`), revocable, **campaign-scoped** `session_tokens` registry (migration 018,
  off the branch axis) lets a player added to a *running* server authenticate without a restart —
  minted via the authed `POST /join` (now returns `{actor_id, token}`), `POST /campaigns/{c}/tokens`,
  or `uro token mint`; revoked via `/tokens/revoke` or `uro token revoke`. `uro serve` gains
  `--admin-token` (an operator tier, distinct from ordinary `--token` players — only operators may act
  for others) and decouples `--arbiter` from the launch token count (so a runtime-added player still
  gets turns). New WS reject code `4403` (a minted token used on the wrong campaign). (D-39)
- **Small P3 follow-ups (B4/B5, #14)** — two evidenced, low-risk gap closures. **B4:** structured
  recall now surfaces a claim whose subject is an on-stage **place or faction** (`relevant()` unions
  on-stage `place_id`/`faction_id`), so a reaction-layer module rumor carrying a bare `p:`/`f:` ref
  (never a `name:` token) actually reaches the narrator when its entity is on stage — closing the
  P4×P9 seam. **B5 follow-up:** `store.current_world_time_batch(branch_ids)` returns each branch's
  in-fiction day in one recursive CTE (seeded from every head, carrying its origin), and `uro branch
  list` now prints each branch's `day=`. A third candidate — a fork-relative snapshot cadence for
  Hollowloop G-4 — was built, reviewed, and **reverted as a validated deferral**: the existing
  absolute cadence already bounds materialization replay to < N in every topology (`docs/18`).

### Changed
- **Repositioned Uro as its own thing — "a world-state engine" — and retired the git→GitHub analogy**
  from all outward-facing framing (README, `CLAUDE.md`, social preview, docs 00/01/03/08/10/glossary).
  New tagline: *"Worlds that remember. Timelines that fork."* The analogy was a comprehension scaffold,
  not the product's identity (D-35, refines D-1; D-1/D-30 keep their historical text).
- Added the logo as the README header + a branded 1280×640 social-preview image
  (`docs/images/`, regenerable from `social-preview.html`).

### Added
- `py.typed` markers on all three packages (PEP 561 — ship types to embedding consumers).
- Public package metadata in each `pyproject.toml` (`[project.urls]`, authors; keywords on uro-core).
- Least-privilege `permissions: contents: read` on the CI workflow.
- **Docker-first quickstart (#15, D-43)** — running any `uro` command against an unreachable
  database now prints one actionable line (`docker compose up -d --wait`, host port 5433, then
  `uro db migrate`; `URO_DATABASE_URL` to point elsewhere) instead of a raw driver traceback, via a
  single `connect_store` wrapper. Postgres + pgvector stays the one store — no second backend.
- **Dependency extras (#15, D-43)** — `uro-core`'s base install is now the pure engine (it imports
  only ports); the bundled adapters move behind extras: `uro-core[postgres]` (the Postgres + pgvector
  store), `uro-core[llm]` (the LLM provider adapters), `uro-core[all]`. `uro-cli` and `uro-server`
  pull both. Verified in a clean venv: the base install carries none of `asyncpg`/`pgvector`/`httpx`.
- **PyPI publishing plumbing (#15, D-43)** — an owner-activated `publish` workflow (trusted
  publishing / OIDC, no stored token) builds and uploads all three packages together; wheels now ship
  the LICENSE (`license-files`) and a per-package README as the PyPI long description. One-time
  pending-publisher setup and the run order are in `docs/14` → "Publishing to PyPI".

### Fixed
- Reconciled `docs/16-honesty-ledger.md` and `docs/10-roadmap.md` to cover Phase 10 (the computation
  layer, D-34) — they had stopped at Phase 9 and still described counters as "refused".
- README "four provider adapters" → accurate (three adapters / four provider kinds); added a
  `just`-less Quickstart fallback and tagged shell code fences as `sh`.
- Regenerated `uv.lock` (was stale at 0.0.1 after the 0.1.0 bump).
- Removed the dead GitHub-Discussions contact link's leaked TODO; enabled Discussions +
  private-vulnerability-reporting + secret-scanning on the repo so SECURITY.md's channel works.
- `just release` now checks all three package versions, not just uro-core.
- Guarded a stray root `data` file (PII) in `.gitignore`.
- `__version__` (and so `uro version`) now reads from installed package metadata on all three
  packages — it was hardcoded `0.0.1` and had drifted from the `0.1.0` in each `pyproject.toml`.

## [0.1.0] - 2026-07-13

First tagged release — the complete proof of concept, made public. The dated **development
milestones** below (P1–P10) are the pre-1.0 history folded into this release.

### Added
- The full engine: five PoC phases + five post-PoC phases (P1–P10) — see the milestones below.
- Public-readiness: MIT `LICENSE` + `license = "MIT"` in every package's metadata; community
  health files (`CONTRIBUTING.md`, `CODE_OF_CONDUCT.md`, `SECURITY.md`, issue & PR templates);
  README badges + an architecture/tests overview; a release workflow + a documented versioning
  and release process.
- **G-3 — reproducible mechanics RNG:** `_beat_rng` derives from the campaign's persisted seed +
  commit depth (both deterministic) instead of random ids, so a played-through fight replays
  given the same event log. `uro campaign new --seed`; seed persisted (migration 016).

### Removed
- The initial LLM deep-research report was removed from the repo (and its history) before going
  public; the `docs/` set is the single source of truth.

## Development milestones (pre-1.0)

## 2026-07-12 — Post-PoC: the computation layer + the dogfood backlog

### Added
- **Phase 10 — computation layer (D-34):** engine-owned, event-sourced integer counters
  (`CounterChanged` → `proj_counters`, migration 015) that **fork by construction**, plus
  cross-entity compare and edge-count conditions; a `world` scope.
- **`Engine.append_and_react`** — the one-call authored-commit path (commit + react).
- Four games built **on** the engine as forcing functions, synthesized into an evidence-backed
  backlog ([`docs/18-gap-findings.md`](docs/internal/18-gap-findings.md)).
- Backlog items: place-state recall (B4), cross-branch query surface (B5), a Chronicler
  ingestion receipt (B6), and an authed REST management surface (B3).

### Fixed
- A fork hot-path sequential scan (missing `memory_index(commit_id)` index, migration 014), a
  `PartyArbiter` holder-disconnect misrotation, accepted-but-inert rule triggers, and silent
  rule-pack death — all surfaced by the games.

## 2026-07-10 — Post-PoC: the reaction layer (D-33)

### Added
- **Phase 9 — reaction layer:** pack-authored reactive behavior as *declarative data*
  (`rules.yaml` / `agendas.yaml`), never code — a closed grammar that structurally cannot name a
  mechanical, lethal, or protected-canon event; a post-beat `react()` hook and a downtime
  `agenda_tick`.

## 2026-07-08 — Post-PoC phases 6–8 + live validation

### Added
- **Phase 6 — the alien ruleset (D-30):** a non-d20 second built-in (`uro_pbta`) through the
  same ruleset port, proving it game-agnostic.
- **Phase 7 — multiplayer (D-31):** per-participant PCs + a round-robin `PartyArbiter` behind
  the `TurnArbiter` port.
- **Phase 8 — Chronicler ingestion hardening (D-32):** `distill_outcome` is trust-scoped — an
  external bundle can't kill/loot/first-hand-witness a PC or a T2+ actor; idempotent replays.
- Per-role model routing; the honesty ledger (`docs/16`).

### Verified
- The core thesis was validated live (with caveats) via an ablation run; the alien-ruleset and
  Chronicler legs were validated end-to-end.

## 2026-07-07 — The five-phase PoC is code-complete

### Added
- **P1 state engine** (recall → narrate → extract → gauntlet → commit → project; claims/beliefs;
  pgvector memory), **P2 branching timelines** (the meteor test), **P3 mechanics** (ruleset port
  + Uro Basic d20; seeded encounters), **P4 worlds** (packs, import, procedural history seeding,
  probes), **P5 server & federation** (WS play, export/import with hash-chain verification,
  belief propagation, Chronicler mode — the war-story test).

## 2026-07-04 — Scoping

### Added
- Initial design: re-scoped from a consumer *platform* to a headless *engine* (the engine/platform
  boundary). Decisions D-1…D-15 (see [`docs/decisions.md`](docs/internal/decisions.md)).

[Unreleased]: https://github.com/cupskeee/uro/compare/v0.30.2...HEAD
[0.30.2]: https://github.com/cupskeee/uro/compare/v0.30.1...v0.30.2
[0.30.1]: https://github.com/cupskeee/uro/compare/v0.30.0...v0.30.1
[0.30.0]: https://github.com/cupskeee/uro/compare/v0.29.0...v0.30.0
[0.29.0]: https://github.com/cupskeee/uro/compare/v0.28.0...v0.29.0
[0.28.0]: https://github.com/cupskeee/uro/compare/v0.27.1...v0.28.0
[0.27.1]: https://github.com/cupskeee/uro/compare/v0.27.0...v0.27.1
[0.27.0]: https://github.com/cupskeee/uro/compare/v0.26.0...v0.27.0
[0.26.0]: https://github.com/cupskeee/uro/compare/v0.25.0...v0.26.0
[0.25.0]: https://github.com/cupskeee/uro/compare/v0.24.0...v0.25.0
[0.24.0]: https://github.com/cupskeee/uro/compare/v0.23.0...v0.24.0
[0.23.0]: https://github.com/cupskeee/uro/compare/v0.22.1...v0.23.0
[0.22.1]: https://github.com/cupskeee/uro/compare/v0.22.0...v0.22.1
[0.22.0]: https://github.com/cupskeee/uro/compare/v0.21.0...v0.22.0
[0.21.0]: https://github.com/cupskeee/uro/compare/v0.20.0...v0.21.0
[0.20.0]: https://github.com/cupskeee/uro/compare/v0.19.0...v0.20.0
[0.19.0]: https://github.com/cupskeee/uro/compare/v0.18.0...v0.19.0
[0.18.0]: https://github.com/cupskeee/uro/compare/v0.17.0...v0.18.0
[0.17.0]: https://github.com/cupskeee/uro/compare/v0.16.0...v0.17.0
[0.16.0]: https://github.com/cupskeee/uro/compare/v0.15.0...v0.16.0
[0.15.0]: https://github.com/cupskeee/uro/compare/v0.14.0...v0.15.0
[0.14.0]: https://github.com/cupskeee/uro/compare/v0.13.0...v0.14.0
[0.13.0]: https://github.com/cupskeee/uro/compare/v0.12.0...v0.13.0
[0.12.0]: https://github.com/cupskeee/uro/compare/v0.11.0...v0.12.0
[0.11.0]: https://github.com/cupskeee/uro/compare/v0.10.0...v0.11.0
[0.10.0]: https://github.com/cupskeee/uro/compare/v0.9.0...v0.10.0
[0.9.0]: https://github.com/cupskeee/uro/compare/v0.8.0...v0.9.0
[0.8.0]: https://github.com/cupskeee/uro/compare/v0.7.0...v0.8.0
[0.7.0]: https://github.com/cupskeee/uro/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/cupskeee/uro/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/cupskeee/uro/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/cupskeee/uro/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/cupskeee/uro/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/cupskeee/uro/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/cupskeee/uro/releases/tag/v0.1.0
