"""Uro Composable — the fourth built-in ruleset: a game that is entirely its settings (D-114).

It carries no vocabulary of its own. A world or a campaign hands it a DEFINITION (`definition.py`:
ratings on a step scale, tracks, tags, modifiers, actions, choices, and the optional gear,
encounter and foes) and picks a RESOLVER (`resolvers.py`: d20, 2d6 or a dice pool). This module
knows only steps, bands, counters and tags; "Strength", "Anger", "hit points" and "Composure" are
strings in someone's data. With empty settings it is a game with no checks: every beat is
narration.

    the sheet        {ratings: {key: step}, tracks: {key: {value, min, max}}, tags: [...],
                      picks: {choice: [option, ...]}, pending: [...], sizes: {track: max}}
    a check          the action's rating step, moved by the modifiers that apply → the resolver's
                     dice → a band → that band's effects on the one acting
    a fight          the same, with a foe: `against` modifiers count and `target` effects land;
                     someone is out when the harm track reaches its `out_at` end
    growing          the advance track fills → a pending choice the player answers (D-113)

Everything is a pure function of its inputs and the Rng, like every ruleset."""

from __future__ import annotations

from collections import Counter
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, model_validator

from uro_core.rulesets.base import (
    RULESET_API_VERSION,
    Action,
    ActionSpec,
    Affordance,
    Award,
    CharSpec,
    CharSpecError,
    CheckRequest,
    CheckResult,
    Choice,
    Combatant,
    Cue,
    Effect,
    EncounterCtx,
    EncounterOutcome,
    EncounterState,
    Holding,
    SpecProblem,
    ThreatScale,
    best_and_worst,
    spec_problems,
    split_threat,
)
from uro_core.rulesets.base import Sheet as SheetDict
from uro_core.rulesets.five_words import FIVE_WORDS
from uro_core.rulesets.rng import Rng
from uro_core.rulesets.uro_composable import definition as D
from uro_core.rulesets.uro_composable.definition import Definition, parse_dice
from uro_core.rulesets.uro_composable.resolvers import Pool, Resolver, TwoD6, roll, shift

_STRICT = ConfigDict(extra="forbid")
_USE_EFFECT: TypeAdapter[D.UseEffect] = TypeAdapter(D.UseEffect)
_ADVANCE = "advance"  # the id of the one pending choice: the advancement
_PACK = "pack"  # the id of the standing choice: what the character carries (D-120)
_USE = "use:"  # a fight's move that uses a carried thing: `use:<thing id>` (D-124)
_END = "end:"  # a fight's move that ends something lent until ended: `end:<lent id>` (D-126)
_MAX_COUNT = 999  # of one carried thing


class TrackState(BaseModel):
    value: int
    min: int
    max: int


class ChargeState(BaseModel):
    """The uses a carried thing holds (D-123), and what gives them back."""

    value: int
    max: int
    renew: D.Renew | None = None


class Lent(BaseModel):
    """Something a used thing lent its user for a while (D-123): modifiers, acts on a turn."""

    id: str
    name: str  # of the thing it came from
    modifiers: list[dict[str, Any]] = Field(default_factory=list)
    acts: int = 0
    lasts: Literal["check", "encounter", "until_ended"] | int = "encounter"
    label: str = ""
    # which thing and which effect of its use lent this: a later use of the like renews it
    source: str = ""


class Carried(BaseModel):
    """One thing in a character's pack (D-120): its name, the tags it carries, how many, and the
    slot it is in use in ("" while packed away)."""

    id: str
    name: str
    tags: list[str] = Field(default_factory=list)
    count: int = 1
    slot: str = ""
    # D-121: what it is in words, the ware it is one of, what it does in words (the game's or the
    # player's own, read by nobody but a client), and modifiers of its own within `craft`.
    text: str = ""
    ware: str = ""
    does: list[str] = Field(default_factory=list)
    modifiers: list[dict[str, Any]] = Field(default_factory=list)
    # D-123: what using it does when that is its own (a ware's is the ware's), the uses it holds
    # when it isn't used up, and words a client keeps with it (read by no rule).
    use: list[dict[str, Any]] = Field(default_factory=list)
    charges: ChargeState | None = None
    labels: dict[str, str] = Field(default_factory=dict)
    acts: int = 0  # D-124: more acts a turn while it is in use, when that is its own
    weight: int = 0  # D-125: of one of them
    kept: bool = False  # D-126: a use of it costs nothing


class Sheet(BaseModel):
    """The one sheet shape, whatever the game: every key in it is the definition's."""

    ratings: dict[str, int] = Field(default_factory=dict)
    tracks: dict[str, TrackState] = Field(default_factory=dict)
    tags: list[str] = Field(default_factory=list)
    picks: dict[str, list[str]] = Field(default_factory=dict)
    pending: list[str] = Field(default_factory=list)
    sizes: dict[str, int] = Field(default_factory=dict)  # a track's size, when a foe tier set it
    pack: list[Carried] = Field(default_factory=list)  # what it carries, in a game with a pack
    lent: list[Lent] = Field(default_factory=list)  # what used things lent it, until it lapses
    looks: str = ""  # how a foe tier says it looks (D-163)


class Spec(BaseModel):
    """What `new_character` takes. `ratings` and `picks` answer the definition's creation choices;
    `seed` is the dice of a rolled creation (the same seed, the same character). An empty spec is
    the default character. (A foe tier is picked by the engine's threat word, never by a spec.)"""

    model_config = _STRICT

    ratings: dict[str, int] | None = None
    picks: dict[str, list[str]] | None = None
    seed: int | None = None


# --- a sheet under a definition (module-level: the settings' own validation builds with them) ---


def _options(defn: Definition, sheet: Sheet) -> list[D.Option]:
    """Every option the character has picked, at creation or since."""
    sources = {c.name: c.source for c in defn.creation if isinstance(c, D.PickChoice)}
    if isinstance(defn.advancement, D.PickChoice):
        sources.setdefault(defn.advancement.name, defn.advancement.source)
    out: list[D.Option] = []
    for name, keys in sheet.picks.items():
        by_key = {o.key: o for o in defn.lists.get(sources.get(name, ""), [])}
        out += [by_key[k] for k in keys if k in by_key]
    return out


def _value(defn: Definition, sheet: Sheet, bound: int | str | D.Formula, lo: int, hi: int) -> int:
    if isinstance(bound, D.Formula):
        raw = bound.base + bound.per.times * sheet.ratings.get(bound.per.rating, 0)
    else:
        raw = lo if bound == "min" else hi if bound == "max" else int(bound)
    return max(lo, min(hi, raw))


def _size(defn: Definition, sheet: Sheet, track: D.Track) -> int:
    if track.key in sheet.sizes:
        return max(track.min + 1, sheet.sizes[track.key])
    top = (
        track.max if isinstance(track.max, int) else _value(defn, sheet, track.max, -(10**6), 10**6)
    )
    top += sum(o.tracks.get(track.key, 0) for o in _options(defn, sheet))
    return max(track.min + 1, top)


def _settle(defn: Definition, sheet: Sheet, key: str) -> None:
    """After a track moved: the tag it wears at either end, and the choice a full advance track
    opens."""
    track, state = defn.track(key), sheet.tracks[key]
    for tag, at in ((track.at_min, state.min), (track.at_max, state.max)):
        if tag is None:
            continue
        if state.value == at and tag not in sheet.tags:
            sheet.tags.append(tag)
        elif state.value != at and tag in sheet.tags:
            sheet.tags.remove(tag)
    if (
        track.role == "advance"
        and defn.advancement is not None
        and state.value >= state.max
        and _ADVANCE not in sheet.pending
    ):
        sheet.pending.append(_ADVANCE)


def _move(defn: Definition, sheet: Sheet, key: str, *, by: int = 0, to: int | None = None) -> int:
    """Set a track `to` a value or move it `by` one, held to its ends. Returns the change."""
    state = sheet.tracks.get(key)
    if state is None:
        return 0
    before = state.value
    state.value = max(state.min, min(state.max, to if to is not None else before + by))
    _settle(defn, sheet, key)
    return state.value - before


def _resize(defn: Definition, sheet: Sheet, *, fresh: bool = False) -> None:
    """Every track's ends from the definition and the sheet's ratings and picks. `fresh` also
    sets each value to its start (a new character); otherwise values are only held to the ends."""
    for track in defn.tracks:
        top = _size(defn, sheet, track)
        state = sheet.tracks.get(track.key)
        if state is None or fresh:
            start = _value(defn, sheet, track.start, track.min, top)
            sheet.tracks[track.key] = TrackState(value=start, min=track.min, max=top)
        else:
            state.min, state.max = track.min, top
            state.value = max(track.min, min(top, state.value))
        _settle(defn, sheet, track.key)
    for gone in [k for k in sheet.tracks if k not in {t.key for t in defn.tracks}]:
        del sheet.tracks[gone]


def _free(defn: Definition, sheet: Sheet, slot: D.PackSlot, but: str = "") -> int:
    """How many more things a slot takes, not counting the thing `but`."""
    return slot.room - sum(1 for c in sheet.pack if c.slot == slot.key and c.id != but)


def _fits(defn: Definition, sheet: Sheet, thing: Carried) -> list[str]:
    """The slots a carried thing may go into now: one of its tags fits, and there is room."""
    if defn.pack is None:
        return []
    return [
        s.key
        for s in defn.pack.slots
        if s.key != thing.slot
        and any(t in s.fits for t in thing.tags)
        and _free(defn, sheet, s, thing.id) > 0
    ]


def _like(sheet: Sheet, name: str, tags: list[str], ware: str = "") -> Carried | None:
    """A packed thing this one would stack with: the same name, tags and ware, and nothing of
    its own (a thing with modifiers of its own is one of a kind)."""
    return next(
        (
            c
            for c in sheet.pack
            if not c.slot
            and not c.modifiers
            and not c.use
            and not c.acts
            and c.charges is None
            and not c.kept
            and c.name.casefold() == name.casefold()
            and c.tags == tags
            and c.ware == ware
        ),
        None,
    )


def _carry(
    defn: Definition,
    sheet: Sheet,
    name: str,
    tags: list[str],
    *,
    count: int = 1,
    ready: bool = False,
    text: str = "",
    ware: str = "",
    does: list[str] | None = None,
    modifiers: list[dict[str, Any]] | None = None,
    use: list[dict[str, Any]] | None = None,
    charges: ChargeState | None = None,
    labels: dict[str, str] | None = None,
    acts: int = 0,
    weight: int = 0,
    kept: bool = False,
) -> Carried:
    """Put a thing in the pack: one more of a packed thing like it, or a new one (into the first
    slot it fits when `ready`). A thing with something of its own (modifiers, a use, charges,
    acts) is one of a kind and never joins another."""
    own = bool(modifiers or use or acts or kept or charges is not None)
    same = None if own else _like(sheet, name, tags, ware)
    if same is not None and not ready:
        same.count = min(same.count + count, _MAX_COUNT)
        same.text, same.does = text or same.text, list(does or same.does)
        same.labels = dict(labels or same.labels)
        same.weight = weight or same.weight
        return same
    taken = {c.id for c in sheet.pack}
    thing = Carried(
        id=next(f"p{n}" for n in range(1, len(taken) + 2) if f"p{n}" not in taken),
        name=name,
        tags=list(tags),
        count=min(count, _MAX_COUNT),
        text=text,
        ware=ware,
        does=list(does or []),
        modifiers=list(modifiers or []),
        use=list(use or []),
        charges=charges.model_copy(deep=True) if charges is not None else None,
        labels=dict(labels or {}),
        acts=acts,
        weight=weight,
        kept=kept,
    )
    sheet.pack.append(thing)
    if ready:
        thing.slot = next(iter(_fits(defn, sheet, thing)), "")
    return thing


