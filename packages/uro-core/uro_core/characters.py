"""A campaign's game and its players' characters (D-112): one implementation both surfaces call
(the CLI and the server, D-60).

- **A campaign may choose its own game.** At start it may name a ruleset and settings, validated by
  that ruleset as a pack's are; the campaign pins both as a snapshot. Named neither, a campaign on a
  fork carries the pin of the story the fork came from (`inherited_ruleset_pin`), and any other
  plays its world's, as before.
- **A character is built from a spec.** The spec is opaque, handed to the pinned ruleset's
  `new_character`; a spec it can't build is refused with its own located problems
  (`CharSpecError`). A preview runs the same build and writes nothing.
- **A build stays open until the story starts.** A PC's spec and name may change until the first
  beat on its branch after it was bound; after that only play changes a sheet. The store checks it
  and commits the change in one transaction (`amend_character`).

This is a composition module (it resolves rulesets through the registry), outside the core ring.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Any

from pydantic import BaseModel, Field

from uro_core.domain.events import (
    CausedBy,
    actor_renamed,
    item_created,
    item_transferred,
    sheet_updated,
)
from uro_core.domain.ids import new_id
from uro_core.errors import StaleStateError
from uro_core.pipeline.encounter import still_held
from uro_core.ports.projections import EngineStore
from uro_core.providers.base import Message
from uro_core.rulesets.base import (
    Award,
    CharSpec,
    CharSpecError,
    Choice,
    Holding,
    Ruleset,
    Sheet,
    SpecProblem,
    answered,
    build_character,
    catalogue,
    check_holdings,
    creation_guidance,
    pending_choices,
    sheet_reads,
    spec_schema_of,
    starting_holdings,
)
from uro_core.rulesets.registry import DEFAULT_RULESET_ID, resolve, resolve_for_campaign
from uro_core.rulesets.rng import Rng
from uro_core.timeline.gear import starting_gear
from uro_core.timeline.models import Campaign, RulesetPin

__all__ = [
    "CharSpecError",
    "CharacterFrozen",
    "CharacterView",
    "Preview",
    "campaign_game",
    "character_sheet",
    "join_campaign",
    "own_character",
    "preview_character",
    "propose_character",
    "rebuild_character",
    "start_campaign",
]


ENCOUNTER_MODES = ("auto", "turns")


class CharacterFrozen(ValueError):
    """A character's build can no longer change (D-112); the message says why."""


class Game(BaseModel):
    """What a new campaign will play: the ruleset id and version to pin, and the settings it pins
    for itself (`own`, a snapshot), or None to follow its world's."""

    model_config = {"arbitrary_types_allowed": True}

    ruleset: Any  # a bound Ruleset
    pin: RulesetPin
    own: dict[str, Any] | None = None


class Preview(BaseModel):
    """A character build checked without writing anything: the sheet it would make, or why not."""

    ok: bool
    ruleset: str
    sheet: Sheet | None = None
    problems: list[SpecProblem] = Field(default_factory=list)
    # D-114: what the build still wants (points to spend, picks to make), in the ruleset's own
    # shape, when the ruleset says; None when it doesn't
    guidance: dict[str, Any] | None = None


class CharacterView(BaseModel):
    """A participant's own character (D-112): its sheet as the ruleset shapes it and what it holds,
    and whether its build may still change. Nothing of anyone else's."""

    campaign_id: str
    participant_id: str
    actor_id: str
    name: str
    ruleset: str
    sheet: Sheet | None = None
    holdings: list[dict[str, Any]] = Field(default_factory=list)
    build_open: bool
    frozen_reason: str = ""
    # D-113: choices the ruleset left for this player (how the character grows, what a setback
    # costs), answered with `answer_character_choice`; play never waits on them
    choices: list[Choice] = Field(default_factory=list)
    # D-119: how the sheet reads to its player where the ruleset keeps a value one way and says
    # it another (`{"ratings": {"str": {"step": 4, "word": "", "reads": "+3"}}}`); None when
    # the ruleset says nothing
    reads: dict[str, Any] | None = None


