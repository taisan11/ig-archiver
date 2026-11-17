# ig-archiver

A small long-running Instagram archive daemon built around `instagrapi`.

It archives:

- incoming Instants / disappearing Direct media (`raven_media`)
- Stories from all accounts returned in the Home reels tray
- feed posts for configured accounts
- Notes currently visible in the Direct tray (text and metadata)

The scheduler uses stable daily anchor times plus a small configurable jitter for ordinary load distribution. It does **not** include automation-evasion logic.

> `instagrapi` is an unofficial API client. Instagram can change endpoints or restrict automated access at any time. Use only for content you are allowed to access/archive and keep request volume modest.

## Requirements

- Python 3.11+
- `uv`

Dependencies require instagrapi 3.2.15+, Typer 0.29.1+, Rich 15+, and Pillow 13+ (through instagrapi). Python 3.11+ is required. `uv.lock` records the resolved versions.

## Setup

```bash
unzip ig-archiver.zip
cd ig-archiver
uv sync
uv run ig-archive init
```

Edit `config.toml`:

```toml
[account]
username = "your_username"

[targets]
usernames = ["account_a", "account_b"]
```

`[targets].usernames` selects accounts for per-account post collection (and Stories
only when `use_reels_tray = false`). Feed-based collection is not account-filtered:
Stories include every account returned in the Home reels tray, Instants include
all inbox threads, and Notes include the visible Direct tray, even if `usernames` is empty.

Then log in interactively:

```bash
uv run ig-archive login
```

Your password is requested interactively and is **not** written to `config.toml`. A reusable instagrapi session is stored in `./state/session.json`.

Check the session:

```bash
uv run ig-archive check
```

Run one pass immediately:

```bash
uv run ig-archive once all
uv run ig-archive once instants
uv run ig-archive once stories
uv run ig-archive once posts
uv run ig-archive once notes
```

Run continuously with the local dashboard and media viewer:

```bash
uv run ig-archive run
# open http://127.0.0.1:8765/
# Use `uv run ig-archive view` for browsing only (no collection).
```

View last job results:

```bash
uv run ig-archive status
```

## Catch-up, manual backfill, and file verification

A normal first post pass saves a recent snapshot, not the entire account history.
Later passes page back to the previous successful snapshot, so the configured scan
amount is no longer a total catch-up limit. A whole page of IDs is tracked to avoid
stopping at a single pinned post. If a boundary post was deleted, the scan may need
to reach the end of the available history. Failed targets retain their retry boundary.

Fetch all available older history explicitly (stop the daemon first):

```bash
uv run ig-archive backfill posts
uv run ig-archive backfill instants
uv run ig-archive backfill all
```

Backfill skips intact saved items. To re-download them and rebuild manifests, use
`backfill posts --refresh` or `backfill instants --refresh`. Backfill can make many
requests; normal pacing and the shared account cooldown also apply. If interrupted
or throttled, rerun the command manually; already saved files are skipped unless
`--refresh` is used. Expired/deleted media without an accessible URL cannot be recovered.

Check the files without contacting Instagram:

```bash
uv run ig-archive verify
uv run ig-archive verify --repair
uv run ig-archive once all
```

Verification checks existence, nonzero size, recorded size, and SHA-256. It exits
with code 1 when broken items are found. `--repair` queues them; it does not download
anything itself. Normal passes also detect missing/size-changed files automatically.
Old posts are repaired directly by ID, even outside the latest feed page. Direct
repairs search the associated thread, and Story repairs require the Story still
to be available. Unrecoverable items remain visible to `verify`; they are not
silently removed. Same-size corruption requires `verify --repair` to queue a repair.

SQLite is upgraded automatically without deleting the existing archive. Legacy
album siblings are recovered from metadata sidecars when possible. If sidecars are
absent/unusable, run `backfill posts --refresh` to register all album files. Legacy
files have no historical size/hash, so only existence/non-empty checks are possible
until refreshed. Legacy Direct items without a stored thread ID may need a manual
`backfill instants` to repair missing files. Back up `state/` and `archive/` before upgrading.

Only run one archive writer (`run`, `once`, or `backfill`) at a time.
`view` is always read-only and can run alongside a writer. If `run` already serves
HTTP on port 8765, use another port for a separate viewer.

## Local dashboard and media browser

Start the scheduler and browser together:

```bash
uv run ig-archive run
# open http://127.0.0.1:8765/
```

`run` starts collection using the saved session and configured schedule (including
`run_on_start`) and serves the dashboard. **`view` only browses saved data**: it does
not log in, contact Instagram, start the scheduler, or write the archive database.
`view --read-only` remains accepted for compatibility, but the flag is unnecessary.
Neither command prompts for a password; use `login` to create/renew the session.

