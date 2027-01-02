# King of the Hill (KOTH) Mode

A competitive lab mode where multiple student teams attack a single shared
deployment of vulnerable boxes. Teams earn points for claiming boxes, keeping
captured services up, and submitting flags. The website renders a live
scoreboard, network map, and event log via Server-Sent Events.

**Audience:** course instructors (admins) and students competing in a KOTH event.

**Status:** single-active-game, admin-controlled deployment, web scoreboard,
in-process scoring loop. Proxmox only: a `koth_mode` group on a cloud backend is refused at deploy.

---

## Concepts

| Concept | Meaning |
|---|---|
| **KOTH game** | A scheduled instance of a KOTH lab. Only **one** game can be active at a time. Lifecycle: `draft → deploying → active → ended`. |
| **Deployment group** | A `templates.yaml` group with `koth_mode: true`. The admin picks one when creating a game; the bundle's templates become the targets. |
| **Team** | An existing `StudentGroup` selected to play. Each team gets a color and a per-team **submission token**. |
| **Box** | One VM in the KOTH deployment, mirrored to a `KothBox` row. Has a name, IPs, services to probe, and an owner team. |
| **Claim** | A team takes ownership of a box by proving it controls the box with its submission token. Two transports, selected per game by `claim_mode` (`beacon`, `file` or `both`; new games take `KOTH_DEFAULT_CLAIM_MODE`, default `both`): a **beacon** (a TCP listener on the box serves the token; the scorer reads it with one extra local connect per box per tick, in the same bounded fan-out as the service probes, and **zero Proxmox API calls**) or a **claim file** (`/koth/claim` by default for every template (a Windows template sets `koth_claim_file`, for example `C:\koth\claim`), read through the QEMU guest agent — **one Proxmox API call per box per tick**). Both are server-pulled, never client-pushed. |
| **Flag** | An admin-defined value worth one-time bonus points. Teams submit flags from the player website; each flag can be accepted once per team. |
| **Scan tick** | A scheduler job (default every 12s) that captures claims, TCP-probes each box's `koth_services`, recomputes scores, and broadcasts one `scan` event carrying the complete state. Claim reads and port probes run concurrently (32 in flight), so tick cost does not scale linearly with box count. |
| **Score** | Accumulates per team on `KothTeam.score`: `box_ownership_score` per claimed box + `port_open_score` per open service, multiplied by an exponential growth factor (`1 + iteration/exp_val`). Accepted-flag bonuses are summed separately at read time so the tick and a flag submission can never clobber each other. `KothScoreSnapshot` is history only, written every `KOTH_SNAPSHOT_INTERVAL_SEC`. |

---

## Admin guide

### 1. Mark a deployment group as `koth_mode: true`

In `templates.yaml`, set `koth_mode: true` on the deployment group you want to
use as a KOTH arena. Optionally add `koth_services` to each template so the
scanner has services to probe (no `koth_services` = the team only earns the
ownership score, no service-uptime bonus).

```yaml
- display_name: "Example KOTH"
  description: "King of the Hill arena."
  enabled: true
  koth_mode: true
  uptime_minutes: 240
  extend_time_minutes: 60
  load_balancing: { enabled: true, cpu_threshold: 80, memory_threshold: 85 }
  templates:
    - name: "koth-mailserver"
      type: "qemu"
      entry_point: true
      memory: 2048
      cores: 2
      koth_services:
        - { name: "SSH",  port: 22 }
        - { name: "SMTP", port: 25 }
        - { name: "HTTP", port: 80 }
      template_locations:
        node1: 9501
        node2: 9601
```

Any deployment group can be configured as `koth_mode: true`; define its
services and template locations in the operator-owned `templates.yaml`.

`koth_mode: true` deployment groups are **hidden from the student `/templates`
list** so students cannot self-deploy them. Admins still see them everywhere.

### 2. Apply the schema migrations (one-time, before first use)

```bash
python scripts/migrate_add_koth.py
python scripts/migrate_koth_deploying_status.py
python scripts/migrate_koth_singleton_index.py
python scripts/migrate_koth_duration.py
python scripts/migrate_koth_claim_files.py
python scripts/migrate_koth_claim_mode.py
python scripts/migrate_koth_flag_submission_index.py
```

All idempotent — safe to re-run in order:

1. `migrate_add_koth.py` — creates the 7 `koth_*` tables and adds `vm_records.koth_game_id`.
2. `migrate_koth_deploying_status.py` — relaxes the `koth_games.status` CHECK constraint to allow `'deploying'`.
3. `migrate_koth_singleton_index.py` — repairs the single-active-game UNIQUE so ended games don't block new drafts (MySQL doesn't support partial indexes; we use an app-managed `active_singleton` sentinel column instead).
4. `migrate_koth_duration.py` — adds `duration_minutes` and `ends_at` columns to `koth_games` for time-boxed games.
5. `migrate_koth_claim_files.py` — adds `koth_boxes.claim_file_path` for the file claim transport. Backfills existing rows with `/koth/claim`.
6. `migrate_koth_claim_mode.py` — adds `koth_games.claim_mode` / `claim_port` (the beacon transport), `koth_teams.score` (the live scoreboard value, backfilled from the latest snapshot so an in-flight game keeps its scores), and the per-team history index.
7. `migrate_koth_flag_submission_index.py` — repairs the one-accepted-flag-per-team UNIQUE on a `koth_flag_submissions` table that `db.create_all()` built as plain `UNIQUE(flag_id, team_id)` (MySQL ignores the SQLite-only partial index): adds the generated `accepted_singleton` column and keys the index on it, so wrong guesses no longer collide. Run it between games: it copies the table, so flag submissions wait for the copy (under a second for a game's worth of rows), and it refuses while a game is active unless given `--during-game`. `--check` reports without changing anything. Timings: `docs/PRODUCTION_DEPLOYMENT.md`.

A KOTH deploy also reads the `protected_vlans` table, which `scripts/migrate_add_protected_vlans.py` creates (see "Network reachability"); run it too.

### 3. Create a game

Open `/admin/koth` (**Manage game** on the King of the Hill page) and fill in the
**New game** form. It is there as long as there is no game:

| Field | Notes |
|---|---|
| **Name** | Free-form label (e.g., "Final Showdown"). |
| **Lab** | One of the `koth_mode: true` deployment groups in `templates.yaml`. |
| **External VLAN** | The entry VLAN. Integer 2–4094, different from the internal VLAN. Validated against all User/StudentGroup/active-KothGame VLANs, and refused while it is a protected VLAN (see "Network reachability"). |
| **Internal VLAN** | Same range and validation. To deploy, it must be recorded as protected. |
| **Minutes** | Optional duration, blank = unlimited. Editable later (`duration_minutes`, `extend_minutes`), until about 15 minutes after the game's end time. |
| **Teams** | Check boxes over your existing `StudentGroup`s. Each gets an auto-assigned color from the palette (24 names, which is also the cap on teams per game). |

**Create draft** creates a **draft** game. The **Teams** panel shows or copies
each team's submission token at any time; students find their own on `/koth`
once the game runs.

Only one game at a time can be `active`. Attempting to create a second active
game returns a 409 from the API.

### 4. Deploy

Click **Deploy** in the panel of the game. The system will:

1. Refuse the deploy with HTTP 409 unless the game's internal VLAN is recorded as protected, its entry VLAN is not, and the jumpbox protection has current verification (see "Network reachability"). Then set `KothGame.status='deploying'` and commit immediately, so the admin
   page (and any other open tab) says **deploying**. It asks every 3 seconds
   and only says **running** once the portal does.
2. Call `deploy_bundle()` in `app/routes/vm_creation.py` — the same
   parallel-clone orchestration the regular `/create` endpoint uses. This
   gives KOTH per-template load-balanced node selection (templates with
   `template_locations: {node1, node2}` are distributed across both nodes),
   per-node ZFS clone semaphores, and partial-failure cleanup for free.
3. VM names follow the pattern `koth-<game_id>-<template_name>`.
4. Populate `KothBox` rows with the cloned VM IDs, IPs, and service
   definitions (post-processed from `deploy_bundle`'s returned
   `VMRecord` list via `_materialize_koth_boxes`).
5. Set the game `status='active'`, `is_active=True`, and start the
   APScheduler-backed scoring loop.

If a clone or scorer startup fails, the portal attempts to clean up the
partial deployment, returns the game to `draft`, and shows the error.
Run the portal with one worker, as required by the deployment configuration.

Arena machines follow the game while a deploy is running and while the
game is active, including unlimited games. The timer ends a timed game
and removes its machines; the portal restarts a missing scorer. Regular
VM expiry is the fallback for ended games, abandoned deployments, and
games still marked active 15 minutes after their deadline. Failed-deploy
leftovers are eligible for cleanup even while the game is active.

### 5. Add flags (optional)

The **Flags** panel is there from the draft on. Add per-game flags:

- **Name** — admin-readable label (e.g., "Root flag on DC").
- **Value** — the exact string students must submit. Stored plaintext so you
  can edit/inspect after creation.
- **Points** — float; awarded once per team per flag.
- **Host** — the host the flag belongs to, or any. The hosts can be chosen after the first deploy.

Values are hidden until you press **show**, and so are the tokens of the teams, because the page may be on a projector.

A team can score each flag once. Flags may contain non-ASCII characters.
The API retains `submission_count_limit` for compatibility: omit it or
send `1` on new flags. An existing flag with an older value can still be
edited without changing that value, but its bonus is still awarded only
once per team.

### 6. Live controls

The panel of a running game has three switches, which take effect at once:

- **Pause all other launches until the game ends** — non-admin `/create` calls return 409 ("Deployments paused: KOTH game in progress."). Admins still bypass.
- **Show the scoreboard to players** — when off, players see only their own team's score, without a rank. Spectators see no scores, and players and spectators do not receive other teams' flag events. Admins retain the full feed.
- **Show the hosts to players** — when on, every signed-in viewer sees the name of each host, the ending of its address, who holds it and which hosts lead to the next network. When off, players see only boxes currently owned by their own team and their team's claim events. Spectators see neither. Direct VM access follows the same restriction. Flag events also stay team-private when the map is hidden. Admins retain the full feed.

The **Scoring** panel has how often the hosts are checked (1–3600 s), what teams claim a host with (`claim_mode`: `both`, `beacon`, `file`) and the port of the listener (`claim_port`, 1024–65535, default 31337); the API also takes the cooldown, scores and exponent. Each is a `PATCH /koth/api/games/<id>` field (the API also takes `duration_minutes` and `extend_minutes`); the scorer reads the claim mode from the game on every tick, so a change applies on the next one.

And action buttons:

- **add minutes** — extends the game; a game without a limit gets one.
- **Redeploy** — clones replacements only after Proxmox confirms the old machines are gone. If any remain, inventory cannot be read, or an earlier failed deploy of the game is still being cleaned up, no replacements are cloned. The portal lists the blockers and returns the game to `active` so you can retry after resolving them. **Scores, claim history, and team assignments persist.** Box ownership clears.
- **Refresh addresses** — re-queries the guest agent for each box's addresses (`refresh-ips`); use it when boxes have no IP yet, since there is nothing to probe or beacon against without one.
- **End game** — destroys all KOTH VMs in Proxmox (idempotent — calling it again on an already-ended game still cleans up any stragglers), sets `status='ended'`, freezes the scoreboard, and stops the scheduler. It publishes `game_ended` before it destroys the VMs, so open scoreboards close their stream at once.
- **Force reset** — shown while a game is `deploying`: destroys what the deploy has left and puts the game back to `draft` (`force-reset`). It is for a deploy or redeploy that was cut off, for example by a restart of the portal; the page then says **deploy cut off**. Teams, tokens, flags and scores stay, players see that the game has ended, and it no longer pauses other launches. While a deploy is still working, the portal refuses with HTTP 409 "This game is still being deployed." If it cannot confirm that every machine is gone, or a launch may still leave one, the game stays as it is, and the answer names what is left; solve that and reset it again.

While a redeploy runs, no page shows a host, who held it or an address: all of that is over as soon as it starts.

`POST /koth/api/games/<id>/cleanup-vms` (API only) destroys any VM of the game that is still alive without ending it, to recover from a partial deploy.

### 7. Token rotation

If a team's submission token leaks, click **new token** in the **Teams** panel.
The old token is no longer matched by the claim poller — any box still
holding the old token in its claim file becomes a no-op until rewritten
with the new token.

### 8. Manual claim override (rare)

There's an API endpoint `POST /koth/api/games/<id>/boxes/<id>/manual-claim`
that lets an admin force a box's ownership. Used when a team can prove they
owned a box but the scorer could not read their token (for example a box whose guest agent was down in `file` mode). Logged as an event with
`meta.manual = true`.

---

## Student guide

### 1. Open the game

Open **koth** in the navigation. You'll see:

- **The map** — the networks from the outside to the inside: internet, external, internal. Each host stands in its outermost network with the ending of its address and the team that holds it; "leads to internal" marks a host that is on the next network too. An address the instructor keeps secret (`mask_ip: true`) says "address hidden". Hosts whose networks the portal does not know stand apart.
- **Your team** — the form to submit a flag, your token, and how to claim a host: choose a way (a listener or a file, on Linux or Windows; a host with a claim file of its own has its own choice), and copy its command. The copy button puts your token into it, and the browser remembers the way.
- **Events** — claims and flags since you opened the page.
- **Score** — the teams in order, yours marked with "you".

The page updates by itself over a Server-Sent Events stream and says **live** while it is connected. If the stream fails or sends nothing for 45 seconds, it says **reconnecting**, with the time it was last seen, and asks every 20 seconds. What is on the page stays meanwhile. A flag that is submitted while the device is offline is not sent and stays in the field.

### 2. Claim a box (after rooting it)

Box ownership is **server-pulled, not client-pushed.** On every scoring tick
(default 12 s, admin-configurable) the KOTH server asks each box who owns it,
and assigns ownership to whichever team's submission token comes back.

Which question it asks depends on the game's `claim_mode`:

#### `beacon` — serve your token on a TCP port (recommended)

Run a listener on the game's `claim_port` (default 31337) that writes your
token to anything that connects:

```bash
# Linux box
while :; do echo 'YOUR-TEAM-TOKEN' | nc -lN -p 31337; done &
```

```powershell
# Windows box
powershell -c "$l=[Net.Sockets.TcpListener]31337;$l.Start();while($true){$c=$l.AcceptTcpClient();$w=New-Object IO.StreamWriter($c.GetStream());$w.WriteLine('YOUR-TEAM-TOKEN');$w.Flush();$c.Close()}"
```

**You have to keep the listener alive.** If it dies — reboot, someone kills
your process, you lose your foothold — the next tick sees nothing and the box
is up for grabs. That is the point: holding the hill means holding it.

The server reads the first line, up to 256 bytes, with a 1.5 s budget for the
whole exchange. That is one extra TCP connect per box per tick — cheap and
local, and crucially not a Proxmox API call.

#### `file` — write your token to the claim file

```bash
# Linux box
echo 'YOUR-TEAM-TOKEN' > /koth/claim

# Windows box (the template must set koth_claim_file to this path)
echo YOUR-TEAM-TOKEN > C:\koth\claim
```

Hosts can have different files (`koth_claim_file:` per template in
`templates.yaml`). The page shows the right command for every host that you can
see, and the usual files for the others. This survives
losing your shell — the file stays until someone overwrites it — but it needs
a working QEMU guest agent, and it costs the server one Proxmox API call per
box per tick.

#### `both`

Both work. **The beacon wins a conflict**, because a live listener is stronger
evidence that you still hold the box than a file somebody wrote once. Use this
when some boxes are Windows (file) and some are Linux (beacon), or to give
teams a way back in when their listener dies.

---

Within one tick the map and the score reflect your claim. The 30-second per-box claim cooldown still applies (configurable per
game), so a script that rewrites the claim every tick can't ping-pong ownership.

What happens with what the server reads:
- nothing there / empty / whitespace → no-op
- token doesn't match any team in this game → debug log, no-op
- token is the current owner's → no-op
- token belongs to a different team and cooldown is clear → ownership flips, `KothClaimEvent(event_type='claim', meta={source: 'beacon'|'file_poll'})` recorded, SSE `claim` event published.

A box whose guest agent stops answering goes into exponential backoff (15 s
doubling to a 5-minute cap) instead of being retried — and timing out — on
every tick. **The beacon has no backoff.** A refused connect (nothing
listening) costs nothing, but a box that is powered off, rebooting, or
running a DROP-by-default firewall absorbs the SYN and burns the full 1.5 s
beacon budget, every tick, for as long as it stays that way. That is the
input class most likely to push a tick over its interval — watch
`tick.overruns` in `/koth/api/_diag`.

The legacy `POST /koth/claim` curl callback was removed: in
deployments where the boxes can't reach the KOTH host (NAT, asymmetric
routing, firewalled VLANs) the push-from-box model never worked. Both current
transports are pull-from-server.