async def campaign_game(
    store: EngineStore,
    branch_id: str,
    *,
    ruleset_id: str | None = None,
    ruleset_config: dict[str, Any] | None = None,
) -> Game:
    """The game a new campaign on `branch_id` will play. Given a ruleset or settings, that (the
    settings default to the world's when the ruleset is the world's, else to the ruleset's own);
    given neither, the story a fork came from, else the world's. Invalid settings or an unknown
    ruleset raise as `resolve` does (ValueError / KeyError)."""
    world = await store.world_ruleset(branch_id)
    if ruleset_id is None and ruleset_config is None:
        inherited = await store.inherited_ruleset_pin(branch_id)
        if inherited is not None:
            rs = resolve(inherited.id, inherited.version, inherited.config)
            pin = RulesetPin(id=rs.id, version=inherited.version, config=inherited.config)
            return Game(ruleset=rs, pin=pin, own=dict(inherited.config))
        rs = resolve(world.id, world.version, world.config)
        return Game(
            ruleset=rs, pin=RulesetPin(id=rs.id, version=world.version, config=world.config)
        )
    rid = ruleset_id if ruleset_id is not None else world.id
    same = (rid or DEFAULT_RULESET_ID) == (world.id or DEFAULT_RULESET_ID)
    config = dict(ruleset_config) if ruleset_config is not None else (world.config if same else {})
    rs = resolve(rid, "", config)
    return Game(ruleset=rs, pin=RulesetPin(id=rs.id, version=rs.version, config=config), own=config)


def character_sheet(
    ruleset: Ruleset, spec: dict[str, Any] | None = None, *, player: bool = True
) -> Sheet:
    """A PC's sheet from an opaque spec (None or {} = the ruleset's default character). A spec the
    ruleset can't build raises `CharSpecError` with its problems. `player` is false for a build the
    world's author wrote (D-151)."""
    if spec is not None and not isinstance(spec, dict):
        raise CharSpecError([SpecProblem(message="a spec is a JSON object")])
    return build_character(ruleset, CharSpec(data=spec or {}, player=player), Rng(0))


async def _players_own(store: EngineStore, branch_id: str, spec: dict[str, Any] | None) -> bool:
    """Whether a spec is the player's own rather than, word for word, one the world suggests."""
    if not spec:
        return True
    return all(c.get("spec") != spec for c in await store.world_characters(branch_id))


async def _adopted_sheeted(store: EngineStore, branch_id: str, adopt_actor_id: str | None) -> bool:
    return (
        adopt_actor_id is not None and await store.get_sheet(branch_id, adopt_actor_id) is not None
    )


async def _as_suggested(
    store: EngineStore,
    branch_id: str,
    character: str | None,
    new_pc_name: str | None,
    spec: dict[str, Any] | None,
) -> tuple[str | None, dict[str, Any] | None]:
    """A new character begun as one the world suggests (D-113): its name (unless one is given)
    and its spec (unless the player edited it: a given spec wins). An unknown id raises
    `CharSpecError` located under `character`."""
    if character is None:
        return new_pc_name, spec
    suggested = {c.get("id"): c for c in await store.world_characters(branch_id)}
    found = suggested.get(character)
    if found is None:
        known = ", ".join(sorted(str(k) for k in suggested)) or "none"
        raise CharSpecError(
            [SpecProblem(loc=["character"], message=f"no such suggested character ({known})")]
        )
    return (new_pc_name or str(found.get("name") or character)), (
        spec if spec is not None else dict(found.get("spec") or {})
    )


CHOSEN = "chosen"  # the item kind of a holding a player chose at start (D-113)
GRANTED = "granted"  # the item kind of a holding the character's build gave it (D-114: a kit)


def granted_holdings(ruleset: Ruleset, spec: dict[str, Any] | None) -> list[dict[str, Any]]:
    """The things a spec gives its character to hold (D-114), as starting-item entries marked
    `granted`: what the ruleset's optional `starting_holdings` names for it (a kit the player
    picked). None for a ruleset without the hook."""
    held = starting_holdings(ruleset, CharSpec(data=spec or {}))
    return [{"name": h.name, "data": h.data, "kind": GRANTED} for h in held]