def _carry_ware(
    defn: Definition,
    sheet: Sheet,
    ware: D.Ware,
    *,
    name: str = "",
    count: int = 1,
    ready: bool = False,
    text: str | None = None,
    does: list[str] | None = None,
    labels: dict[str, str] | None = None,
) -> Carried:
    """One of a thing the game knows (D-121), with what its ware gives it: its words, its weight
    and, when it holds charges (D-123), a full count of them."""
    charges = (
        ChargeState(value=ware.charges.max, max=ware.charges.max, renew=ware.charges.renew)
        if ware.charges is not None
        else None
    )
    return _carry(
        defn, sheet, name or ware.name, list(ware.tags), count=count, ready=ready,
        text=text if text is not None else ware.describes, ware=ware.key, does=does,
        charges=charges, labels=labels, weight=ware.weight, kept=ware.kept,
    )  # fmt: skip


def _in_use(defn: Definition, sheet: Sheet) -> list[str]:
    """The tags of what a character has in use: the things in a slot, or with no slots declared,
    everything in the pack."""
    if defn.pack is None:
        return []
    known = {s.key for s in defn.pack.slots}
    return [t for c in sheet.pack if not known or c.slot in known for t in c.tags]


def _worn(defn: Definition, sheet: Sheet) -> list[tuple[D.Modifier, str]]:
    """The modifiers of what a character has in use (D-121): each thing's ware's, and its own,
    each with the name of the thing it is on (D-131)."""
    if defn.pack is None:
        return []
    known = {s.key for s in defn.pack.slots}
    mods: list[tuple[D.Modifier, str]] = []
    for c in sheet.pack:
        if known and c.slot not in known:
            continue
        ware = defn.pack.ware(c.ware) if c.ware else None
        mods += [(m, c.name) for m in (ware.modifiers if ware is not None else [])]
        mods += [(D.Modifier.model_validate(m), c.name) for m in c.modifiers]
    return mods


def _uses(defn: Definition, thing: Carried) -> list[D.UseEffect]:
    """What using a carried thing does (D-123): its ware's, else its own."""
    ware = defn.pack.ware(thing.ware) if defn.pack is not None and thing.ware else None
    if ware is not None:
        return list(ware.use)
    return [_USE_EFFECT.validate_python(e) for e in thing.use]


def _aimed(effects: list[D.UseEffect]) -> bool:
    """Whether a use is done TO someone: one of its effects lands on a target."""
    return any(getattr(e, "who", "self") == "target" for e in effects)


def _usable(thing: Carried) -> bool:
    """Whether there is a use left in it: a charge, when it holds charges; else one of them (a
    kept thing always has one)."""
    return thing.charges.value > 0 if thing.charges is not None else thing.count > 0


def _source(thing: Carried) -> str:
    """How what a thing lends is keyed to it: its ware (any of them lends the same), else the
    thing itself, by its id. Two things a player made are never one source, whatever they are
    called."""
    return thing.ware or f"@{thing.id}"


def _switch(effects: list[D.UseEffect]) -> bool:
    """Whether a use only switches something on (D-126): everything it does is lent until ended.
    Such a use, like ending what it lent, costs no act in a fight."""
    return bool(effects) and all(
        isinstance(e, D.Lend) and e.lasts == "until_ended" for e in effects
    )


def _holds(use: list[dict[str, Any]]) -> bool:
    """Whether a use, as a thing keeps it, lends anything until ended."""
    return any(e.get("lasts") == "until_ended" for e in use)


def _unlend(sheet: Sheet, thing: Carried) -> None:
    """A thing that has left the pack takes back what it lent until ended, unless another of
    its ware is still carried."""
    key = _source(thing)
    if any(_source(c) == key for c in sheet.pack):
        return
    sheet.lent = [
        lent
        for lent in sheet.lent
        if not (lent.lasts == "until_ended" and lent.source.rsplit("#", 1)[0] == key)
    ]


def _acts(defn: Definition, sheet: Sheet) -> int:
    """How many acts a character takes on its turn in a fight (D-124): the game's, and what the
    things it has in use and what it was lent add."""
    acts = defn.encounter.acts if defn.encounter is not None else 1
    if defn.pack is not None:
        known = {s.key for s in defn.pack.slots}
        for c in sheet.pack:
            if known and c.slot not in known:
                continue
            ware = defn.pack.ware(c.ware) if c.ware else None
            acts += ware.acts if ware is not None else c.acts
    return acts + sum(lent.acts for lent in sheet.lent)


def _weight(sheet: Sheet) -> int:
    return sum(c.weight * c.count for c in sheet.pack)


def _burden(defn: Definition, sheet: Sheet) -> None:
    """The tag a pack that weighs past its game's limit puts on its carrier (D-125), kept true."""
    load = defn.pack.load if defn.pack is not None else None
    if load is None:
        return
    limit = (
        load.limit
        if isinstance(load.limit, int)
        else _value(defn, sheet, load.limit, -(10**6), 10**6)
    )
    over = _weight(sheet) > limit
    if over and load.over not in sheet.tags:
        sheet.tags.append(load.over)
    elif not over and load.over in sheet.tags:
        sheet.tags.remove(load.over)


def _renew(sheet: Sheet, *, days: int = 0, fight: bool = False) -> None:
    """Charges a rest of so many days or a fight's end gives back, and what was lent that long
    lapsing (D-123)."""
    for c in sheet.pack:
        renew = c.charges.renew if c.charges is not None else None
        if c.charges is None or renew is None:
            continue
        if (fight and renew.encounter) or (renew.downtime_days and days >= renew.downtime_days):
            c.charges.value = c.charges.max
    sheet.lent = [
        lent
        for lent in sheet.lent
        if not (
            (fight and lent.lasts == "encounter")
            or (isinstance(lent.lasts, int) and days >= lent.lasts > 0)
        )
    ]


def _scale_of(defn: Definition) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """The threat words and the kinds the foe tiers read."""
    words = tuple(dict.fromkeys(w for f in defn.foes for w in f.threat))
    kinds = tuple(dict.fromkeys(f.kind for f in defn.foes if f.kind))
    return (FIVE_WORDS.words if set(words) <= set(FIVE_WORDS.words) else words), kinds


def _tier(defn: Definition, threat: str) -> D.FoeTier | None:
    """The foe tier a threat picks, if any: its kind's own for the word, else its kind's plain
    one, else the word's (D-163)."""
    words, kinds = _scale_of(defn)
    word, kind = split_threat(ThreatScale(words=words, measures="", kinds=kinds), threat)
    for want_kind, want in ((kind, word), (kind, ""), ("", word)):
        for f in defn.foes:
            fits = want in f.threat or (not want and not f.threat)
            if (want_kind or want) and (f.kind or "") == want_kind and fits:
                return f
    return None


def _best(defn: Definition, facing: list[SheetDict]) -> int:
    """The best rating of those a foe meets, on average; with nobody known, a new character's."""
    tops = [max(load(defn, s).ratings.values()) for s in facing if defn.ratings]
    if not tops:
        return max((defn.base_step(r.key) for r in defn.ratings), default=0)
    return round(sum(tops) / len(tops))


def load(defn: Definition, sheet: SheetDict) -> Sheet:
    """A stored sheet brought up to this definition: a rating it lacks at its default, one the
    definition no longer has dropped, tracks resized. A sheet made under another definition (an
    earlier version, another campaign's game on the same branch) still reads."""
    s = Sheet.model_validate(sheet)
    s.ratings = {r.key: s.ratings.get(r.key, defn.base_step(r.key)) for r in defn.ratings}
    if defn.pack is not None:  # a slot the definition no longer has holds nothing
        slots = {slot.key: slot for slot in defn.pack.slots}
        filled: Counter[str] = Counter()
        for thing in s.pack:  # nor one that no longer takes it, or has no room left for it
            slot = slots.get(thing.slot)
            fits = slot is not None and any(t in slot.fits for t in thing.tags)
            if slot is None or not fits or filled[slot.key] >= slot.room:
                thing.slot = ""
            else:
                filled[slot.key] += 1
    _resize(defn, s)
    _burden(defn, s)
    return s


