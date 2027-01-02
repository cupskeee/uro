# 08 — API and Sessions

`uro-server` is a thin FastAPI shell over `uro-core`: transport, sessions, auth, wiring — no engine logic. Everything here is also callable in-process by embedding `uro-core` directly (the CLI does both: embedded for local play, HTTP client mode against a server).

## Surface

REST for management, WebSocket for play. All responses JSON; narration streams.

```
# Worlds & timeline
POST   /worlds                          create from world pack (multipart or path)
POST   /worlds/{w}/seed                 run History seeding (idempotent per seed), from the manifest the world keeps (D-104)
GET    /worlds/{w}/branches             list branches, heads, markers
POST   /worlds/{w}/branches             fork: {from_commit | from_marker, name}
GET    /worlds/{w}/chronicle?branch=B   the Lore Wall projection (paginated)
GET    /worlds/{w}/state?branch=B&at=C  materialized state queries (entity, edges)
POST   /worlds/{w}/probe                run capability probes → report
GET    /worlds/{w}/export | POST /worlds/import

# Campaigns & play
POST   /worlds/{w}/campaigns            {branch | fork_spec, party_spec, seed}
GET    /campaigns/{c}/scene             current scene projection
POST   /campaigns/{c}/beats             submit intent (SSE stream) [?dry_run=true]
POST   /campaigns/{c}/encounters/{e}/outcome   external resolver reports an outcome bundle (Chronicler mode, D-25)
WS     /campaigns/{c}/play              interactive channel (below)

# Ops
GET    /usage?world=&campaign=&stage=   token/latency metering
GET    /healthz
```

### What actually ships (docs/18 B3)

The table above is the aspirational surface. Until B3 only `WS /campaigns/{c}/play` and the
Chronicler `POST …/outcome` were wired — every other management op forced embedding `uro-core`
(the "*Uro has a server* vs *Uro is a server*" gap four games hit). B3 lands a real, authed
management surface over the `EngineStore` port (`ServerDeps.store`; `501` when a deployment wires
transport-only deps). **Built now:**