def chosen_holdings(
    ruleset: Ruleset, holdings: list[dict[str, Any]] | None
) -> list[dict[str, Any]]:
    """Things a new character starts holding (D-113), as starting-item entries marked `chosen`:
    each `{name, data?}`, checked by the ruleset when it declares a check for them. A malformed
    entry or one the ruleset refuses raises `CharSpecError`, located under `holdings`."""
    if holdings is None:
        return []
    if not isinstance(holdings, list):
        raise CharSpecError([SpecProblem(loc=["holdings"], message="holdings is a list")])
    problems: list[SpecProblem] = []
    parsed: list[Holding] = []
    for i, h in enumerate(holdings):
        name = h.get("name") if isinstance(h, dict) else None
        data = h.get("data", {}) if isinstance(h, dict) else None
        if not isinstance(name, str) or not name.strip():
            problems.append(SpecProblem(loc=["holdings", i, "name"], message="a non-empty name"))
        elif not isinstance(data, dict):
            problems.append(SpecProblem(loc=["holdings", i, "data"], message="data is an object"))
        else:
            parsed.append(Holding(item_id=f"new:{i}", name=name.strip(), data=data))
    if problems:
        raise CharSpecError(problems)
    try:
        check_holdings(ruleset, parsed)
    except CharSpecError as exc:
        raise CharSpecError(
            [SpecProblem(loc=["holdings", *p.loc], message=p.message) for p in exc.problems]
        ) from exc
    return [{"name": h.name, "data": h.data, "kind": CHOSEN} for h in parsed]


def _no_holdings_for_an_adopted_actor() -> CharSpecError:
    return CharSpecError(
        [SpecProblem(loc=["holdings"], message="only a new character chooses what it starts with")]
    )


async def _pc_sheet(
    store: EngineStore,
    branch_id: str,
    ruleset: Ruleset,
    spec: dict[str, Any] | None,
    adopt_actor_id: str | None,
) -> Sheet:
    """A new PC's sheet: from the player's spec; for an adopted actor with none given, from the
    spec and danger word the actor carries (a pack's authored build, D-112 review), falling back
    to the ruleset's default if that doesn't build under this game."""
    if spec is not None or adopt_actor_id is None:
        player = await _players_own(store, branch_id, spec)
        return character_sheet(ruleset, spec, player=player)
    data, threat = await store.actor_spec(branch_id, adopt_actor_id)
    try:
        return build_character(ruleset, CharSpec(data=data, threat=threat), Rng(0))
    except CharSpecError:
        return build_character(ruleset, CharSpec(threat=threat), Rng(0))


def _no_spec_for_a_sheeted_actor() -> CharSpecError:
    return CharSpecError(
        [SpecProblem(message="an adopted character keeps the sheet it already has")]
    )


async def start_campaign(
    store: EngineStore,
    world_id: str,
    branch_id: str,
    *,
    participant_id: str,
    new_pc_name: str | None = None,
    adopt_actor_id: str | None = None,
    spec: dict[str, Any] | None = None,
    ruleset_id: str | None = None,
    ruleset_config: dict[str, Any] | None = None,
    seed: int = 0,
    encounters: str = "auto",
    holdings: list[dict[str, Any]] | None = None,
    character: str | None = None,
) -> Campaign:
    """Start a campaign whose game is `campaign_game`'s and whose PC is built from `spec`, holding
    the world's starting gear and the `holdings` the player chose (D-113).
    `encounters` is how its fights play: "auto" (one beat) or "turns" (the player picks each of
    their character's actions)."""
    if encounters not in ENCOUNTER_MODES:
        raise ValueError(f"encounters is one of {', '.join(ENCOUNTER_MODES)}")
    new_pc_name, spec = await _as_suggested(store, branch_id, character, new_pc_name, spec)
    game = await campaign_game(
        store, branch_id, ruleset_id=ruleset_id, ruleset_config=ruleset_config
    )
    sheeted = await _adopted_sheeted(store, branch_id, adopt_actor_id)
    if spec is not None and sheeted:
        raise _no_spec_for_a_sheeted_actor()
    own = await _players_own(store, branch_id, spec)
    pc_sheet = None if sheeted else character_sheet(game.ruleset, spec, player=own)
    if holdings is not None and new_pc_name is None:
        raise _no_holdings_for_an_adopted_actor()
    chosen = chosen_holdings(game.ruleset, holdings)

    pc_sheet = (
        None if sheeted else await _pc_sheet(store, branch_id, game.ruleset, spec, adopt_actor_id)
    )
    return await store.start_campaign(
        world_id,
        branch_id,
        participant_id=participant_id,
        new_pc_name=new_pc_name,
        adopt_actor_id=adopt_actor_id,
        pc_sheet=pc_sheet,
        starting_items=(
            [*await starting_gear(store, branch_id), *granted_holdings(game.ruleset, spec), *chosen]
            if new_pc_name is not None
            else None
        ),
        ruleset_id=game.pin.id,
        ruleset_version=game.pin.version,
        seed=seed,
        ruleset_config=game.own,
        encounters=encounters,
    )


