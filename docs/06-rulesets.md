# 06 — Rulesets

Decision on record: mechanics live behind a **pluggable ruleset interface**; the engine ships one minimal built-in ruleset so it's playable out of the box. This keeps the engine game-agnostic without shipping nothing.

## The port

A ruleset is a Python plugin (entry-point discoverable) implementing:

```python
class Ruleset(Protocol):
    id: str; version: str

    # Character model — a Sheet is an OPAQUE dict[str, Any]; the ruleset owns its shape.
    def sheet_schema(self) -> JsonSchema            # what THIS ruleset's sheet looks like
    def new_character(self, spec: CharSpec, rng: Rng) -> Sheet   # CharSpec.data is opaque
    def progression(self, sheet: Sheet, award: Award) -> Sheet  # Award.data is opaque

    # Action resolution (free-roam checks)
    def affordances(self) -> list[Affordance]       # vocabulary + mandatory trigger categories (D-21)
    def resolve_check(self, req: CheckRequest, rng: Rng) -> CheckResult   # owns ALL resolution

    # Encounter mode — EncounterState is OPAQUE (a ruleset subclass); the runner never reads it.
    def start_encounter(self, ctx: EncounterCtx, rng: Rng) -> EncounterState
    def current_actor(self, state) -> str | None    # who acts next, or None when decided
    def legal_actions(self, state, actor_id: str) -> list[ActionSpec]
    def npc_action(self, state, actor_id: str, rng: Rng) -> Action   # monster/NPC chooser
    def resolve_action(self, state, action: Action, rng: Rng) -> (EncounterState, list[Effect])
    def is_over(self, state) -> EncounterOutcome | None
    def sheets(self, state) -> dict[str, Sheet]     # final opaque sheets → SheetUpdated at end

    # Optional since D-112 (a ruleset without it still loads, port version unchanged)
    def spec_schema(self) -> JsonSchema             # what CharSpec.data may hold; {} = any object
    # Optional since D-113
    def check_holdings(self, holdings) -> None      # refuse a new character's chosen holdings
    def pending_choices(self, sheet) -> list[Choice]   # choices left for the player, from the sheet
    def answer_choice(self, sheet, choice_id, answer) -> Sheet   # the sheet after an answer
    # Optional since D-114
    def join_encounter(self, state, combatant, rng) -> EncounterState   # a latecomer enters a fight
    def standing(self, state) -> list[str]             # who is still in the fight
    def leave_encounter(self, state, actor_id) -> Sheet   # the sheet of one leaving it undecided
    def creation_guidance(self, spec) -> dict          # what a build still wants, its own shape
    def starting_holdings(self, spec) -> list[Holding] # things a build gives its character to hold
```