```
POST /worlds                     {name, tone?, description?, content?, rule_pack?, ruleset?, ruleset_version?, ruleset_config?}   create world (JSON body; OPERATOR-only, D-46; bad settings → 400, D-62; `content` in a pack's `[content]` shape, D-104)
POST /worlds/create              (multipart .zip) [?backfill=]     import a pack as a new world, its ruleset pinned (OPERATOR-only, D-44)
POST /worlds/{w}/seed            [multipart .zip] [?seed=]         History seeding from the manifest the world keeps (D-104); a world made before that takes its own pack (OPERATOR-only, D-44)
POST /worlds/validate            (multipart .zip of the pack)      grade an uploaded pack, no import (BE-6)
POST /worlds/parse               (multipart .zip of the pack)      the pack as Uro reads it (`WorldPack` as JSON, every default filled in), no import, same upload guards (D-105)
POST /worlds/backfill            (multipart .zip of the pack)      AI gap-fill preview for every gap (D-108): `filled` dimensions + the ai_backfill `places`, `factions`, `actors`, `seeds` (threads), `claims` and `tone`, nothing committed (OPERATOR-only, D-44) (BE-7)
POST /worlds/probe               (multipart .zip) [?tries=]        model-capability report, warn-not-fail (OPERATOR-only, D-44) (BE-7)
GET  /worlds                                                       list: each world's id, name, main branch, and (D-115) the game it was written for (`ruleset_id`, `ruleset_config`), and (D-104) its `description`, `tone` and `content` declaration (null when it declared none)
GET  /worlds/{w}/branches                                          branch tree + markers, per-branch in-fiction day (BE-1)
GET  /worlds/{w}/log             [?branch=&limit=]                 commit lineage, git-log style (BE-3)
GET  /worlds/{w}/events          [?branch=&type=&entity_ref=&caused_by=&limit=]  raw event log (OPERATOR-only, D-45) (BE-4)
GET  /worlds/{w}/commits/{id}                                      one commit's events (OPERATOR-only, D-45) (BE-4)
POST /worlds/{w}/branches        {from_ref, name, time_skip_days?}  fork (OPERATOR-only, D-44) (BE-2)
DELETE /worlds/{w}                                                 remove the world and everything it holds, for good (OPERATOR-only, D-99)
DELETE /worlds/{w}/branches/{name}                                 remove a branch, its campaigns and the commits only it reaches; `main` → 400 (OPERATOR-only, D-99)
POST /worlds/{w}/markers         {name, branch?}                   name a branch head (OPERATOR-only, D-44) (BE-3)
GET  /worlds/{w}/export                                            whole world → hash-chained bundle (OPERATOR-only, D-45) (BE-8)
POST /worlds/import              {…WorldBundle JSON…}              verify chain + instantiate a fresh world (OPERATOR-only, D-44) (BE-8)
GET  /worlds/{w}/chronicle       [?branch=&limit=]                a named branch's recent beats, shaped like the campaign chronicle's but with no `player_view` (OPERATOR-only) (BE-10, D-115)
GET  /worlds/{w}/state           [?branch= | ?at=][&sections=]    projections at a branch head or ANY commit, read-only (OPERATOR-only, D-45)
GET  /worlds/{w}/diff            ?a=&b=[&sections=]               what differs between two branches, per projection (OPERATOR-only, D-45) (docs/18 B5)
POST /worlds/{w}/campaigns       {participant, new_pc_name|adopt_actor_id|character, branch?, seed?, own_branch?, from?, branch_name?, spec?, ruleset?, ruleset_config?, encounters?, holdings?}   start_campaign on any branch (name or id; default main); with `own_branch: true` it forks `branch` (at its head, or at `from`) into a new branch and starts there (OPERATOR-only, D-100); `from`/`branch_name` without it → 400. D-112: `ruleset`/`ruleset_config` give the campaign its own game (validated, pinned as a snapshot; naming neither, a campaign on a fork plays the story it came from's, any other its world's); `spec` builds the PC (a refused spec → 400 `{detail: {message, problems: [{loc, message}]}}`); `encounters: "turns"` plays its fights turn by turn
GET  /worlds/{w}/characters                                        the player characters the world suggests (D-113); begin as one with `character: <id>` on start or join
POST /worlds/{w}/character-preview {spec?, branch?, ruleset?, ruleset_config?}   the sheet a spec would make in a new campaign there, or `{ok: false, problems}`, with the ruleset's `guidance` on what the build still wants when it gives one (D-114); writes nothing (D-112)
POST /worlds/{w}/character-proposal {description, branch?, ruleset?, ruleset_config?}   a build proposed by the model from free text, checked like a preview; saves nothing (OPERATOR-only: a model call, D-112)
GET  /campaigns                  [?world_id=]                      list
GET  /campaigns/{c}                                                one campaign
POST /campaigns/{c}/join         {participant, new_pc_name|adopt_actor_id|character, spec?, holdings?}   bind an additional PC, built from `spec` under the campaign's game (D-112)
POST /campaigns/{c}/character/preview {spec?}                      the sheet a spec would make under the campaign's game, or `{ok: false, problems}` (D-112)
POST /campaigns/{c}/character/proposal {description}               a build proposed from free text under the campaign's game (OPERATOR-only, D-112)
GET  /campaigns/{c}/character    [?participant=]                   your own character: sheet, holdings, whether its build is open; an operator may name another (D-112); `reads`: how the sheet reads to its player, when the ruleset says (D-119); for `uro-composable`, a rating that what is in use changes also has `with` (`step`, `word`, `reads`, `parts`; D-132)
PATCH /campaigns/{c}/character   {spec?, name?, participant?}      rebuild and/or rename until the first beat after it was bound; then 409 with why (D-112)
GET  /campaigns/{c}/encounter    [?participant=]                   the fight waiting on the caller's character (whose turn and whose player, legal actions), or `{encounter: null}` (D-112, D-114)
POST /campaigns/{c}/encounter/abandon {participant?}               close a fight undecided: sheets as they stand, nobody wounded or looted; `{encounter_id}` or null (OPERATOR-only, D-114)
POST /campaigns/{c}/character/choices/{id} {answer, participant?}  answer a choice the ruleset left on your character (one with `standing: true` is always there and stays after an answer, D-120); 400 with problems if refused, 409 if the sheet changed meanwhile; not a beat (D-113). An answer may be for someone else (`target`, an actor id, D-154), and one that takes days moves the clock (D-155)
POST /campaigns/{c}/character/award {award, participant?}      growth by the ruleset's own rules (`uro-5e`: `{"levels": 1}`, `{"xp": 300}`); 409 in a fight (operator, D-157)
GET  /campaigns/{c}/roster                                         active PC ids
GET  /campaigns/{c}/state        [?sections=actors,threads,…][&scope=story]  branch projections; player allowlist, omniscient sections operator-only (D-46) (B5). `scope=story` narrows actors, places, factions and threads to what the told story has shown: named or made by a beat, every actor with a player binding, threads not dormant (D-117); the response says its `scope`
GET  /campaigns/{c}/chronicle    [?limit=]                         recent beats, oldest first: each one's words and what its commit said (`commit_id`, `mode`, `checks` with `player_view` on the acting player's own character only, `created`, `threads_changed`: plots that moved until the next beat) (D-115)
GET  /campaigns/{c}/pacing                                         each live thread's quiet beats + the one the next beat would name, under the world's `[pacing]` (D-95)
DELETE /campaigns/{c}                                              remove the campaign and its branch; one on `main` or sharing its branch → 400 (OPERATOR-only, D-99)
POST /campaigns/{c}/threads/{t}/state {state}                      the game moves a plot through its lifecycle; the world's rules react (OPERATOR-only, D-102)
POST /campaigns/{c}/time-skip    {days, downtime?}                 engine agenda_tick, or pass_time with downtime:false (D-80) (OPERATOR-only, D-46) (D-33)
POST /campaigns/{c}/dry-run      {intent}                          preview a beat's events, commit nothing (BE-5)
GET  /campaigns/{c}/consistency                                    narrator contradiction-survival proxy T2 (BE-5)
POST /campaigns/{c}/end          {marker, outcome?}                end campaign, release PCs (OPERATOR-only, D-44) (BE-9)
GET  /campaigns/{c}/codex         [?participant=]                  a participant's fork-surviving notes (self/admin, D-39) (BE-9)
POST /campaigns/{c}/codex        {text, participant?, key?, pinned?, refs?}   add a note (self/admin, D-39) (BE-9); a `key` can't contain `/` (D-134)
DELETE /campaigns/{c}/codex/{key} [?participant=]                  remove one note by its key (self/admin, D-39; 404 when there is none) (D-134)
GET  /campaigns/{c}/tokens                                         runtime tokens, metadata only (self/admin, D-39)
POST /campaigns/{c}/tokens/revoke {token} | {participant}           revoke one token, or all of a participant's (self/admin, D-39)
GET  /usage                      [?stage=&world=&campaign=]       LLM-call telemetry by stage (OPERATOR-only, D-44) (BE-10, D-66)
GET  /llm-calls                  [?stage=&world=&campaign=&limit=] recent calls with each structured call's response (OPERATOR-only, D-45) (D-66)
GET  /rulesets                                                    registry: id@version + sheet shape + settings schema + affordances (each under its default settings), plus installed plugins that can't be used (`unusable`, with the reason) (any-authed) (BE-10, D-62, D-65)
POST /rulesets/describe          {ruleset, ruleset_config?}        one ruleset under given settings: its sheet, spec and settings schemas and its affordances; refused settings are a 400; saves nothing (any-authed, D-114)
GET  /rulesets/{id}/catalogue[/{kind}[/{entry}]]                the rules' own words: the kinds, a kind's entries, or one entry, with the `credits` to show; a `secret` kind is operator-only (any-authed, D-158)
GET  /rules/schema                                                the world-rules grammar: `rules_api_version`, `supported_versions`, and a rule pack's JSON Schema (D-105)
POST /rules/validate             {rules_api_version, rules, agendas}   check a rule pack on its own, as creating a world would: `{ok, rules, agendas, problems: [{loc, message}]}` (200 either way; D-105)
GET  /version                                                     the server's uro-server/uro-core versions (any-authed; /healthz stays a bare probe)
GET  /providers                                                   model-connection registry snapshot: connections+roles+credential-metadata (OPERATOR-only, D-47)
POST /providers                  {name, provider, base_url?, auth_id?}   register a connection (OPERATOR-only, D-47)
PATCH  /providers/{id}           {is_enabled?, auth_id?}          enable/disable a connection and/or relink its credential (null unlinks) (OPERATOR-only)
DELETE /providers/{id}                                            delete a connection (bindings cascade) (OPERATOR-only)
POST /providers/credentials      {provider, access_token, auth_mode?}    store a credential, encrypted at rest (OPERATOR-only; 501 w/o URO_SECRET_KEY)
PATCH  /providers/credentials/{id} {access_token, refresh_token?}  rotate a key in place; every linked connection uses it (OPERATOR-only)
DELETE /providers/credentials/{id}                                delete a credential (linked connections unlinked) (OPERATOR-only)
PUT  /providers/roles/{role}     {connection_id, model}           bind an engine role → connection+model (OPERATOR-only, D-47); embedder needs an embedding model (on `local` and `openai_compat`, one whose name doesn't say so is asked for an embedding: a live call, D-165)
DELETE /providers/roles/{role}                                    unbind a role (OPERATOR-only)
POST /providers/{id}/refresh                                      discover a connection's models → cached_models w/ modality (LIVE call; OPERATOR-only, D-47)
POST /providers/{id}/test        {model?}                         probe a connection with a 1-token call → {ok, detail} (OPERATOR-only)
POST /providers/reload                                            rebuild the instance router from the registry, no restart (OPERATOR-only)
```