async def join_campaign(
    store: EngineStore,
    campaign: Campaign,
    *,
    participant_id: str,
    new_pc_name: str | None = None,
    adopt_actor_id: str | None = None,
    spec: dict[str, Any] | None = None,
    holdings: list[dict[str, Any]] | None = None,
    character: str | None = None,
) -> str:
    """Seat a participant on a campaign with a PC built from `spec` under the campaign's game,
    holding the world's starting gear and the `holdings` they chose (D-113). Returns the PC's
    actor id (an already-seated participant keeps theirs)."""
    new_pc_name, spec = await _as_suggested(store, campaign.branch_id, character, new_pc_name, spec)
    sheeted = await _adopted_sheeted(store, campaign.branch_id, adopt_actor_id)
    if spec is not None and sheeted:
        raise _no_spec_for_a_sheeted_actor()
    if holdings is not None and new_pc_name is None:
        raise _no_holdings_for_an_adopted_actor()
    ruleset = await resolve_for_campaign(store, campaign)
    chosen = chosen_holdings(ruleset, holdings)
    pc_sheet = None
    if not sheeted:
        own = await _players_own(store, campaign.branch_id, spec)
        pc_sheet = character_sheet(ruleset, spec, player=own)

        pc_sheet = await _pc_sheet(
            store,
            campaign.branch_id,
            await resolve_for_campaign(store, campaign),
            spec,
            adopt_actor_id,
        )
    return await store.bind_pc(
        campaign.campaign_id,
        participant_id,
        adopt_actor_id=adopt_actor_id,
        new_pc_name=new_pc_name,
        pc_sheet=pc_sheet,
        starting_items=(
            [
                *await starting_gear(store, campaign.branch_id),
                *granted_holdings(ruleset, spec),
                *chosen,
            ]
            if new_pc_name is not None
            else None
        ),
        ruleset_id=campaign.ruleset_id,
    )


async def preview_character(
    store: EngineStore,
    *,
    branch_id: str,
    spec: dict[str, Any] | None,
    campaign: Campaign | None = None,
    ruleset_id: str | None = None,
    ruleset_config: dict[str, Any] | None = None,
) -> Preview:
    """The sheet a spec would make, under a campaign's game or the one a new campaign on the branch
    would play, or the ruleset's problems with it. Writes nothing."""
    if campaign is not None:
        ruleset = await resolve_for_campaign(store, campaign)
    else:
        game = await campaign_game(
            store, branch_id, ruleset_id=ruleset_id, ruleset_config=ruleset_config
        )
        ruleset = game.ruleset
    own = await _players_own(store, branch_id, spec) if isinstance(spec, dict) else True
    guidance = (
        creation_guidance(ruleset, CharSpec(data=spec or {}, player=own))
        if spec is None or isinstance(spec, dict)
        else None
    )
    try:
        sheet = character_sheet(ruleset, spec, player=own)
    except CharSpecError as exc:
        return Preview(ok=False, ruleset=ruleset.id, problems=exc.problems, guidance=guidance)
    return Preview(ok=True, ruleset=ruleset.id, sheet=sheet, guidance=guidance)


async def _pc(store: EngineStore, campaign: Campaign, participant_id: str) -> str:
    actor_id = await store.pc_for_participant(campaign.campaign_id, participant_id)
    if actor_id is None:
        raise KeyError(f"{participant_id!r} has no character in this campaign")
    return actor_id


