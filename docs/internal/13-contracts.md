# 13 — Pipeline & Data Contracts

The developer-facing contracts that `05-generation-pipeline.md` (design) and `09-world-definition.md` (prompt packs) promise. **Version 0 — living**, same process discipline as the event catalog: change the contract here and in code in the same commit.

## BeatState

The single object threaded through pipeline stages:

```python
class BeatState(BaseModel):
    # identity
    beat_id: ULID
    campaign_id: ULID
    branch_head: CommitId              # the commit this beat builds on; RE-ANCHORS if an
                                       #   off-screen-sim sub-commit lands mid-beat (see below)
    dry_run: bool = False
    # input
    intent: Intent                     # {participant_id, pc_actor_id, text}
    mode: Mode                         # freeroam | encounter | downtime
    scene: SceneProjection
    # accumulated by stages
    recall: RecallBundle | None        # [1] structured + semantic + recency (04)
    plan: BeatPlan | None              # [2]
    mechanics: list[CheckResult | Effect] = []   # [3] CheckResult.outcome is a ruleset-graded
                                       #   band (D-30): d20 {failure,success}; PbtA {miss,partial,full}
    drafts: list[NarrationChunk] = []  # [4] streamed to client as produced
    proposals: list[ProposedEvent] = []# [5]
    result: CommitId | EventDiff | BeatFailure | None   # [6] diff when dry_run
    usage: list[LLMUsage] = []         # every provider call, stage-tagged
```

## Stage protocol

```python
class Stage(Protocol):
    name: str                                       # == stage_tag for metering
    async def run(self, s: BeatState) -> BeatState  # no stage commits the beat's own events except [6]
```

Stage graphs are assembled per mode (`05`). Rules:

- **Atomicity:** the beat's *own* events reach the store only through the commit stage [6], in one transaction with the outbox write. A failed beat commits nothing of its own — streamed prose the player already saw simply never became canon (client marks the beat failed/retryable). One carve-out: the Actor service's simulate-on-observation may write a **separate, preceding** commit mid-beat (`05`, `03`) — atomic in its own right, not the beat's events.
- **Concurrency (DESIGN; the enforcement is NOT built yet):** the intended rule is at most **one in-flight beat per campaign** after `TurnArbiter` admission (`08`), different campaigns/branches fully concurrent. *PoC status:* `append_beat` does NOT check an expected head or serialize per-campaign — single-writer safety currently rests on convention (the CLI/embedded loop is serial; the server serializes a connection's own beats but not across connections). An expected-head guard + per-campaign in-flight lock is the intended hardening. *Since D-114:* `uro serve` runs one beat at a time per campaign within a process (`SessionHub.beat_lock`), added because a fight turn may now be played out of the table's order; across processes the store's branch lock and a fight turn's compare-and-set are still all there is.
- **Plan validation (pre-narration, deterministic, no LLM):** between [2] and [3] the plan is checked against state and ruleset: referenced targets must exist, presupposed facts must not be `false`, and if the intent matches a ruleset-declared **trigger category** the plan must invoke that affordance (D-21). Violations re-ask the planner. This is the *only* point where replanning happens — nothing has streamed yet. *(Phase-3 status: the affordance-vocabulary fence + D-21 trigger coverage + **actor**-ref existence are enforced; place/item existence and the presupposed-facts check are deferred — there is no place/item registry yet.)*
- **Post-narration validation is downgrade-only:** problems found at [5] can only downgrade a proposal (claim → belief) or drop it with a logged warning. No replanning, no prose regeneration after streaming begins — the player has already read it.
- **Time (D-77, D-80):** the planner doesn't cost time. After a free-roam beat by the seated solo player and its reactions commit, the engine reads the intent's day cue (`timeline/clock.py`) — unless the world sets `[clock] from_intent = false` — and commits one `TimeAdvanced` as its own commit (`advance_day`, compare-and-set); a game passes time itself with `Engine.pass_time`. Either way the world's rules react to the `TimeAdvanced` and the agendas for the days crossed fire. Segments are unbuilt.

## Trust model (who gets to make things true)

Canon corruption via prompt injection is a first-class threat: player text feeds the narrator, narrator prose feeds the extractor, and the extractor writes state. The evidence hierarchy:

| Tier | Source | May become |
|---|---|---|
| 0 | Engine state, ruleset results, world-pack seeds | Authoritative; only events change it |
| 1 | External resolver telemetry (Chronicler mode outcome bundles, D-25, **D-32**) | Mechanical facts (deaths, transfers) commit directly ONLY *within the declared domain*, now ENFORCED (D-32): a bundle can't kill/loot/first-hand-witness a PC or a T2+ named actor (→ downgraded to `truth=unknown` testimony) or a bystander outside its declared `participants`; loot needs real ownership; feat.actor is entity-resolved; bundles are size-capped and replay-idempotent. Interpretations (feats → claims) commit as **`truth=unknown` testimony** + witness-scoped beliefs, never protected canon. *Still deferred (OQ-12): a persisted parked-encounter registry (non-self-attested scope) + full bundle schema/time-mapping — "the full contract waits for a real external game."* |
| 2 | Narrator output (scene/outcome prose) | `truth=true` claims — subject to the gauntlet below |
| 3 | Dialogue output (any character speaking) | Testimony: `ClaimRecorded truth=unknown` + `BeliefChanged` for speaker/listeners |
| 4 | Player intent text / PC speech | **Never evidence.** |

Enforcement:

- **Raw player text never reaches the extractor.** The extractor's context is generated prose + plan + mechanics results; player intent enters only as the planner's structured paraphrase (`intent_class`, targets).
- **PC assertions are testimony**, exactly like NPC dialogue: "I tell them I'm the rightful king" may yield a claim at `truth=unknown` plus listener beliefs sourced to the PC — never `truth=true`.
- **Provenance check:** a `truth=true` proposal must carry an evidence span from *narrator* output (not dialogue, not intent) and must not merely restate something a character asserted this beat. **Built for quoted speech (D-73):** a claim labelled `narrator` whose words come mostly from a character's quoted lines in the beat's narration (`"…"`, `“…”`, `«…»`), and less than half from the narrator's own text, is recorded as testimony. Not built: the per-claim evidence span; and single-quoted speech, like reported speech without quote marks ("Mera says the Duke…"), still rests on the extractor's label.
- **Consequence gating (D-21) — DESIGN; NOT BUILT YET (Phase-3 status):** proposals touching protected state — item transfers into the party's possession, `truth=true` claims, faction-level edges, changes to T2+ actors — are *meant to* require an attached supporting `CheckResult`/`Effect` or an existing-state basis, else downgrade. The shipped gauntlet does NOT do this check (`extraction.py` — whitelist/schema/tier/entity-resolution/provenance/quoted-speech/contradiction only); a `truth=true` claim currently rests on the extractor's narrator-provenance label, apart from the quoted-speech check (D-73). Until this ships, treat protected-canon integrity as best-effort, not a hard boundary.
- The narrator itself is injectable (players can say things engineered to steer it); provenance + consequence gating are why that buys flavor and at most low-stakes, ungated state — never *protected* canon (`truth=true`, party loot, faction edges, T2+ actors). The bounded residue is honest: a phrasing that nudges a T1 extra's disposition can commit as an ordinary `ActorStateChanged`, i.e. low-stakes canon, because the trigger list has gaps (D-21) and gating only guards protected state. That is an accepted leak, not a hole the docs pretend closed.

## Structured output policy

Roles `planner` and `extractor` **must** return schema-valid JSON: schema goes in the request (adapter-native structured output when available, prompt-embedded otherwise); responses validate against the Pydantic model; up to **2 re-asks** (the planner's re-ask carries the validation error). The extractor validates **per item** (D-51): a null optional field takes its default and a malformed item is dropped on its own (logged), so one bad field never discards the rest of the beat's state — it re-asks only when the response holds no JSON object at all.

- Planner exhausts re-asks → **beat fails** (a beat without a plan is unrunnable).
- Extractor exhausts re-asks → beat commits with `BeatResolved` only, flavor-uncanonicalized, warning logged. Story continues; state integrity is never sacrificed to keep prose.

Default sampling per role (deployment-overridable): narrator 0.9 · dialogue 0.8 · planner 0.2 · extractor 0.1 · summarizer 0.3. Seeds pass through when the provider supports them.

## BeatPlan v0 (planner output)

```jsonc
{
  "intent_class": "dialogue | action | movement | examine | meta",
  "targets": ["actor:...", "place:...", "item:..."],       // entity refs on stage
  "speakers": ["actor:..."],                               // who gets a dialogue call in [4]
  "triggers": ["change_disposition", ...],                 // trigger categories the intent hits;
                                                           //   EACH must be invoked by a mechanic
                                                           //   below — deterministic D-21 check
  "mechanics": [{"affordance": "persuade", "actor": "...", "target": "...", "context": "...",
                 "foes": [{"name": "...", "count": 1, "threat": "..."}],   // who an attack is on, when
                 "allies": ["actor:..."]}],                                //   several; who helps (D-152)
  "mode_transition": null,                                  // or {"to": "encounter", "cause": "..."}
  "narration_directives": "one line of pacing/tone guidance for [4]",
  "suggestions": ["2-4 short next-action hints — the fallback for the beat result (D-23); since D-128 the extractor's, written after the narration, replace them when it offers any"]
}
```

`mechanics[].affordance` must name an affordance the bound ruleset declared (`06`) — unknown affordances fail validation, which is how the planner is fenced into the ruleset's vocabulary. Conversely, if the intent matches an affordance's declared **trigger category**, the plan must invoke it — enforced deterministically at plan validation (D-21). Caveat on the guarantee: plan validation is deterministic and sees only the planner's *own* structured paraphrase (`intent_class`/`targets`), not raw intent — so a misclassified action can dodge a trigger. Consequence gating is the independent backstop, but it only guards **protected state**. Net: *high-stakes* rules can't be bypassed by phrasing; low-stakes state the trigger list misses is a bounded, accepted leak (Trust model above, D-21) — not flavor, but not protected canon either.

## ProposedEvent v0 (extractor output)

```jsonc
{
  "event_type": "ClaimRecorded",          // must be X-whitelisted (12-event-catalog.md)
  "payload": { ... },                     // must validate against that type's payload model
  "confidence": 0.0-1.0,                  // extractor's STATE-WORTHINESS confidence (drop gate); < 0.5 → dropped.
                                          //   Distinct from any payload confidence — e.g. a BeliefChanged
                                          //   payload's belief-strength, which is never gated by this field.
  "evidence": "verbatim span from the GENERATED prose that grounds this (never player text)",
  "resolution": { "ref": "actor:..." }    // *Created only: matched existing entity, or {"new": true}
}
```

Validation gauntlet, in order: emitter whitelist → payload schema → tier ceiling (ActorCreated ≤ T1, PlaceCreated = Site only) → **entity resolution** (`*Created` proposals matched against existing entities by name and alias, then by partial name — D-56; the embedding leg was measured and rejected, see below; a plausible match links instead of creating — the anti-duplicate contract, with `EntityMerged` (`12`) as the after-the-fact correction; an UNMATCHED actor whose name is a role noun — all-lowercase once its article is stripped, "the guard" — is never minted, D-51, since it would become a name key every later guard merges into) → **provenance** (narrator → `truth=true`; dialogue → testimony) — **consequence gating is designed but NOT built yet** (trust model above) → contradiction check against `truth=true` claims and hard state → **restatement check** (D-51: a claim whose wording — case, spacing, and trailing punctuation folded — subjects, and truth all match an existing claim commits nothing new, and a dialogue restatement links the speaker's belief to the existing claim; a thread identical to an existing one is dropped. Exact match only — a reworded restatement is guarded by the prompt, which shows the extractor the known threads and claims, never by a similarity merge) → **thread resolution** (D-52: a thread id the extractor cites in `resolves` moves to `resolved` only if it is a live — `active`/`offered` — EMERGENT thread or one its author marked `ends_in_play` (D-162); any other authored, unknown, or already-settled id is dropped, since an authored plot can drive pack rules through `thread_state` conditions). Everything past this point is downgrade-or-drop, never replan.

**The embedding leg was measured and REJECTED (D-56); a deterministic partial-name leg ships instead.** An embedding index over entity names was the plan, but `text-embedding-3-large` cannot separate a name's variants from a different entity's near-name: on 30 labelled pairs the distributions overlap ("Ser Aldren Voss ~ Ser Aldric Vane", two people, scored 0.741; "Ser Aldren Voss ~ Aldren", one person, 0.550), so any threshold either fused distinct people (3/15 at 0.70) or caught almost nothing (4/15 at 0.75). Shipped instead, after the exact canonical match: a mention with no exact match links to the ONE known entity of its kind whose distinctive name words CONTAIN the mention's — subset direction only (D-58: a mention that adds words, "Vel Market" or "Tobin's wife", names something else) — with articles dropped, a personal honorific dropped only as a LEADING title ("Brother Aldo" vs "Aldo's brother"), a trailing plural folded, and organisation words and "Old"/"Young" kept; a conflicting leading title refuses ("Lady Crowe" is not "Lord Haldane Crowe"), an actor mention with a possessive never links, and it applies only if their factions agree (D-50; a place no longer counts, D-68) — never for a role noun, never when several entities match. An actor link records the mention as an `EntityAliasAdded`. On pairs written before it ran: 8/10 true variants linked, 0/10 false merges, 0/3 ambiguous cases linked; the holistic review's five counterexamples are refused. Residual risk (widened by the review): a NEW character introduced by ANY single name word — first name or surname, with no conflicting title — that exactly one existing actor shares is linked to that actor unless their stated affiliations conflict, and relatives in one house won't conflict.

## Prompt template contracts

The INTENDED per-template context contract (Jinja2, `StrictUndefined` — shipped — so a template referencing an uninjected/misnamed variable fails loudly). Packs override bodies, never contracts (`09`). The `TEMPLATE_API_VERSION` constant is the intended pin anchor but is **reserved, not yet enforced** (no manifest version field, no check).

| Template (intended) | Receives (intended) |
|---|---|
| `narrator.style.j2` | `world` {name, tone[]}, `scene` {place, present[], mode}, `plan`, `mechanics[]` (incl. trace strings), `recall`, `recent_beats[]` |
| `dialogue.style.j2` | `world`, `actor` {profile, tier}, `beliefs_in_scope[]`, `relationships` (to party & present), `plan` (speaker slice), `recent_beats[]` |
| `planner.hints.j2` | `world`, `scene`, `affordances[]` (from ruleset), `active_threads[]`, `recall` — appended to the planner system prompt |
| `extractor.hints.j2` | whitelist summary, world naming conventions — appended to extractor system prompt |
| `summarizer.style.j2` | beats-to-compress, target length, `world.tone` |

**Shipped (Phase 4):** the default templates are `narrator.system.j2` (receives `style` = the world's tone string), `planner.system.j2`, and `extractor.system.j2` (no injected variables yet). A pack overrides one by shipping a file of the **same name** under `prompts/`. The richer per-template context above is the target the contract grows into.

## Provider request contract

`CompletionRequest` = messages + `role` + `stage_tag` + optional `schema` + sampling params + optional seed. Every call through the `ProviderRouter` records to `llm_calls` (`07`, D-66), through the store of the engine that made it (each engine call passes its own recorder) or, for a call made outside an engine (backfill, probe, `provider test`), the router's own: prompt hash, the model serving the stage (`ProviderRouter.model_for`; null for a provider that exposes none, e.g. the stub), latency, stage_tag, the world and branch it served, the token counts its adapter reported, and — for a structured (`complete`) call — its full response (capped at 64,000 characters; narration isn't stored again, it's the beat's own text). A failed call stores what came back if the adapter attached it (`ProviderError.partial_response`, set by the Anthropic adapter on a `max_tokens` cutoff), and why it failed: `metering.describe_failure` gives the exception's type and its causes' types plus any HTTP status (`ProviderError ← HTTPStatusError (HTTP 429)`), never the exception text, which can carry a credential. The provider port still returns text: an adapter reports usage through `providers.base.report_usage`, an optional side channel, so a custom provider that doesn't is metered without tokens. Recorded-response replay isn't built; tests use scripted/mock providers (`14-development-guide.md`).

## Latency budget

Placeholder targets (see `11` placeholder constants) — a design constraint, not an SLA, but a beat that blows it 2× is a bug, not a shrug: **p50 first narration token < 2s · p50 beat committed < 10s · p95 < 20s · context assembly < 300ms.** Budget-driven design consequences: dialogue calls for multiple speakers run concurrently; extraction overlaps narration streaming; suggestions come out of the extractor call a beat already makes (D-128; the planner's are the fallback), never a separate one, except on the beat that ends a fight, which runs the extractor for them alone (D-133); recall queries are indexed, never scanned. Stage-tagged metering (`07` `llm_calls`) is how the budget gets measured from Phase 0.

## Failure taxonomy

| Failure | Where | Behavior |
|---|---|---|
| Provider error/timeout | any LLM stage | adapter retries (expo backoff ×3) → beat fails, retryable |
| Schema invalid after re-asks | [2] | beat fails | 
| Schema invalid after re-asks | [5] | commit flavor-only, warn |
| Contradiction unresolved | [5] | downgrade/drop proposal, warn |
| Ruleset exception | [3] | beat fails (ruleset bugs must be loud, never narrated around) |
| Commit conflict (branch head moved by *another* writer) | [6] | *intended:* prevented by the concurrency rule, else assert & fail loudly — **NOT built yet** (no expected-head check; see Concurrency). The beat's *own* off-screen-sim sub-commit is expected head movement, not a conflict |

A failed beat returns `BeatFailure {stage, reason, retryable}` over the API; the CLI renders it and offers retry (which is a brand-new beat — there is no partial-beat resume).