### 3. Submit a flag

Flags are admin-defined strings that grant **one-time bonus points per team**. Submit them from the player website.

Paste the value into **submit a flag** in the **Your team** panel. The answer stands below the field:

- "Accepted: flag name, +N." — points credited.
- "This is not a flag of this game." — the value didn't match any flag in the active game.
- "Your team has already submitted this flag." — that flag's bonus is already burned.

The server endpoint is `POST /koth/api/flags/submit` (session-authenticated; team identity comes from your `StudentGroupMember` row, not from a token).

Admins can add flags on the **Manage game** page one at a time with **Add flag** or in bulk with **Upload YAML**. Both paths work in **draft** state too, so the flag set can be prepped before deploying. YAML format:

```yaml
- name: "Root flag — DC"
  value: "<UUID>"     # the string players submit
  points: 10
  box_name: "final-dc"   # optional; resolves to box_id by name lookup. Omit for global.
- name: "Web pivot flag"
  value: "<UUID>"
  points: 5
```

Atomic — any per-row validation failure (unknown `box_name`, missing required field) aborts the whole upload and inserts zero rows.

### 4. Service uptime scoring

Every scan tick (default 12s), the website TCP-probes each `koth_service` you
own. **Open services earn `port_open_score` per tick.** Closed services earn
zero. Keep services up to maximize your score; if you defend by killing a
service, you lose the bonus while still keeping ownership.