async def rebuild_character(
    store: EngineStore,
    campaign: Campaign,
    participant_id: str,
    *,
    spec: dict[str, Any] | None = None,
    name: str | None = None,
    holdings: list[dict[str, Any]] | None = None,
) -> CharacterView:
    """Replace a participant's character build, name and/or chosen holdings while it is open
    (until the first beat after it was bound). New `holdings` replace the ones the player chose at
    start (the world's starting gear stays). A spec or holdings the ruleset refuses raises
    `CharSpecError`; a frozen build raises `CharacterFrozen` saying why; no PC raises KeyError."""
    actor_id = await _pc(store, campaign, participant_id)
    if spec is None and name is None and holdings is None:
        raise CharSpecError(
            [SpecProblem(message="nothing to change: give a spec, a name or holdings")]
        )
    if name is not None and not name.strip():
        raise CharSpecError([SpecProblem(loc=["name"], message="a name can't be empty")])
    ruleset = await resolve_for_campaign(store, campaign)
    cause = CausedBy(kind="player_action", participant_id=participant_id)
    events = []
    if spec is not None:
        own = await _players_own(store, campaign.branch_id, spec)
        sheet = character_sheet(ruleset, spec, player=own)
        events.append(
            sheet_updated(actor_id=actor_id, sheet=sheet, ruleset_id=ruleset.id, caused_by=cause)
        )
    if name is not None:
        events.append(actor_renamed(actor_id=actor_id, name=name.strip(), caused_by=cause))
    # what a build gave (a kit) follows the build; what the player chose follows `holdings`
    replaced: dict[str, list[dict[str, Any]]] = {}
    if spec is not None and callable(getattr(ruleset, "starting_holdings", None)):
        granted = granted_holdings(ruleset, spec)
        had = any(
            h.get("kind") == GRANTED for h in await store.holdings(campaign.branch_id, actor_id)
        )
        if granted or had:  # a build that gives and gave nothing changes nothing held
            replaced[GRANTED] = granted
    if holdings is not None:
        replaced[CHOSEN] = chosen_holdings(ruleset, holdings)
    if replaced:
        for old in await store.holdings(campaign.branch_id, actor_id):
            if old.get("kind") in replaced:  # put down what was held before: it leaves the world
                events.append(
                    item_transferred(
                        item_id=old["item_id"], from_ref=actor_id, to_ref="", caused_by=cause
                    )
                )
        for kind, entries in replaced.items():
            for entry in entries:
                events.append(
                    item_created(
                        item_id=f"i:{new_id()}",
                        name=entry["name"],
                        owner_ref=actor_id,
                        data=entry["data"],
                        kind=kind,
                        caused_by=cause,
                    )
                )
    try:
        # a name and chosen holdings are a new character's to change, never an adopted one's
        await store.amend_character(
            campaign.branch_id,
            actor_id,
            events,
            renames=name is not None or bool(replaced),
        )
    except ValueError as exc:
        raise CharacterFrozen(str(exc)) from exc
    return await own_character(store, campaign, participant_id)


async def own_character(
    store: EngineStore, campaign: Campaign, participant_id: str
) -> CharacterView:
    """A participant's own character: its sheet, what it holds, and whether its build is open."""
    actor_id = await _pc(store, campaign, participant_id)
    actor = await store.get_actor(campaign.branch_id, actor_id)
    sheet = await store.get_sheet(campaign.branch_id, actor_id)
    reason = await store.character_frozen(campaign.branch_id, actor_id)
    ruleset = campaign.ruleset_id or (await store.world_ruleset(campaign.branch_id)).id
    bound = await resolve_for_campaign(store, campaign)
    holdings = await store.holdings(campaign.branch_id, actor_id)
    return CharacterView(
        campaign_id=campaign.campaign_id,
        participant_id=participant_id,
        actor_id=actor_id,
        name=actor.name if actor is not None else "",
        ruleset=ruleset or DEFAULT_RULESET_ID,
        sheet=sheet,
        holdings=holdings,
        build_open=reason is None,
        frozen_reason=reason or "",
        choices=pending_choices(bound, sheet),
        reads=sheet_reads(bound, sheet, [Holding(**h) for h in holdings]),
    )