def build(
    defn: Definition,
    spec: Spec,
    threat: str = "",
    *,
    enforce: bool | None = None,
    facing: list[SheetDict] | None = None,
) -> tuple[Sheet, list[SpecProblem], list[dict[str, Any]]]:
    """The sheet a spec makes, the problems with it, and what its creation choices still want.
    The choices are enforced when the spec answers any of them (`enforce=None`), or always
    (`True`, for guidance); an empty spec is the default character and a foe tier skips them."""
    scale = defn.scale
    sheet = Sheet(ratings={r.key: defn.base_step(r.key) for r in defn.ratings})
    problems: list[SpecProblem] = []
    left: list[dict[str, Any]] = []
    given = dict(spec.ratings or {})
    for key, step in list(given.items()):
        if key not in sheet.ratings:
            problems.append(SpecProblem(loc=["ratings", key], message="no such rating"))
            del given[key]
        elif not scale.min <= step <= scale.max:
            problems.append(
                SpecProblem(loc=["ratings", key], message=f"from {scale.min} to {scale.max}")
            )
            del given[key]
    tier = _tier(defn, threat)
    if tier is not None:
        steps = tier.steps + (_best(defn, facing or []) if tier.against == "facing" else 0)
        sheet.ratings = {
            k: max(scale.min, min(scale.max, steps + tier.ratings.get(k, 0))) for k in sheet.ratings
        } | given
        sheet.tags = list(dict.fromkeys(tier.tags))
        sheet.looks = tier.looks
        sheet.sizes = dict(tier.tracks)
        if spec.picks:
            problems.append(SpecProblem(loc=["picks"], message="a foe tier takes no picks"))
        _resize(defn, sheet, fresh=True)
        return sheet, problems, left
    answered = spec.ratings is not None or spec.picks is not None or spec.seed is not None
    if not (answered if enforce is None else enforce):
        _resize(defn, sheet, fresh=True)
        return sheet, problems, left
    picks = dict(spec.picks or {})
    setter = next((c for c in defn.creation if not isinstance(c, D.PickChoice)), None)
    if setter is None:
        sheet.ratings |= given  # no rule for ratings: any step on the scale
    for choice in defn.creation:
        if isinstance(choice, D.ArrayChoice):
            want, got = sorted(choice.steps), sorted(given.values())
            if got != want:
                rest = list(want)
                for step in got:
                    if step in rest:
                        rest.remove(step)
                problems.append(
                    SpecProblem(
                        loc=["ratings"],
                        message=f"assign the steps {', '.join(map(str, choice.steps))}, one each, "
                        f"to {len(want)} ratings",
                    )
                )
                left.append({"choice": "array", "steps": rest})
            sheet.ratings |= given
        elif isinstance(choice, D.BudgetChoice):
            lo = choice.caps.min if choice.caps.min is not None else scale.min
            hi = choice.caps.max if choice.caps.max is not None else scale.max
            spent = 0
            for key, step in given.items():
                if not lo <= step <= hi:
                    problems.append(
                        SpecProblem(loc=["ratings", key], message=f"from {lo} to {hi} here")
                    )
                    continue
                base = defn.base_step(key)
                up, down = range(base + 1, step + 1), range(step + 1, base + 1)
                spent += sum(choice.price(s, scale) for s in up)
                spent -= sum(choice.price(s, scale) for s in down)
                sheet.ratings[key] = step
            if spent > choice.points:
                problems.append(
                    SpecProblem(loc=["ratings"], message=f"{spent} points spent of {choice.points}")
                )
            if spent != choice.points:
                left.append({"choice": "budget", "points": choice.points - spent})
        elif isinstance(choice, D.RollChoice):
            if spec.ratings is not None:
                problems.append(SpecProblem(loc=["ratings"], message="the dice set the ratings"))
            if spec.seed is None:
                problems.append(SpecProblem(loc=["seed"], message="a seed for the dice"))
                left.append({"choice": "roll", "dice": choice.dice})
                continue
            dice = Rng(spec.seed)
            _, count, sides, bonus = parse_dice(choice.dice)
            for key in sheet.ratings:
                total = dice.roll(count, sides) + bonus
                band = next((b for b in choice.steps if total <= b.upto), choice.steps[-1])
                sheet.ratings[key] = band.step
        else:
            options = {o.key for o in defn.lists[choice.source]}
            chosen = picks.pop(choice.name, [])
            valid = [k for k in dict.fromkeys(chosen) if k in options]
            if len(valid) != len(chosen):
                problems.append(
                    SpecProblem(
                        loc=["picks", choice.name],
                        message=f"each one once, from: {', '.join(sorted(options))}",
                    )
                )
            if len(valid) != choice.count:
                problems.append(
                    SpecProblem(loc=["picks", choice.name], message=f"pick {choice.count}")
                )
                if len(valid) < choice.count:
                    left.append(
                        {"choice": "pick", "key": choice.name, "count": choice.count - len(valid)}
                    )
            sheet.picks[choice.name] = valid[: choice.count]
    for name in picks:
        problems.append(SpecProblem(loc=["picks", name], message="no such pick"))
    for option in _options(defn, sheet):
        for key, bonus in option.ratings.items():
            sheet.ratings[key] = scale.clamp(sheet.ratings[key] + bonus)
        sheet.tags += [t for t in option.tags if t not in sheet.tags]
        if defn.pack is not None:  # what a pick gives to hold goes in the pack, in use if it fits
            for held in option.holdings:
                _carry(defn, sheet, held.name, list(held.tags), ready=True, weight=held.weight)
            for key in option.wares:
                ware = defn.pack.ware(key)
                assert ware is not None  # the settings were checked
                _carry_ware(defn, sheet, ware, ready=True)
    _resize(defn, sheet, fresh=True)
    _burden(defn, sheet)
    return sheet, problems, left


class ComposableConfig(BaseModel):
    """Uro Composable's settings: the game's definition and the resolver it is played with. An
    unknown key anywhere is refused."""

    model_config = _STRICT

    definition: Definition = Field(
        default_factory=lambda: Definition.model_validate({}),
        description="the game: ratings, tracks, tags, modifiers, actions, choices (all optional)",
    )
    resolver: Resolver = Field(
        default_factory=lambda: TwoD6(),
        description="how a check is rolled: kind d20, 2d6 (the default) or pool, with its tuning",
    )

    @model_validator(mode="after")
    def _check(self) -> ComposableConfig:
        push = self.resolver.push if isinstance(self.resolver, Pool) else None
        if push is not None and push.track not in {t.key for t in self.definition.tracks}:
            raise ValueError(f"resolver.push: no track {push.track!r}")
        for i, ready in enumerate(self.definition.ready_made):
            try:
                _, problems, _ = build(self.definition, Spec.model_validate(ready.spec))
            except ValidationError as exc:
                problems = spec_problems(exc)
            if problems:
                why = "; ".join(f"{'.'.join(map(str, p.loc))}: {p.message}" for p in problems)
                raise ValueError(f"ready_made[{i}] ({ready.name}) doesn't build: {why}")
        return self


# --- the fight's private state ---


class _Fighter(BaseModel):
    actor_id: str
    team: str
    sheet: Sheet
    gear: list[str] = Field(default_factory=list)  # the tags on what the engine says it holds
    fled: bool = False


class _Encounter(EncounterState):
    fighters: dict[str, _Fighter]
    order: list[str]
    turn_index: int = 0
    committed: dict[str, Action] = Field(default_factory=dict)  # simultaneous rounds only
    round: int = 1
    acted: int = 0  # the acts the one whose turn it is has taken this turn (D-124)


def _gear(holdings: list[Holding], in_use: list[str] | None = None) -> list[str]:
    """The tags whose `gear` rules a character has: those on what the engine says it holds, and
    those on what its pack has in use (D-120)."""
    tags = [t for h in holdings for t in h.data.get("tags", []) if isinstance(t, str)]
    return sorted({*tags, *(in_use or [])})


# A modifier with where it comes from (D-131): `{"from": rule|gear|worn|lent|foe, ...}`.
_Sourced = tuple[D.Modifier, dict[str, Any]]


class _Attempt(BaseModel):
    band: D.Band
    trace: str
    view: dict[str, Any]
    effects: list[D.Effect] = Field(default_factory=list)  # the band's, to apply
    paid: list[D.Cost] = Field(default_factory=list)  # the action's cost, a pool's push
    # D-123: what was lent for one check and counted in this one, the actor's and the foe's
    spent: list[str] = Field(default_factory=list)
    spent_foe: list[str] = Field(default_factory=list)