The exponential growth factor (`1 + iteration / exp_val`) means later ticks
are worth more — late-game claims are extra valuable.

---

## Configuration reference

Defaults live in `app/config.py`; per-game overrides are editable in the admin UI.

| Key | Default | Meaning |
|---|---|---|
| `KOTH_DEFAULT_SCAN_INTERVAL_SEC` | `12` | Seconds between scan ticks. |
| `KOTH_DEFAULT_CLAIM_COOLDOWN_SEC` | `30` | Per-box cooldown after a claim. |
| `KOTH_DEFAULT_CLAIM_MODE` | `both` | Claim transport for NEW games: `file`, `beacon`, or `both`. Games created before this column existed stay on `file`. |
| `KOTH_DEFAULT_CLAIM_PORT` | `31337` | Port the claim beacon listens on. Per-game editable, 1024–65535. |
| `KOTH_SNAPSHOT_INTERVAL_SEC` | `60` | Wall-clock seconds between `KothScoreSnapshot` history rows. The live scoreboard reads `KothTeam.score` and never touches this table. |
| `KOTH_STREAM_REVALIDATE_SEC` | `60` | Seconds between an open scoreboard stream's checks of its session and its game. Every tab wakes on the same publish, so checking on each frame cost one pooled DB connection per open tab per tick. A stream ends within this many seconds of a logout, password change, disabled or deleted account, or of its game no longer being active; at once when the game ends through the end button or its timer. |
| `KOTH_DEFAULT_BOX_OWNERSHIP_SCORE` | `1` | Points per owned box per tick (pre-exp). |
| `KOTH_DEFAULT_PORT_OPEN_SCORE` | `3` | Points per open service per tick (pre-exp). |
| `KOTH_DEFAULT_EXP_SCORING` | `true` | Enable exponential late-game multiplier. |
| `KOTH_DEFAULT_EXP_VAL` | `60` | Divisor in `1 + iteration / exp_val`. Lower = faster growth. |
| `KOTH_TEAM_COLORS` | 24 distinct names | Auto-assigned in order of selection; caps teams per game. |