**Model-connection registry (D-47, `docs/20`).** The `/providers` surface configures the
instance-level LLM provider registry over HTTP (so any client drives it; `uro provider …`
edits the DB directly). All of it is **operator-only** (D-44 — provider config is a cost/structural
concern). A credential's `access_token` arrives as **plaintext over the (operator-only, TLS-in-prod)
wire** and is **encrypted at rest** under `URO_SECRET_KEY`; **no read ever returns a secret**
(`GET /providers` lists credential *metadata* — `has_access_token`, never the value). At `uro serve`
startup the router is built from the registry when it has bindings, else the `uro.toml`/`--provider`
seed. Per-end-user credentials / org isolation stay a platform/BFF concern (out of scope here).

The shipped `state`/`chronicle` reads are **campaign-scoped** (they resolve the campaign's branch)
rather than the aspirational `world`-scoped `?branch=&at=` form. A REST-created campaign **pins the
world's declared ruleset and sheets its PC** exactly like the CLI `uro campaign new`/`join` path
(D-30 + Phase-3) — so a PbtA world's campaign started over REST plays as PbtA (the server picks
the campaign's ruleset engine from that pin). Bad **input** is `400` (a malformed body, an unknown `?sections=`,
a non-int `?limit=`, `days<=0`), an unknown campaign/world `404`. **World export/import ship over
HTTP (BE-8):** `GET …/export` returns the whole world as a portable, SHA-256 hash-chained
`WorldBundle` JSON (the `.uwp` content); `POST /worlds/import` recomputes that chain and rejects a
tampered bundle with `400` (`ExportError`; the chain has no key, so it catches damage and careless edits, not a forger) **before** any write, else re-instantiates a fresh world
(remapped ids, projections rebuilt by replay). Both are **operator-only** (import a structural write
→ D-44; export bulk omniscient disclosure → D-45). **Telemetry + registry + world-scoped chronicle
ship (BE-10):** `GET /usage[?stage=&world=&campaign=]` aggregates the `llm_calls` metering by engine
stage and model (count, failed count, token sums, avg latency) — **operator-only** (D-44, it reveals
model/token/latency cost); the engine only *exposes* metering, it never bills. Since D-66
every call through the `ProviderRouter` is recorded with the tokens its adapter reported and the
world and branch it served, so `?world=` / `?campaign=` filter it. `?campaign=` means the campaign's
branch: every campaign on that branch shares one total. Calls metered before 0.7, and backfill and
probe calls (which serve no world yet), have no world and count only in the unfiltered total. `GET
/llm-calls[?stage=&world=&campaign=&limit=]` lists recent calls with each structured call's full
response and, for a failed call, why it failed (exception types and HTTP status, never the text) (operator-only, D-45: an extractor response holds claim truth values). `GET /rulesets` lists each built-in ruleset's `id`, `version`, and sheet schema
(any-authed — public capability info). `GET /worlds/{w}/chronicle[?branch=&limit=]` is the
**world-scoped** twin of the campaign chronicle: it reads ANY named branch's recent beats (incl.
sibling what-if forks), so it's a GM/operator timeline-inspection surface (operator-only, same family
as `/log`, `/events`). The world-scoped **`state?branch=&at=`** shipped 2026-10-30: `?branch=` reads a
head (the `query_across` the campaign `/state` uses), and `?at=` materializes ANY commit through
`store.state_at`, which runs the fork path (nearest snapshot + replay) into a scratch branch inside a
transaction that is always rolled back. It's read-only by construction, and equal to what a fork at
that commit starts from (tested, across a snapshot boundary). Operator-only, like `/log`/`/events`. **The AI
world-authoring stages ship (BE-7):** `POST /worlds/backfill` previews a thin pack's AI gap-fill
(the augmented seeds, each tagged `provenance=ai_backfill`, + before/after grade) and `POST
/worlds/probe[?tries=]` returns the judge-scored model-capability report. Both are
**operator-only** (D-44 — they make live, uncapped LLM calls; the engine exposes cost but never
caps it) and **pack-UPLOAD-shaped** (multipart `.zip`, like `/worlds/validate`), NOT `/worlds/{w}/`:
backfill's sufficiency gaps read `manifest.generate_population`/`history`/lore and probe reads
`manifest.content`, none of which a stored world persists — so the pack must be re-supplied.
Backfill is **preview-only** (mirrors `uro world backfill` — it commits nothing); committing the
`ai_backfill` `ThreadCreated` seeds is `world create --backfill`, or `POST /worlds/create?backfill=true`
(below). Probe is **warn-not-fail** (D-24): a weak/refusing model yields
`status=warn|fail` in a `200` report (`ok` is the machine verdict), never an HTTP error; a real
provider transport failure is a `502`, a malformed pack a `400`, and an unwired provider a `501`.
An over-cap upload (Content-Length > 20 MB) is `413`'d by a small middleware **before** the body is
spooled — so a large body can't be buffered pre-auth on these operator-only routes (the same guard
now also fronts `/worlds/validate`; `/worlds/import`'s legitimately-large JSON bundle is exempt).
CI never makes live calls — the stub provider drives the deterministic path; the live pass is the
operator's. **Pack import and seeding ship (2026-10-30):** `POST /worlds/create[?backfill=true]` imports
an uploaded pack as a new world and `POST /worlds/{w}/seed[?seed=]` runs History seeding, both
operator-only and pack-upload-shaped, through the same core path as `uro world create|seed`
(`uro_core.worldpack.create`). Seeding reads the manifest's `[history]` (era, simulate_years,
vocabulary) from the manifest the world keeps on its `WorldGenesis` (D-104), so it needs no upload;
a world made before worlds kept their manifest still takes its pack, which must be the one it was
created from (its name must match), else another world's history would be seeded here. Still **CLI-only /
scaffolded**: the SSE `POST …/beats` (play is WS). **Authority:** `/branches` is a plain any-authed read, and `/log` (whose lines are players' own words) is for an operator or who plays on that branch (D-141); the
*structural writes* — `POST …/branches` (fork) and `POST …/markers` — are **operator-only** (D-44;
require an `--admin-token`, a plain player token → 403), via `_require_operator` on the same
`is_admin` choke point as D-39's self-or-admin scoping. The **raw event log** (`GET …/events`,
`GET …/commits/{id}`) is ALSO operator-only, but for a different reason (**D-45**): the raw log
carries omniscient truth — `ClaimRecorded` truth-values, hidden beliefs, `caused_by` — that the
non-omniscient player reads deliberately never expose, so it is a GM/operator observability surface.
The **dry-run** (`POST …/dry-run`) is for who may play the campaign, rolls dice of its own (never the
ones the next beat will, D-140), and is
**intent-only** (no client `plan=`, D-37: a network-supplied plan would first have to route through
the D-32 protection ceiling, so this path never accepts one). **A campaign is for who plays in it (D-141):** `/state`,
`/chronicle`, `/roster`, `/pacing`, `/consistency`, `/codex`, `/encounter`, `/dry-run` and the play
socket take an operator, a token minted for that campaign, or a participant who has (or had, before
it ended) a character in it; anyone else gets a 403, or close code 4403. `GET /campaigns/{c}`, `join`
and the character preview come before a seat, so any token but one minted for another campaign may
use them. `POST …/outcome` is operator-only.

