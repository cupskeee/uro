<p align="center">
  <img src="docs/images/four-timelines.webp" alt="One harbour town in four timelines: lamplit at dusk, burning under a falling star, frozen in ice, and rebuilt as a city of light. One gold line branches to separate them, beside the Uro mark, a snake eating its tail around an infinity sign." width="100%">
</p>

<h1 align="center">The world engine for AI-narrated RPGs</h1>

<p align="center">
  The model tells the story. Uro keeps the world: what is true, who believes it, what the dice said.<br>
  And you can fork all of it, like a git branch.
</p>

<p align="center">
  <a href="https://pypi.org/project/uro-cli/"><img src="https://img.shields.io/pypi/v/uro-cli?label=pypi&color=d9822b" alt="PyPI"></a>
  <a href="https://github.com/cupskeee/uro/actions/workflows/ci.yml"><img src="https://github.com/cupskeee/uro/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <img src="https://img.shields.io/badge/python-3.12+-2f6f73" alt="Python 3.12 or later">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-2f6f73" alt="MIT license"></a>
</p>

<p align="center">
  <a href="#try-it"><b>Try it</b></a> ·
  <a href="#build-on-it"><b>Build on it</b></a> ·
  <a href="docs/README.md"><b>Docs</b></a> ·
  <a href="CHANGELOG.md"><b>Changelog</b></a>
</p>

A chat model alone makes a poor game master. It forgets, it contradicts itself, and a player can talk it into anything. Uro puts an engine under it:

- **The world is saved.** People, places, factions and plots are kept in a database and come back when the story needs them.
- **The dice are real.** Rules decide hits, wounds and deaths. If the prose claims more, it isn't recorded as fact.
- **Any moment can fork.** Branch the world, and both timelines carry on.

## Try it

You need Python 3.12 or later, Docker and git. No API key.

```sh
pip install uro-cli

docker run -d --name uro-pg -p 5433:5432 \
  -e POSTGRES_DB=uro -e POSTGRES_USER=uro -e POSTGRES_PASSWORD=uro \
  pgvector/pgvector:pg17
uro db migrate

git clone https://github.com/cupskeee/uro && cd uro
python examples/games/hollowloop/game.py --demo
```

That plays a short scripted story about a village that dies every night. You wake each morning remembering, until you break the loop. Every loop is a real branch of the world:

```
branch                      ending
main                        in progress
   loop-0001                fell
      whatif-loop-0001-seg4 in progress
   loop-0002                WARDED — the loop broke
```

Run it without `--demo` to play it yourself.

## Fork a world

<p align="center">
  <img src="docs/images/forked-story.webp" alt="A story line that forks: The night the star fell, and the city still stands. The night the star fell, and the city is a crater." width="100%">
</p>

Import a world, mark a moment, and fork it a year ahead:

```sh
uro world create worlds/ashfall
uro branch mark Ashfall start
uro branch fork Ashfall --at start --name a-year-on --time-skip-days 365
uro branch diff Ashfall main a-year-on
```

The diff shows what a year did. Old Weck says raiders burned a wagon, and the story has travelled down the road, less certain each time it's told:

| Who | Heard it from | How sure |
|---|---|---|
| Old Weck, a dock fisher | saw it | 0.90 |
| Hesk, a carter | Weck | 0.50 |
| Brannoc, a tavern regular | Hesk | 0.27 |

On `main`, nobody has heard a thing. No model was called: the world's own rules did it.

## Play it

```sh
uro campaign new Ashfall --pc Maren            # prints a campaign id
uro play <campaign-id> --provider anthropic    # needs ANTHROPIC_API_KEY
```

Use `--provider openai` with `OPENAI_API_KEY`, or `--provider local` for Ollama. Without a provider you get a stand-in that answers every turn with one canned line: good for testing, not for stories.

## Build on it

**A game or app, over HTTP and WebSocket.** Run `uro serve` and open <http://127.0.0.1:8000/docs>. [Building a client](docs/22-building-a-client.md) takes you from there to a playable screen.

**A Python program.** Install `"uro-core[postgres,llm]"` and call the engine yourself. [`hello_uro.py`](examples/hello_uro/hello_uro.py) is a complete example that needs no API key.

**A game with its own combat.** Keep your game loop and report what happened: who fought, who died, who saw it. Uro remembers, and the tale spreads as rumor. No model needed. [Ironwake](examples/games/ironwake) is a whole season played this way.

## What's in the box

- **Four rulesets:** a d20 game, a 2d6 game, a dice pool, and one you define entirely in settings. [Or write your own](docs/06-rulesets.md).
- **Five worlds** to play or take apart, and [a format for making more](docs/09-world-definition.md).
- **Truth and belief, kept apart.** Characters can be wrong, and rumors weaken as they travel.
- **Worlds that move on their own.** A world's rules say what happens as days pass, as data, not code.
- **Your own model.** Anthropic, OpenAI-compatible or local, with a different one for each job if you like.

## Status

**Alpha.** The engine is covered by more than 1,100 tests that need no model. The parts a model drives are checked in live runs, not in CI, and few people have played long stories on it yet. Minor versions can break things, and the [changelog](CHANGELOG.md) says how. Postgres with pgvector is required.

Found a problem, or built something? [Open an issue](https://github.com/cupskeee/uro/issues). To work on Uro itself, start with [CONTRIBUTING.md](CONTRIBUTING.md).

[MIT](LICENSE) © 2026 cupskeee. Built by [Yusuf Ramadhan](https://yusuframadhan.com).