Override any default by setting the matching environment variable (e.g.
`KOTH_DEFAULT_SCAN_INTERVAL_SEC=20`). Every Compose file the repository ships passes them from `.env` into the container: `docker-compose.prod.yml` (and so the release bundle, whose override builds on it) and `docker-compose.yml` name each one, and `docker-compose.hub.yml` reads `.env` whole through `env_file`. One left unset keeps the default above. An unknown `KOTH_DEFAULT_CLAIM_MODE` falls back to `both`.

---

## Operational notes

### Network reachability

The KOTH VMs sit on the admin-supplied entry/internal VLANs (2–4094, not inside a protected pair).
On Proxmox the isolation is enforced, not left to your router:

- The per-student Headscale policy (`scripts/apply_headscale_policy.sh`) grants a non-ended game's **entry** network to the roster and never its internal network. The jumpbox drops tailnet traffic to and from the internal VLAN, except for the single staff addresses in `JUMPBOX_TAILNET_STAFF_IPS`. Players reach the internal network by **pivoting through a box they hold on the entry network**.
- The portal host reaches the boxes over the tailnet, so when KOTH runs its tailnet address is one of the `JUMPBOX_TAILNET_STAFF_IPS`, and its tailnet user (a dedicated non-roster user such as `portal@`) is in the base policy's `group:staff`, which grants it the lab networks; the exemption alone does not (`docs/INTERNAL_VLAN_ROLLOUT.md`, section 9, step 2).
- `--apply` records the protected VLANs in the portal (`protected_vlans`, `scripts/record_protected_vlans.py`). A deploy is refused with HTTP 409 unless the game's internal VLAN is recorded, its entry VLAN is not, and the latest verification is less than eleven minutes old. The Headscale watchdog renews the verification. An unreadable jumpbox blocks deploys until the watchdog can confirm a match; changed protection or a failed SSH filter or listener check requires a successful `--apply`. Creating a game with an entry VLAN that is still protected is refused. **Re-run `apply_headscale_policy.sh --apply` after creating a game and before deploying it, and after ending one.** Setup and rollback are in `docs/INTERNAL_VLAN_ROLLOUT.md`, section 9; the acceptance test is in `docs/STAGING.md`, section 7.
- This is not yet enforced on the cloud backends or through another VPN; KOTH is Proxmox-only anyway.

