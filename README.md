# SpriteOps 🧦

A persistent build-in-public & repo watcher agent for Fly.io Hack-mas 2026.
It sleeps on a Sprite, wakes on webhook/schedule/HTTP, pulls repo issue/PR
context through a Sprites connector, diffs it against its last snapshot on
the persistent disk, runs isolated reproduction scripts, drafts patches
(never auto-applies), and prepares a clean digest + draft thread. Then it
goes back to sleep. Idle cost: zero.

**Credentials never sit inside the VM.** The GitHub connector credential is
held by Fly and injected by the gateway; the Sprite only sees API responses.

## Two views, one engine
- **Executive view** — clean, monospace, inspect the engineering.
- **🧦 Ugly Sweater Mode** — one click: GeoCities/Win98 holiday chaos,
  marquee, synth chime, receipt-printer log. Same state, same outputs.
  The tackiness is a skin, not a crutch.

## Run locally
```sh
python3 -m spriteops.server          # http://localhost:8080
python3 -m unittest discover tests   # tests
```
No dependencies. Python 3.10+ stdlib only.

## Connector wiring (real GitHub path)
| Env | Meaning |
|---|---|
| `GITHUB_CONNECTOR_URL` | Sprites connector gateway base URL (preferred on a Sprite) |
| `GITHUB_TOKEN` | Local-dev fallback, direct `api.github.com`, env only |
| *(neither)* | Clearly-labelled **DEMO DATA** mode, UI pill says so |
| `SPRITEOPS_DATA` | Persistent data dir (default `./data`) |
| `PORT` | HTTP port (default 8080) |

Secrets are never written to disk, logs, or artifacts; the reproduction
sandbox runs with a scrubbed environment and a hard timeout.

### Box archive (partner connector)
Digests, submission/patch drafts and repo reports auto-archive to the
**SpriteOps Archive** folder in Box through the Fly Sprites Box connector
gateway (`spriteops/boxstore.py`): the gateway is discovered at runtime
(`sprite.internal/v1/gateway/list?provider=box`), requests carry **no
Authorization header** — Fly holds the Box OAuth token and attaches it
outside the Sprite, so no Box credential ever exists on disk. The
Artifacts page shows live Box proof (connected account, folder, file
count, last archived report); owner-only buttons archive the latest
artifact or run an upload → list → download roundtrip with SHA-256
verification. Verified live 2026-12-31: roundtrip listed and
download-matched, latest digest archived. File names stay owner-only;
anonymous visitors see connection proof only. The connector catalog
lists only real connectable connectors: Box and GitHub first, then
the rest in gateway order (not alphabetical), each with its logo
before the name and status as text (no dot indicator), split by
clear Connected / Available divider labels. Brain, Voice, WorkOS,
Fly and Sandbox cannot be connected manually, so they have no
catalog rows; they sit in the Integrations subsection under the
catalog, marked Built-in. On mobile the catalog shows six rows,
with the rest following by scrolling inside the list; an
always-visible scrollbar (custom track and draggable thumb, since
mobile browsers hide native overlay bars) shows the list goes
deeper.