class ChoiceError(ValueError):
    """An answer that can't be taken now (D-113): the character changed meanwhile."""


async def _someone_near(
    store: EngineStore, campaign: Campaign, ruleset: Ruleset, target: str
) -> tuple[dict[str, Sheet | None], dict[str, Sheet]]:
    """Whom an answer may be for (D-154), with their sheet as stored and as the ruleset is given
    it: another character of this campaign, or someone alive whom the last turn left there, in no
    fight. Refuses anyone else."""
    branch = campaign.branch_id

    def no(why: str) -> CharSpecError:
        return CharSpecError([SpecProblem(loc=["answer", "target"], message=why)])

    actor = await store.get_actor(branch, target)
    last = await store.recent_beats(branch, 1)
    scene = last[-1].scene if last else None
    here = target in await store.campaign_pcs(campaign.campaign_id) or (
        scene is not None and target in scene.present
    )
    if actor is None or actor.status == "dead" or not here:
        raise no("they aren't with you")
    for started, log in await store.open_encounters(branch):
        if target in still_held(ruleset, started, log):
            raise no("they are in a fight")
    sheet = await store.get_sheet(branch, target)
    if sheet is not None:
        return {target: sheet}, {target: sheet}
    data, threat = await store.actor_spec(branch, target)
    try:
        built = build_character(ruleset, CharSpec(data=data, threat=threat), Rng(0))
    except CharSpecError:  # a spec written for another game
        built = build_character(ruleset, CharSpec(threat=threat), Rng(0))
    return {target: None}, {target: built}


async def answer_character_choice(
    store: EngineStore,
    campaign: Campaign,
    participant_id: str,
    choice_id: str,
    answer: dict[str, Any],
    *,
    on_days: Callable[[Campaign, int, str], Awaitable[Any]] | None = None,
) -> CharacterView:
    """Answer one of the choices the ruleset left on a participant's character (D-113): the
    ruleset checks the answer and returns the new sheet, committed as `SheetUpdated` only if the
    sheet hasn't changed since it was read. Not a beat: no turn, no narration. A
    refused answer or a choice that isn't pending raises `CharSpecError`; a sheet that changed
    meanwhile, `ChoiceError`; no PC, KeyError.

    An answer may name someone it is for (`target`, an actor id): a ruleset that reads others is
    given their sheet and may change it for the better (D-154). One that takes days hands them to
    `on_days(campaign, days, actor_id)` (`Engine.rest`), which a caller with an engine passes;
    without it the clock alone moves. At a table of several the clock stays: one player's night
    isn't everyone's (D-77)."""
    if not isinstance(answer, dict):
        raise CharSpecError([SpecProblem(loc=["answer"], message="an answer is a JSON object")])
    actor_id = await _pc(store, campaign, participant_id)
    sheet = await store.get_sheet(campaign.branch_id, actor_id)
    if sheet is None:
        raise CharSpecError([SpecProblem(loc=["choice_id"], message="no such pending choice")])
    ruleset = await resolve_for_campaign(store, campaign)
    # A fight plays from the sheets its fighters entered with and writes them back when it ends:
    # an answer given meanwhile would be lost (D-139)
    for started, log in await store.open_encounters(campaign.branch_id):
        if actor_id in still_held(ruleset, started, log):
            raise ChoiceError("your character is in a fight; answer this when it is over")
    read: dict[str, Sheet | None] = {}
    others: dict[str, Sheet] = {}
    # only for a ruleset that reads others: to any other, `target` is a word of its own answer
    target = answer.get("target") if callable(getattr(ruleset, "choose", None)) else None
    if isinstance(target, str) and target and target != actor_id:
        read, others = await _someone_near(store, campaign, ruleset, target)
    got = answered(ruleset, sheet, choice_id, answer, others)
    cause = CausedBy(kind="player_action", participant_id=participant_id)
    changed = {actor_id: got.sheet, **got.others}
    try:
        await store.append_beat(
            campaign.branch_id,
            [
                sheet_updated(actor_id=a, sheet=s, ruleset_id=ruleset.id, caused_by=cause)
                for a, s in changed.items()
            ],
            sheets_read={actor_id: sheet, **{a: s for a, s in read.items() if a in changed}},
        )
    except StaleStateError as exc:
        raise ChoiceError("the character changed meanwhile; read it again") from exc
    if got.days and len(await store.campaign_pcs(campaign.campaign_id)) == 1:
        if on_days is not None:
            await on_days(campaign, got.days, actor_id)
        else:
            await store.advance_day(
                campaign.branch_id,
                based_on_day=None,
                days=got.days,
                reason="rest",
                evidence="",
                caused_by=cause,
            )
    return await own_character(store, campaign, participant_id)


