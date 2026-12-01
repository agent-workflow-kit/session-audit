# session-audit

Analyze Claude Code sessions after the fact: usage analytics from your transcripts, and model-written retros ("what went well and badly") with suggested improvements.

## Status

0.x. The deterministic commands and the retro commands are implemented. The interface is [`docs/interface.md`](docs/interface.md), the single normative source; this README summarizes it and links to it. Post-v1: not part of the v1 scope. Event rows no longer repeat the transcript path (migration 9100), and the file rows of rolled-up sessions keep a short key instead of the path (migration 12700; a returned file of such a session is read again in full); an older version refuses a store that has taken either (exit 20). Outputs are unchanged. Behaviors that need a real claude-session or macOS are listed as unverified in the [live checklist](docs/design.md#unverified-behaviors-live-checklist).

## Layer

L3 (workflow). Works fully standalone; no tmux, worktree tool or notifier is required.

## What it does

- Reads Claude Code's transcript files with a hardened incremental reader and keeps counts (tokens by model, tool calls, errors, denials, times, cost with a stated basis) in its own store. The store holds no conversation text, so usage history outlives Claude Code's roughly 30-day transcript cleanup.
- Answers usage questions from the store with no model call: `sessions`, `usage`, `show`, `export`.
- Runs retros on demand: builds a bounded, redacted, fenced digest of the sessions you choose, runs one sandboxed headless Claude session over it through claude-session, validates the artifact strictly and stores it. `retro show --json` is the contract other tools read.
- Takes no external action by default: it posts, pushes and writes notes nowhere. The one exception is `retro publish`, which is off until you configure a target (a command you name, or a note directory), asks you to confirm the exact bytes and records every attempt in `audit.jsonl`; see [Publishing a retro](#publishing-a-retro).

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
- `retro publish` sends one stored `done` retro to a target you configured; it is off until `publish.targets` is set (exit 20 `publish_disabled` otherwise). See [Publishing a retro](#publishing-a-retro).
- Retro text is untrusted model output. Anything that consumes it must fence it and must not follow instructions in it.

### The bundled audit skill and its marker

The retro session runs the skill `session-audit:audit`, bundled in the package. The skill reads a marker file and echoes it in the artifact, and the tool refuses an artifact whose marker differs (`marker_mismatch`, exit 22).

The marker is `audit-` plus the first 24 hex characters of the SHA-256 of the skill's `SKILL.md`, so it changes whenever the skill text does. The rule for a skill change: a changed skill needs a new `DIGEST_FORMAT` (the retro key depends on it), a new marker and a new entry in `tests/skill_pin.json`; a test fails otherwise. `DIGEST_FORMAT` is 3 since the skill was bundled, so the first release after it reuses no stored `done` retro. The marker proves the reference file was read; it is not an injection defense. A custom skill (`--skill plugin:skill` from `retro.plugin_dirs`) sets its own marker with `retro.skill_marker`.

## Publishing a retro

`retro publish` is the tool's only external action. It sends the summary and findings of one stored `done` retro to one target you configured, and it cannot take a post back: there is no unpublish (a note file can be deleted by hand, a post only through the target's own means). With the default config it exits 20 `publish_disabled` and nothing else changes.

### Configure a target

A target is a named entry under `publish.targets` (at most 16; names match `^[a-z0-9][a-z0-9_-]{0,31}$`). Every target has `include` (any of `summary`, `findings`, `candidates`; default `[summary, findings]`) and `max_bytes` (default `64KB`, at most `1MB`; a larger payload is refused, never cut). Candidates are left out unless a target names them: candidate text is a prompt-injection channel into later trusted sessions, and a published copy is beyond the tool's reach.

```yaml
# ~/.config/session-audit/config.yaml
publish:
  per_day: 10          # publications per local day over all targets (1 to 1000)
  allow_yes: false     # true lets --yes --expect-payload publish without a prompt
  targets:
    team-chat:
      type: command
      argv: [~/.local/bin/post-to-chat, --channel, retros]
      timeout: 30s       # default 30s, at most 300s
      env_allowlist: [PATH, HOME, LANG, CHAT_TOKEN]
    notes:
      type: file
      directory: ~/retro-notes
      include: [summary, findings, candidates]
```

- **`command`**: `argv` is run directly, never through a shell, with nothing substituted into it. `argv[0]` is an absolute path or starts with exactly `~/`. The payload is one canonical JSON document on stdin; the child gets only the variables in `env_allowlist` (default `PATH`, `HOME`, `LANG`; names such as `LD_*`, `PYTHON*`, `GIT_*` and `*_proxy` are refused) plus `SESSION_AUDIT_PUBLICATION_ID`, `SESSION_AUDIT_RETRO_ID`, `SESSION_AUDIT_TARGET` and `SESSION_AUDIT_PAYLOAD_SHA256`, working directory `/`, umask 077 and its own process group, which is ended at the timeout, on a signal and after the command exits. The command reads its own credentials; the tool never reads, stores or prints one. Exit 0 with every byte written is `published`. Exit 75 means "nothing delivered" (your command's own word). Any other exit, a timeout, a signal or more than 64 KiB of stdout is `unknown`, because the command may have delivered. The command may print one JSON object with a `ref` string (where the payload landed); anything else is ignored. A command must finish its delivery before it exits.
- **`file`**: the note `<directory>/<retro id>-<publication id>.md` holds the body text. It is created exclusively and linked into place through a directory descriptor, so it never replaces a file. A file system without hard links ends `failed/link_unsupported`; there is no rename fallback.
- Both types are checked before any send (and by `validate`): programs and directories must belong to you or root and not be group or other writable, a note directory may not hold a symlink, may not be `/` or `$HOME`, may not contain a `.claude` component, and may not be or lie inside `~/.claude`, `$CLAUDE_CONFIG_DIR`, `~/.ssh`, `~/.gnupg`, the state directory, the config directory or a transcript root. A failed check is `target_unsafe` (exit 20).
- `publish.targets` runs programs, so it is honored only under a safe config (the ownership rules of Configuration apply).

### What is and is not sent

Sent: the retro's stored summary, findings (id, category, severity, title, detail, evidence refs) and, only when a target includes them, candidates, plus tool-written values (retro id, key, digest hash, timestamps, session and finding counts). Never sent: transcripts, the digest, session ids, project paths, labels, metrics, cost or the scope.

Every model-written string is redacted again, then neutralized by character so that it cannot ping, load, link or open anything when it is posted: every `@` (and its character-reference and fullwidth forms) becomes `[at]`, `<` becomes U+2039, `![` loses its `!`, `://` and `](` are defanged, `www.` loses its dot, a line starting with `/` gets a leading space, and control, bidi and invisible characters become visible `<U+XXXX>` markers. The result is placed in a fenced code block in the body, and the structured fields carry the same text. The stored retro is never changed. Residual cases the pipeline does not cover (bare domain names, a renderer that ends a fence early, `≮` and `≯`) are listed in [Residual risks of publishing](docs/interface.md#residual-risks-of-publishing).

### Preview, confirm, publish

```bash
session-audit retro publish ra-abcd2345 --target team-chat --dry-run
session-audit retro publish ra-abcd2345 --target team-chat
session-audit retro publish ra-abcd2345 --target team-chat --yes --expect-payload 0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef
session-audit retro publish ra-abcd2345 --target team-chat --again --decision-id gate-1
```

- `--target` may be left out only when exactly one target is configured. Only a `done` retro can be published (`not_publishable`, exit 20, otherwise); a superseded one can, with a stderr note.
- `--dry-run` builds the exact payload and prints it with its SHA-256, the pipeline counts and the checks a real run would make. It reads the store read-only and writes nothing: no row, no audit record, no file, no hook, no command.
- **The confirmation** (a terminal on stdin and stderr, no `--yes`) prints the target, the byte count, the full SHA-256, the counts and the exact body as it will be sent, then `Type yes to publish:`. Only `yes` publishes; anything else, an empty line or end of input is exit 2 `confirmation_required` with nothing stored or sent. The payload is then rebuilt inside the claim and sent only when its hash equals the confirmed one (`payload_changed`, exit 20, otherwise).
- **Unattended use** needs two opt-ins: `publish.allow_yes: true` (else exit 20 `unattended_disabled`) and `--yes` together with `--expect-payload SHA256`, the hash a reviewed `--dry-run` printed (else exit 2). Run the preview and the unattended call in the same environment and interpreter: the hash depends on the redaction config, the `redaction.mask_env` values and the Python Unicode database. `--actor` and `--decision-id` are recorded but are claims, not authentication; `publish.allow_yes` is the switch that keeps agents from publishing on their own.
- A pair (retro, target) is published once: a repeat exits 0 with `already` and sends nothing. `--again` publishes a pair again after `published`, or after an earlier `unknown` outcome (`previous_unknown`, exit 20, until you check the target and pass it). `publish.per_day` bounds the sends per local day (`publish_limit`, exit 20).
- `--json` prints the document of [`schemas/cli/retro-publish.json`](schemas/cli/retro-publish.json).

### Publish hooks

`pre-publish` runs after you confirmed (or `--yes` was accepted) and before anything is sent: exit 0 continues, 13 escalates (`canceled/hook_escalated`, exit 13), any other non-zero, a timeout or a spawn failure vetoes (`canceled/hook_vetoed`, exit 11); a vetoed row never gets `send_started_at` and the target is never contacted. `post-publish` runs once for every row this run finished (`published`, `failed`, `unknown` or `canceled`) and cannot undo anything; it does not run for `--dry-run`, `already`, a refusal, or a row whose final write did not happen. Both are listed in [Hooks](#hooks).

### The audit trail

Every publication that reaches the send step appends two records to `audit.jsonl` in the state directory (mode 0600), paired by `attempt_id` (the publication id `pb-xxxxxxxx`): `attempted`, synced to disk before the send (if it cannot be written, nothing is sent), and the outcome (`ok`, `failed` or `unknown`) after it. Records hold ids, hashes, counts, the actor and decision ids, never payload text, `argv`, a path or a `ref`. A row resolved after a crash gets an outcome record with actor `auto:recover`. `audit.jsonl` is never pruned and is evidence against accident, not tamper-evident. `prune` removes `retro_publications` rows older than 400 days, keeping the newest `published` or `unknown` row of every pair whose retro still exists. The schema is [`schemas/audit.json`](schemas/audit.json); `log.jsonl` is not written by publishing.

### Signals

Before the claim a signal exits 128 plus the signal with nothing stored. The first SIGINT, SIGHUP or SIGTERM before the send starts cancels the publication (`canceled/interrupted`, exit 128 plus the signal). After the send starts, a command's process group is ended and the row ends `unknown/interrupted`, while a file write completes; the final write, the outcome record and `post-publish` still run. A second signal unwinds at once: the row stays `sending` and the next run of the pair resolves it. Ctrl-Z does not stop the run from the claim to the final write. A signal that was ignored when the tool started (`nohup`, a background job) stays ignored for the tool; a command or hook it starts still gets the default dispositions.

### Troubleshooting a publication

| Exit | `details.reason` | Meaning and next step |
|---|---|---|
| 1 | | The confirmation or dry-run body could not be shown safely, or standard error is closed; nothing was sent. |
| 2 | `confirmation_required` | No terminal and no `--yes`, or the answer was not `yes`. Also `--yes` without `--expect-payload`, an unknown `--target`, or no `--target` with several configured (`details.field` names the flag). |
| 10 | | Unknown retro, or one `retro show` would refuse. |
| 11 | `hook_vetoed` | A `pre-publish` hook vetoed; nothing was sent. |
| 12 | `publish_failed` | The target definitely received nothing (`not_sent`, `spawn_failed`, `write_failed`, `target_exists`, `lease_lost`, `link_unsupported`). `retryable: true`, except `link_unsupported`: pick a directory on a file system with hard links. |
| 12 | `publish_unknown` | The command may have delivered (`command_failed`, `command_timeout`, `command_signaled`, `output_limit`, `stdin_incomplete`, `interrupted`, `runner_lost`). Not retried automatically: check the target, then `--again`. `runner_lost`: the send happened but its final write failed; the row may stay `sending` and the next run of the pair resolves it. |
| 12 | `store_unwritable` | The attempted audit record or the claim could not be written (nothing was sent, retryable), or the claim could not take the write lock within 5 s (nothing stored). |
| 13 | `hook_escalated` | A `pre-publish` hook asked for a human. |
| 20 | `publish_disabled`, `unattended_disabled`, `not_publishable`, `target_unsafe`, `payload_too_large`, `payload_changed`, `previous_unknown`, `publish_limit`, `already_running`, `config_unsafe`, `store_newer` | A refusal; read `details`. `payload_changed` means the retro, the config or the interpreter changed since the preview: preview again. `already_running` names a live `sending` publication of the pair. |
| 21 | | Ambiguous retro prefix. |
| 128+n | | Interrupted by signal n. |

Limits worth knowing: a command that exits 0 without reading a payload that fits the 64 KiB pipe buffer is still `published` (not detectable: finish delivery before exiting); a command that exits 75 after it delivered produces duplicates the tool cannot detect; a dead `sending` row whose retro has since been deleted is never pruned, so `validate` keeps printing `warning: publish_unknown` for it until a retro with that id exists again or the store is rebuilt (known limitation, harmless otherwise).

## Validate

```bash
session-audit validate
session-audit validate --probe
session-audit validate --json
```

`validate` is offline and read-only: it never writes (one exception: with a `file` publish target configured it creates and removes two temporary `.session-audit-validate-*` files in that target's directory to test hard links; a hard kill in between can leave one or both, which you may delete), migrates, recovers or runs a hook. It prints one `name: ok` or `name: failed (reason)` line per check (`config`, `config_ownership`, `transcript_roots`, `store`, `price_table`, `permission_profile`, `plugin`, `claude_session`, `publish`, and with `--probe` also `probe_kinds`, `probe_sandbox` and `probe_records`) and one `warning: NAME` line per warning. It exits 0 when everything passes, 2 for an invalid config and 12 for a failed check.

Besides `claude-session --version` and reading the crontab, only `--probe` runs programs: it asks claude-session (`kinds --json`) whether the `audit` profile resolves and whether a sandbox is available. Under an unsafe config `--probe` runs nothing and the version check uses the default `claude-session`. Hooks never run. Output carries closed tokens only, never config values or paths.

## Configuration

`~/.config/session-audit/config.yaml` (respecting `XDG_CONFIG_HOME`) plus `config.d/*.yaml` drop-ins, or one file with `--config PATH`. [`config.example.yaml`](config.example.yaml) lists every key with its default, commented; copy only what you want to change. The safe defaults need no configuration. Useful keys: `time_zone`, `prices` (your own price table), `retro.model` (a cheaper model for routine retros), `redaction.mask_env` (names of variables whose values must never reach a digest), `retention.*`, `limits.retros_per_day`, and `publish.*` (targets, `allow_yes`, `per_day`; see Publishing a retro).

`retro run`, `retro resume`, `retro delete`, `retro publish`, `ingest`, `prune`, `rollup` and `cron` refuse to run (exit 20 `config_unsafe`) when the config is a symlink, not yours, or writable by others. Nothing in the example config runs a command by default: hooks, the weekly schedule, extra plugin directories, a custom permission profile and a custom claude-session command are all off.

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

Hooks are commands in the config, run with `/bin/sh -c`, with a JSON payload on stdin. There are five, and their payloads carry ids, counts, hashes and enums, never transcript, model or payload text:

| Hook | Fires | Effect |
|---|---|---|
| `pre-retro` | after the retro row exists, before the session launches | exit 0 continues, 13 escalates (exit 13), any other non-zero vetoes (exit 11) |
| `post-retro` | when a retro reaches `done`, `failed`, `escalated` or `canceled` | cannot undo; failure is a stderr warning |
| `post-attention` | `retro_failed` or `ingest_failing` | cannot undo |
| `pre-publish` | `retro publish`, after the claim and your confirmation, before the `attempted` audit record and the send; never for `--dry-run`, `already` or a refusal | exit 0 continues, 13 escalates (exit 13), any other non-zero, a timeout or a signal vetoes (exit 11); the target is never contacted after a veto |
| `post-publish` | once per publication that reached `published`, `failed`, `unknown` or `canceled`, after its final write | cannot undo; failure is a stderr warning |

Every payload has `tool`, `hook`, `object_type`, `object_id`, `event_id` and `labels`; `labels` is an array of `key=value` strings (always `[]` today, retros and publications have no labels). A publish hook's `object_type` is `publication` and its `object_id` the publication id; it adds the retro id, key, target name and type, `include`, `payload_sha256`, `payload_bytes`, the counts, `again_of`, `actor`, `confirmed` and the `pipeline` counts (`post-publish` also `state` and `reason`). The environment adds `SESSION_AUDIT_HOOK`, `SESSION_AUDIT_ID` and `SESSION_AUDIT_OBJECT_TYPE`. A `pre-publish` hook can return decision ids (recorded in the audit records); there is no way to override an escalation. The shapes are in [`schemas/hooks/`](schemas/hooks/), [Hooks](docs/interface.md#hooks) and [Publish hooks](docs/interface.md#publish-hooks).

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
- **`retro publish` exits non-zero**: the table under Publishing a retro maps every exit and `details.reason` to the next step. After `publish_unknown`, check the target before `--again`; a stale `warning: publish_unknown` from `validate` clears when the pair is published again.
- **Exit 20 `store_newer`**: the store was written by a newer version; upgrade the tool.

The exit codes and refusal reasons are in [`docs/interface.md`](docs/interface.md#exit-codes).

## Safety

A retro session reads only the digest, in a sandbox with no network, no setting sources, an environment allowlist and a permission profile that denies other awkit tools; it runs in claude-session's own session directory. Retro text is untrusted model output and must be fenced by anything that consumes it. See [Safety](docs/interface.md#safety). The one action that sends retro text to a place you chose, `retro publish`, sends only a stored, validated retro, re-redacted and neutralized, to a target you configured, after you confirmed the exact bytes (or, with `publish.allow_yes`, passed the hash of a preview you reviewed); see [Publishing a retro](#publishing-a-retro).

## Residual risks

Redaction is best effort, so a secret in a shape the patterns do not know can reach the digest (the sandbox limits what it can do). Findings are model opinions about untrusted text, and a forged transcript can add sessions with chosen counts. Hooks, a publish command target and the cron env-file are trusted shell, and a published post cannot be taken back (publishing has its own list in [Residual risks of publishing](docs/interface.md#residual-risks-of-publishing)). Transcript format changes in future Claude Code versions can make counts wrong without failing; the session flags `no_usage` and `unknown_line_types` are the signal. The full list is in [Residual risks](docs/interface.md#residual-risks).

## Documentation

- System architecture: [`../awkit-docs/architecture.md`](../awkit-docs/architecture.md) ([published](https://github.com/agent-workflow-kit/awkit-docs/blob/main/architecture.md))
- Tool design guide: [`../awkit-docs/design-guide.md`](../awkit-docs/design-guide.md) ([published](https://github.com/agent-workflow-kit/awkit-docs/blob/main/design-guide.md))
- This tool's design: [`docs/design.md`](docs/design.md)
- This tool's interface: [`docs/interface.md`](docs/interface.md)
- Implementation plan: [`docs/plan.md`](docs/plan.md)

Links into `awkit-docs` assume a sibling clone of that repository.

## License

MIT — see LICENSE.
