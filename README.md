# SpriteOps

A persistent build-in-public and repo-watcher agent that lives on a
[Fly.io Sprite](https://fly.io) for Hack-mas 2026.

**Live:** https://spriteops-cal6v.sprites.app (sleeps when idle, wakes on visit)

SpriteOps sleeps until a webhook, schedule, voice command, or page visit
wakes it. On each wake it pulls issue and PR context for the repos on its
watchlist, diffs that against snapshots on its persistent disk, runs isolated
reproduction scripts, drafts patches for human review (never auto-applies),
and prepares a digest plus a draft build-in-public thread. Then it goes back
to sleep. Idle cost: zero.

Everything shown in the UI is real data from the connected accounts. There
are no mock metrics: if a connector is not connected, the UI says so.

## What it does

- **Repo watcher** — watchlist of GitHub repos; every wake diffs issues/PRs
  (new / changed / closed / gone) against the last snapshot in SQLite on the
  persistent disk, so it remembers what changed while it slept.
- **Per-user GitHub** — each visitor connects their own GitHub account via
  OAuth and sees only their own repos. Sessions are per-user; disconnecting
  deletes the stored token. The owner's Sprites connector credential is held
  by Fly's gateway and never enters the Sprite.
- **Connector catalog** — 136 Sprites connector providers are listed with
  real connection status. Connected connectors can be asked for account
  status reports (identity, resources, recent activity, rate limits) from
  real gateway probes; unconnected ones report honestly as unavailable.
- **Connector flow** — GitHub change / webhook / manual run → wake → scan →
  repro → patch or change draft → digest dispatch to Slack, Discord, email,
  Linear, Jira, Drive, Notion, or Box. Every external send waits in
  Approvals until a human approves it; blocked dispatches are recorded,
  never fake-sent.
- **Hackathon sweep** — ask it to look through your GitHub repos and it
  checks names, descriptions, topics, homepages, and READMEs, ranks the
  hackathon-linked ones with evidence, adds the strong matches to the
  watchlist, and verifies the result.
- **Voice** — talk to the mascot hands-free: wake phrase, status reports,
  scan/watch/sleep commands, compound and multi-step instructions, barge-in
  (talk over her and she stops and listens). Her on-screen state follows
  what she is actually doing: sleeping, waking, listening, working, done.
  A maximized chat view keeps the conversation thread with live agent logs
  beside it on large displays.
  Her speaking voice is Jenny (younger, soft) by default, with a
  preview-and-pick voice list in Settings.
- **Fly/System controls** — owner-only Settings panel for the Sprite itself:
  power and keep-awake, usage, Fly logs, checkpoints/restore/fork, scheduled
  automations, services, network policy, connector and token management.
  Destructive actions require typed confirmation, and responses are redacted
  before they reach the browser.
- **LLM brain** — general questions go to a real model with tools (GitHub,
  connectors, state, scan/watch, builds), not canned replies. Provider chain:
  Fly/OpenRouter connector or OpenRouter/Groq/Gemini free keys or local Ollama,
  then keyless-free Pollinations/LLM7 fallback (rate-limited, no signup;
  questions/tool results go to that endpoint, disable with
  `SPRITEOPS_KEYLESS_BRAIN=0`). `SPRITEOPS_LLM_SPEND_CAP_USD` defaults to 0:
  free models only, paid blocked.
- **Autonomous builds, prepaid caps** — "build me a site" plans, estimates,
  checks Agent-Plan caps (3 Machines, 3 Sprites, 5GB) and build budget,
  scaffolds/tests/deploys on the Sprite disk (`/builds/<name>/`), logs an
  agent activity feed, and auto-stops at TTL. Payment is never executed by
  the agent: blocked plans create an MPP approval request for the owner to
  approve in Link.
- **Sweater Mode** — one toggle flips the whole interface into a knit
  fair-isle ugly-sweater skin. Same engine, same real data underneath.

## Run locally

```sh
python3 -m spriteops.server          # http://localhost:8080
python3 -m unittest discover tests   # test suite
```

Python 3.10+ standard library only for the core. Optional: `edge-tts`
(`pip install edge-tts`) enables the server-side neural voice; without it
the browser's built-in speech synthesis is used.

## Configuration

All configuration is via environment variables; no secrets in code or on
disk beyond the encrypted per-user token store.

| Env | Meaning |
|---|---|
| `PORT` | HTTP port (default 8080) |
| `SPRITEOPS_DATA` | Persistent data dir (default `./data`) |
| `SPRITEOPS_SECRET` | Encrypts stored per-user GitHub tokens |
| `SPRITEOPS_OWNER_LOGIN` | GitHub login allowed into Fly/System controls |
| `SPRITEOPS_PUBLIC_URL` | Public base URL (OAuth redirect) |
| `GITHUB_OAUTH_CLIENT_ID` / `GITHUB_OAUTH_CLIENT_SECRET` | Per-user GitHub OAuth app |
| `GITHUB_CONNECTOR_URL` | Sprites connector gateway base URL (owner path) |
| `GITHUB_TOKEN` | Local-dev fallback, direct `api.github.com`, env only |
| `FLY_SPRITES_TOKEN` / `FLY_ORG` / `FLY_SPRITE_NAME` | Owner-only Fly/System controls |
| `SPRITEOPS_TTS_VOICE` / `_RATE` / `_PITCH` | Voice selection |
| `SPRITEOPS_LLM_SPEND_CAP_USD` | LLM spend cap (default 0 = free models only) |
| `OPENROUTER_API_KEY` / `GROQ_API_KEY` / `GEMINI_API_KEY` / `OLLAMA_HOST` | Brain providers (free tiers / local) |
| `SPRITEOPS_KEYLESS_BRAIN` | `0` disables keyless-free Pollinations/LLM7 fallback |
| `SPRITEOPS_BUILD_BUDGET_USD` / `SPRITEOPS_BUILD_TTL_HOURS` | Build budget cap / auto-stop TTL |

## API

- `GET /` UI · `GET /health` · `GET /api/state` · `GET /api/me`
- `POST /api/watch {repo}` — one wake cycle
- `POST /api/webhook` — GitHub webhook wake (repo from payload)
- `POST /api/tick` — schedule wake, watch the whole watchlist
- `POST /api/watchlist {repo}` · `POST /api/repro {name,script}`
- `POST /api/patch {title,before,after}` — draft only, human review
- `POST /api/ask {text}` — natural-language command/question
- `POST /api/flow/run` · `POST /api/dispatch/decide` — connector flow + approvals
- `GET /api/connectors` · `GET /api/repos` (per-user session)
- `GET /api/fly` · `POST /api/fly/action` — owner-only Fly/System controls
- `GET /auth/github` · `GET /auth/github/callback` — per-user OAuth
- `GET /api/brain` · `GET /api/activity` — brain status, agent activity feed
- `POST /api/build/plan` · `POST /api/build/execute` · `GET /builds/<name>/`

## Persistence

SQLite plus artifact files under `data/`: snapshots (diff history), runs,
digests, thread drafts, repro outputs, patch drafts, and a persistent event
log. State survives sleep/restart on the Sprite disk; checkpoint before
risky changes, fork to experiment.

## Safety model

- Connector credentials for the owner path are held by Fly and injected by
  the gateway; the Sprite only sees API responses.
- Per-user GitHub tokens are encrypted at rest with `SPRITEOPS_SECRET`,
  never sent to the browser, and deleted on disconnect.
- Reproduction scripts run in a sandbox with a scrubbed environment and a
  hard timeout.
- Patch drafts are drafts. Nothing is auto-applied, and every external
  send requires explicit approval.
- Fly/System responses are redacted (env values, token-shaped strings)
  before reaching the browser; minted tokens are shown once, never stored.

## Limits, plainly

Patch drafts need human review. Repro scripts are Python-only and
timeout-boxed. Per-user OAuth is implemented for GitHub; other connectors
use the Sprites gateway catalog and setup links. Server voice replies are
synthesized by Microsoft Edge's speech service when `edge-tts` is present.

## License

MIT