async def award_character(
    store: EngineStore, campaign: Campaign, participant_id: str, data: dict[str, Any]
) -> CharacterView:
    """Growth a game gives a participant's character (D-157): `data` is the ruleset's own award
    (`uro-5e`: `{"levels": 1}`, `{"xp": 300}`), handed to its `progression`. For whoever runs the
    game, not a player. `ChoiceError` in a fight or when the sheet changed; `CharSpecError` for an
    award the ruleset can't read; no PC, KeyError."""
    actor_id = await _pc(store, campaign, participant_id)
    sheet = await store.get_sheet(campaign.branch_id, actor_id)
    if sheet is None:
        raise KeyError("this character has no sheet")
    ruleset = await resolve_for_campaign(store, campaign)
    for started, log in await store.open_encounters(campaign.branch_id):
        if actor_id in still_held(ruleset, started, log):
            raise ChoiceError("the character is in a fight; award this when it is over")
    try:
        new = ruleset.progression(sheet, Award(data=data))
    except CharSpecError:
        raise
    except (ValueError, TypeError, KeyError, ArithmeticError) as exc:
        raise CharSpecError([SpecProblem(loc=["award"], message=str(exc))]) from exc
    if new != sheet:
        try:
            await store.append_beat(
                campaign.branch_id,
                [
                    sheet_updated(
                        actor_id=actor_id,
                        sheet=new,
                        ruleset_id=ruleset.id,
                        caused_by=CausedBy(kind="system"),
                    )
                ],
                sheets_read={actor_id: sheet},
            )
        except StaleStateError as exc:
            raise ChoiceError("the character changed meanwhile; read it again") from exc
    return await own_character(store, campaign, participant_id)


def ruleset_info(ruleset: Ruleset) -> dict[str, Any]:
    """What a client needs to build a character for a ruleset: its sheet, spec and settings
    schemas (the spec schema `{}` when the ruleset declares none)."""
    return {
        "id": ruleset.id,
        "version": ruleset.version,
        "sheet_schema": ruleset.sheet_schema(),
        "spec_schema": spec_schema_of(ruleset),
        "config_schema": ruleset.config_schema(),
        # D-114: the checks it offers the planner, as they stand under its settings
        "affordances": [a.model_dump() for a in ruleset.affordances()],
        # D-158: the line a client must show with these rules' words, "" when they ask for none
        "credits": str(getattr(ruleset, "credits", "") or ""),
        "catalogue": [dict(k) for k in (catalogue(ruleset) or {}).get("kinds", [])],
    }


# --- proposing a character from a description (D-112, Uro Loom request 14) ---

PROPOSAL_ROLE = "worldsmith"  # the authoring role backfill uses (unbound → the router's default)

_PROPOSAL_SYSTEM = """You turn a player's description of their character into a build for the
game's rules. Reply with ONLY a JSON object: {{"name": "<a name, if the description gives or
suggests one, else empty>", "spec": {{...}}}}. The spec follows this JSON Schema, and uses only the
keys it allows:

{schema}

Put in the spec what the description suggests (a strong, slow character: high strength, low
speed); leave out what it doesn't. Keep within every limit the schema states.{tone}"""


class Proposal(BaseModel):
    """A character build proposed from free text (D-112), checked through the same build a campaign
    start runs. Nothing is saved: the player edits `spec` and sends it to start or join."""

    ok: bool
    ruleset: str
    name: str = ""
    spec: dict[str, Any] = Field(default_factory=dict)
    sheet: Sheet | None = None
    problems: list[SpecProblem] = Field(default_factory=list)