The dashboard shows:

- scheduler state and the currently running job with its start time;
- each job's actual next execution time, including jitter, retries, and shared cooldown;
- the previous success/failure, completion time, saved count or error details;
- disabled jobs, account cooldown deadline, and fatal/startup errors.

Status refreshes every five seconds while the tab is visible without reloading the
media list or interrupting video playback. Times use the configured schedule timezone.
Jobs execute serially, so overdue jobs may wait for the running job. If the scheduler
stops on a fatal error, the viewer stays available to show it; fix the error and
restart the service to resume crawling. Last results survive restarts in SQLite;
live state and the actual jittered schedule belong to the current service process.
HTTP request/protocol logs are suppressed in both `view` and `run`, including
status polling. Service startup, collection results, and scheduler errors still log normally.

Use `--port 9999` to choose another port, `--host` to select a listen address,
or `--config path/to/config.toml`. These options work with both `view` and `run`.

```bash
uv run ig-archive view            # no Instagram requests or archive DB writes
uv run ig-archive run --no-view   # scheduler only, no HTTP listener
```

The read-only viewer shows saved results but does not claim to know another process's
live state or next execution times. It requires an existing archive database.

The browser filters by media type and username, pages through results, and previews
all images and videos in each album (including HTTP range requests for playback).
Notes display their text, timestamps, and escaped metadata, including available music
information. HTTP routes only read archive data; `run`'s scheduler is the archive writer.
No frontend build or extra Web framework is required.

**Security:** This is a personal viewer with no authentication. It binds to
`127.0.0.1` by default. Do not expose it to the public internet or a shared
network. The media route serves only recognized media files from the configured
archive directory, never session files or adjacent metadata JSON.

### Updating dependencies

A regenerated `uv.lock` is included. Install its exact versions with `uv sync --locked`.
To update to the latest compatible stable dependencies:

```bash
uv lock --upgrade
uv sync
```

Keep the regenerated `uv.lock` for reproducible installations. A non-Android Pydantic
constraint keeps desktop/server installs current without inheriting instagrapi's
Android-only older pin.


## Default schedule

The defaults in `config.example.toml` are:

| Job | Daily anchors | Jitter |
|---|---|---:|
| Instants | 08:00, 20:00 | ±30 min |
| Stories | 07:30, 14:30, 21:30 | ±20 min |
| Posts | 18:00 | ±45 min |
| Notes | 07:30, 14:30, 21:30 | ±20 min |

Timezone defaults to `Asia/Tokyo`.

The daemon calculates the next occurrence from these anchors rather than sleeping a fixed number of hours from the previous run. Completed nominal slots are stored in SQLite, so an early jittered run does not execute the same slot repeatedly, including after a restart.

## Post behavior

`[posts].scan_amount` is the requested page size (minimum 12), not a total-history
cap. Normal first passes use one page; later passes catch up to the previous
snapshot. Historical collection is the manual `backfill posts` command.

## Story behavior

By default Stories use the Home reels tray as an update index:

1. `get_reels_tray_feed("pull_to_refresh")`
2. compare `latest_reel_media` with SQLite state
3. fetch the private Story feed for every account whose tray entry changed, regardless of `[targets]`
4. save unseen story PKs

Accounts are discovered directly from the tray; no configured-account lookup is
needed. Unchanged entries are skipped unless saved Story files need repair. This
covers accounts Instagram returns in the tray, not every account on Instagram.

Set:

```toml
[stories]
use_reels_tray = false
```

to call `user_stories()` for every configured target on every Story run.

### Story links, stickers, and raw metadata

With `save_metadata = true` (the default), each newly saved Story has:

- `<pk>.story.json`: the normalized instagrapi Story model, including supported
  links, link-sticker placement, mentions, hashtags, locations, polls, etc.;
- `<pk>.story.raw.json`: the unfiltered item returned by the private Story endpoint,
  including unknown fields, question/music/countdown/other sticker payloads when
  Instagram returns them. It is written before typed-model validation.

Previously only the normalized model was saved, so unsupported fields could be lost.
After upgrading, the next eligible Story run also fetches still-live Stories for
old tray checkpoints to add raw sidecars without re-downloading intact media.
Expired/deleted Stories cannot be enriched retroactively. Raw sidecars are not part
of the media integrity manifest, and `save_metadata = false` disables both sidecars.

This preserves the data returned to the logged-in account, not every Instagram
internal field. The viewer does not recreate tappable overlays, submit votes, reply,
or download linked pages/music assets. Raw JSON stays on disk and is not served
through the media route. Unsupported model payloads are reported as failures, while
the raw item remains saved for inspection.

