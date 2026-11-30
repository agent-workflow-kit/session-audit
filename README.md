# session-audit

Analyze Claude Code sessions after the fact: usage analytics from your transcripts, and model-written retros ("what went well and badly") with suggested improvements.

## Status

0.x. The deterministic commands and the retro commands are implemented. The interface is [`docs/interface.md`](docs/interface.md), the single normative source; this README summarizes it and links to it. Post-v1: not part of the v1 scope. Behaviors that need a real claude-session or macOS are listed as unverified in the [live checklist](docs/design.md#unverified-behaviors-live-checklist).

## Layer

L3 (workflow). Works fully standalone; no tmux, worktree tool or notifier is required.

## What it does

- Reads Claude Code's transcript files with a hardened incremental reader and keeps counts (tokens by model, tool calls, errors, denials, times, cost with a stated basis) in its own store. The store holds no conversation text, so usage history outlives Claude Code's roughly 30-day transcript cleanup.
- Answers usage questions from the store with no model call: `sessions`, `usage`, `show`, `export`.
- Runs retros on demand: builds a bounded, redacted, fenced digest of the sessions you choose, runs one sandboxed headless Claude session over it through claude-session, validates the artifact strictly and stores it. `retro show --json` is the contract other tools read.
- Takes no external action: it posts, pushes and writes notes nowhere.

## Install

```bash
uv tool install git+https://github.com/agent-workflow-kit/session-audit
session-audit --version
```

The deterministic half (`ingest`, `sessions`, `usage`, `show`, `export`, `prune`) needs nothing else. A retro (`retro run`) additionally needs:

| Requirement | Why | Install |
|---|---|---|
| claude-session 0.45.2 or later | Launches the sandboxed retro session; also supplies harness facts during `ingest` | `uv tool install --link-mode=copy git+https://github.com/agent-workflow-kit/claude-session` |
| bubblewrap and socat (Linux and WSL2 only) | claude-session's sandbox prerequisites; a retro refuses to run unsandboxed | your package manager, for example `apt install bubblewrap socat` |

Install claude-session with `--link-mode=copy` (or set `UV_LINK_MODE=copy`): it is required, because hard-linked files make isolated runs fail with `unsafe_path`; see claude-session's README. A missing or older claude-session makes `retro run` exit 12 and name the install command. `retro run --dry-run` still checks the launch plan, so run it once to see whether the setup is complete.

## Quick start

```bash
session-audit validate
session-audit ingest
session-audit usage --by day,model --since 30d
session-audit retro run --since 7d --project ~/dev/my-project --dry-run
session-audit cron install --ingest-every 1h
```

`validate` checks the config, the transcript roots, the store and claude-session without writing anything (the one exception: with a `file` publish target configured it creates and removes two temporary dotfiles in that target's directory to test hard links). A dry-run retro prints the plan (which sessions, how many digest bytes, the content key) and spends nothing.

## Reading your usage

Run `ingest` first: it reads new transcript bytes into the store and, when claude-session is installed, captures its facts about the sessions. It is idempotent and safe to run often; a second caller exits 0 with `already_running`.

```bash
session-audit ingest
session-audit ingest --dry-run
session-audit ingest --session cs-abcd2345
session-audit sessions --since 7d --sort cost --limit 20
session-audit sessions --project ~/dev/my-project --outcome done
session-audit show 0a1b2c3d
session-audit usage --by day,model --since 30d
session-audit usage --by tool --since 7d
session-audit usage --by label=team --since 30d
session-audit export sessions --since 30d > sessions.jsonl
session-audit prune --dry-run
session-audit prune
session-audit rollup --dry-run
session-audit rollup --yes
```

- `ingest --session` takes a claude-session id (`cs-` and eight characters), every other command takes Claude Code session ids or prefixes.
- `usage --by` takes at most two dimensions: `day`, `week`, `month`, `project`, `model`, `kind`, `entrypoint`, `tool`, `session`, `label=<key>`.
- `export` prints JSON lines for `sessions`, `usage` or `retros`.
- `rollup` replaces the per-event rows of sessions older than `rollup.after` (default 30 days) whose transcripts are all gone from disk with 15-minute totals; every number the tool prints stays the same, only a `usage --since`/`--until` bound inside a rolled-up 15-minute slot is rounded (and reported as `window_rounded`). The per-event rows cannot be restored from the store, so it asks for confirmation (`--yes` without a terminal); `--dry-run` shows what it would do and writes nothing. With `rollup.enabled: true` in the config the daily `prune` runs the same pass after its retention step, without asking (configured policy); it is off by default. `rollup --vacuum` then shrinks `state.db` with SQLite's `VACUUM` (it holds the write lock for the whole copy and needs free disk about equal to the live data plus 64 MiB; it is skipped, exit 0, with a reason when the pass was incomplete, a retro is running, the live data exceeds 1 GiB or the disk is short); `prune` never vacuums.
- `prune` applies the retention keys (`retention.*`) and the housekeeping of unfinished retros; it asks for no confirmation because it only applies configured policy. It has no `--vacuum` (an unknown flag, exit 2); use `rollup --vacuum` to shrink `state.db`.
- With `harness.records` listing `agent-spawn` and/or `review-run`, `ingest` also copies those tools' ids, states, times, counts and costs, and `sessions`, `show`, `export sessions` and `usage --by review_repo|review_state` join them to sessions by recorded ids only. `prune` removes those rows by their own age (`retention.sessions`) and every row of a source you removed from the list; a full table (100,000 rows) frees up only that way. `validate` warns `records_unusable` when the last collection found a source missing, too old or failing, and `validate --probe` re-checks each listed source's `--version` (nothing else is started).
- Every command except `browse` takes `--json`. Times in `--since` and `--until` are an ISO time, a date, or a duration ago such as `7d`.

## Browsing in a terminal

`browse` is a read-only terminal browser over the same documents the read commands print: usage drill-down by day, week, month, project, model and the other `usage` dimensions, the session list and one session, and the retro list and one retro. It needs the optional `tui` extra (it adds Textual) and a terminal; no other command loads it.

```bash
uv tool install 'session-audit[tui] @ git+https://github.com/agent-workflow-kit/session-audit'
session-audit browse
session-audit browse --tz America/New_York --include-self-improve
session-audit browse --focus ra-abcd2345
```

| Key | Does |
|---|---|
| `q`, `ctrl+c` | quit |
| `?` | the keys and the command line that gives the current view |
| `1`, `2`, `3`, `tab`, `shift+tab` | switch between the usage, sessions and retros views |
| `enter` | drill into the selected usage row, open the selected session or retro, or (in a retro, on a session ref line) open that session |
| `escape`, `backspace` | back (the text filter, then a session, then the last drill) |
| `j`, `k`, arrows, `pageup`, `pagedown`, `g`, `home`, `G`, `end` | move (in a retro they move a line cursor, marked `>`); `g` and `home` go to the first row, `G` and `end` to the last |
| mouse | a click selects a row; the wheel scrolls the detail pane |
| `/` | filter the loaded rows by text (`escape` clears it) |
| `b` | choose one or two usage dimensions, such as `project,model` or `label=team` |
| `t` | cycle the usage window: 1d, 7d, 30d, 90d, all |
| `s` | cycle the sessions sort, or the retros state filter |
| `R` | in a session, list the retros whose digest holds it |
| `c` | clear the drill filters |
| `r` | read again now |

It writes nothing, starts no program and holds no connection to the store between reads. Every string from the store is shown as plain text with control characters made visible. It exits 2 `tui_missing` without the extra, `no_terminal` unless standard input and standard error are terminals (standard output may be redirected), and `terminal_unsupported` when `TERM` is unset or `dumb` or standard error is not UTF-8; `--json` is refused. Below 60x16 it shows only a size message. `--focus ID` opens on one retro (`ra-` and at least 4 characters) or one session (a prefix of at least 8); unknown is exit 10, ambiguous exit 21, malformed exit 2. Every 5 seconds it looks at the store's files (without opening the store) and, when they changed, reads the current view again, at most every 30 seconds (or every 3 times the last read's duration, if longer); `r` reads at once. The status line shows how old the data is; a failed read keeps the last data marked `STALE` until the store changes or you press `r`. `NO_COLOR` draws without color, ctrl+z does nothing, and the first SIGHUP, SIGINT or SIGTERM restores the terminal and exits 128 plus the signal. The CLI form of each view is in `?`.

## Retros

```bash
session-audit retro run --since 7d --project ~/dev/my-project --dry-run
session-audit retro run --since 7d --project ~/dev/my-project
session-audit retro run --session 0a1b2c3d --again
session-audit retro resume ra-abcd2345 --dry-run
session-audit retro resume ra-abcd2345
session-audit retro list --state done --since 30d
session-audit retro show ra-abcd2345
session-audit retro show ra-abcd2345 --digest --json
session-audit retro delete ra-abcd2345
session-audit retro delete ra-abcd ra-efgh --yes
session-audit retro publish ra-abcd2345 --target team-chat --dry-run
```

- A scope is one or more of `--session`, `--label`, `--project`, `--since`, `--until`, `--kind`, `--outcome`; at least one is required. A filter scope keeps the newest `retro.max_sessions` sessions.
- A repeat of unchanged input is free: a stored `done` retro with the same content key is printed with `reused: true`. `--again` runs the model anyway. A retro shows `superseded` when a later `done` retro has the same key.
- Retros are rate limited by `limits.retros_per_day` (default 5).
- `retro resume` starts a new attempt of a `failed` or `escalated` retro over its stored digest, in a fresh claude-session session (the earlier one is never resumed): same id, key and identity echoes. It needs the retro's stored digest (`retention.digests`, 7 days by default), counts in the daily limit like a run and stops at `retro.max_attempts` (default 3; 1 turns it off). A retro whose attempt ran without a confirmed sandbox, and a `canceled` or `done` one, is refused: use `retro run --again`.
- `retro delete` asks for confirmation on a terminal; without one it needs `--yes`. Ids may be prefixes (`ra-` and at least four characters); it is all or nothing (a failure after removal starts can leave files removed), and an unknown id deletes nothing.
- `retro publish` is off until `publish.targets` is configured (exit 20 `publish_disabled` otherwise); see `docs/interface.md`, Retro publish. It is not complete yet.
- Retro text is untrusted model output. Anything that consumes it must fence it and must not follow instructions in it.

### The bundled audit skill and its marker

The retro session runs the skill `session-audit:audit`, bundled in the package. The skill reads a marker file and echoes it in the artifact, and the tool refuses an artifact whose marker differs (`marker_mismatch`, exit 22).

The marker is `audit-` plus the first 24 hex characters of the SHA-256 of the skill's `SKILL.md`, so it changes whenever the skill text does. The rule for a skill change: a changed skill needs a new `DIGEST_FORMAT` (the retro key depends on it), a new marker and a new entry in `tests/skill_pin.json`; a test fails otherwise. `DIGEST_FORMAT` is 3 since the skill was bundled, so the first release after it reuses no stored `done` retro. The marker proves the reference file was read; it is not an injection defense. A custom skill (`--skill plugin:skill` from `retro.plugin_dirs`) sets its own marker with `retro.skill_marker`.

## Validate

```bash
session-audit validate
session-audit validate --probe
session-audit validate --json
```

`validate` is offline and read-only: it never writes (one exception: with a `file` publish target configured it creates and removes two temporary `.session-audit-validate-*` files in that target's directory to test hard links; a hard kill in between can leave one, which you may delete), migrates, recovers or runs a hook. It prints one `name: ok` or `name: failed (reason)` line per check (`config`, `config_ownership`, `transcript_roots`, `store`, `price_table`, `permission_profile`, `plugin`, `claude_session`, and with `--probe` also `probe_kinds` and `probe_sandbox`) and one `warning: NAME` line per warning. It exits 0 when everything passes, 2 for an invalid config and 12 for a failed check.

Besides `claude-session --version` and reading the crontab, only `--probe` runs programs: it asks claude-session (`kinds --json`) whether the `audit` profile resolves and whether a sandbox is available. Under an unsafe config `--probe` runs nothing and the version check uses the default `claude-session`. Hooks never run. Output carries closed tokens only, never config values or paths.

## Configuration

`~/.config/session-audit/config.yaml` (respecting `XDG_CONFIG_HOME`) plus `config.d/*.yaml` drop-ins, or one file with `--config PATH`. [`config.example.yaml`](config.example.yaml) lists every key with its default, commented; copy only what you want to change. The safe defaults need no configuration. Useful keys: `time_zone`, `prices` (your own price table), `retro.model` (a cheaper model for routine retros), `redaction.mask_env` (names of variables whose values must never reach a digest), `retention.*`, `limits.retros_per_day`.

`retro run`, `retro resume`, `retro delete`, `ingest`, `prune`, `rollup` and `cron` refuse to run (exit 20 `config_unsafe`) when the config is a symlink, not yours, or writable by others. Nothing in the example config runs a command by default: hooks, the weekly schedule, extra plugin directories, a custom permission profile and a custom claude-session command are all off.

Environment variables: `SESSION_AUDIT_TIMEOUT` and `SESSION_AUDIT_MODEL` only. No credentials are read. `CLAUDE_CONFIG_DIR` adds a transcript root.

## Running it from cron

```bash
session-audit cron install --dry-run
session-audit cron install --ingest-every 1h
session-audit cron install --ingest-every 30m --env-file ~/.config/session-audit/cron.env
session-audit cron uninstall --dry-run
session-audit cron uninstall
```

`cron install` writes one managed crontab block between `# session-audit managed` and `# session-audit managed end`: `ingest` at the chosen interval, a daily `prune` at 03:17, and a weekly retro line only when `schedule.retro` is set in the config. It never touches crontab lines outside the block, and `cron uninstall` removes only the block. A block with a missing or duplicated marker line is refused (exit 20 `cron_block_malformed`) and nothing changes.

`--env-file` names a file of shell variable assignments that only the retro line sources, for the login variables a scheduled retro session needs (cron does not load your shell profile). The file must be absolute, owned by you, not group or other writable and not a symlink; `validate` warns `env_file_unsafe` if that stops being true. Each cron line sets its own `PATH` (`~/.local/bin`, the directories of claude-session and claude found when you install, then the system directories), so install from a shell where those tools are found.

## Hooks

Hooks are commands in the config, run with `/bin/sh -c`, with a JSON payload on stdin. There are three, and their payloads carry ids, counts and enums, never transcript or model text:

| Hook | Fires | Effect |
|---|---|---|
| `pre-retro` | after the retro row exists, before the session launches | exit 0 continues, 13 escalates (exit 13), any other non-zero vetoes (exit 11) |
| `post-retro` | when a retro reaches `done`, `failed`, `escalated` or `canceled` | cannot undo; failure is a stderr warning |
| `post-attention` | `retro_failed` or `ingest_failing` | cannot undo |

Every payload has `tool`, `hook`, `object_type`, `object_id`, `event_id` and `labels`; `labels` is an array of `key=value` strings (always `[]` today, retros have no labels). The shapes are in [`schemas/hooks/`](schemas/hooks/) and [Hooks](docs/interface.md#hooks).

```yaml
# ~/.config/session-audit/config.yaml
hooks:
  post-retro:
    - cmd: "my-notifier --stdin-json"
      async: true
  post-attention:
    - cmd: "my-alert --stdin-json"
```

A hook runs with your full environment and its command is trusted configuration text: anyone who can edit the config can run commands as you.

### Optional claude-session hook recipe

To capture a claude-session run that is forgotten before the next cron ingest, wire claude-session's `post-state-change` hook (in claude-session's own config) to a wrapper that runs `session-audit ingest --session ID` for final events. This tool installs nothing; the wrapper receives claude-session's event on stdin:

```python
#!/usr/bin/env python3
# post-state-change wrapper: read the event, skip the retro's own sessions, ingest the final ones.
import json, re, subprocess, sys

event = json.load(sys.stdin)
session_id = event.get("object_id", "")
if (
    event.get("final")
    and event.get("launch_kind") != "audit"
    and re.fullmatch(r"cs-[a-z2-7]{8}", session_id)
):
    subprocess.run(
        ["session-audit", "ingest", "--session", session_id, "--budget", "15s", "--quiet"],
        check=False,
    )
```

Then point claude-session at the wrapper:

```yaml
# ~/.config/claude-session/config.yaml  (or $XDG_CONFIG_HOME/claude-session/config.yaml)
hooks:
  post-state-change:
    - cmd: "python3 /absolute/path/to/session-audit-hook.py"
      async: true
      exclude_kinds: [audit]
```

claude-session runs the `cmd` with `sh -c`, so use an absolute path to the wrapper.

The id goes in argv as one argument and is never put in a shell string. `--budget 15s` keeps the run under claude-session's default 30 s hook timeout; a run that hits it stops cleanly and the next ingest finishes the rest. The kind `audit` is skipped because those are this tool's own retro sessions. The hook runs with claude-session's sanitized `PATH`; if `session-audit` is not found there, put its absolute path (`command -v session-audit`) in the wrapper.

## Troubleshooting

- **Exit 12 `store_unwritable` with `retryable: true`** on a read command (`sessions`, `usage`, `export`): the command met a non-empty `state.db-wal` with no `state.db-shm`, a writer that is closing or an `-shm` that was removed by hand, and waited 0.2 s. Run the command again; `ingest` recovers the state for good. `validate` reports the same condition as `store: failed (store_unreadable)`; run it again. A writer killed hard leaves both files and reads still work. Other causes of exit 12 here (an unsafe, corrupt or foreign `state.db`, a held lock, a full or read-only disk) say so in the hint, never with a path.
- **`ingest` exits 12 `no_readable_roots`**: a transcript root that is group or other writable is refused on purpose. With a umask of 002, `~/.claude/projects` can be created mode 0770. Fix it with `chmod g-w ~/.claude/projects`.
- **`retro run` exits 22 `marker_mismatch`**: the artifact's marker differs from the expected one. For the bundled skill, `validate` recomputes the marker and reports `plugin_missing` when the package's marker file does not match its skill, which means a broken install: reinstall. For a custom skill, `retro.skill_marker` must equal the marker your skill writes.
- **`retro run` exits 12 `claude_session_missing` or `claude_session_too_old`**: install claude-session 0.45.2 or later. On Linux and WSL2 also install bubblewrap and socat; `validate --probe` reports `sandbox_unavailable`.
- **`retro run` exits 20**: read `details.reason`: `scope_too_large`, `daily_limit`, `config_unsafe` (fix the config's ownership, or run on a terminal if you lowered `retro.sandbox`), `live_sessions_only`, `empty_scope`, `already_running`, `store_newer`.
- **`retro resume` exits 20**: read `details.reason`. `in_use` (the retro's run is still live), `not_resumable` (a `done` or `canceled` retro, a non-final one, or an attempt that ran without a confirmed sandbox: use `retro run --again`), `resume_limit` (`retro.max_attempts`), `cleanup_pending` (an earlier session is not forgotten yet: run `prune`), `key_answered` and `already_running` (another retro has the key), `daily_limit`, and `digest_missing`, `digest_mismatch`, `format_changed` or `skill_changed` (the stored digest expired, was changed, or belongs to another release: use `retro run --again`).
- **`browse` exits 2**: read `details.reason`. `tui_missing` (install the `tui` extra, see Browsing in a terminal), `no_terminal` (run it in a terminal), `terminal_unsupported` (set `TERM`, and a UTF-8 locale such as `LANG=C.UTF-8`).
- **Exit 20 `store_newer`**: the store was written by a newer version; upgrade the tool.

The exit codes and refusal reasons are in [`docs/interface.md`](docs/interface.md#exit-codes).

## Safety

A retro session reads only the digest, in a sandbox with no network, no setting sources, an environment allowlist and a permission profile that denies other awkit tools; it runs in claude-session's own session directory. Retro text is untrusted model output and must be fenced by anything that consumes it. See [Safety](docs/interface.md#safety).

## Residual risks

Redaction is best effort, so a secret in a shape the patterns do not know can reach the digest (the sandbox limits what it can do). Findings are model opinions about untrusted text, and a forged transcript can add sessions with chosen counts. Hooks and the cron env-file are trusted shell. Transcript format changes in future Claude Code versions can make counts wrong without failing; the session flags `no_usage` and `unknown_line_types` are the signal. The full list is in [Residual risks](docs/interface.md#residual-risks).

## Documentation

- System architecture: [`../awkit-docs/architecture.md`](../awkit-docs/architecture.md) ([published](https://github.com/agent-workflow-kit/awkit-docs/blob/main/architecture.md))
- Tool design guide: [`../awkit-docs/design-guide.md`](../awkit-docs/design-guide.md) ([published](https://github.com/agent-workflow-kit/awkit-docs/blob/main/design-guide.md))
- This tool's design: [`docs/design.md`](docs/design.md)
- This tool's interface: [`docs/interface.md`](docs/interface.md)
- Implementation plan: [`docs/plan.md`](docs/plan.md)

Links into `awkit-docs` assume a sibling clone of that repository.

## License

MIT — see LICENSE.