def _without_nulls(node: Any) -> Any:
    """A proposed spec without its nulls and the objects they leave empty (live pass: under a
    strict schema a model writes `"level": null` for a field it leaves to the default)."""
    if isinstance(node, dict):
        kept = {k: _without_nulls(v) for k, v in node.items() if v is not None}
        return {k: v for k, v in kept.items() if v != {}}
    if isinstance(node, list):
        return [_without_nulls(v) for v in node]
    return node


def _strict_expressible(node: Any) -> bool:
    """Whether a schema survives structured outputs' closed objects (D-112 review): an object with
    no named properties but open extra keys (a `dict[str, int]` map) would close to `{}`, so the
    model could fill none of it. Such a schema rides in the prompt only."""
    if isinstance(node, dict):
        if (
            node.get("type") == "object"
            and not node.get("properties")
            and node.get("additionalProperties") not in (None, False)
        ):
            return False
        return all(_strict_expressible(v) for v in node.values())
    if isinstance(node, list):
        return all(_strict_expressible(v) for v in node)
    return True


def _with_defs_hoisted(spec_schema: dict[str, Any]) -> dict[str, Any]:
    """The reply's schema: {name, spec} with the spec schema nested and its `$defs` at the top, so
    its `#/$defs/…` references still resolve."""
    spec = dict(spec_schema)
    defs = spec.pop("$defs", None)
    out: dict[str, Any] = {
        "type": "object",
        "properties": {"name": {"type": "string"}, "spec": spec},
        "required": ["spec"],
    }
    if defs:
        out["$defs"] = defs
    return out


async def propose_character(
    store: EngineStore,
    router: Any,
    *,
    branch_id: str,
    description: str,
    campaign: Campaign | None = None,
    ruleset_id: str | None = None,
    ruleset_config: dict[str, Any] | None = None,
) -> Proposal:
    """Ask the bound model for a build matching `description` under a campaign's game (or the one a
    new campaign on the branch would play), given the ruleset's spec schema and the world's tone,
    then check it like a preview. A reply that isn't a JSON object is a proposal with a problem,
    never an exception; the call itself may raise ProviderError. The model call lives here, in the
    narrator layer, never in a ruleset."""
    if campaign is not None:
        ruleset = await resolve_for_campaign(store, campaign)
    else:
        ruleset = (
            await campaign_game(
                store, branch_id, ruleset_id=ruleset_id, ruleset_config=ruleset_config
            )
        ).ruleset
    schema = spec_schema_of(ruleset)
    tone, _ = await store.world_style(branch_id)
    system = _PROPOSAL_SYSTEM.format(
        schema=json.dumps(schema or {"type": "object"}, indent=2),
        tone=f"\n\nThe world's tone: {tone}." if tone else "",
    )
    raw = await router.complete(
        PROPOSAL_ROLE,
        [Message(role="system", content=system), Message(role="user", content=description)],
        json_mode=True,
        json_schema=(
            _with_defs_hoisted(schema)
            if schema.get("type") == "object" and _strict_expressible(schema)
            else None
        ),
        temperature=0.7,
        branch_id=branch_id,
    )
    try:
        reply = json.loads(raw[raw.find("{") : raw.rfind("}") + 1])
    except ValueError:
        reply = None
    spec = reply.get("spec") if isinstance(reply, dict) else None
    if not isinstance(spec, dict):
        return Proposal(
            ok=False,
            ruleset=ruleset.id,
            problems=[SpecProblem(message="the model's reply held no build; try again")],
        )
    name = reply.get("name") if isinstance(reply.get("name"), str) else ""
    spec = _without_nulls(spec)  # a strict schema makes a model write null for what it leaves out
    try:
        sheet = character_sheet(ruleset, spec)
    except CharSpecError as exc:
        return Proposal(ok=False, ruleset=ruleset.id, name=name, spec=spec, problems=exc.problems)
    return Proposal(ok=True, ruleset=ruleset.id, name=name, spec=spec, sheet=sheet)