The boxes never need outbound access to the Flask host — claims are
server-pulled either way. What each transport does need:

| Transport | Requires |
|---|---|
| `beacon` | Flask host → box TCP on `claim_port`. Same direction and same network path the service probe already uses, so if your services probe `open`, the beacon works. |
| `file` | Proxmox host → QEMU guest agent on each VM, over the Proxmox cluster network. Same channel as IP discovery. |

Flag submissions go through the player's already-authenticated browser
session, unaffected by box egress either way.

### Cost per tick at classroom scale

For a game with `B` boxes and `S` services per box, one tick costs:

| | Proxmox API calls | TCP connects | SQL queries |
|---|---|---|---|
| `beacon` | 0 | `B` (beacon) + `B×S` (services) | ~6 |
| `file` | `B` (minus boxes in backoff) | `B×S` | ~6 |
| `both` | `B` (minus backoff, minus boxes that answered their beacon) | `B` + `B×S` | ~6 |

All network work runs 32 in flight, so a 22-box game is one round of beacons
plus two of probes even when every box is unreachable — about 5.5 s against
the 12 s default interval. SQL is flat in team count: the scoreboard reads
`KothTeam.score` plus one grouped flag-bonus query.

SSE is one `json.dumps` per tick and per audience (staff, players, and one per
team while something is hidden) regardless of how many tabs are open — and each
`scan` carries the complete state so no client ever polls `/koth/api/state`
during a game.
Each open stream checks its session and its game every
`KOTH_STREAM_REVALIDATE_SEC`, from a random phase, rather than on every frame:
at 90 open tabs the per-frame check drove MySQL to 97 connections every tick,
and at 200 tabs to the whole 150-connection pool.

If a tick ever runs longer than its own interval, APScheduler silently skips
runs. The scorer now logs a warning when that happens and counts it in
`/koth/api/_diag` under `tick.overruns`. If you see overruns, raise
`scan_interval_sec` or switch to `beacon` mode.

### Scheduler lifecycle

- The scoring loop runs as an **APScheduler `BackgroundScheduler`** inside the
  Flask process. It's idempotent — `start_scheduler(app)` is a no-op if
  already running.
- On Flask boot, `app/__init__.py` checks for `KothGame.is_active=True` and
  resumes the scheduler automatically. Tests skip this via `TESTING=True`.
- Production must run exactly one gevent worker. APScheduler and the SSE
  event bus are both in-process; additional workers run competing schedulers
  and split events across separate subscriber sets.

### Database state preservation

Across redeploys, **scores and team assignments persist**. Box `owner_team_id`
clears (because the boxes have new IPs). `KothScoreSnapshot` and
`KothClaimEvent` rows are append-only and never touched by redeploy. The
only way to wipe state is **End game → Create new game**.

### What viewers can read

Players and spectators can read the raw answers, so the portal leaves out what
they may not know instead of hiding it on the page. `/koth/api/state` and every
`scan` event go through the same function (`state_view()` in
`app/koth_scorer.py`), with the same rules for the same viewer. They hold:

- the game's name, status, end time, round, check interval, claim mode and port, and the two switches;
- the teams (name and color) and the scores, or only the own team's score while the scoreboard is hidden;
- per visible host: name, holder, networks, one address per network, and the claim file when files count;
- the networks those hosts are on, with their subnet.

While the hosts are hidden, a team gets only the hosts it holds, each on its
outermost network with an address, and no subnet: nothing says which of them
leads inside. VLAN tags, services and their state, scoring values and the
numbers of groups and machines are only in the admin API.

The addresses of a machine with `mask_ip: true` are for staff only, also when a
team holds it. `app/koth_addresses.py` decides that for the state, the stream
and `/api/vms/<vmid>`, from the catalog file as it is at that moment: a change
counts at once, without a redeploy. A machine is looked up under the `name` of
its catalog entry, not under the name of its clone. While the file cannot be
read, does not have the entry, or has a broken `proxmox` block in it, the
addresses count as hidden.

Which networks a host is on comes from the record of its machine, never from an
address. Its addresses are matched to those networks by the game's VLANs, so
VLANs outside `VLAN_BANDS` have no addresses on the map.

An open stream follows its viewer: when the portal changes a membership, a role,
an account or a team's token, every stream looks its viewer up again before its
next frame (`app/access_changes.py`). It sends `event: team`, without data, when
the viewer's team or its token is another one, and the page then asks for it.
What another process changes, such as an import script, counts within
`KOTH_STREAM_REVALIDATE_SEC`.