## Notes behavior

`once notes` and `once all` collect Notes currently returned in the Direct inbox
tray, regardless of `[targets]`. The daemon runs them on `[schedule.notes]`.
Notes are enabled by default at 07:30, 14:30, and 21:30 (±20 minutes), including
existing configs without a `[schedule.notes]` section. On loading a valid config,
missing Notes options are written back to that same `config.toml` (including when
using `view`). Existing settings, explicit `enabled = false`, and comments are kept;
subsequent loads do not rewrite an already complete config. Updates use an atomic
replacement; if the file is not writable, the command reports a config error rather
than silently using unsaved defaults. To customize the schedule, edit:

```toml
[schedule.notes]
enabled = true
times = ["07:30", "14:30", "21:30"]
jitter_minutes = 20
```

Set `enabled = false` in `[schedule.notes]` to disable scheduled Notes collection.
As with other jobs, `view` never starts collection; use `run`.

Notes are saved as `archive/<username>/notes/<year>/<month>/<id>.note.json`, with
text, author, creation/expiry time, audience/style, and, when `save_metadata = true`,
the original tray item including returned music/unknown metadata. When the API omits
expiry, instagrapi infers creation +24h. The core Note JSON is always saved even with
optional metadata disabled; it is the content itself. IDs deduplicate Notes and
files participate in size/hash verification and repair while the Note is available.
The archive retains expired Notes already saved, but cannot retrieve missed/expired
history. There is no Notes backfill. Music/audio/video assets are not downloaded.
No Notes seen-timestamp update, reaction, or reply is sent.

## Instant behavior

Incoming disappearing Direct media are read through all `direct_threads_chunk()` inbox pages,
without filtering accounts by `[targets]`, and filtered by:

```python
message.item_type == "raven_media" and message.visual_media
```

The daemon does not call the Direct `seen` endpoint. If Instagram no longer returns
a playable URL for an expired/already-viewed item, it is left unmarked. Future polls
can retry items that are returned again; unavailable media cannot be guaranteed.

Each thread's first pass uses its recent message snapshot. Later passes page back
to the previous message boundary when needed. `thread_message_limit` is a page/snapshot
size, not a catch-up cap. The old `thread_amount` setting is accepted for compatibility
but no longer limits the number of inbox threads. Pending message requests are not
included. Use `backfill instants` to explicitly scan all available history in inbox threads.

By default outgoing visual messages are ignored:

```toml
[instants]
incoming_only = true
```

## Archive layout

Example:

```text
archive/
  account_a/
    posts/2026/09/...
    stories/2026/09/...
    notes/2026/09/...
  some_dm_peer/
    instants/2026/09/...
state/
  session.json
  archive.sqlite3
```

Metadata JSON is saved next to media by default. Disable with:

```toml
[archive]
save_metadata = false
```

## Rate limiting / backoff

`instagrapi`'s `delay_range` is configured from `[pacing]` for its public/private
request methods. The separate fixed `request_timeout` pause is zero to avoid stacking
delays. Jobs run serially. Throttling pauses **all jobs for the account**, including
startup runs, using `[backoff]`. The cooldown is stored in SQLite and respected by
`run`, `once`, and `backfill`, including before startup session validation after
a restart. A throttled one-shot/backfill command exits; rerun it after the cooldown.

Ordinary target/thread failures are collected while other targets continue; the
run is recorded as failed with a partial saved count. Authentication/challenge
errors stop the run instead of continuing other jobs.

The daemon validates the session using `account_info()` but does not automatically
relogin. Run `ig-archive login` when authentication needs attention. It asks for the
password interactively; no password is stored for unattended relogin. Session JSON
and metadata are written to a temporary file and atomically replaced. Media is
downloaded into a staging directory before replacing the final files, so interrupted
downloads are not reused as complete media.

```toml
[pacing]
min_seconds = 1.0
max_seconds = 3.0

[backoff]
min_minutes = 60
max_minutes = 180
```

## Development checks and tests

`ty` and `ruff` are included in the default development dependency group:

```bash
uv sync --locked
uv run ty check
uv run ruff check
uv run python -m unittest discover -s tests -v
```

Tests use local files and mocked Instagram responses; they do not log into Instagram.

## Notes

- Keep `state/session.json` private: it contains authenticated session state.
- `config.toml`, `state/`, and `archive/` are in `.gitignore`.
- For a server, run `uv run ig-archive run` under tmux/screen or a process supervisor if desired. Use `run --no-view` when no HTTP listener is wanted; `view` is browsing only.