**Holistic-review hardening (D-46).** A system-wide cross-phase review of the whole BE-1…BE-11
surface tightened three seams. **Authority:** `POST /worlds` (create) and `POST
/campaigns/{c}/time-skip` are now **operator-only** — both are the same structural timeline write as
their already-operator siblings (`import` / fork time-skip / `end`), which D-44's *principle*
covers even though its enumerated list omitted them; time-skip also caps `days`. **Epistemic
(D-45 enforced, not just default):** `GET /campaigns/{c}/state` restricts a **player** token to the
scene-safe sections `{actors,threads,places,factions,pcs}` and `403`s any omniscient section
(`claims`' truth values, `beliefs`, `sheets`, `items`, `edges`, `counters`) — an **operator** reads
anything. **Scope + hygiene:** `start_campaign` gains the self-or-admin check (a player may name only
themselves, like `join`); `time-skip`/`dry-run` gain the minted-token campaign-scope check the
WS/outcome paths already enforced; the mechanics `seed` is stripped from a player-facing campaign
read; `beat_failed` broadcasts a generic reason (the raw exception is logged, not fanned out); pack
upload caps decompressed size (zip-bomb); `?limit<0` and a non-int `seed` are `400`; `/roster` `404`s
an unknown campaign.

### Refusals (D-142)

Every refused request has `error: {status, message, problems: [{loc, message}]}`, whatever went
wrong; read that. `detail` beside it is what each route has always sent (a string, or `{message,
problems}` for a refused character). A JSON body with a key the route doesn't list is a 400 that
names it and suggests the nearest.

### Inputs in the OpenAPI (D-111)

`/openapi.json` also says what each route takes (`uro_server/inputs.py`): every query parameter
(with its default), a model for every JSON body, and the two ways to send a token (`Authorization:
Bearer …` or `?token=`; every route but `/healthz`). The declarations refuse an unknown key (D-142) and otherwise document:
handlers still read their own inputs and answer a bad one with a 400 naming the field. A test parses
every handler and fails if one reads a query parameter or body field the declarations lack. A body
model that would share a component name with a different response shape is published as
`<Name>Input`. Every `branch` input (query or body, and `DELETE /worlds/{w}/branches/{name}`) takes
a branch name or a branch id (a name wins); `/log` replies with both.

### Response schemas (D-74)

Every HTTP route declares its response shape (`uro_server/schemas.py`), so `GET /openapi.json`
describes what each endpoint returns and a client can generate its types from it (for TypeScript,
`openapi-typescript`). FastAPI validates every response against its schema. Every shape a handler
builds by hand is strict — the envelopes, the state rows and the core models a route returns whole —
so an undeclared key fails instead of being sent, and the tests reach every route. A core model
nested in an envelope (`ModelConnection`, `Campaign`, `DomainEvent`, …) is a dump of that model
itself, so it matches by construction and is not checked for extra keys. A key a handler leaves out
stays out (no `null` is added), except on the export, which sends every field so the bundle carries
its format version `v`. Timestamps are ISO 8601 as pydantic writes them (`…Z` for UTC). The state
rows mirror the projection catalog column for column (a test keeps them in lockstep). Opaque by design and typed only as
objects: a ruleset's sheet and settings schemas (D-30), event payloads, edge attributes. The
WebSocket frames below are not in the OpenAPI document (it has no WebSocket model); this section is
their contract.

### The WebSocket wire contract (BE-11 — frame-for-frame with `app.py`)

Every frame is a JSON object with a `type`. There is **no** universal envelope: a frame carries only its `type` + the fields listed below. The channel is already scoped to one campaign by the connection URL, so frames do **not** repeat `campaign_id`; `participant_id` names the actor of the frame (absent only where there is none, e.g. `vote_decided`).

**client→server** (anything else, or a frame that isn't a JSON object, gets an `error` frame, D-140). A text is at most 8,000 characters. A browser page may connect from the server's own origin or a `--cors-origin` (D-141):

| frame | fields | effect |
|---|---|---|
| `intent` | `text`, optional `id`, optional `action` | run a beat as this participant's PC (canonical — commits). The frames that settle it echo `id` as `intent_id`. *(D-112: `action` `{kind, target_id?, data?}` is a choice on the character's turn in a fight played turn by turn, one of the `legal_actions` `beat_committed`'s `encounter` lists; `text` may then be empty, and the action's words stand in for it.)* |
| `choose` | `choice_id`, `answer`, optional `id` | D-113: answer a choice the ruleset left on your own character; settled by `choice_answered` or `choice_refused` (echoing `id` as `intent_id`); not a beat, no turn taken |
| `table_talk` | `text` | the non-canon coordination lane (D-38) — broadcast only, never a beat |
| `vote` | `choice` | cast a vote on a `--arbiter vote` server (D-38) |

**server→client** (all broadcast to every connection on the campaign):

| frame | fields |
|---|---|
| `participant_joined` / `participant_left` | `participant_id` |
| `beat_started` | `participant_id`, `intent`, `intent_id`† |
| `beat_narrated` | `participant_id`, `intent`, `intent_id`† *(D-71: the narration is complete; the beat is being extracted and normally commits next (`beat_committed`), or ends in `beat_failed` if extraction or the commit fails. `uro connect` frees its prompt here. Not sent for an empty narration, which fails the beat.)* |
| `narration_chunk` | `participant_id`, `text` |
| `beat_checks` | `participant_id`, `intent`, `mode`, `checks[]`, `intent_id`† *(D-100: what the rules decided — each check's outcome, and `mode: encounter` for a fight — sent BEFORE the narration, without waiting for its first words (D-148), since checks and fights resolve before the narrator speaks; only when a beat has a check or a fight; provisional until `beat_committed` — a `beat_failed` after it means nothing took effect)* |
| `beat_committed` | `participant_id`, `intent`, `narration`, `commit_id` *(D-67)*, `intent_id`†; and *(D-98)* `checks[]` (`{actor_id, affordance, outcome}` per free-roam check: the ruleset's grade, never its trace, which may carry sheet values a player isn't shown, D-46), `suggestions[]` (the acting player's next-action hints from the planner, D-23; empty without a ruleset), `mode` (`encounter` when a fight resolved in the beat, else `freeroam`), `world_day` (the in-fiction day once the beat and any day it passed are committed), `threads_changed[]` (`{thread_id, stakes, from_state, to_state}`: plots whose state moved during the beat — by its narration, the world's rules reacting, or the days it passed; `from_state` empty for one its reactions created; a before/after read of the branch, so on a branch other writers share it can include their concurrent changes; D-103), *(D-122)* `cues[]` (`{key, text, count}`: the bound ruleset's own cues the narration showed happening to the acting character; a report, nothing was changed for one), `created[]` (`{kind: actor\|place\|faction\|thread, id, name}` the beat made — scene-safe like the `state` sections; never claims, whose truth is operator-only, D-45); *(D-112)* a check's `player_view` (the part of it the ruleset says a player may see: the acting character's own dice, modifier and band) on the acting player's own checks only, absent when the ruleset declares none, also on `beat_checks`; and `encounter` (`{encounter_id, actor_id, participant_id, legal_actions: [{kind, targets}]}`, the fight now waiting on that character's choice and whose player that is (D-114), or null); *(D-113)* `choices[]` (`{id, prompt, options}`: choices the ruleset left on the acting player's character); *(D-143)* `degraded[]` (what the turn went without because a model call failed: `extraction`, what the story established wasn't recorded; `recall`, older memories weren't searched, unless the bound embedder has no embeddings at all; normally empty) |

A waiting fight may also carry `acts: {left, of}` (D-135): how many acts the one waited on has in this turn and how many are left, when the ruleset says (`uro-composable` does), and `view` (D-136): the fight in the ruleset's own terms (who stands where), a JSON object the engine doesn't read, sent to every seat; no built-in sends one. In a fight, `legal_actions` may also list `use:<thing id>` and `end:<lent id>` for a `uro-composable` game with a pack (D-124, D-126): a carried thing used as a move (the turn's result is `used`, or `out` when it puts its target out) and something lent until ended being ended (`ended`; it and a use that only lends until ended take no act). An attack on someone the story showed but nobody tracks opens a fight against a foe the engine makes in that beat (D-127): an actor with `provenance: "foe"`, in the beat's `created`.
| `encounter_action_refused` | `participant_id`, `reason`, `legal_actions[]`, `waiting_on` (the character whose move it is, when that is another's; else null), `intent_id`† *(D-112: a fighting character's free-text intent, an action that isn't legal or not its turn, or an action with no fight; nothing commits. The table's turn isn't passed on, except (D-114) when its holder is refused because their fight waits on someone else; since D-115 the server also moves the table's turn on by itself, after any beat or departure, while its holder's fight waits on another player)* |
| `encounter_abandoned` | `encounter_id` *(D-114: the game closed a fight undecided)* |
| `beat_failed` | `participant_id`, `intent`, `error`, `intent_id`† |
| `choice_answered` / `choice_refused` | `participant_id`, `choice_id`, `choices[]` (those left) / `reason`, `problems[]`, `intent_id`† *(D-113)* |
| `not_your_turn` | `participant_id`, `text` *(round-robin, D-31)*, `intent_id`† |
| `proposal_opened` | `participant_id`, `text` *(a QUEUED non-holder intent, D-38)*, `intent_id`† |
| `intent_rejected` | `participant_id`, `text`, `reason` when there is one (empty, too long, modifiers from a player), `intent_id`† |
| `error` | `reason`, `intent_id`† *(D-140: to the sender alone: a frame that couldn't be read or taken)* |
| `table_talk` | `participant_id`, `text` |
| `vote_tally` | `participant_id`, `choice`, `tally` *(D-38)* |
| `vote_decided` | `choice` |
| `vote_unsupported` | `participant_id` *(the server's arbiter has no vote shape)* |
| `outcome_recorded` | `encounter_id`, + the distilled receipt (`committed_events`, `commit_id`, …) *(Chronicler mode, D-25 — broadcast when an external outcome is posted)* |
| `commit` | `commit_id`, `branch_id`, `depth`, `beats[]` (`participant_id`, `intent`, `narration`) *(D-67, with `uro serve --nats`: a commit on this campaign's branch made ELSEWHERE, by another server, the CLI or an embedder. Never the beat this campaign just played, which already arrived as `beat_committed`; its reactions do arrive here. The server pushes only commits its own database made, read from that database, never from the NATS message. Only narration, never raw events (D-45). Empty `beats` means the branch moved without a beat, such as a time-skip, so refetch state.)* |

† `intent_id` echoes the `id` the client sent with that intent (absent if it sent none), so a client can tell its own outcome from another player's identical text.

**Deliberately NOT emitted yet (a future GROW, not drift).** Since D-98 the beat's mode, check results and suggestions ride `beat_committed` (above). Since D-100 the check outcomes also arrive before the narration (`beat_checks`). Still not sent: a `scene_update` (each chronicle beat carries the `scene` it ended in, D-145; `SceneEntered` is reserved), and a `beat_committed` `beat_id` (for deep-linking a committed beat). A fight turn's choice rides `intent` as its `action` (D-112), not a separate `encounter_action` frame; `pin_actor` waits on PC-anchored recall. Each is a deliberate transport extension, tracked for when its engine state exists.

Beat results may carry `suggestions[]` — 2–4 next-action hints at no extra LLM call, except on the beat that ends a fight, which runs the extractor for them alone (D-133: one more extractor run, with its usual re-asks; the turns inside a fight carry none, nor does the turn of a character who leaves a fight that goes on). Since D-128 they are written by the extractor after the narration when it offers any (so they fit where the telling leaves the character; not promised to map to an affordance), else the planner's (D-23); each chronicle beat carries the ones offered with it, so a reload has them. **Free-text intent is canonical**; suggestions are hints clients may ignore entirely (the CLI renders them dimmed), never a constrained choice list. Since D-98 they ride `beat_committed`, which every seat receives; they belong to the acting `participant_id` (`uro connect` offers them only under the player's own beats, `uro play` under every beat).

## Session model — multiplayer (round-robin, D-31)

Owner requirement: single-player MVP, **architecturally prepared** for multiplayer. Phase 7 (OQ-7 → D-31) made the preparation real — a single-player leak audit (35 findings) proved the "shaped-for-MP" seam had leaked single-player assumptions (the pipeline planned every beat as one campaign-wide PC; `admit` was a bare bool; `Session`/`Participant` were dead-wired), and building a real `PartyArbiter` forced them out.

- **Campaign ≠ Session.** A *campaign* is the persistent story (branch, party, mode). A *session* is a live connection context. A campaign's PARTY is now real: `start_campaign` seats the first participant's PC; `bind_pc` / `uro campaign join` seats each additional participant on their OWN PC (one `PCBound` per participant). ~~Nothing anywhere assumes party size 1~~ — corrected: it *did* (`campaign_pc` was singular); now the pipeline resolves the acting participant's PC via `pc_for_participant`, with `campaign_pc` kept only as the solo fallback.
- **Participants, not "the player."** Every intent, beat, and event `caused_by` carries a `participant_id` mapped to a PC actor — and a beat is now PLANNED and RESOLVED as the submitting participant's PC (the planner "YOU ARE actor X", the mechanics gate, the encounter aggressor). Single-player is the degenerate one-participant case.
- **Arbitration port.** Beat admission goes through the `TurnArbiter` port: `admit -> AdmitDecision` (`ADMITTED` / `NOT_YOUR_TURN` / `REJECTED` / `QUEUED`) + a `note_joined`/`note_left`/`beat_committed` lifecycle. `SoloArbiter` always admits; `PartyArbiter` (D-31) rotates one turn token per campaign over the connected roster in join order (only the holder is admitted; the token advances on `beat_committed`). Turn state is **session-only** (not event-sourced — a turn token is a live-connection concern, not campaign history). **Two more shapes ship (D-38, `uro serve --arbiter proposal|vote`):** `ProposalWindowArbiter` (a non-holder's intent returns `QUEUED` — now live — and is surfaced to the table as a `proposal_opened`, not a silent `NOT_YOUR_TURN`; the holder still acts, the decided action runs as one ordinary beat) and `VoteArbiter` (a session-only tally via the optional `VoteCoordinator` capability, decided by strict plurality). Both round-robin like `PartyArbiter`; both ride the **non-canon coordination lane** (`table_talk` / `vote` broadcast via the hub, never reaching `append_beat`) so no proposal/debate/vote burns a canonical beat. GM-player / simultaneous / reactive-interrupt / consensual-PvP arbiters remain deferred behind the same port (below); encounter mode still self-arbitrates via initiative.
- **Broadcast-shaped output.** Server→client messages are addressed to a session and fan out to all its connections; with one connection this is invisible, with four it's already correct.
- **Durable turn ORDER + runtime tokens (D-39, refines D-31).** Turn *order* is reconnect/restart-stable: the arbiter ring is seeded from `store.pc_seats` — the durable PC-binding order recovered from the `PCBound`/`PCReleased` log — so reconnect re-forms the SAME order regardless of connect race. The turn *cursor* stays session-only (D-31's letter kept: a durable cursor would ride `fork_branch` into what-if branches; a full restart re-forms the order but restarts the round). Auth is no longer frozen at launch: a durable, hashed (`sha256`-at-rest), revocable, **campaign-scoped** `session_tokens` registry (migration 018, off the branch axis) sits behind the single `resolve_participant` choke point, so a player added at runtime mints a live token via the authed `POST /join` (`{actor_id, token}`), `POST /tokens`, or `uro token mint`; `/tokens/revoke` revokes one token (`{token}`) or every live token a participant holds on the campaign (`{participant}`, `uro token revoke --participant`), so an operator can remove a player without holding their token, and `GET /tokens` (`uro token list`) lists them (metadata only; `token_id` is a 12-character hash prefix; a player sees only their own). A revoked token is refused at connect and its open socket is closed at its next message; it still received broadcasts until then. A launch `--token` is argv config and can't be revoked at runtime. **Token tiers:** ordinary `--token` peers may act only for THEMSELVES; the `--admin-token` operator subset may seat/mint/revoke for others. `uro serve --arbiter` is decoupled from token count (unset = auto solo/party; set explicitly = that shape always, so a runtime-added player on a 1-token launch still gets turns).
- **What is deliberately NOT built (deferred, D-38 — each verified to fit behind the same port):** **consensual-PvP** (the only shape that would edit the P7 anti-grief invariant + the effect path — reserved until a 2nd game evidences *mechanical*, not narrated, consensual PvP; a trusted in-process consent bypass would drop that invariant from by-construction to by-policy); **simultaneous/composite beats** (the only shape that rewrites one-intent-one-beat — a mixed combat+free-roam composite double-books the fight's canon through one fused extraction; own phase when built); **reactive/interrupt** (admitting out-of-band *during* an in-flight beat is a SECOND concurrent writer — needs the deferred `expected_head` guard, below, or an in-process per-campaign beat-lock, settled first); **`take_pending`** (auto-promoting a winning proposal into an on-behalf-of beat). Also still deferred: auto-binding a PC on WS-join (`uro campaign join` pre-seats the party); an optimistic-concurrency `expected_head` guard (round-robin serializes turns, so concurrent free-for-all beats aren't reachable); lobby discovery, invitations, per-participant hidden information, voice/chat (platform/post-MVP). D-39 residuals (named, low): resume-after-crash (the cursor resets over a now-stable order); ~~a per-message token re-check~~ (built: a revoke closes the revoked player's open sockets at once, and each message re-checks too); a per-participant token cap + revoke-on-`end_campaign` (durable tokens outlive their binding); cross-process token-cache coherence (single-process PoC).

## Auth & identity

The engine has **no user system** (platform concern). Server modes:

- `local` (default): bind localhost, no auth — the solo dev loop.
- `token`: static bearer token(s) from config, per-token participant identity — enough to test "two clients, one campaign" without building accounts.
- OAuth/OIDC integration, org/user management: platform layer, never in the engine.

Content settings do **not** live on any identity — they live on the world manifest (`09-world-definition.md`), per owner feedback.

## CLI reference client (`uro-cli`)

The only first-party consumer; doubles as the dev harness. Command sketch:

```sh
uro world create ./worlds/ashfall/        uro world seed ashfall --seed 42
uro world probe ashfall                   uro world validate ./worlds/ashfall/
uro campaign new ashfall --branch main --pc wizard.yaml
uro play <campaign>                       # interactive loop (rich TUI-lite: streamed prose + status line)
uro dry-run <campaign> "I kick the door"  # pipeline without commit; prints proposed events
uro branch fork ashfall --at campaign-a-end --name aftermath
uro log <world> [--branch B]              # chronicle view — commit lineage (defaults to main; per-branch, never a cross-branch merge — `02`)
uro world export ashfall -o ashfall.uwp   # hash-chain-stamped bundle;  uro world import ashfall.uwp verifies + instantiates
uro serve --token alice --token bob       # run the server;  uro connect <campaign> --server URL --token alice  (WS client)
uro serve --token dev --cors-origin http://localhost:5173   # allow a browser SPA — see "Browser access" below
uro serve --nats nats://localhost:4222    # push commits made by ANY process to clients live (D-67; run `uro outbox relay` too)
uro world list | uro campaign list [--world W] | uro campaign show <campaign>   # what exists, who sits where
uro state <campaign> [--story] | uro state --world W [--branch B | --at REF] [--sections …]   # projections now, or at any past commit; --story = what the campaign's told story has shown (D-117)
uro chronicle <campaign> | uro chronicle --world W --branch B   # recent beats, oldest first
uro events <world> [--branch --type --entity --caused-by]      # the raw event log (operator view, D-45)
uro show <world> <commit|prefix|marker>   # one commit's events;  ids print in FULL (a ULID's first 10 chars are a timestamp)
uro branch diff <world> <a> <b> [--sections]   # + added / - removed / ~ changed, per projection
uro usage [--stage S] [--world W | --campaign C]   # LLM-call telemetry by stage;  uro ruleset list
uro calls [--stage extractor] [--campaign C]       # recent calls with what each structured one returned (D-66)
uro campaign time-skip <campaign> --days N   # advance the campaign's OWN branch + fire downtime agendas (fork: `branch fork --time-skip-days`)
uro campaign outcome <campaign> bundle.json  # record an external game's outcome (Chronicler, D-25/D-32) — same gate as the endpoint
uro extraction-policy show | set --no-places …   # which emergent categories play may create (D-49)
uro token list <campaign> | uro token revoke <campaign> --participant P   # against a running server
uro outbox status                         # committed beats waiting to be published (D-57)
uro outbox relay --nats nats://localhost:4222 [--once]   # publish them to NATS JetStream
uro memory reembed [--world W]            # re-embed memories as intent + narration once, after upgrading or an old import (D-75)
uro memory reembed --switched            # after binding another embedder: re-embed every memory with it, all or nothing (D-164)
```

`uro play` and `uro dry-run` are the two commands the whole roadmap's acceptance tests run through.

**Browser access (CORS).** A browser SPA (a web console) is a *different origin* from the
server, so without a CORS header the browser blocks every cross-origin call — the request never
reaches the app (a `curl` from the shell still works, which is the tell). The server sends **no CORS
header by default** (CLI/embedded use needs none, and a permissive default would be an unsafe
surprise); a deployment opts in with `uro serve --cors-origin <origin>` (repeatable — list each
allowed origin; `*` allows any origin for pure dev and then drops credentials per the CORS spec).
For a local dev server on Vite's default port that's `--cors-origin http://localhost:5173`. A production deployment can
instead (or additionally) terminate CORS at a reverse proxy, or route the browser through a
backend-for-frontend so calls are same-origin.