**Characters, held things and what a player sees (D-112, optional on the port).** A ruleset may
publish the schema of the spec its `new_character` takes (`spec_schema`, on `GET /rulesets`) and
refuse a spec it can't build: raise `CharSpecError` with located `SpecProblem`s, or let a
`ValidationError` from its own spec model escape. Callers go through `build_character`, which turns
either into problems; an empty spec must always build. The built-ins validate strictly (an
unknown key or a value past a cap is refused, not clamped; a cap is the world's setting).
`CharSpec.player` is true when a player wrote the spec for their own character, and false for what
a world's author or the engine makes, a suggested character included (D-151): hold a player to
limits an author is free of (a stat block, gear nobody starts with) by it.
`CharSpec.count` is how many alike one sheet stands for (D-152): more than 1 only for a ruleset with
`groups = True`, which then plays that one combatant as several. Without it each foe is its own actor.
`CharSpec.threat` is one word of the ruleset's own threat scale (D-116): the optional hook
`threat_scale()` returns a `ThreatScale` (`words`, lowest first; `measures`, how the extractor is
told to pick one; `examples`). The engine carries the word as an opaque string, set by a pack's
actor (refused at validate if the pack's ruleset doesn't name it) or by the extractor for a new
person (asked only in the bound ruleset's words), and hands it back the first time that actor
needs a sheet; a word from another game's scale is passed as none. A ruleset with no hook is never
handed one. A scale's words are distinct, lowercase and trimmed. A scale may also list `kinds` beside its words (D-163; never alone), what someone may be beside how
much of a match they are; a threat is then a word (`deadly`), a kind (`ogre`) or both (`deadly ogre`), which
`split_threat(scale, threat)` takes apart. What a deadly ogre is, and whether anyone grows with the characters, is
your game's or the world's to say: the engine only tells you, when a fight or a check gives someone their first sheet, who they face
(`CharSpec.facing`, sheets; empty when unknown) and how many stand on their side (`CharSpec.side`).
That sheet is then theirs, and isn't sized again. `looks(sheet)` (optional) says in a few words what sets someone apart to the eye,
told to the narrator whenever they are in the scene or spoken of (D-166), and as a fight breaks out. Before their
first sheet it is read from a trial one, made against the player's character and not kept, so let it follow from the threat or the spec. The three dice built-ins share five fight words (`harmless`, `weak`, `average`,
`strong`, `deadly`, in `rulesets/five_words.py`) and map them to a level, a stat spread or trait
dice, capped, with the spec's own values winning. `CheckRequest.holdings` and `Combatant.holdings`
carry what the actor holds (`Holding`: item id, name, opaque data from a pack's `{name, data}`
starting gear); a ruleset may ignore them. `Effect.player_view` does the same for an action in a fight (D-118):
set on the effect of the action being resolved, it reaches the acting character's own player
among the beat's checks; a ruleset that resolves a round at once names whose roll each is in
`Effect.viewer` (D-119). `resolve_action` may refuse a legal kind asked for in a way the rules don't allow by raising `ActionRefused` with its reason (D-149: a square out of reach, a spell with no slot): nothing is committed and the player reads your words. Refuse before any dice fall, or a refusal tells how they fell. `turn_acts(state, actor_id)` (optional, D-135) says how many acts a fighter has in its turn and how many are left (`{left, of}`); it reaches a client on the waiting fight as `acts`. `fight_view(state)` (optional, D-136) returns what the fight looks like now as a JSON object (at most 32 KiB): keep places in your fight state, offer moving as a legal action whose targets are squares or zones, and return who stands where; it reaches every seat on the waiting fight as `view`, so put in it only what every player may see. `sheet_lines(sheet)` (optional, D-144) says in a few short lines how the character stands, in your game's words, for the narrator. `sheet_reads(sheet[, holdings])` (optional, D-119) says how a sheet reads to its
player where the ruleset keeps a value one way and says it another (a step read as "+3"); it
reaches the player's own character read as `reads`. A ruleset whose hook takes the holdings is
given them (D-132): `uro-composable` then adds `with` to a rating a standing modifier changes
(its `step`, `word` and `reads` as it stands, and the `parts` that make the difference), and
its checks' `player_view` carries the same `parts` when more than the rating made the step
(D-131: `{from: rating|rule|gear|worn|lent|foe, name?|tag?, step, band?}`; a `step` is a place on the scale, not what the dice add, and the rating's part also carries `reads`; a rule with no tag or key to name it has neither `name` nor `tag`). A fight's roll is its own fighter's to see (`Effect.viewer`). `CheckResult.player_view` is the part of a check a
player may see, the ruleset's choice (the built-ins: the actor's own dice, modifier, total, the
difficulty faced and the band); the engine sends it only for the acting player's own character.

**What a check is for, whom it reaches, how long it takes (D-153 to D-155).** `CheckRequest.context`
says in a few words what is being done (a model's paraphrase, so a hint), for an affordance that
stands for many things; the narrator is told it beside the check's trace (D-159). On the acting
player's own check, `CheckRequest.others` holds the sheets of
whoever it may reach. `target` is who it is for: `actor` for themself, and someone with no sheet in
`others` (or words naming nobody known) when they can't be reached, which a ruleset refuses rather
than helping somebody else (D-160). Return the ones it changed in `CheckResult.others`, by actor id,
and only to help: what hurts someone is a fight, and the engine can't tell. `CheckResult.days` is
the in-fiction days it took (a night's sleep is 1). A ruleset whose choices do the same has
`choose(sheet, choice_id, answer, others) -> ChoiceAnswer` (`{sheet, others, days}`), used instead of
`answer_choice`; `others` is filled when the answer has a `target`, an actor id.

**Cues (D-122, optional).** A ruleset may ask to be told when a beat's narration shows something
happening to the acting character: `cues()` returns `[Cue(key, describes)]`, its own keys and a
sentence for each ("the character came to hold something they did not have before"). The engine
hands them to the extractor and reports which it saw on the beat (`cues: [{key, text, count}]`);
it understands none of them and changes nothing for one. What a cue does is the game's to decide: a
client may act on the report, or the ruleset may, with `on_cues(sheet, cues)` (D-156), which returns the
acting character's sheet after what was told, committed with the turn. It is called once for each told
turn outside a fight, with no cues too. The cues are a model's reading: let the player undo them.

**Growth from the story, and words to look up (D-157, D-158, optional).** `award_for(plot)` returns
what a plot the story just finished (`{thread_id, stakes}`) is worth, as an `Award` for your own
`progression`. `catalogue(kind, entry)` gives a client your rules' text: the kinds with no argument
(`{"kinds": [{"kind", "name", "secret"?}]}`; a secret kind is read by operators only), a kind's
entries (`{"entries": [{"id", "name", …}]}`), or one entry. `credits` is a string a client must show
with them.

**A standing choice (D-120).** `Choice.standing = true` marks a choice that is always there to be
made and is never settled by an answer (what a character has in hand); a client lists it with the
character instead of announcing it.

**Choices left for the player (D-113, optional).** A ruleset may leave a choice on a character (how
it grows, what a setback costs): `pending_choices(sheet)` derives them from the sheet, so a choice is
event-sourced and forks with the character, and `answer_choice` returns the sheet after the player's
answer (or refuses it). Play never waits on one. Uro Basic's opt-in `ability_choice_on_level`
setting proves it: each level gained leaves an ability score to raise. A ruleset may also check the
things a new character starts holding (`check_holdings`).

**GAME-AGNOSTIC BY CONSTRUCTION (OQ-13 → D-30).** The port names NO game vocabulary — no
abilities, no hp/ac, no DC, no attack/damage. A `Sheet` is an opaque `dict` each ruleset
validates internally; a `CheckResult` carries a ruleset-declared graded `outcome` string (d20:
`{failure, success}`; PbtA 2d6: `{miss, partial, full}` — the 7-9 partial a `bool` could not
hold); `CheckRequest` carries a `stat` key + opaque `difficulty` hint (no numeric DC — the
ruleset owns thresholds, so `dc_for` is gone from the port); `Action`/`Effect` kinds are open
strings; `EncounterState` is an opaque ruleset subclass. **Harm** never assumes an hp scalar:
the runner persists each combatant's opaque final sheet as `SheetUpdated` (an hp system zeroes
hp; a harm-clock system fills the clock), and `ActorDied` is only a ruleset-agnostic lifecycle
trace. Two structurally different built-ins keep this honest (below).

Contract notes:

- **Deterministic:** rulesets get a seeded `Rng`, never wall-clock or global random — required for replay and dry-run.
- **No LLM calls inside rulesets.** Rules are code. The pipeline narrates *around* mechanical results; the ruleset produces `CheckResult`/`Effect` data with human-readable trace fields ("rolled 16 + 3 vs DC 15", "2d6 (8) +1 → partial") that the narrator role weaves into prose.
- **Affordances are the coupling point** with generation: the planner is prompted with the ruleset's declared affordances (`persuade → CHA check`, `attack → encounter`, `sneak → DEX check`…) so it can *invoke* mechanics without *knowing* the math. Every built-in also declares a physical-risk affordance on the `danger` trigger (Uro Basic `athletics`, Uro Pool `endure`, PbtA `act_under_pressure`): the second live pass (parties and Uro Pool, 2026-10-31) found a forced lock and a row through rising surf went unrolled, with no affordance to invoke (D-69). Turn-based structure only ever enters through `start_encounter` — free-roam stays turnless (owner requirement).
- **Triggers make affordances mandatory, not just available (D-21):** each affordance declares trigger categories — intent/risk classes that *must* invoke it (e.g. `persuade` triggers on any attempt to change an NPC's disposition or intent). Plan validation enforces triggers deterministically (`13-contracts.md`), and consequence gating is *intended* to backstop it at commit: protected-state changes without mechanics backing get downgraded, so "I persuade the king to hand me the crown" can't succeed by phrasing alone. **Phase-3 status: only the plan-side trigger check ships; the commit-time consequence-gating backstop is NOT built yet (`13`, `extraction.py`) — a misclassified intent can still slip a low-stakes change through, so this is not yet a hard boundary.**
- **Who chooses each turn's action (D-26):** the pipeline drives the initiative loop; on a PC's turn the action comes from the player (an intent's `action`, `08`, D-112); on an NPC's turn it comes from `npc_action`. Either way it runs through `resolve_action` and is recorded as `EncounterTurnTaken` (emitter R, `12`). *(D-29: encounters auto-resolve by default — both sides use `npc_action` and the whole fight commits as one beat. D-112: a campaign started with `encounters: "turns"` plays its fights turn by turn: the fight pauses on the player character's turn, and each later beat is the player's chosen action (an intent's `action`, validated against `legal_actions`). The ruleset's opaque state is never stored: each turn replays the fight from its `EncounterStarted` (seed, combatants as they entered) and the choices recorded on its turns, so a fork taken mid-fight carries it. D-114: a second player's character may enter an open fight by attacking someone in it, and a character who leaves a fight that goes on plays on; see "Leaving, joining and more than one player in a fight" above.)* NPC selection lives in the **ruleset as deterministic code**, not an LLM planner — because Phase 3 requires seeded-RNG, recorded-response replay, and dry-run (`10`, `05`), which a live LLM chooser would break. (The "no LLM in rulesets" rule alone wouldn't forbid a *planner*-side chooser; the determinism requirement is what settles it.)
- Effects map to domain events so mechanical outcomes are timeline citizens like everything else: harm reaches the timeline as the ruleset's opaque final `SheetUpdated` (D-30 — never an hp-scalar event), loot as `ItemTransferred`, and the fight bracketed by `EncounterStarted`/`EncounterEnded`. (`ActorDamaged` is legacy — pre-D-30 — retained only for replaying old logs.)
- The world pack declares `ruleset = "id@version"` + config; a campaign snapshots the ruleset id+version at creation so worlds don't break under it. **Binding (inc 6.3, D-30):** a **registry** (`rulesets/registry.py`) resolves the declared id → a bound `Ruleset`; `create_world` records the pack's ruleset on `WorldGenesis`, a campaign started on the world **pins** it (`CampaignStarted.ruleset_id`/`ruleset_version` + the `campaigns` projection), and `play`/`dry-run` **rebind** from the campaign's pin — so a PbtA pack (`worlds/emberfell`) plays under `uro_pbta`, not the old hard-coded default. An unknown id fails loudly. **Per-game settings (D-62):** a pack's `[ruleset.config]` is validated by the ruleset itself (an unknown or invalid key fails `validate`, import and `create_world`, never silently ignored), stored on the world's WorldGenesis, and passed to every ruleset built for the world's campaigns, on the CLI and the server alike. Each built-in exposes its numbers as settings defaulting to the rules as written (`uro ruleset list` shows them): Uro Pool `push_strain`, `strain_limit`, `triumph_marks`, `milestones_per_advance`, `trait_cap`; PbtA `xp_on_miss`, `xp_per_advance`, `stat_cap`; Uro Basic `max_level`. The PoC ships an explicit registry of the four built-ins (`uro-basic`, `uro-pbta`, `uro-pool`, `uro-composable` — `uro ruleset list`, `GET /rulesets`); a game can also install its own ruleset as a **plugin** (D-65, see "Writing a ruleset plugin" below), and an embedder can `register()` one in-process. *(`uro serve` rebinds per campaign too (2026-10-30): its engine serves its own ruleset and unpinned campaigns, and each other ruleset gets a sibling engine (`Engine.with_ruleset`) built once and sharing the router and the per-branch react locks, so a reload reaches it and D-34's counter serialization holds across rulesets.)*

## Built-in: "Uro Basic"

A deliberately minimal, original d20-flavored system — enough to exercise every port method, small enough to fit in a few hundred lines:

- Six abilities (STR/DEX/CON/INT/WIS/CHA), modifiers = (score−10)//2.
- Checks: d20 + modifier vs. difficulty (Easy 10 / Medium 15 / Hard 20), advantage/disadvantage.
- HP, simple AC, initiative = d20+DEX; encounter turns: one action (`attack`/`defend`/`flee` — no positioning/`move` in the PoC built-in); attack = check vs. AC, damage dice by weapon tier.
- Level 1–5 progression, flat proficiency bonus.
- Original text/terminology (d20-*mechanics* are uncopyrightable; we still avoid replicating 5e's expression — if fuller D&D compatibility is ever wanted, the 5.1 SRD is CC-BY-4.0 and can become a *separate* `srd51` plugin with attribution).

Uro Basic doubles as the reference implementation and the test fixture for the port.

## Second built-in: "Uro PbtA" — the generality probe (OQ-13 → D-30)

One built-in validates *playability*, not *game-agnosticism*: a port shaped against only Uro
Basic would quietly inherit d20 assumptions until a structurally different ruleset is attempted.
So the port is now proven by a deliberately **alien** second built-in — `uro_pbta`, a PbtA-style
2d6 system that shares nothing with d20:

- Four stats (`forceful/clever/quick/steady`, −1..+3); the **stat IS the modifier** (no `(score-10)//2`).
- **2d6 + stat vs fixed 7/10** → three outcomes: `miss` / `partial` (success-at-a-cost) / `full`. No DC, no binary success.
- **No hp, no ac.** Harm is a **0-4 clock** + narrative **conditions**; "out of the fight" at clock 4, not hp 0.
- **Moves** (`seize_by_force`, `persuade`, …), not attack/defend/flee.
- A **move-exchange** conflict — no initiative, no rounds.
- **Advance by failing** — mark XP on a miss.

**Leaving, joining and more than one player in a fight (D-114, optional).** A decided fight's
`EncounterOutcome.fled` lists who got away; the engine leaves them unwounded and unlooted. Each
built-in offers a way out that can fail (`flee`, `get_clear`, `withdraw`); only a player chooses it
(the ruleset's own turns never leave, so auto-resolved fights are as they were). A ruleset with
`join_encounter` takes a latecomer into a fight played turn by turn: the acting player's character
attacks someone in it and enters on the side against them, as an `EncounterJoined` in the fight's
ordered log, so the fight still replays from its start. `standing` says who is still in it; a
player character who is not (beaten, or away) while the fight goes on is released to free-roam
with its sheet as it left (`leave_encounter`, when the ruleset tidies what only lasts a fight;
the same sheet an abandoned fight leaves). It starts or joins no other fight until that one ends,
and the end neither loots it nor advances it. A join is only into a fight one of the joiner's own
campaign's characters is in. A ruleset without `join_encounter` plays the attack as free-roam; one
without `standing` holds everyone to the fight's end. Both hooks must be pure functions of their
inputs and the Rng, like every encounter method. `creation_guidance(spec)` is the ruleset's own
count of what a build still wants, carried on a character preview; `starting_holdings(spec)` names
things a build gives its character to hold (a picked kit), which the engine makes items.
A known NPC without a sheet rolls a free-roam check on a first sheet built from its hint; that
sheet is for the roll and is not stored (a fight stores the one its combatants enter with).

Building it forced every d20 assumption out of the "generic" port into `uro_basic` (the full
forced-change list is the leak report in D-30). A narrate-only null ruleset would **not** have
counted — it exercises no encounter path, exactly where d20 leaks hid. The two built-ins now run
through the identical port + runner, which is the actual game-agnosticism proof.

A **third** built-in, `uro_pool` (D-55) — an original d6 dice-pool system — probes the axes neither
of those touches, and the port hosted it with **no changes**:

- **Target-number pools:** roll trait-many d6; the difficulty sets the target each die must reach
  (3+…6); count marks → `fail` / `success` / `triumph` (3+ marks).
- **Push-your-luck strain:** a failed roll is rerolled once at +1 strain, a standing resource.
- **Capability-degrading harm:** wounds shrink every pool (never below one die); 3 wounds = out.
- **Simultaneous exchanges:** every fighter commits, then the round resolves at once — most
  actions produce NO effect until the round closes, and two fighters can wound each other.
- **Milestones** from surviving encounters, not levels or failures.

Its affordances carry real difficulties (`investigate` hard 5+, `talk_down` normal 4+, `endure` normal
4+, `hold_firm` easy 3+) — the mechanics gate passes an affordance's difficulty into the check. Hosting it needed no PORT
change, but the holistic review found the shared runner kept only each turn's FIRST effect trace
(now every trace is kept, so a simultaneous round's strikes all reach the narrator) and that a mutual
knockout left no fallout (now everyone downed is wounded; with no winner, nothing is looted).

**Free-roam checks change sheets (D-61).** A check that changes its actor's sheet returns the new
sheet in `CheckResult.sheet`. The ruleset applies its own rules, and the engine commits the result
as `SheetUpdated` in the beat, just as an encounter's harm arrives through its final sheets. Today
that means:
- a pushed Uro Pool check costs +1 strain;
- a PbtA miss marks XP, through PbtA's own `progression`, so a full track advances the weakest stat;
- a d20 check changes nothing.

The gate threads a changed sheet into the actor's next check in the same beat, so a second push
sees the first one's strain. A fight in the same beat starts from the checked sheets. Only the
ACTING player character's sheet takes a check's consequences: another participant's PC is never
rolled for in someone else's beat (the fight path's PvP rule), and an NPC's check is reported
(`CheckResolved`) but changes nothing, just as only PCs advance (D-63).

**Fights and downtime (D-63).** The engine says WHEN, the ruleset says WHAT, and the world's
settings say HOW MUCH. Two port hooks:
- **`conclude_encounter(state, outcome, pcs)`** returns every combatant's sheet once a fight is over.
  That is what gets committed, after the ruleset's own aftermath. The engine tells it which
  combatants are player characters (`Combatant.is_pc`), so foes don't advance.
- **`downtime(sheet, days)`** runs for each of the ruleset's sheets when a branch's time skips (a
  campaign time-skip, or a fork with one). It commits as `SheetUpdated` caused by the ruleset,
  right after the TimeAdvanced commit, under the branch's react lock, and a fault there can't fail
  the durable skip.

The built-ins:
- **Uro Basic:** a PC still standing on the winning side gains `levels_per_win` (default 1), and a
  level-up restores hit points if `heal_on_level` (default on).
- **Uro Pool:** a PC still standing earns `milestones_per_fight` (default 1); `rest_days` of downtime
  (default 1; 0 turns it off) clear strain.
- **PbtA:** each move a PC missed in a fight marks `xp_on_conflict_miss` (default 1). It has no
  downtime rule.

## Writing a ruleset plugin (D-65)

A game that needs rules none of the built-ins have ships them as its own Python package. Uro finds it
through an entry point; the example is `examples/plugins/uro-coinflip`, a complete coin-flip
ruleset in one file. A plugin needs:
- **An entry point** in the `uro.rulesets` group. Its name is the ruleset id a world declares
  (`[ruleset] id`), and it points at a factory taking the world's `[ruleset.config]` (a class whose
  `__init__(config)` validates them works):
  ```toml
  [project.entry-points."uro.rulesets"]
  coinflip = "uro_coinflip:CoinFlip"
  ```
- **`api_version = RULESET_API_VERSION`** (`uro_core.rulesets.base`), the port version it was written
  against; v1 is the D-63 port.
- **Every port method:** the character model and `progression`, `config_schema`, free-roam checks,
  the encounter loop, and the D-63 hooks `conclude_encounter` and `downtime`.
- **Settings validation that refuses unknown keys,** so a typo in a pack fails `validate`.

The registry checks each plugin once, at first use: its id must match its entry-point name, its
`api_version` must match, and every method must be present. A factory that is a class is checked on
the class itself, so a ruleset may have REQUIRED settings (a world supplies them); any other factory
is built once with empty settings to check it. The same contract is checked on every ruleset
`resolve` builds (an embedder's `register()` included) and by the `Engine` it's handed to, so an
incompatible ruleset fails at construction, never mid-fight. Two plugins claiming one id are both
refused, never decided by install order. A plugin that fails any of these, or
fails to import, is listed by `uro ruleset list` (and `GET /rulesets` as `unusable`) with the
reason, and any world declaring it is refused. It is never silently missing. A plugin can't take
a built-in's id; the built-in stays.

Installing a plugin is trusting its code, like any package you install. World packs still never
ship code (D-33): a pack names a ruleset, it can't bring one.

## Encounters as the federation seam

An encounter is "hand authority to a resolver, receive effects back as events." Usually the resolver is the in-process ruleset, turn by turn — but the port deliberately allows **out-of-band resolution**: an encounter may be parked with an external resolver (a real game engine running its own battle), and resolution arrives later as an **outcome bundle** — validated like any other untrusted input (external trust tier, `13-contracts.md`). This is Chronicler mode's mechanical door (D-25): Final Fantasy Tactics keeps its battle feel; Uro gets the war story. The full ingestion contract (domain declarations, bundle schema, distillation rules) is OQ-12 and stays unbuilt beyond the Phase 5 toy proof until a real external game demands it.

## What this enables

A rules-light narrative system (PbtA-style 2d6) is now a shipped built-in (`uro_pbta`, above) —
proof the port hosts a non-d20 system without engine changes. Pathfinder-ish plugins or a
consumer's fully custom system follow the same seam, all without touching engine code. A
"no-mechanics" world remains possible by binding a trivial ruleset whose checks always
narrate-only; the engine itself never special-cases mechanics-free play.

## Uro Composable: a game that is its settings (D-114)

A **fourth** built-in, `uro-composable`, carries no vocabulary. The three above each fix their
words in code (six abilities, four stats, three traits); here everything a game is arrives as the
ruleset's settings (`[ruleset.config]` on a world, `ruleset_config` on a campaign), validated like
any settings. The code knows steps, bands, counters and tags; "Strength", "Anger", "hit points" and
"Composure" are strings in someone's data. Two examples that share no word play through the same
code: `examples/definitions/classic-six.toml` (on a d20) and `six-feelings.toml` (on 2d6). Read a
game with `uro ruleset describe uro-composable --config <file>` or `POST /rulesets/describe`.

The settings are `{definition, resolver}`:

- **`resolver`**: `{kind: "d20" | "2d6" | "pool", ...tuning}`. It turns a rating's **step** and a
  **difficulty** (`easy`, `normal`, `hard`, `extreme`) into dice and a **band** (`fail`, `cost`,
  `success`, `great`; a resolver produces only some). Any definition plays under any resolver.

  | Resolver | Dice | Difficulty | Bands |
  |---|---|---|---|
  | `d20` | d20 + 2 x step (`per_step`), plus `base` (default 0) | a target: 8 / 12 / 16 / 20 | `fail` below, `success` at it, `great` at target + 10 or a natural 20 |
  | `2d6` | 2d6 + (step - 1, held to -1..+3) | a shift: +1 / 0 / -1 / -2 | `fail` to 6, `cost` 7 to 9, `success` 10+; `great` at 12+ only if turned on |
  | `pool` | max(step, 1) d6 | the face a die must reach: 3 / 4 / 5 / 6 | `fail` none, `success` one or two, `great` three; `push` rerolls a failed pool once, paid on a track |

  The defaults come from exact odds. Chance of anything but `fail` at `normal`, by step 0 to 5:
  d20 .45 .55 .65 .75 .85 .95; 2d6 .42 .58 .72 .83 .92 .92; pool .50 .50 .75 .88 .94 .97.
- **`definition`**, every part optional:
  - `scale` (`min`, `max`, `default`, `words` per step) and `ratings` (`key`, `label`, `describes`).
  - `tracks`: counters with `min`, `max` (a number, or `{base, per: {rating, times}}`), `start`,
    `renew` (`downtime_days`, `encounter`), `at_min`/`at_max` (a tag worn while it sits there) and
    a `role`: `harm` (out of a fight at `out_at`) or `advance` (full opens the advancement).
  - `tags` (`lasts`: `until_removed`, `encounter`, or N: gone after one rest of at least N days;
    days of play don't add up) and `modifiers`
    (`applies_to` ratings or actions or `all`, `when: {has, lacks}`, `side: self | against`,
    `change: {step, band}`, `stack`).
  - `actions`: `uses` (the ratings it may roll: one affordance each, `key` or `key.rating`),
    `triggers`, `difficulty`, `cost`, `harm`, `in_fight`, and `effects` per band:
    `{adjust, by | to, who}`, `{tag, who}`, `{untag, who}`, `{leave: true}`.
  - `gear`: `{tag, modifier}`, what a tag on a held thing (`data.tags`) means while it is held.
  - `cues` (D-122): `{key, describes}`, what the game asks to be told of when the story shows it.
  - `pack` (D-120): what a character carries, kept in the sheet. `slots` (`key`, `label`, the
    tags it `fits`, `room`), `room` (how many different things), `claim` (the tags a player may
    give a thing they add). The sheet then has `pack: [{id, name, tags, count, slot}]`; what a
    pick gives to hold goes there, in a slot when it fits, and the engine is handed nothing to
    hold. A carried thing's tags reach `gear` only while it is in a slot (with no slots, while
    carried). The player answers the standing choice `pack` with `{do: "add", name, kind?,
    count?}`, `{do: "ready", thing, slot}`, `{do: "stow", thing}`, `{do: "use", thing,
    count?}` or `{do: "drop", thing, count?}`; its options list each thing (`thing`, `name`,
    `count`, `tags`, `slot`, the slots it may go to now as `ready`) and `{add: true, kinds}`
    while there is room. It sees the sheet alone: it doesn't know a fight is on (a fight plays
    from the sheets its fighters entered with, so what this choice changes mid-fight is
    overwritten at the fight's end; in a fight a thing is used as a move, D-124).
    `wares` (D-121) are things the game knows by name (`key`, `name`, `describes`, `tags`,
    `modifiers` held while in use, `use`: what using one up does, tracks moved by a number);
    `{do: "add", ware}` adds one, and a pick's option may give `wares`. A carried thing keeps
    `text`, `does` (words a client shows; no rule reads them) and `ware`, changed with `{do:
    "describe", thing, text?, does?}`. `craft` (`step`, `count`) lets an added thing carry
    `modifiers` of its own: so many, each a step of so much, each naming what it applies to.
    **Using a thing (D-123).** A ware's `use` lists what one use does: to its user `{adjust, by
    | to}` (a number, never dice), `{tag}`, `{untag}` and `{lend: [modifier], acts?, lasts,
    label?}`; to someone else in a fight (`who: "target"`) `{adjust}` (dice too) and tags.
    What is lent sits in the sheet's `lent` until it lapses: `lasts: "check"` (the next check
    one of its modifiers applies to), `"encounter"` (a fight's end) or a number of days of
    rest. `charges` (`max`, `renew` like a track's) make a thing one that is used without being
    used up; without them a use takes one of them. `{do: "use"}` outside a fight refuses a
    thing aimed at someone. `craft.use` lets a thing a player adds carry a `use` and `charges`
    of its own (`{do: "add", …, use?, charges?}`), and `{do: "craft", thing, kind?, weight?,
    modifiers?, use?, charges?, acts?}` sets what such a thing does again; a thing also keeps
    `labels` (words under names a client chooses; no rule reads them). Each thing's option
    carries `modifiers`, `use`, `usable`, `charges`, `acts`, `weight` and `labels`.
    **In a fight (D-124).** `encounter.acts` (default 1) is how many acts a fighter takes on its
    turn; a ware's `acts` adds to its holder's while in use, a thing a player made may carry
    `acts` up to `craft.acts`, and a `lend` may give some. `hold` passes what is left of a turn;
    a round where everyone commits at once is one act each. A carried thing with a use left is
    a move, `use:<thing id>` among `legal_actions` (with targets when it is aimed): no check is
    rolled, what it does lands at once, and the effect's kind is `used` (a turn that puts its
    target out reads `out`, as after a strike). A second use of the like renews what the first
    lent; it never adds to it. A thing a player makes lends at most `craft.count` modifiers and
    `craft.acts` acts across its whole use.
    **Until ended, and at no cost (D-126).** A `lend` may last `until_ended`: no check, fight
    or rest takes it back; its holder ends it with `{do: "end", lent}` (any lent thing may be
    ended so), and it goes when the thing that lent it leaves the pack. Only a thing that stays
    may lend so (`kept`, or with charges). A ware's lend is keyed to the ware; a thing a player
    made is its own source, so two of one name switch on and off apart. `kept: true` on a ware
    (or on a thing a player makes, where `craft.use` allows a use) makes a use cost nothing:
    the thing is neither used up nor holds charges. In a fight each thing lent until ended is
    the legal action `end:<lent id>` (the effect's kind is `ended`), and it and a use that only
    lends until ended take no act: they land at once and the turn is still the fighter's. A
    thing's option carries `kept` and `lent` (the ids of what it has lent and still holds).
    **Weight (D-125).** `pack.load` (`limit`: a number or `{base, per}`, `over`: a tag) and a
    `weight` on wares, on what a pick gives and on a thing a player adds: while everything
    carried weighs more than the limit, its carrier wears the tag, and the game says what that
    tag does. The tag is the pack's alone: a definition where anything else gives or takes it,
    or where it lapses, is refused. The choice's options end with `{load: true, weight, limit,
    over}`. (`room` bounds what a player adds; a kit may start a character past it.)
  - `lists` of options (each may give tags, steps, room on a track, things to hold), `creation`
    (`array`, `budget`, `roll`, `pick`) and `advancement` (`budget` or `pick`, with `then`).
  - `encounter` (`by`: a rating, `alternate` or `simultaneous`; `award`), `foes` (tiers, each
    picked by the threat words it lists; a spec can't ask for one; D-116: tiers picked only by the five
    standard words keep that whole scale; any other word makes the scale the tiers' own words,
    with optional `threat_measures` and `threat_examples` saying what they measure; D-163: a tier
    with a `kind` is that kind's own, for the words it lists or, with none, whenever no other tier
    of the kind fits; `ratings` adds steps to single ratings, `tags` are worn from the start, `looks`
    goes to the narrator, and `against = "facing"` counts `steps` from the best rating of those it
    meets, averaged, kept on the scale), `ready_made`
    (`{name, line, spec}`), `credits`.

A spec is `{ratings?, picks?, seed?}`. An empty one is the default character; one that answers
any creation choice must complete every array and pick and stay within a budget (points may be
left unspent), and a preview's `guidance` says what is left (`left`, `complete`) and reads each
rating for a creator (`ratings.<key>`: `step`, the scale's `word`, how the resolver `reads` it
such as `+2` or `3d6`, and `can_raise` / `can_lower` under the creation's rules, so a client
never counts points itself). A rolled creation uses the spec's
`seed`. Outside a fight an effect on a `target` does nothing (a check is handed one sheet). A
band's effects are only used under a resolver that rolls that band (`cost` under `2d6` only).
Answering an advancement always starts the advance track over unless its `then` already did. A
sheet made under another definition is read as this one's (missing ratings at their default). With no `encounter`, a violent action is a check like any other. The
language stops at these pieces: a game they can't express is a code plugin (D-65).