### Anonymous students

Logged-out users hitting `/koth` get redirected to login. Signed-in users
who aren't on a participating team can view the public scoreboard and map
when enabled, but have no flag form or submission token.

---

## Security considerations

- **Box ownership comes from "who has shell on the box."** The team that can run the beacon listener, or write the claim file, owns the box on the next tick. That is the entire identity check — no source-IP, no client-supplied box name, no callback to hijack. The threat model is "rooting the box = owning it," which is exactly the intent for a competitive lab.
- **Your token is visible to whoever else is on the box.** Anyone who can read `/koth/claim`, or simply connect to your beacon port, sees your submission token. That lets them claim boxes *as you* — which helps you, not them — but it does muddy attribution, and a team that wants to can keep a box pinned to a rival to deny them a reclaim. Rotate via the admin UI if it matters. There is no transport where the token stays secret from someone standing on the same box.
- **A beacon claim read needs no guest agent.** A box with a broken or missing `qemu-guest-agent` can still be claimed once its address is known; while a box has no address yet the scorer may query the guest agent to find it (`refresh-ips`). The reverse is also true: beacon mode needs the Flask host to reach the box's `claim_port`, which the service probe already requires.
- **Guest agent must be available for `file` mode.** If `qemu-guest-agent` isn't running on a template, the read fails, the box enters backoff, and ownership stays at whatever it was before. Confirm with `systemctl status qemu-guest-agent` (Linux) or `Get-Service QEMU-GA` (Windows). Proxmox VM config must also have `agent: 1` set.
- **A hostile box can't flood or stall the scorer.** The beacon read is capped at 256 bytes with a 1.5 s budget for the *whole* exchange, and the guest-agent read at 4096 bytes — so a root-owned box can neither make the tick buffer nor hold its slot in the fan-out by drip-feeding bytes. (It could before: the beacon's timeout used to apply per-`recv()` inside a 256-iteration loop, which one box could stretch to minutes, freezing scoring for the whole class.) Watch `tick.overruns` in `/koth/api/_diag` during a game regardless.
- **Flag submission** is session-authed via the player's already-logged-in browser. Team identity comes from the user's `StudentGroupMember` row, not from a token. A user not on a participating team gets HTTP 403 with no points credited.
- **One accept per (flag, team)** is enforced by a unique index on `koth_flag_submissions` (`uq_koth_flag_sub_accepted`, over `flag_id`, `team_id` and the generated `accepted_singleton`, which is NULL for rejected rows), not just by application logic — even a race condition can't double-credit.
- **Plaintext flag storage:** `KothFlag.value` is stored as plain text so admins can edit/copy after creation. Anyone with admin DB access can read the answer key — same posture as the rest of the app's secrets.

---

## API summary

Admin (session + admin):

| Method | Path | Purpose |
|---|---|---|
| GET | `/admin/koth` | KOTH admin page |
| POST | `/koth/api/games` | Create draft game + teams |
| PATCH | `/koth/api/games/<id>` | Update settings: toggles, scoring tunables, `claim_mode` (`file`, `beacon`, `both`), `claim_port`, `duration_minutes`, `extend_minutes` |
| GET | `/koth/api/games/current` | The latest non-ended game with teams, tokens, flags and boxes (admin view, includes drafts) |
| POST | `/koth/api/games/<id>/deploy` | Clone VMs, activate game, start scheduler |
| POST | `/koth/api/games/<id>/redeploy` | Re-clone VMs after confirmed teardown, preserve scores; returns 409 with blockers if teardown cannot be confirmed |
| POST | `/koth/api/games/<id>/end` | End game, stop scheduler; refused for a draft, which is deleted instead |
| POST | `/koth/api/games/<id>/cleanup-vms` | Destroy any still-alive VM of the game without ending it |
| POST | `/koth/api/games/<id>/refresh-ips` | Re-read each box's addresses from the guest agent |
| POST | `/koth/api/games/<id>/force-reset` | Put a game stuck in `deploying` back to `draft` and clean up partial VMs; 409 while the deploy is alive, and with `blockers` while a VM is not confirmed gone |
| DELETE | `/koth/api/games/<id>` | Delete ended game (only if VMs destroyed) |
| POST | `/koth/api/games/<id>/flags` | Add a single flag (allowed in draft/deploying/active; rejected on ended) |
| POST | `/koth/api/games/<id>/flags/upload` | Bulk-add flags from YAML (`Content-Type: application/x-yaml` with the YAML body, or JSON `{yaml: "..."}`). Atomic. |
| PATCH | `/koth/api/games/<id>/flags/<flag_id>` | Edit a flag |
| DELETE | `/koth/api/games/<id>/flags/<flag_id>` | Delete (force=1 if accepted submissions exist) |
| POST | `/koth/api/games/<id>/teams/<id>/rotate-token` | New token for a team |
| POST | `/koth/api/games/<id>/boxes/<id>/manual-claim` | Override box ownership |
| GET | `/koth/api/_diag` | Live resource numbers: SSE subscriber count, dropped frames, tick duration + overrun count, boxes in guest-agent backoff, DB pool checkouts. Read this *during* a game. |