## WorkOS AuthKit sign-in
App account sign-in via [WorkOS AuthKit](https://workos.com/docs/authkit)
(email, social, SSO), alongside per-user GitHub connect (which loads repos).
Setup: create a WorkOS project, enable AuthKit, register the redirect URI
`https://spriteops-cal6v.sprites.app/auth/workos/callback` in the WorkOS
Dashboard (Redirects), then set on the Sprite:

| Env | Meaning |
|---|---|
| `WORKOS_CLIENT_ID` | WorkOS client ID (`client_...`) |
| `WORKOS_API_KEY` | WorkOS API key (`sk_...`), server-side only |
| `SPRITEOPS_SECRET` | Encrypts stored WorkOS refresh tokens |
| `WORKOS_REDIRECT_URI` | Optional callback override |

Routes: `GET /auth/workos` (hosted AuthKit sign-in, `?screen_hint=sign-up`
for sign-up), `GET /auth/workos/callback`, `POST /api/workos/logout`.
Sessions are HttpOnly cookies (30-day cap), separate from the GitHub
session; `GET /api/me` reports `workos: {configured, user}`. Without the
env vars the sign-in button reports setup required — nothing is faked.

### Multi-user workspaces
WorkOS sign-in is the app account for mass users: each user gets a
personal workspace (own watchlist, members, approvals, audit log),
isolated from every other user and from the shared demo/owner state.
Invite teammates by email — they join automatically when they sign in
with WorkOS using that email. Roles gate actions: viewer (read +
request a repo watch), member (add/remove workspace repos), admin
(invite/remove members, set roles, decide approvals), owner (rename,
everything; cannot be removed or demoted). API: `GET /api/workspace`,
`POST /api/workspace {action: rename|invite|set_role|remove_member|
watch_add|watch_remove|approve|reject|forget_memory, ...}`; `GET /api/me` also
reports the caller's `workspace: {id, name, role}`. Build v17
(2027-01-02): invited workspaces are reachable via a persisted
workspace switcher (Connectors + Settings); the selected
`workspace_id` is sent with state/workspace/sandbox/connector/Ask
calls and honoured server-side only for members. Member runs and
digest artifacts are derived from that workspace's own snapshots so
totals, lists and Ask agree; member Box archive/test uses their own
Box token; Connector Flow and Run Repro show owner-only notes instead
of dead buttons; the hackathon follow-up renders in member Settings
and saves per selected workspace; Test Connector reports own-GitHub
success; disconnect deletes session + workspace-bound GitHub; member
sleep is an honest local Pause Here (shared Sprite stays up).

### Learning memory + drafts
She progressively gets smarter per workspace: preferences, corrections
(newer wins), draft style, decisions and failure lessons are stored on
the Sprite disk scoped to the WorkOS workspace (or GitHub login),
retrieved before answering, and listed under "What she remembers" on
Connectors with per-item Forget. Anonymous chats store nothing;
secrets are refused. Draft/write requests (e.g. "make a draft for the
SpriteOps submission", then "make it shorter") complete immediately
with the draft shown and saved (owner: Artifacts; member: workspace
memory) — never posted or submitted without approval, and never left
hanging on the free brain's rate limits.

### Repo reports (source-labelled, never bare “zero changes”)
Ask “what changed in the SpriteOps repo today?” and she reports each source
separately for the Africa/Lagos period: fresh GitHub commits/PRs/issues and
latest push, live Sprite app changes (change ledger, file mtimes, and Fly
checkpoints for the owner), and the watch scan — which measures issue/PR
snapshot diffs only, not commits or deploys. If GitHub has no commits but the
live app changed after the latest push, she says GitHub is unsynced and the
public repo sync is pending instead of claiming zero changes. Anonymous
visitors get public-repo facts only; members use their own GitHub; the owner
connector is never used for another user.

## Ephemeral subagent sandboxes

The Runs page Ephemeral Subagent Sandboxes section plans a coding task into up to 3 parallel subagents, each
assigned a repo, branch (`sbx/<slug>`) and slice of the task. Viewer/member
requests wait for workspace admin/owner approval; anonymous is read-only.
Approval re-checks every guardrail before anything spins up: max 3
concurrent, TTL 15/30/60 minutes with auto-stop/delete, per-run budget cap
($0.50/$1/$2) with hard-stop metering, Agent Plan caps and prepaid credit
with a $1 reserve. Spawn forks a **dedicated clean harness Sprite
checkpoint** with an ephemeral disk (or runs a harness Machine image) — the
parent SpriteOps Sprite is never forked, because a fork copies services and
config and could carry owner secrets. The harness runs inside the sandbox;
logs, results, diffs and artifacts stream back to the parent. Pause/resume,
stop/delete, retry and diff collection are real controls. Merge review saves
a review artifact; approving a merge never auto-merges or pushes.

Accounts: only scoped, short-lived OAuth/vault grant references are passed
to a sandbox — local subscription sessions, cookies and tokens are never
copied into sandbox disk, logs or UI, and secret-shaped env keys are
refused. An unconnected provider is an honest blocked/fallback state, not a
fake connection.

Inside each sandbox a **free-brain coding harness** (Pollinations →
LLM7, keyless, rate-limited) receives the task plus bounded,
secret-filtered repo context and returns a strict JSON patch. The
harness validates paths (no traversal/symlinks), file count/size caps
and secret-shaped names/values, applies the patch, runs allowlisted
compile/tests, and streams the real git diff and artifacts back for
merge review. Brain failure or rate-limit is an honest blocked state —
no fake patch; deterministic verify-only mode is labelled as such.
Public or user-authorized accessible repos only; no push/PR.

Verified live 2026-12-29: clean harness Sprite + checkpoint configured,
$0.50 approved budget, 1-sandbox/15-min plan forked the harness, cloned
the repo, streamed logs and a real diff back, merge review saved, sandbox
deleted; Fly month usage stayed $0.49 estimated (spend limit $1). Sandbox
cards appear only after a plan is set, exactly the selected count.
Deleted/completed/rejected runs auto-collapse into Sandbox history
(count + expandable diffs/artifacts/audit, admin/owner Clear history)
so finished cards never litter the main section. The
Acting as Anonymous/Member/Owner pill is a sliding role preview — it
restricts the UI per role but never escalates real permissions; the API
enforces the signed-in role. Count, TTL, budget
cap, approval requirement and account connection are per-workspace
preferences, changeable and saved in the app (Runs > Sandboxes, admin/
owner); new plans prefill from them. The harness template is platform-
preconfigured by the operator — users never configure checkpoints or
env.

## API
Route lock-down: anonymous visitors are read-only (demo state + chat
ask; ask cannot mutate global state or use the owner's connector).
Signed-in members act inside their own workspace, plan builds and use
TTS. Global watchlist/flows/hackathon edits, dispatch decisions, repro,
build execution, sleep and Fly controls are owner-GitHub only.
- `GET /` UI · `GET /api/state` · `GET /health`
- `POST /api/watch {repo}` — one wake cycle (owner)
- `POST /api/webhook` — GitHub webhook wake; requires the
  operator-configured webhook secret (GitHub `X-Hub-Signature-256`).
  Fails closed (503) until configured.
- `POST /api/tick` — schedule wake, watch whole watchlist (owner)
- `POST /api/watchlist {repo}` · `POST /api/repro {name,script}` (owner)
- `POST /api/patch {title,before,after}` — draft only, human review (owner)
- `GET /api/box` — Box connector proof (file names owner-only) ·
  `POST /api/box {action: archive|test}` — archive latest / roundtrip (owner)

## Persistence
SQLite + artifact files under `data/`: snapshots (diff history), runs,
digests, thread drafts, repro outputs, patch drafts. Survives sleep/restart
on the Sprite disk; checkpoint before risky changes, fork to experiment.

## Limits, plainly
Patch drafts are drafts. Repro scripts are Python-only, timeout-boxed.
Demo-data mode is a demo, labelled everywhere it appears.

## Data truth

Every metric is live from the signed-in user's/workspace's activity or a
connected source, source-labelled (GitHub vs live Sprite vs watch-scan
snapshot vs sandbox metered spend vs model/builder spend vs Fly month
usage). Sub-cent sandbox metering shows 4 decimals (e.g. $0.0003), never
a rounded $0.00. Fly month billing is unavailable in-Sprite and shown as
unavailable, not zero. Anonymous sees public SpriteOps only; members see
their workspace only; owner sees global.

## Per-user connector connections (real, not generic)
- **API-key connectors (49 of the catalog):** a signed-in user clicks
  Connect, pastes their OWN key; SpriteOps validates it live against the
  provider's real identity/account endpoint (`spriteops/connectors_real.py`)
  and only then stores it encrypted under that user's workspace scope.
  Invalid keys are rejected and never stored. Disconnect removes only
  their own connection.
- **OAuth connectors:** GitHub and Box flows exist; GitLab and Slack flows
  exist too. Each needs an OAuth app registered by the platform owner with
  redirect URI `https://spriteops-cal6v.sprites.app/auth/<provider>/callback`
  and env `<PROVIDER>_OAUTH_CLIENT_ID` / `<PROVIDER>_OAUTH_CLIENT_SECRET`
  on the Sprite (Box: `BOX_OAUTH_CLIENT_ID/SECRET`, app created at
  developer.box.com under the owner's Box account, OAuth 2.0 with
  read/write scopes). Until set, status honestly reads setup required.
  Per-user Box tokens auto-refresh with the stored refresh token.
- Providers with no validation endpoint wired refuse unverified connect
  rather than faking a connected state.