class UroComposable:
    id = "uro-composable"
    version = "0"
    api_version = RULESET_API_VERSION

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        self.config = ComposableConfig.model_validate(config or {})
        self.d = self.config.definition
        self.resolver = self.config.resolver

    # --- what a client reads ---

    def config_schema(self) -> dict[str, Any]:
        return ComposableConfig.model_json_schema()

    def threat_scale(self) -> ThreatScale | None:
        """The definition's own scale (D-116). A game with no foe tiers sizes nobody up. Tiers
        picked only by the five standard words keep that whole scale and its reading, as before
        (a word no tier lists, `average` say, builds the default foe). Any other word makes the
        scale the tiers' own words, in the order they list them; what those measure is the
        definition's to say (`threat_measures`, `threat_examples`), with a general line unsaid."""
        if not self.d.foes:
            return None
        words, kinds = _scale_of(self.d)
        standard = words == FIVE_WORDS.words
        return ThreatScale(
            words=words,
            kinds=kinds,
            measures=self.d.threat_measures
            or (
                FIVE_WORDS.measures
                if standard
                else "how much of a match they would be for the characters"
            ),
            examples=self.d.threat_examples
            or (FIVE_WORDS.examples if standard and not self.d.threat_measures else ""),
        )

    def cues(self) -> list[Cue]:
        """What this game asks to be told of when the story shows it (D-122)."""
        return [Cue(key=c.key, describes=c.describes) for c in self.d.cues]

    def sheet_schema(self) -> dict[str, Any]:
        """The sheet's shape, with this definition's ratings and tracks named in it."""
        schema = Sheet.model_json_schema()
        scale = self.d.scale
        schema["properties"]["ratings"] = {
            "type": "object",
            "properties": {
                r.key: {
                    "type": "integer",
                    "minimum": scale.min,
                    "maximum": scale.max,
                    "title": r.label or r.key,
                }
                for r in self.d.ratings
            },
        }
        schema["properties"]["tracks"] = {
            "type": "object",
            "properties": {
                t.key: {"$ref": "#/$defs/TrackState", "title": t.label or t.key}
                for t in self.d.tracks
            },
        }
        return schema

    def spec_schema(self) -> dict[str, Any]:
        """What a spec may say under this definition: its ratings, its picks, a seed when the
        creation rolls."""
        scale, props = self.d.scale, {}
        if self.d.ratings:
            props["ratings"] = {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    r.key: {
                        "type": "integer",
                        "minimum": scale.min,
                        "maximum": scale.max,
                        "title": r.label or r.key,
                        "description": r.describes,
                    }
                    for r in self.d.ratings
                },
            }
        picks = [c for c in self.d.creation if isinstance(c, D.PickChoice)]
        if picks:
            props["picks"] = {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    c.name: {
                        "type": "array",
                        "items": {"enum": [o.key for o in self.d.lists[c.source]]},
                        "minItems": c.count,
                        "maxItems": c.count,
                        "uniqueItems": True,
                    }
                    for c in picks
                },
            }
        if any(isinstance(c, D.RollChoice) for c in self.d.creation):
            props["seed"] = {"type": "integer", "description": "the dice of a rolled character"}
        return {"type": "object", "additionalProperties": False, "properties": props}

    # --- characters ---

    def new_character(self, spec: CharSpec, rng: Rng) -> SheetDict:
        """A rolled creation takes its dice from the spec's `seed`, never from `rng`: the
        character a preview showed is the one that begins."""
        sheet, problems, _ = build(
            self.d, Spec.model_validate(spec.data), spec.threat, facing=spec.facing
        )
        if problems:
            raise CharSpecError(problems)
        return sheet.model_dump()

    def looks(self, sheet: SheetDict) -> str:
        return str(sheet.get("looks", ""))

    def creation_guidance(self, spec: CharSpec) -> dict[str, Any]:
        """What a spec's creation choices still want (points to spend, steps to assign, picks to
        make), so a client shows the ruleset's own count. Optional on the port (D-114)."""
        try:
            sheet, problems, left = build(
                self.d, Spec.model_validate(spec.data), spec.threat, enforce=True
            )
        except ValidationError:
            return {"left": [], "complete": False, "ratings": {}}
        return {
            "left": left,
            "complete": not left and not problems,
            "ratings": self._readings(sheet, left),
        }

    def sheet_lines(self, sheet: SheetDict) -> list[str]:
        """The character for the narrator (D-144): where each track stands, their best and worst
        ratings, what they chose, the tags they wear, what is in use and packed, what was lent."""
        s = load(self.d, sheet)
        tags = {t.key: t.label or t.key for t in self.d.tags}
        lines = [
            f"{t.label or t.key}: {s.tracks[t.key].value} of {s.tracks[t.key].max}"
            for t in self.d.tracks
            if t.key in s.tracks
        ]
        lines += best_and_worst(
            {r.label or r.key: s.ratings[r.key] for r in self.d.ratings if r.key in s.ratings}
        )
        chosen = [
            o.label or o.key
            for c in self.d.creation
            if isinstance(c, D.PickChoice)
            for o in self.d.lists.get(c.source, [])
            if o.key in s.picks.get(c.name, [])
        ]
        if chosen:
            lines.append("Chosen: " + ", ".join(chosen))
        if s.tags:
            lines.append("Marked: " + ", ".join(tags.get(t, t) for t in s.tags))

        def things(carried: list[Carried]) -> str:
            return ", ".join(c.name + (f" ({c.count})" if c.count > 1 else "") for c in carried)

        used = [c for c in s.pack if c.slot]
        packed = [c for c in s.pack if not c.slot]
        if used:
            lines.append("In use: " + things(used))
        if packed:
            lines.append("In their pack: " + things(packed))
        if s.lent:
            lines.append("In effect: " + ", ".join(x.name for x in s.lent))
        return lines

    def sheet_reads(
        self, sheet: SheetDict, holdings: list[Holding] | None = None
    ) -> dict[str, Any]:
        """Each rating of a character in play as its player reads it (D-119): the step the sheet
        keeps, the scale's word for it and the resolver's reading (`+3`, `3d6`), the same values
        a creation preview's guidance gives. When what the character has in use, holds or was
        lent changes a rating itself (a modifier that names the rating, or every check), `with`
        says the rating as it then stands and `parts` where the difference comes from (D-132);
        a modifier on one action only is that action's and is not counted here. Optional on the
        port."""
        s, scale = load(self.d, sheet), self.d.scale
        gear = _gear(holdings or [], _in_use(self.d, s))
        standing = self._sourced(s, gear, "self")
        out: dict[str, dict[str, Any]] = {}
        for key, step in s.ratings.items():
            reading: dict[str, Any] = {
                "step": step,
                "word": scale.word(step),
                "reads": self.resolver.reads(step),
            }
            counted = [x for x in self._counted(standing, "", key) if x[0].change.step]
            now = max(0, step + sum(m.change.step for m, _ in counted))
            if now != step:  # modifiers that cancel out, or the floor, leave it as kept
                reading["with"] = {
                    "step": now,
                    "word": scale.word(now),
                    "reads": self.resolver.reads(now),
                    "parts": self._parts(counted),
                }
            out[key] = reading
        return {"ratings": out}

    def _readings(self, sheet: Sheet, left: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        """Each rating as a creator shows it: its step, the scale's word for it, how the resolver
        reads it (`+2`, `3d6`), and whether a step up or down is still a build the creation's
        rules allow. The counting is here so no client does it."""
        scale = self.d.scale
        setter = next((c for c in self.d.creation if not isinstance(c, D.PickChoice)), None)
        budget = setter if isinstance(setter, D.BudgetChoice) else None
        lo, hi = scale.min, scale.max
        points = None
        if budget is not None:
            lo = budget.caps.min if budget.caps.min is not None else lo
            hi = budget.caps.max if budget.caps.max is not None else hi
            points = next((x["points"] for x in left if x["choice"] == "budget"), 0)
        free = setter is None  # no rule for ratings: any step on the scale
        out = {}
        for key, step in sheet.ratings.items():
            up = (free or budget is not None) and step < hi
            if up and budget is not None and points is not None:
                up = budget.price(step + 1, scale) <= points
            out[key] = {
                "step": step,
                "word": scale.word(step),
                "reads": self.resolver.reads(step),
                "can_raise": up,
                "can_lower": (free or budget is not None) and step > lo,
            }
        return out

    def starting_holdings(self, spec: CharSpec) -> list[Holding]:
        """The things a spec's picks give its character to hold from the start. Optional on the
        port (D-114); the engine makes them items. A game with a pack keeps them in the sheet
        instead (D-120), so there is nothing for the engine to hold."""
        if self.d.pack is not None:
            return []
        try:
            sheet, _, _ = build(self.d, Spec.model_validate(spec.data), spec.threat)
        except ValidationError:
            return []
        return [
            Holding(item_id="", name=h.name, data={"tags": list(h.tags)} if h.tags else {})
            for option in _options(self.d, sheet)
            for h in option.holdings
        ]

    def progression(self, sheet: SheetDict, award: Award) -> SheetDict:
        """`{"adjust": {track: by}}`: the tracks an award moves."""
        s = load(self.d, sheet)
        for key, by in dict(award.data.get("adjust") or {}).items():
            _move(self.d, s, str(key), by=int(by))
        return s.model_dump()

    def pending_choices(self, sheet: SheetDict) -> list[Choice]:
        s = load(self.d, sheet)
        return [*self._advance_choice(s), *self._pack_choice(s)]

    def _pack_choice(self, s: Sheet) -> list[Choice]:
        """The standing choice of a game with a pack (D-120): what may be done with each carried
        thing now, and whether one may be added. Answered with `{do: add | ready | stow | use |
        drop, …}`; it is never settled, so it is always here."""
        pack = self.d.pack
        if pack is None:
            return []
        options: list[dict[str, Any]] = [
            {
                "thing": c.id,
                "name": c.name,
                "count": c.count,
                "tags": list(c.tags),
                "slot": c.slot,
                "ready": _fits(self.d, s, c),
                "text": c.text,
                "ware": c.ware,
                "does": list(c.does),
                # D-123..125: what it does of its own, as kept (a ware's is in the settings)
                "modifiers": list(c.modifiers),
                "use": list(c.use),
                "usable": bool(_uses(self.d, c)) and _usable(c),
                "charges": c.charges.model_dump(exclude_none=True) if c.charges else None,
                "acts": c.acts,
                "weight": c.weight,
                "labels": dict(c.labels),
                # D-126: whether a use costs nothing, and what it has lent that is still held
                "kept": c.kept,
                "lent": [lent.id for lent in s.lent if lent.source.rsplit("#", 1)[0] == _source(c)],
            }
            for c in s.pack
        ]
        if len(s.pack) < pack.room:
            options.append(
                {
                    "add": True,
                    "kinds": list(pack.claim),
                    "wares": [w.key for w in pack.wares],
                    "craft": pack.craft.model_dump() if pack.craft is not None else None,
                }
            )
        if pack.load is not None:
            limit = pack.load.limit
            options.append(
                {
                    "load": True,
                    "weight": _weight(s),
                    "limit": limit
                    if isinstance(limit, int)
                    else _value(self.d, s, limit, -(10**6), 10**6),
                    "over": pack.load.over in s.tags,
                }
            )
        return [Choice(id=_PACK, prompt="What you carry", options=options, standing=True)]

    def _advance_choice(self, s: Sheet) -> list[Choice]:
        adv = self.d.advancement
        if adv is None or _ADVANCE not in s.pending:
            return []
        if isinstance(adv, D.BudgetChoice):
            top = adv.caps.max if adv.caps.max is not None else self.d.scale.max
            options: list[dict[str, Any]] = [
                {
                    "rating": r.key,
                    "label": r.label or r.key,
                    "step": s.ratings[r.key],
                    "cost": adv.price(s.ratings[r.key] + 1, self.d.scale),
                }
                for r in self.d.ratings
                if s.ratings[r.key] < top
            ]
            prompt = f"Raise your ratings: {adv.points} to spend"
        else:
            taken = set(s.picks.get(adv.name, []))
            options = [
                {"option": o.key, "label": o.label or o.key, "describes": o.describes}
                for o in self.d.lists[adv.source]
                if o.key not in taken
            ]
            prompt = f"Pick {min(adv.count, len(options))}"
        return [Choice(id=_ADVANCE, prompt=prompt, options=options)] if options else []

    def answer_choice(self, sheet: SheetDict, choice_id: str, answer: dict[str, Any]) -> SheetDict:
        s, adv = load(self.d, sheet), self.d.advancement
        if choice_id == _PACK:
            self._manage(s, answer)
            _burden(self.d, s)
            return s.model_dump()
        assert adv is not None
        if isinstance(adv, D.BudgetChoice):
            self._spend(s, adv, answer)
        else:
            self._pick(s, adv, answer)
        s.pending.remove(_ADVANCE)
        track = self.d.advance_track
        if adv.then is not None:
            by = adv.then.by if isinstance(adv.then.by, int) else 0
            _move(self.d, s, adv.then.adjust, by=by, to=adv.then.to)
        elif track is not None:
            _move(self.d, s, track.key, to=track.min)
        _resize(self.d, s)
        # One answer, one advance: a `then` that leaves the track full would open the choice
        # again at once, for ever. The track starts over instead.
        if track is not None and _ADVANCE in s.pending:
            s.pending.remove(_ADVANCE)
            _move(self.d, s, track.key, to=track.min)
            if _ADVANCE in s.pending:  # (a track whose lowest is its highest can't happen)
                s.pending.remove(_ADVANCE)
        _burden(self.d, s)  # a rating the pack's limit is counted from may have risen
        return s.model_dump()

    def _manage(self, s: Sheet, answer: dict[str, Any]) -> None:
        """One thing done with the pack (D-120). Refused with why: a thing that isn't there, a
        slot it doesn't fit or that is full, a tag a player may not claim, a pack with no room."""
        pack = self.d.pack
        assert pack is not None

        def refuse(message: str, *loc: str) -> CharSpecError:
            return CharSpecError([SpecProblem(loc=list(loc), message=message)])

        def number(key: str, default: int) -> int:
            n = answer.get(key, default)
            if not isinstance(n, int) or isinstance(n, bool) or not 1 <= n <= _MAX_COUNT:
                raise refuse(f"a whole number from 1 to {_MAX_COUNT}", key)
            return n

        def words() -> tuple[str | None, list[str] | None]:
            """The words an answer gives a thing: what it is, and what it does (read by no rule)."""
            text, does = answer.get("text"), answer.get("does")
            if text is not None and (not isinstance(text, str) or len(text) > 400):
                raise refuse("at most 400 characters", "text")
            if does is not None and (
                not isinstance(does, list)
                or len(does) > 4
                or any(not isinstance(d, str) or not 1 <= len(d) <= 160 for d in does)
            ):
                raise refuse("at most 4 lines of 1 to 160 characters", "does")
            return text, does

        def labels() -> dict[str, str] | None:
            """Words a client keeps with a thing under names of its own (read by no rule)."""
            given = answer.get("labels")
            if given is None:
                return None
            if (
                not isinstance(given, dict)
                or len(given) > 8
                or any(
                    not isinstance(k, str) or not isinstance(v, str) or not 1 <= len(k) <= 40
                    or len(v) > 80
                    for k, v in given.items()
                )
            ):  # fmt: skip
                raise refuse("at most 8 short words, each under a short name", "labels")
            return dict(given)

        def weight() -> int | None:
            n = answer.get("weight")
            if n is None:
                return None
            if not isinstance(n, int) or isinstance(n, bool) or not 0 <= n <= 1000:
                raise refuse("a whole number from 0 to 1000", "weight")
            return n

        own_keys = {"modifiers", "use", "charges", "acts", "kept"}
        do = answer.get("do")
        if do == "add":
            allowed_keys = {
                "do", "name", "kind", "count", "ware", "text", "does", "labels", "weight",
                *own_keys,
            }  # fmt: skip
            if set(answer) - allowed_keys:
                raise refuse(
                    "answer with {do: add, name | ware, kind?, count?, text?, does?, labels?, "
                    "weight?, modifiers?, use?, charges?, kept?, acts?}"
                )
            ware = None
            if answer.get("ware") is not None:
                ware = pack.ware(str(answer["ware"]))
                if ware is None:
                    raise refuse("no such ware in this game", "ware")
            name = answer.get("name", ware.name if ware is not None else None)
            if not isinstance(name, str) or not 1 <= len(name.strip()) <= 120:
                raise refuse("a name of 1 to 120 characters", "name")
            kind = answer.get("kind")
            if kind is not None and (ware is not None or kind not in pack.claim):
                allowed = ", ".join(pack.claim) or "none"
                raise refuse(f"a kind a player may give a thing here: {allowed}", "kind")
            tags = list(ware.tags) if ware is not None else [kind] if isinstance(kind, str) else []
            if ware is not None and any(answer.get(k) is not None for k in (*own_keys, "weight")):
                raise refuse("a thing the game knows does what the game says", "ware")
            made = self._made(answer, refuse)
            if made["charges"] is not None and not made["use"]:
                raise refuse("charges are for a thing with a use", "charges")
            if made["kept"] and (not made["use"] or made["charges"] is not None):
                raise refuse("kept is for a thing with a use and no charges", "kept")
            if _holds(made["use"]) and not made["kept"] and made["charges"] is None:
                raise refuse("what lasts until ended is lent by a thing that stays: kept", "use")
            text, does = words()
            count = number("count", 1)
            charged = made["charges"] is not None or (ware is not None and ware.charges is not None)
            if charged and count > 1:
                raise refuse("a thing that holds charges is added one at a time", "count")
            one_of_a_kind = charged or any(made[k] for k in ("modifiers", "use", "acts", "kept"))
            new = one_of_a_kind or _like(s, name.strip(), tags, ware.key if ware else "") is None
            if new and len(s.pack) >= pack.room:
                raise refuse(f"the pack holds {pack.room} different things")
            if ware is not None:
                _carry_ware(
                    self.d, s, ware, name=name.strip(), count=count, text=text, does=does,
                    labels=labels(),
                )  # fmt: skip
            else:
                _carry(
                    self.d, s, name.strip(), tags, count=count, text=text or "", does=does,
                    labels=labels(), weight=weight() or 0, **made,
                )  # fmt: skip
            return
        if do == "end":  # D-126: what was lent is ended by the one who holds it
            if set(answer) - {"do", "lent"}:
                raise refuse("answer with {do: end, lent}")
            if not any(lent.id == answer.get("lent") for lent in s.lent):
                raise refuse("nothing lent by that id", "lent")
            s.lent = [lent for lent in s.lent if lent.id != answer["lent"]]
            return
        if do not in ("ready", "stow", "use", "drop", "describe", "craft"):
            raise refuse("do is one of: add, ready, stow, use, drop, describe, craft, end", "do")
        thing = next((c for c in s.pack if c.id == answer.get("thing")), None)
        if thing is None:
            raise refuse("no such thing in the pack", "thing")
        if do == "ready":
            if set(answer) - {"do", "thing", "slot"}:
                raise refuse("answer with {do: ready, thing, slot}")
            slot = next((x for x in pack.slots if x.key == answer.get("slot")), None)
            if slot is None:
                raise refuse("no such slot", "slot")
            if not any(t in slot.fits for t in thing.tags):
                raise refuse(f"{thing.name} doesn't go there", "slot")
            if _free(self.d, s, slot, thing.id) < 1:
                raise refuse(f"no room there: it takes {slot.room}", "slot")
            if thing.count > 1:  # one of a stack goes into use; the rest stay packed
                if len(s.pack) >= pack.room:
                    raise refuse(f"the pack holds {pack.room} different things")
                taken = {c.id for c in s.pack}
                thing.count -= 1
                thing = thing.model_copy(  # the same thing in every way, and one of it
                    deep=True,
                    update={
                        "id": next(
                            f"p{n}" for n in range(1, len(taken) + 2) if f"p{n}" not in taken
                        ),
                        "count": 1,
                    },
                )
                s.pack.append(thing)
            thing.slot = slot.key
        elif do == "describe":
            if set(answer) - {"do", "thing", "text", "does", "labels"}:
                raise refuse("answer with {do: describe, thing, text?, does?, labels?}")
            text, does = words()
            if text is not None:
                thing.text = text
            if does is not None:
                thing.does = list(does)
            marks = labels()
            if marks is not None:
                thing.labels = marks
        elif do == "craft":
            # D-123: what a thing a player added does of its own, set again within the game's
            # `craft`; whatever the answer names replaces what was there.
            if set(answer) - {"do", "thing", "kind", "weight", *own_keys}:
                raise refuse(
                    "answer with {do: craft, thing, kind?, weight?, modifiers?, use?, charges?, "
                    "kept?, acts?}"
                )
            if thing.ware:
                raise refuse("a thing the game knows does what the game says", "thing")
            if thing.count > 1:
                raise refuse("one thing at a time: there are several of these", "thing")
            made = self._made(answer, refuse)
            if "modifiers" in answer:
                thing.modifiers = made["modifiers"]
            if "use" in answer:
                thing.use = made["use"]
            if "acts" in answer:
                thing.acts = made["acts"]
            if "charges" in answer:
                was, now = thing.charges, made["charges"]
                if was is not None and now is not None:  # remaking a thing refills nothing
                    now.value = min(was.value, now.max)
                thing.charges = now
            if "kept" in answer:
                thing.kept = made["kept"]
            if thing.charges is not None and not thing.use:
                raise refuse("charges are for a thing with a use", "charges")
            if thing.kept and (not thing.use or thing.charges is not None):
                raise refuse("kept is for a thing with a use and no charges", "kept")
            if _holds(thing.use) and not thing.kept and thing.charges is None:
                raise refuse("what lasts until ended is lent by a thing that stays: kept", "use")
            heavy = weight()
            if heavy is not None:
                thing.weight = heavy
            if "kind" in answer:
                kind = answer["kind"]
                if kind is not None and kind not in pack.claim:
                    allowed = ", ".join(pack.claim) or "none"
                    raise refuse(f"a kind a player may give a thing here: {allowed}", "kind")
                thing.tags = [kind] if isinstance(kind, str) else []
                slot = next((x for x in pack.slots if x.key == thing.slot), None)
                if slot is not None and not any(t in slot.fits for t in thing.tags):
                    thing.slot = ""  # it no longer goes where it was
        elif do == "stow":
            if set(answer) - {"do", "thing"}:
                raise refuse("answer with {do: stow, thing}")
            if thing.modifiers or thing.use or thing.acts or thing.kept or thing.charges:
                thing.slot = ""  # one of a kind: it joins nothing, and stays itself (its id too)
                return
            s.pack.remove(thing)
            _carry(  # back among any like it
                self.d, s, thing.name, thing.tags, count=thing.count, text=thing.text,
                ware=thing.ware, does=thing.does, modifiers=thing.modifiers, use=thing.use,
                charges=thing.charges, labels=thing.labels, acts=thing.acts, weight=thing.weight,
                kept=thing.kept,
            )  # fmt: skip
        elif do == "use":
            # D-123: a thing with a use is used once an answer (a charge of it, or one of them);
            # a thing with none is simply used up, as many as the answer says.
            if set(answer) - {"do", "thing", "count"}:
                raise refuse("answer with {do: use, thing, count?}")
            effects = _uses(self.d, thing)
            gone = number("count", 1)
            if not effects:
                if gone > thing.count:
                    raise refuse(f"there are {thing.count}", "count")
                thing.count -= gone
                if thing.count == 0:
                    s.pack.remove(thing)
                return
            if _aimed(effects):
                raise refuse(f"{thing.name} is used on someone, in a fight", "thing")
            for _ in range(gone):
                if not _usable(thing):
                    raise refuse(f"{thing.name} has nothing left to use", "thing")
                self._use(s, thing, effects)
        else:  # drop some
            if set(answer) - {"do", "thing", "count"}:
                raise refuse("answer with {do: drop, thing, count?}")
            gone = number("count", thing.count)
            if gone > thing.count:
                raise refuse(f"there are {thing.count}", "count")
            thing.count -= gone
            if thing.count == 0:
                s.pack.remove(thing)
                _unlend(s, thing)

    def _use(
        self,
        s: Sheet,
        thing: Carried,
        effects: list[D.UseEffect],
        rng: Rng | None = None,
        target: Sheet | None = None,
    ) -> None:
        """One use of a carried thing (D-123): a charge spent or one of them gone, then what it
        does. Effects on a target land only where there is one (a fight, which also has dice)."""
        if thing.charges is not None:
            thing.charges.value -= 1
        elif not thing.kept:  # a kept thing's use costs nothing (D-126)
            thing.count -= 1
            if thing.count == 0:
                s.pack.remove(thing)
        for at, eff in enumerate(effects):
            if isinstance(eff, D.Lend):
                # A second use of the like renews what the first lent; it never adds to it.
                source = f"{_source(thing)}#{at}"
                s.lent = [lent for lent in s.lent if lent.source != source]
                taken = {lent.id for lent in s.lent}
                s.lent.append(
                    Lent(
                        id=next(f"l{n}" for n in range(1, len(taken) + 2) if f"l{n}" not in taken),
                        name=thing.name,
                        modifiers=[m.model_dump(exclude_none=True) for m in eff.lend],
                        acts=eff.acts,
                        lasts=eff.lasts,
                        label=eff.label,
                        source=source,
                    )
                )
            elif eff.who == "self":
                self._apply(s, eff, rng or Rng(0))  # on oneself there are no dice to roll
            elif target is not None and rng is not None:
                self._apply(target, eff, rng)
        _burden(self.d, s)

    def _made(self, answer: dict[str, Any], refuse: Any) -> dict[str, Any]:
        """What a thing a player adds does of its own, as an answer gives it (D-121, D-123,
        D-124), each part within the game's `craft`."""
        pack = self.d.pack
        assert pack is not None
        craft = pack.craft
        out: dict[str, Any] = {
            "modifiers": self._crafted(answer.get("modifiers"), refuse),
            "use": [],
            "charges": None,
            "acts": 0,
            "kept": False,
        }
        use, charges, acts = answer.get("use"), answer.get("charges"), answer.get("acts")
        kept = answer.get("kept")
        if kept not in (None, False):
            if craft is None or not craft.use or kept is not True:
                raise refuse("a thing added here is used up when it is used", "kept")
            out["kept"] = True
        if use not in (None, []):
            if craft is None or not craft.use:
                raise refuse("a thing added here has no use of its own", "use")
            if not isinstance(use, list) or len(use) > 4:
                raise refuse("at most 4 effects", "use")
            for i, raw in enumerate(use):
                try:
                    eff = _USE_EFFECT.validate_python(raw)
                except ValidationError as exc:
                    raise refuse("not something a use may do", "use", str(i)) from exc
                self._use_allowed(eff, craft, refuse, str(i))
                out["use"].append(eff.model_dump(exclude_none=True))
            lends = [e for e in out["use"] if "lend" in e or e.get("acts")]
            if (
                sum(len(e.get("lend", [])) for e in lends) > craft.count
                or sum(e.get("acts", 0) for e in lends) > craft.acts
            ):
                raise refuse(
                    f"a use lends at most {craft.count} modifiers and {craft.acts} acts in all",
                    "use",
                )
        if charges is not None:
            if craft is None or not craft.use:
                raise refuse("a thing added here holds no charges", "charges")
            try:
                c = D.Charges.model_validate(charges)
            except ValidationError as exc:
                raise refuse("charges are {max, renew?}", "charges") from exc
            out["charges"] = ChargeState(value=c.max, max=c.max, renew=c.renew)
        if acts not in (None, 0):
            limit = craft.acts if craft is not None else 0
            if not isinstance(acts, int) or isinstance(acts, bool) or not 1 <= acts <= limit:
                raise refuse(f"from 0 to {limit} here", "acts")
            out["acts"] = acts
        return out

    def _use_allowed(self, eff: D.UseEffect, craft: D.Craft, refuse: Any, at: str) -> None:
        """One effect of a player-made thing's use, checked against the game: every track, tag,
        rating and action is one it has; what it lends stays within `craft`; on the one who uses
        it a track moves by a number."""
        tracks = {t.key for t in self.d.tracks}
        tags = {t.key for t in self.d.tags}
        if isinstance(eff, D.Adjust):
            if eff.adjust not in tracks:
                raise refuse(f"no track {eff.adjust!r}", "use", at)
            if eff.who == "self" and isinstance(eff.by, str):
                raise refuse("on the one who uses it, a number or `to`", "use", at)
        elif isinstance(eff, D.AddTag | D.RemoveTag):
            tag = eff.tag if isinstance(eff, D.AddTag) else eff.untag
            if tag not in tags:
                raise refuse(f"no tag {tag!r}", "use", at)
            load = self.d.pack.load if self.d.pack is not None else None
            if load is not None and tag == load.over:
                raise refuse(f"{tag!r} is the pack's own tag", "use", at)
        else:
            if len(eff.lend) > craft.count or eff.acts > craft.acts:
                raise refuse(
                    f"at most {craft.count} modifiers and {craft.acts} acts lent here", "use", at
                )
            self._crafted([m.model_dump(exclude_none=True) for m in eff.lend], refuse)

    def _crafted(self, given: Any, refuse: Any) -> list[dict[str, Any]]:
        """The modifiers of its own a thing a player adds may carry (D-121), within the game's
        `craft`: so many, each moving a step by so much, each naming the ratings or actions it
        applies to. Nothing that reads tags, moves a band or applies to everything."""
        pack = self.d.pack
        assert pack is not None
        if given is None or given == []:
            return []
        craft = pack.craft
        if craft is None:
            raise refuse("a thing added here does only what its kind does", "modifiers")
        if not isinstance(given, list) or len(given) > craft.count:
            raise refuse(f"at most {craft.count} here", "modifiers")
        names = {r.key for r in self.d.ratings} | {a.key for a in self.d.actions}
        out: list[dict[str, Any]] = []
        for i, raw in enumerate(given):
            try:
                m = D.Modifier.model_validate(raw)
            except ValidationError as exc:
                raise refuse("not a modifier", "modifiers", str(i)) from exc
            if (
                m.change.band
                or not 1 <= abs(m.change.step) <= craft.step
                or m.when is not None
                or not isinstance(m.applies_to, list)
                or not m.applies_to
                or any(k not in names for k in m.applies_to)
            ):
                raise refuse(
                    f"a step of up to {craft.step}, on ratings or actions it names",
                    "modifiers",
                    str(i),
                )
            out.append(m.model_dump(exclude_none=True))
        return out

    def _spend(self, s: Sheet, adv: D.BudgetChoice, answer: dict[str, Any]) -> None:
        raises = answer.get("ratings")
        if set(answer) != {"ratings"} or not isinstance(raises, dict) or not raises:
            raise CharSpecError([SpecProblem(message="answer with {ratings: {<rating>: <steps>}}")])
        top = adv.caps.max if adv.caps.max is not None else self.d.scale.max
        problems, spent = [], 0
        for key, steps in raises.items():
            if key not in s.ratings:
                problems.append(SpecProblem(loc=["ratings", key], message="no such rating"))
            elif not isinstance(steps, int) or isinstance(steps, bool) or steps < 1:
                problems.append(SpecProblem(loc=["ratings", key], message="a number of steps up"))
            elif s.ratings[key] + steps > top:
                problems.append(SpecProblem(loc=["ratings", key], message=f"at most {top} here"))
            else:
                reached = range(s.ratings[key] + 1, s.ratings[key] + steps + 1)
                spent += sum(adv.price(step, self.d.scale) for step in reached)
        if not problems and spent > adv.points:
            problems.append(
                SpecProblem(loc=["ratings"], message=f"{spent} points spent of {adv.points}")
            )
        if problems:
            raise CharSpecError(problems)
        for key, steps in raises.items():
            s.ratings[key] += steps

    def _pick(self, s: Sheet, adv: D.PickChoice, answer: dict[str, Any]) -> None:
        picked = answer.get("picks")
        taken = s.picks.get(adv.name, [])
        open_ = [o.key for o in self.d.lists[adv.source] if o.key not in taken]
        want = min(adv.count, len(open_))
        if (
            set(answer) != {"picks"}
            or not isinstance(picked, list)
            or len(set(map(str, picked))) != len(picked)
            or len(picked) != want
            or any(p not in open_ for p in picked)
        ):
            raise CharSpecError(
                [SpecProblem(loc=["picks"], message=f"pick {want} of: {', '.join(open_)}")]
            )
        s.picks[adv.name] = [*taken, *picked]
        for option in self.d.lists[adv.source]:
            if option.key in picked:
                for key, bonus in option.ratings.items():
                    s.ratings[key] = self.d.scale.clamp(s.ratings[key] + bonus)
                s.tags += [t for t in option.tags if t not in s.tags]
                if (
                    self.d.pack is not None
                ):  # what it gives to hold goes in the pack, as at creation
                    for held in option.holdings:
                        _carry(self.d, s, held.name, list(held.tags), weight=held.weight)
                    for key in option.wares:
                        ware = self.d.pack.ware(key)
                        assert ware is not None  # the settings were checked
                        _carry_ware(self.d, s, ware)

    def downtime(self, sheet: SheetDict, days: int) -> SheetDict | None:
        """Tracks renewed by this many days go back to their start; tags that last days lapse."""
        s = load(self.d, sheet)
        before = s.model_dump()
        for track in self.d.tracks:
            renew = track.renew
            if renew is not None and renew.downtime_days and days >= renew.downtime_days:
                state = s.tracks[track.key]
                start = _value(self.d, s, track.start, state.min, state.max)
                _move(self.d, s, track.key, to=start)
        lapsed = {t.key for t in self.d.tags if isinstance(t.lasts, int) and days >= t.lasts}
        s.tags = [t for t in s.tags if t not in lapsed]
        _renew(s, days=days)
        after = s.model_dump()
        return after if after != before else None

    # --- checks ---

    def affordances(self) -> list[Affordance]:
        out: list[Affordance] = []
        for action in self.d.actions:
            for aid, rating in action.ids():
                r = self.d.rating(rating)
                words = action.describes or action.label or action.key
                if len(action.uses) > 1:
                    using = f"{r.label or r.key}: {r.describes}" if r.describes else r.label
                    words = f"{words} ({using or r.key})"
                out.append(
                    Affordance(
                        id=aid,
                        stat=aid,  # the check is handed only this: it names action and rating
                        difficulty=action.difficulty,
                        trigger_categories=list(action.triggers),
                        starts_encounter=action.harm and self.d.encounter is not None,
                        description=words,
                    )
                )
        return out

    def _sourced(self, sheet: Sheet, gear: list[str], side: str) -> list[_Sourced]:
        """The modifiers a character has standing on `side`, each with where it comes from
        (D-131): the definition's own (`rule`, named by the tag its `when` reads), those of the
        tags on what it holds (`gear`), those of what its pack has in use (`worn`, D-121) and
        those a used thing lent (`lent`, D-123), each when its `when` reads true of the
        character's tags."""
        have = set(sheet.tags)
        labels = {t.key: t.label or t.key for t in self.d.tags}

        def rule(m: D.Modifier) -> dict[str, Any]:
            named = next((labels.get(t, t) for t in (m.when.has if m.when else [])), m.key)
            return {"from": "rule", **({"name": named} if named else {})}

        rows: list[_Sourced] = [
            *((m, rule(m)) for m in self.d.modifiers),
            *((g.modifier, {"from": "gear", "tag": g.tag}) for g in self.d.gear if g.tag in gear),
            *((m, {"from": "worn", "name": name}) for m, name in _worn(self.d, sheet)),
            *(
                (D.Modifier.model_validate(m), {"from": "lent", "name": lent.label or lent.name})
                for lent in sheet.lent
                for m in lent.modifiers
            ),
        ]
        return [
            (m, source)
            for m, source in rows
            if m.side == side
            and (
                m.when is None
                or (all(t in have for t in m.when.has) and not any(t in have for t in m.when.lacks))
            )
        ]

    def _modifiers(self, sheet: Sheet, gear: list[str], side: str) -> list[D.Modifier]:
        """The modifiers a character has standing on `side` (see `_sourced`)."""
        return [m for m, _ in self._sourced(sheet, gear, side)]

    @staticmethod
    def _once(sheet: Sheet, side: str, action: str, rating: str) -> list[str]:
        """What was lent for one check and counts in this one (D-123): the ids to take back."""
        have = set(sheet.tags)

        def counts(raw: dict[str, Any]) -> bool:
            m = D.Modifier.model_validate(raw)
            return (
                m.side == side
                and (m.applies_to == "all" or action in m.applies_to or rating in m.applies_to)
                and (
                    m.when is None
                    or (
                        all(t in have for t in m.when.has)
                        and not any(t in have for t in m.when.lacks)
                    )
                )
            )

        return [
            lent.id
            for lent in sheet.lent
            if lent.lasts == "check" and any(counts(m) for m in lent.modifiers)
        ]

    @staticmethod
    def _counted(mods: list[_Sourced], action: str, rating: str) -> list[_Sourced]:
        """The modifiers that count in a check of `action` on `rating`: those that apply, and of a
        shared stack only the largest (the first of equals)."""
        counted: list[_Sourced] = []
        stacked: dict[str, _Sourced] = {}
        for m, source in mods:
            if m.applies_to != "all" and action not in m.applies_to and rating not in m.applies_to:
                continue
            if m.stack is None:
                counted.append((m, source))
                continue
            best = stacked.get(m.stack)
            size = (abs(m.change.step), abs(m.change.band))
            if best is None or size > (abs(best[0].change.step), abs(best[0].change.band)):
                stacked[m.stack] = (m, source)
        return [*counted, *stacked.values()]

    @classmethod
    def _sum(cls, mods: list[D.Modifier], action: str, rating: str) -> tuple[int, int]:
        """(step, band) the modifiers that apply add up to; of a shared stack, the largest."""
        counted = cls._counted([(m, {}) for m in mods], action, rating)
        return (
            sum(m.change.step for m, _ in counted),
            sum(m.change.band for m, _ in counted),
        )

    @staticmethod
    def _parts(counted: list[_Sourced]) -> list[dict[str, Any]]:
        """Each counted modifier as a player reads it (D-131): where it comes from and what it
        changes. One made against the holder (a foe's armour) says no more than that."""
        return [
            {
                **source,
                "step": m.change.step,
                **({"band": m.change.band} if m.change.band else {}),
            }
            for m, source in counted
        ]

    def _can_pay(self, sheet: Sheet, cost: D.Cost | None) -> bool:
        if cost is None:
            return True
        state = sheet.tracks.get(cost.track)
        return state is not None and state.value - cost.by >= state.min

    def _attempt(
        self,
        sheet: Sheet,
        gear: list[str],
        action: D.Action,
        rating: str,
        rng: Rng,
        foe: tuple[Sheet, list[str]] | None = None,
    ) -> _Attempt:
        """One use of an action: the step, the dice, the band and what the band does. Nothing is
        applied here; the caller decides whose sheets the effects reach."""
        name = action.label or action.key
        r = self.d.rating(rating)
        if not self._can_pay(sheet, action.cost):
            assert action.cost is not None
            return _Attempt(
                band="fail",
                trace=f"{name}: nothing left to pay for it ({action.cost.track})",
                view={"action": action.key, "rating": rating, "band": "fail", "unpaid": True},
            )
        mods = self._sourced(sheet, gear, "self")
        if foe is not None:  # what stands against the check says only that it is the foe's
            mods += [(m, {"from": "foe"}) for m in self._modifiers(foe[0], foe[1], "against")]
        counted = self._counted(mods, action.key, rating)
        d_step = sum(m.change.step for m, _ in counted)
        d_band = sum(m.change.band for m, _ in counted)
        kept = sheet.ratings.get(rating, self.d.scale.default_step)
        step = max(0, kept + d_step)
        push = self.resolver.push if isinstance(self.resolver, Pool) else None
        after_cost = sheet
        if push is not None and action.cost is not None:  # the push is paid after the action
            after_cost = sheet.model_copy(deep=True)
            _move(self.d, after_cost, action.cost.track, by=-action.cost.by)
        rolled = roll(
            self.resolver, step, action.difficulty, rng, may_push=self._can_pay(after_cost, push)
        )
        band = shift(self.resolver, rolled.band, d_band)
        paid = [c for c in (action.cost, push if rolled.pushed else None) if c is not None]
        view = {
            "action": action.key,
            "rating": rating,
            "step": step,
            **({"word": self.d.scale.word(step)} if self.d.scale.words else {}),
            **rolled.view,
            "band": band,
            # D-131: where the step comes from, when more than the rating made it
            **(
                {
                    "parts": [
                        {
                            "from": "rating",
                            "name": r.label or r.key,
                            "step": kept,
                            # a step is a place on the scale, not what the dice add: this is
                            "reads": self.resolver.reads(kept),
                        },
                        *self._parts(counted),
                    ]
                }
                if counted
                else {}
            ),
        }
        return _Attempt(
            band=band,
            trace=f"{name} ({r.label or r.key} {step}): {rolled.trace} → {band}",
            view=view,
            effects=list(action.effects.get(band, [])),
            paid=paid,
            spent=self._once(sheet, "self", action.key, rating),
            spent_foe=self._once(foe[0], "against", action.key, rating) if foe else [],
        )

    def _apply(self, sheet: Sheet, effect: D.Effect, rng: Rng) -> None:
        """One effect on the sheet it reaches (a `leave` is the fight's to carry out)."""
        if isinstance(effect, D.Adjust):
            if effect.to is not None:
                _move(self.d, sheet, effect.adjust, to=effect.to)
            elif isinstance(effect.by, str):
                sign, count, sides, bonus = parse_dice(effect.by)
                _move(self.d, sheet, effect.adjust, by=sign * (rng.roll(count, sides) + bonus))
            else:
                _move(self.d, sheet, effect.adjust, by=effect.by or 0)
        elif isinstance(effect, D.AddTag):
            if effect.tag not in sheet.tags:
                sheet.tags.append(effect.tag)
        elif isinstance(effect, D.RemoveTag) and effect.untag in sheet.tags:
            sheet.tags.remove(effect.untag)

    def resolve_check(self, req: CheckRequest, rng: Rng) -> CheckResult:
        found = self.d.affordance(req.stat)
        if found is None:
            raise ValueError(f"uro-composable: this game has no action {req.stat!r}")
        action, rating = found
        before = load(self.d, req.sheet)
        sheet = before.model_copy(deep=True)
        gear = _gear(req.holdings, _in_use(self.d, sheet))
        tried = self._attempt(sheet, gear, action, rating, rng)
        for cost in tried.paid:
            _move(self.d, sheet, cost.track, by=-cost.by)
        sheet.lent = [lent for lent in sheet.lent if lent.id not in tried.spent]
        for effect in tried.effects:  # outside a fight there is no target: only what lands on self
            if getattr(effect, "who", "self") == "self":
                self._apply(sheet, effect, rng)
        return CheckResult(
            outcome=tried.band,
            trace=tried.trace,
            detail=tried.view,
            sheet=sheet.model_dump() if sheet != before else None,
            player_view=tried.view,
        )

    # --- fights ---

    def _out(self, sheet: Sheet) -> bool:
        track = self.d.harm_track
        state = sheet.tracks.get(track.key) if track is not None else None
        if track is None or state is None:
            return False
        return state.value == (state.min if track.out_at == "min" else state.max)

    def _active(self, f: _Fighter) -> bool:
        return not f.fled and not self._out(f.sheet)

    @property
    def _mode(self) -> Literal["rating", "alternate", "simultaneous"]:
        by = self.d.encounter.by if self.d.encounter is not None else "alternate"
        return by if by in ("alternate", "simultaneous") else "rating"  # type: ignore[return-value]

    def _fighter(self, c: Combatant) -> _Fighter:
        sheet = load(self.d, c.sheet)  # a sheet from before a definition changed still plays
        return _Fighter(actor_id=c.actor_id, team=c.team, sheet=sheet, gear=_gear(c.holdings))

    def _tags(self, f: _Fighter) -> list[str]:
        """The gear tags a fighter has NOW: a thing used up or lost mid-fight no longer counts."""
        return sorted({*f.gear, *_in_use(self.d, f.sheet)})

    def start_encounter(self, ctx: EncounterCtx, rng: Rng) -> EncounterState:
        fighters = {c.actor_id: self._fighter(c) for c in ctx.combatants}
        order = [c.actor_id for c in ctx.combatants]
        if self._mode == "rating":
            assert self.d.encounter is not None
            by = self.d.encounter.by
            order.sort(key=lambda a: (-fighters[a].sheet.ratings.get(by, 0), a))
        first = next((i for i, a in enumerate(order) if self._active(fighters[a])), 0)
        return _Encounter(
            encounter_id=ctx.encounter_id, fighters=fighters, order=order, turn_index=first
        )

    def join_encounter(
        self, state: EncounterState, combatant: Combatant, rng: Rng
    ) -> EncounterState:
        """A latecomer takes the last place in the order."""
        st = _as_enc(state).model_copy(deep=True)
        st.fighters[combatant.actor_id] = self._fighter(combatant)
        st.order.append(combatant.actor_id)
        return st

    def standing(self, state: EncounterState) -> list[str]:
        return sorted(a for a, f in _as_enc(state).fighters.items() if self._active(f))

    def turn_acts(self, state: EncounterState, actor_id: str) -> dict[str, int]:
        """The acts a fighter has in its turn and how many are left (D-135): the game's, with
        what the fighter has in use and was lent (D-124), less those taken this turn. In a
        round where all commit at once a fighter has the one."""
        st = _as_enc(state)
        if self._mode == "simultaneous":
            return {"left": 1, "of": 1}
        of = max(1, _acts(self.d, st.fighters[actor_id].sheet))
        taken = st.acted if st.order[st.turn_index] == actor_id else 0
        return {"left": max(1, of - taken), "of": of}

    def current_actor(self, state: EncounterState) -> str | None:
        st = _as_enc(state)
        if self.is_over(st) is not None:
            return None
        if self._mode == "simultaneous":
            waiting = (a for a in st.order if self._active(st.fighters[a]))
            return next((a for a in waiting if a not in st.committed), None)
        return st.order[st.turn_index]

    def sheets(self, state: EncounterState) -> dict[str, SheetDict]:
        return {a: f.sheet.model_dump() for a, f in _as_enc(state).fighters.items()}

    def _foes(self, st: _Encounter, actor_id: str) -> list[str]:
        me = st.fighters[actor_id]
        return sorted(a for a, f in st.fighters.items() if f.team != me.team and self._active(f))

    @staticmethod
    def _aims(action: D.Action) -> bool:
        """Whether an action is done TO someone: it harms, or an effect of it lands on a target."""
        return action.harm or any(
            getattr(e, "who", "self") == "target" for effs in action.effects.values() for e in effs
        )

    @staticmethod
    def _in_fight(action: D.Action) -> bool:
        leaves = any(isinstance(e, D.Leave) for effs in action.effects.values() for e in effs)
        return action.harm or action.in_fight or leaves

    def legal_actions(self, state: EncounterState, actor_id: str) -> list[ActionSpec]:
        st = _as_enc(state)
        me, foes = st.fighters[actor_id], self._foes(st, actor_id)
        specs: list[ActionSpec] = []
        for action in self.d.actions:
            if not self._in_fight(action) or not self._can_pay(me.sheet, action.cost):
                continue
            aims = self._aims(action)
            if aims and not foes:
                continue
            specs += [ActionSpec(kind=aid, targets=foes if aims else []) for aid, _ in action.ids()]
        for thing in me.sheet.pack:  # D-124: a carried thing with a use left is a move too
            effects = _uses(self.d, thing)
            if not effects or not _usable(thing):
                continue
            aims = _aimed(effects)
            if aims and not foes:
                continue
            specs.append(ActionSpec(kind=f"{_USE}{thing.id}", targets=foes if aims else []))
        specs += [  # D-126: what is lent until ended may be ended, at no cost
            ActionSpec(kind=f"{_END}{lent.id}")
            for lent in me.sheet.lent
            if lent.lasts == "until_ended"
        ]
        return [*specs, ActionSpec(kind="hold")]

    def npc_action(self, state: EncounterState, actor_id: str, rng: Rng) -> Action:
        """The first harmful action it can pay for, with its best rating, at the foe nearest to
        going out (then by name). No dice: the same fight, the same choice."""
        st = _as_enc(state)
        me, foes = st.fighters[actor_id], self._foes(st, actor_id)
        track = self.d.harm_track
        action = next(
            (a for a in self.d.actions if a.harm and self._can_pay(me.sheet, a.cost)), None
        )
        if action is None or not foes or track is None:
            return Action(kind="hold", actor_id=actor_id)

        def room(foe: str) -> int:
            state_ = st.fighters[foe].sheet.tracks[track.key]
            return state_.value - state_.min if track.out_at == "min" else state_.max - state_.value

        aid, _ = max(action.ids(), key=lambda pair: me.sheet.ratings.get(pair[1], 0))
        return Action(kind=aid, actor_id=actor_id, target_id=min(foes, key=lambda f: (room(f), f)))

    def resolve_action(
        self, state: EncounterState, action: Action, rng: Rng
    ) -> tuple[EncounterState, list[Effect]]:
        st = _as_enc(state).model_copy(deep=True)
        if self._costs_nothing(st, action):
            # D-126: switching something on, or ending what was lent, is no act: it lands at once
            # and the turn (or the round's commit) is still the fighter's to take.
            return st, self._act(st.fighters, st.fighters, action, rng, st.round)
        if self._mode != "simultaneous":
            done = self._act(st.fighters, st.fighters, action, rng, st.round)
            # D-124: the turn goes on while its fighter has acts left and didn't pass
            st.acted += 1
            me = st.fighters[action.actor_id]
            if (
                action.kind != "hold"
                and self._active(me)
                and st.acted < _acts(self.d, me.sheet)
                and self.is_over(st) is None
            ):
                return st, done
            st.acted = 0
            return self._advance_turn(st), done
        st.committed[action.actor_id] = action
        if any(a not in st.committed for a in st.order if self._active(st.fighters[a])):
            return st, []  # the round isn't closed yet
        # everyone acts on the fight as it stood when the round began, then it all lands at once
        was = {a: f.model_copy(deep=True) for a, f in st.fighters.items()}
        effects: list[Effect] = []
        leaving: list[str] = []
        for actor_id in st.order:
            if actor_id in st.committed:
                effects += self._act(
                    was, st.fighters, st.committed[actor_id], rng, st.round, leaving
                )
        for actor_id in leaving:  # who gets away is settled once every blow has landed
            effects += self._leave(st.fighters, actor_id)
        st.committed, st.round = {}, st.round + 1
        return st, effects

    def _costs_nothing(self, st: _Encounter, action: Action) -> bool:
        """Whether a move takes no act (D-126): ending something lent, or a use that only switches
        something on."""
        if action.kind.startswith(_END):
            return True
        if not action.kind.startswith(_USE) or action.actor_id not in st.fighters:
            return False
        pack = st.fighters[action.actor_id].sheet.pack
        thing = next((c for c in pack if c.id == action.kind[len(_USE) :]), None)
        return thing is not None and _switch(_uses(self.d, thing))

    def _act(
        self,
        read: dict[str, _Fighter],
        write: dict[str, _Fighter],
        action: Action,
        rng: Rng,
        round_: int,
        leaving: list[str] | None = None,
    ) -> list[Effect]:
        """One fighter's action: judged on the fighters in `read`, landing on those in `write`
        (the same ones, unless the round is simultaneous). One who leaves goes at once, or is
        only noted in `leaving` when the round settles that after every action."""
        actor = action.actor_id
        if action.kind == "hold":
            return [Effect(kind="hold", actor_id=actor, trace=f"{actor} holds")]
        if action.kind.startswith(_USE):
            return self._use_move(write, action, rng, round_)
        if action.kind.startswith(_END):
            sheet = write[actor].sheet
            lent = next((x for x in sheet.lent if x.id == action.kind[len(_END) :]), None)
            if lent is None:
                raise ValueError(f"uro-composable: {action.kind!r} is nothing {actor} holds")
            sheet.lent = [x for x in sheet.lent if x.id != lent.id]
            return [
                Effect(
                    kind="ended",
                    actor_id=actor,
                    payload={"thing": lent.name},
                    trace=f"round {round_}: {actor} ends {lent.label or lent.name}",
                    player_view={"ended": lent.name},
                    viewer=actor,
                )
            ]
        found = self.d.affordance(action.kind)
        if found is None or not self._in_fight(found[0]):
            raise ValueError(f"uro-composable: {action.kind!r} is no action of this game's fights")
        act, rating = found
        target = action.target_id if action.target_id in read else None
        if self._aims(act) and target is None:
            raise ValueError(f"uro-composable: {action.kind!r} needs a target in the fight")
        me = read[actor]
        foe = (read[target].sheet, self._tags(read[target])) if target is not None else None
        tried = self._attempt(me.sheet, self._tags(me), act, rating, rng, foe)
        was_out = self._out(write[target].sheet) if target is not None else False
        for cost in tried.paid:
            _move(self.d, write[actor].sheet, cost.track, by=-cost.by)
        mine = write[actor].sheet
        mine.lent = [lent for lent in mine.lent if lent.id not in tried.spent]
        if target is not None:
            theirs = write[target].sheet
            theirs.lent = [lent for lent in theirs.lent if lent.id not in tried.spent_foe]
        left = False
        for effect in tried.effects:
            if isinstance(effect, D.Leave):
                left = True
            elif effect.who == "self":
                self._apply(write[actor].sheet, effect, rng)
            elif target is not None:
                self._apply(write[target].sheet, effect, rng)
        aim = f" at {target}" if target is not None else ""
        effects = [
            Effect(
                kind=tried.band,
                actor_id=actor,
                payload={"target": target, **tried.view},
                trace=f"round {round_}: {actor}{aim}: {tried.trace}",
                player_view=tried.view or None,  # the acting character's own roll (D-118)
                # theirs alone: in a round where all commit, every fighter's roll comes back on
                # the commit that closes it, and no one is shown another's (D-119, D-131)
                viewer=actor,
            )
        ]
        if target is not None and not was_out and self._out(write[target].sheet):
            effects.append(
                Effect(kind="out", actor_id=target, trace=f"{target} is out of the fight")
            )
        if left and leaving is not None:
            leaving.append(actor)
        elif left:
            effects += self._leave(write, actor)
        return effects

    def _use_move(
        self, fighters: dict[str, _Fighter], action: Action, rng: Rng, round_: int
    ) -> list[Effect]:
        """A fighter uses a carried thing as its move (D-124): what the thing does lands at once,
        on its user and, when it is aimed, on the one it is used on. No check is rolled."""
        actor = action.actor_id
        me = fighters[actor].sheet
        thing = next((c for c in me.pack if c.id == action.kind[len(_USE) :]), None)
        effects = _uses(self.d, thing) if thing is not None else []
        if thing is None or not effects or not _usable(thing):
            raise ValueError(f"uro-composable: {action.kind!r} is nothing {actor} can use now")
        target = action.target_id if action.target_id in fighters else None
        if _aimed(effects) and target is None:
            raise ValueError(f"uro-composable: {action.kind!r} needs a target in the fight")
        was_out = self._out(fighters[target].sheet) if target is not None else False
        name = thing.name
        self._use(me, thing, effects, rng, fighters[target].sheet if target is not None else None)
        aim = f" on {target}" if target is not None and _aimed(effects) else ""
        done = [
            Effect(
                kind="used",
                actor_id=actor,
                payload={"thing": name, "target": target},
                trace=f"round {round_}: {actor} uses {name}{aim}",
                player_view={"used": name},
                viewer=actor,  # its player's to see, whoever's turn closes the round
            )
        ]
        if target is not None and not was_out and self._out(fighters[target].sheet):
            done.append(Effect(kind="out", actor_id=target, trace=f"{target} is out of the fight"))
        return done

    def _leave(self, fighters: dict[str, _Fighter], actor: str) -> list[Effect]:
        if self._out(fighters[actor].sheet):
            return []  # beaten in the same breath: out, not away
        fighters[actor].fled = True
        return [Effect(kind="fled", actor_id=actor, trace=f"{actor} gets away")]

    def _advance_turn(self, st: _Encounter) -> _Encounter:
        if self.is_over(st) is not None:
            return st
        n, idx = len(st.order), st.turn_index
        for _ in range(n):
            idx = (idx + 1) % n
            if idx == 0:
                st.round += 1
            if self._active(st.fighters[st.order[idx]]):
                break
        st.turn_index = idx
        return st

    def is_over(self, state: EncounterState) -> EncounterOutcome | None:
        st = _as_enc(state)
        live = {f.team for f in st.fighters.values() if self._active(f)}
        if len(live) > 1:
            return None
        return EncounterOutcome(
            winner_team=next(iter(live)) if live else None,
            survivors=sorted(a for a, f in st.fighters.items() if self._active(f)),
            out_of_fight=sorted(a for a, f in st.fighters.items() if self._out(f.sheet)),
            fled=sorted(a for a, f in st.fighters.items() if f.fled),
        )

    def conclude_encounter(
        self, state: EncounterState, outcome: EncounterOutcome, pcs: frozenset[str]
    ) -> dict[str, SheetDict]:
        """The fight's end: tags that last a fight lapse, tracks a fight renews go back to their
        start, and each player character still standing gets the encounter's award."""
        st = _as_enc(state).model_copy(deep=True)
        award = self.d.encounter.award if self.d.encounter is not None else None
        for actor_id, f in st.fighters.items():
            self._after_fight(f.sheet)
            if award is not None and actor_id in pcs and actor_id in outcome.survivors:
                self._apply(f.sheet, award, Rng(0))  # an award is a number, never dice
        return {a: f.sheet.model_dump() for a, f in st.fighters.items()}

    def _after_fight(self, sheet: Sheet) -> None:
        """What only lasts a fight ends with it: such tags lapse, tracks a fight renews restart."""
        brief = {t.key for t in self.d.tags if t.lasts == "encounter"}
        sheet.tags = [t for t in sheet.tags if t not in brief]
        _renew(sheet, fight=True)
        for track in self.d.tracks:
            state = sheet.tracks.get(track.key)
            if track.renew is not None and track.renew.encounter and state is not None:
                start = _value(self.d, sheet, track.start, state.min, state.max)
                _move(self.d, sheet, track.key, to=start)

    def leave_encounter(self, state: EncounterState, actor_id: str) -> SheetDict:
        """The sheet of one who leaves an undecided fight (it goes on, or the game closed it):
        tidied like a fight's end, with no award. Optional on the port (D-114)."""
        sheet = _as_enc(state).fighters[actor_id].sheet.model_copy(deep=True)
        self._after_fight(sheet)
        return sheet.model_dump()


def _as_enc(state: EncounterState) -> _Encounter:
    return state if isinstance(state, _Encounter) else _Encounter.model_validate(state.model_dump())