Players (session):

| Method | Path | Purpose |
|---|---|---|
| GET | `/koth` | Player scoreboard + map page |
| GET | `/koth/api/state` | The state as this viewer may see it (see "What viewers can read"); 204 without a game |
| GET | `/koth/api/my-team` | Calling user's team + submission token; `{"team": null}` for everyone else |
| POST | `/koth/api/flags/submit` | `{"value": "<flag string>"}` — submit a flag; the session determines your team |
| GET | `/koth/api/stream` | Server-Sent Events: `scan`, `claim`, `flag`, `team`, `game_ended`, and `ping` after 15 seconds without another one; hidden data is filtered per viewer |

There are no token-authed callback endpoints. Box claims are server-pulled, over a TCP beacon read or the Proxmox guest agent (see "Claim a box" above), never pushed by the box.

---

## Files

| File | Role |
|---|---|
| `app/models.py` | KothGame / KothTeam / KothBox / KothFlag / KothFlagSubmission / KothClaimEvent / KothScoreSnapshot |
| `app/config.py` | KOTH defaults, color palette, `get_koth_defaults()` |
| `app/template_manager.py` | `get_koth_groups()`, `get_koth_services()`, `get_koth_claim_file()` |
| `app/vlan_allocator.py` | KOTH VLAN-collision check (active games reserve their tags) |
| `app/network_protection.py` | The recorded protected VLANs; `deployment_refusal()` and `reuse_refusal()` gate create and deploy |
| `app/koth_layout.py` | Stored box positions; only the map of earlier releases uses them |
| `app/koth_scoring.py` | Pure scoring math (`compute_team_deltas`) |
| `app/koth_scanner.py` | TCP service probe (`probe_port`, `probe_many`) and claim-beacon read (`probe_beacon`, `probe_beacons`) |
| `app/koth_addresses.py` | Which machines players may see the addresses of (`mask_ip`) |
| `app/access_changes.py` | Counts changes of memberships, roles, accounts and tokens, so that open streams notice them |
| `app/koth_events.py` | SSE pub/sub: frames serialized once per publish, bounded per-subscriber buffer, `scan` snapshots coalesce |
| `app/concurrency.py` | `map_concurrent()` — bounded fan-out that works under gevent and plain threads. Workers must not touch the DB session. |
| `app/koth_scorer.py` | Scoring tick (`run_tick`), claim capture (`_poll_claims`, `_apply_claim`), shared state payload (`build_state_payload`, `latest_scores`), what each viewer gets of it (`Audience`, `state_view`), APScheduler lifecycle |
| `app/routes/utils.py` | `_read_guest_file()` helper that calls Proxmox guest agent `file-read` |
| `app/routes/koth.py` | Blueprint root |
| `app/routes/koth_admin.py` | Admin endpoints (CRUD, deploy/redeploy, flag add + bulk YAML upload, tokens). `deploy()` and `redeploy()` are thin wrappers around `deploy_bundle()` plus KothBox materialization. |
| `app/routes/koth_player.py` | Player endpoints (state, my-team, **flag submit**, SSE stream) |
| `app/routes/vm_creation.py` | Hosts `deploy_bundle()` — the shared parallel-clone orchestration KOTH and `/create` both use. |
| `templates/pages/koth.html`, `templates/pages/koth_manage.html` | Player page and **Manage game** |
| `static/css/pages/koth.css` | The map, and the few rules only these pages need |
| `static/js/pages/koth.js`, `static/js/pages/koth_manage.js` | Requests, the stream and events of the two pages |
| `static/js/views/koth_map.js` | The map: any number of networks, drawn from the state |
| `static/js/views/koth.js`, `static/js/views/koth_manage.js` | The other markup of the two pages |
| `scripts/migrate_*koth*.py`, `scripts/migrate_add_protected_vlans.py` | Schema migrations ("Apply the schema migrations") |
| `tests/test_koth_*.py`, `tests/integration/test_game_pages.py` | Unit tests, and the pages in a browser |
