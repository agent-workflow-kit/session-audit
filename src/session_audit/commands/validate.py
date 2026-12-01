"""``validate``: check the installation (interface, Commands, ``validate``).

Offline and read-only, except that the publish check creates and removes two dotfiles in each
file target's directory: the store is opened through ``inspect_store`` and the read-only reader
(nothing is created, migrated or recovered), the crontab is only read, no prompt is made and no
hook is ever run. The document is printed on exits 0, 2 and 12 (``run`` returns those codes
itself), also with a config that does not parse: ``store`` and ``claude_session`` then still run
on the built-in defaults.

Nothing the checks read is printed: a check has a name, a flag and a closed reason, a warning is
one closed token.

Exec-bearing config (``harness.claude_session_cmd``, ``harness.agent_spawn_cmd``,
``harness.review_run_cmd``, ``hooks``, ``publish.targets``, ``retro.plugin_dirs``,
``retro.permission_profile``) is
applied by the loader even when the config is unsafe (``ctx.config_issues`` not empty).
``validate`` honors it only while the config is safe: under an unsafe config the ``claude_session``
check runs the default command and ``--probe`` runs nothing. A record source
(``harness.records``, 1.x Record enrichment) is run only under ``--probe`` and only for its
``--version`` (``probe_records``); without ``--probe`` the warning ``records_unusable`` is read from
the stored collection state and nothing is started.
Hooks are never run (a parsed config already holds only well-formed entries).
"""

from __future__ import annotations

import argparse
import errno
import hashlib
import os
import re
import sqlite3
import stat as statmod
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from .. import asversion, lease, plugins, publishtarget, records, rrversion
from ..command import Command, Context
from ..config import (
    DEFAULT_AGENT_SPAWN_CMD,
    DEFAULT_CLAUDE_SESSION_CMD,
    CommandTarget,
    ConfigIssue,
    home_dir,
    profile_issues,
)
from ..csversion import Presence, check_version
from ..errors import CliError
from ..gateway import Gateway
from ..grammar import GrammarError, parse_ingest_every
from ..harness import Invalid, strict_loads
from ..launchplan import PROFILE_RELATIVE, RETRO_KIND
from ..reader import open_root_checked
from ..retroartifact import bundled_marker
from ..retrorecovery import planned
from ..sessionquery import read_store, whole_ms
from ..store import StoreStatus, inspect_store, wal_without_shm
from . import cron, retro_publish

PRICE_MAX_AGE_DAYS = 180
DAY_MS = 86_400_000
HOUR_MS = 3_600_000
MIN_STALE_MS = 24 * HOUR_MS
PROBE_TIMEOUT = 30.0
PROBE_OUTPUT_LIMIT = 1024 * 1024
SKILL_LIMIT = 1024 * 1024
BUNDLED_SKILL = "skills/audit/SKILL.md"
DEFAULT_CS = DEFAULT_CLAUDE_SESSION_CMD
DEFAULT_AS = DEFAULT_AGENT_SPAWN_CMD
UNUSABLE_STATES = (records.ABSENT, records.TOO_OLD, records.FAILED)
SANDBOX_FALLBACK_KIND = "review"  # a sandbox-capable built-in kind

WARNING_ORDER = (
    "price_table_old",
    "migration_pending",
    "root_unusable",
    "ingest_stale",
    "retros_unrecovered",
    "cleanup_incomplete",
    "sandbox_lowered",
    "env_file_unsafe",
    "claude_session_missing",
    "agent_spawn_too_old",
    "publish_unknown",
    "records_unusable",
)


@dataclass
class Report:
    checks: list[tuple[str, str | None]] = field(default_factory=list)
    warnings: set[str] = field(default_factory=set)

    def add(self, name: str, reason: str | None = None) -> None:
        self.checks.append((name, reason))

    def warn(self, name: str) -> None:
        self.warnings.add(name)

    @property
    def ok(self) -> bool:
        return all(reason is None for _, reason in self.checks)

    def document(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "checks": [{"name": n, "ok": r is None, "reason": r} for n, r in self.checks],
            "warnings": [w for w in WARNING_ORDER if w in self.warnings],
        }


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--probe", action="store_true", help="also probe claude-session and the sandbox"
    )


def check(ctx: Context, args: argparse.Namespace) -> None:
    return None


# --- the config checks -------------------------------------------------------------------------


def _config_reason(ctx: Context) -> str | None:
    return "config_invalid" if ctx.config_error is not None else None


def _ownership_reason(issues: tuple[ConfigIssue, ...]) -> str | None:
    return "config_unsafe" if issues else None


def _roots(ctx: Context, report: Report) -> str | None:
    seen: set[tuple[int, int]] = set()
    opened = []
    try:
        for root in ctx.settings.transcript_roots:
            opened.append(open_root_checked(ctx.gateway, root, seen))
        usable = [r for r in opened if r.usable]
        unusable = [r for r in opened if r.reason not in (None, "duplicate")]
    finally:
        for root in opened:
            if root.handle is not None:
                root.handle.close()
    if not usable:
        return "no_readable_roots"
    if unusable:
        report.warn("root_unusable")
    return None


def _price_table(ctx: Context, report: Report) -> None:
    as_of = ctx.settings.prices.as_of
    if as_of is None:
        return
    try:
        age = (ctx.gateway.now().date() - date.fromisoformat(as_of)).days
    except ValueError:
        return
    if age > PRICE_MAX_AGE_DAYS:
        report.warn("price_table_old")


def _is_file(gateway: Gateway, path: str) -> bool:
    try:
        return statmod.S_ISREG(gateway.lstat(path).st_mode)
    except OSError:
        return False


def _permission_profile(ctx: Context, bundled: str | None) -> str | None:
    gateway = ctx.gateway
    configured = ctx.settings.retro.permission_profile
    if configured is None:
        if bundled is None or not _is_file(gateway, os.path.join(bundled, PROFILE_RELATIVE)):
            return "permission_profile_missing"
        return None
    try:
        gateway.lstat(configured)
    except (FileNotFoundError, NotADirectoryError):
        return "permission_profile_missing"
    except OSError as exc:
        if exc.errno == errno.ENAMETOOLONG:
            return "permission_profile_missing"
        return "config_unsafe"
    if profile_issues(gateway, configured, home_dir(os.environ)):
        return "config_unsafe"
    return None


def _marker_matches(gateway: Gateway, bundled: str) -> bool:
    """The bundled marker is ``audit-`` and the first 24 hex digits of the SHA-256 of the skill."""
    try:
        content = gateway.read_file(os.path.join(bundled, BUNDLED_SKILL), SKILL_LIMIT)
    except OSError:
        return False
    if content.truncated or not statmod.S_ISREG(content.stat.st_mode):
        return False
    expected = "audit-" + hashlib.sha256(content.data).hexdigest()[:24]
    return bundled_marker(gateway, bundled) == expected


def _plugin(ctx: Context, bundled: str | None) -> str | None:
    if bundled is None:
        return "plugin_missing"
    settings = ctx.settings.retro
    try:
        choice = plugins.skill_preflight(
            ctx.gateway,
            settings.skill,
            plugin_dirs=settings.plugin_dirs,
            env=os.environ,
            state_directory=ctx.state_path(),
            bundled=bundled,
        )
    except CliError as exc:
        if exc.details.get("reason") == "unsafe_plugin_dir":
            return "unsafe_plugin_dir"
        return "plugin_missing"
    except OSError:
        return "plugin_missing"
    if choice.bundled is not None and choice.found == choice.bundled:
        if not _marker_matches(ctx.gateway, choice.bundled):
            return "plugin_missing"
    return None


# --- the store ---------------------------------------------------------------------------------


@dataclass
class Facts:
    """What the read-only reader found (all False/None without a store)."""

    last_complete: int | None = None
    interval_minutes: int | None = None
    unrecovered: bool = False
    cleanup_incomplete: bool = False
    publish_unknown: bool = False
    records_unusable: bool = False


def _meta(conn: sqlite3.Connection, key: str) -> object:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return None if row is None else row[0]


def _read_facts(ctx: Context) -> Facts:
    """Read the facts the warnings need, in one read transaction. A table a pending migration
    has not created yet is skipped. ``OSError`` (a lease check that cannot answer) and ``CliError``
    propagate."""
    gateway = ctx.gateway
    cutoff = int(gateway.now().timestamp() * 1000) - DAY_MS

    def work(conn: sqlite3.Connection | None) -> Facts:
        facts = Facts()
        if conn is None:
            return facts
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "meta" in tables:
            last = _meta(conn, "last_complete_ingest_at")
            facts.last_complete = whole_ms(last)
            interval = _meta(conn, "ingest_interval")
            if isinstance(interval, str):
                try:
                    facts.interval_minutes = parse_ingest_every(interval).minutes
                except GrammarError:
                    pass
        if "retros" in tables:
            facts.unrecovered = bool(planned(conn, gateway))
        if "retro_sessions" in tables:
            facts.cleanup_incomplete = (
                conn.execute(
                    "SELECT 1 FROM retro_sessions WHERE cleanup_state IN ('pending', 'incomplete') "
                    "AND created_at < ? LIMIT 1",
                    (cutoff,),
                ).fetchone()
                is not None
            )
        if "retro_agents" in tables and not facts.cleanup_incomplete:
            facts.cleanup_incomplete = (
                conn.execute(
                    "SELECT 1 FROM retro_agents WHERE teardown_state = 'pending' "
                    "AND created_at < ? LIMIT 1",
                    (cutoff,),
                ).fetchone()
                is not None
            )
        if "meta" in tables:
            facts.records_unusable = _records_unusable(conn, ctx.settings.harness.records)
        if "retro_publications" in tables:
            facts.publish_unknown = _publish_unknown(conn, gateway)
        return facts

    return read_store(ctx, work)


def _records_unusable(conn: sqlite3.Connection, listed: tuple[str, ...]) -> bool:
    """A source listed in ``harness.records`` whose stored collection state says the last ``ingest``
    could not use it (read from ``meta``; nothing is executed)."""
    stored = records.store_records(conn, listed)
    return any(one["state"] in UNUSABLE_STATES for one in stored.values())


def _publish_unknown(conn: sqlite3.Connection, gateway: Gateway) -> bool:
    """An ``unknown`` publication newer than every ``published`` one of its pair (the rule of
    ``previous_unknown``), or a ``sending`` row whose lease is not live (a run that died)."""
    unknown = conn.execute(
        "SELECT 1 FROM retro_publications u WHERE u.state = 'unknown' AND NOT EXISTS ("
        "SELECT 1 FROM retro_publications p WHERE p.retro_id = u.retro_id AND p.target = u.target "
        "AND p.state = 'published' AND (p.created_at > u.created_at "
        "OR (p.created_at = u.created_at AND p.id > u.id))) LIMIT 1"
    ).fetchone()
    if unknown is not None:
        return True
    for pid, start, expires in conn.execute(
        "SELECT lease_pid, lease_start, lease_expires_at FROM retro_publications "
        "WHERE state = 'sending'"
    ):
        if not lease.is_live(gateway, lease.LeaseState(pid, start, expires)):
            return True
    return False


def _unreadable(ctx: Context, report: Report, exc: CliError) -> None:
    """The ``store`` check failed. The reason stays ``store_unreadable``; a read that a writer
    disturbed (retryable) says so on stderr, because the store itself may be fine."""
    report.add("store", "store_unreadable")
    if exc.details.get("retryable") is True:
        ctx.note("session-audit: the store changed while it was read; run validate again")


def _store(ctx: Context, report: Report) -> Facts | None:
    """The ``store`` check; the facts when the store can be read (None: not readable, or a newer
    one that is never read)."""
    if wal_without_shm(ctx.gateway, ctx.state_path()):
        # Opening it read-only would create a persistent ``-shm``; a writer command recovers it.
        report.add("store", "store_unreadable")
        return None
    try:
        status: StoreStatus = inspect_store(ctx.gateway, ctx.state_path())
    except CliError as exc:
        _unreadable(ctx, report, exc)
        return None
    if status.state == "newer":
        report.add("store", "store_newer")
        return None
    if status.state == "pending":
        report.warn("migration_pending")
    if status.state == "missing":
        report.add("store")
        return Facts()
    try:
        facts = _read_facts(ctx)
    except CliError as exc:
        _unreadable(ctx, report, exc)
        return None
    except (OSError, sqlite3.Error, TypeError, ValueError, OverflowError):
        # A lease whose liveness cannot be read (or whose stored values are not a lease at
        # all) is an error, never a dead holder.
        report.add("store", "store_unreadable")
        return None
    report.add("store")
    return facts


def _publish(ctx: Context, report: Report, invalid: str | None) -> None:
    """The ``publish`` check: the target checks of Retro publish, Targets, on every configured
    target, without starting a command. A ``file`` target's directory is also probed (the one file
    ``validate`` writes). ``target_unsafe`` wins over ``link_unsupported``."""
    targets = ctx.settings.publish.targets
    if invalid is not None:
        report.add("publish", invalid)
        return
    if not targets:
        report.add("publish")
        return
    if ctx.config_issues:
        # ``publish.targets`` is an exec-bearing key: under an unsafe config no target is checked.
        report.add("publish", "config_unsafe")
        return
    home = home_dir(os.environ)
    found: set[str] = set()
    for target in targets.values():
        if isinstance(target, CommandTarget):
            reason = publishtarget.check_command(ctx.gateway, target.argv, home)
        else:
            reason = publishtarget.probe_directory(
                ctx.gateway, target.directory, retro_publish.refused(ctx), home
            )
        if reason is not None:
            found.add(reason)
    reason = "target_unsafe" if "target_unsafe" in found else next(iter(found), None)
    report.add("publish", reason)


def _warn_retro_state(report: Report, facts: Facts | None) -> None:
    if facts is None:
        return
    if facts.publish_unknown:
        report.warn("publish_unknown")
    if facts.records_unusable:
        report.warn("records_unusable")
    if facts.unrecovered:
        report.warn("retros_unrecovered")
    if facts.cleanup_incomplete:
        report.warn("cleanup_incomplete")


# --- the crontab -------------------------------------------------------------------------------

_ENV_PREFIX = re.compile(r"\S+ \S+ \S+ \S+ \S+ \. '")


def env_file_of(line: str) -> str | None:
    """The env file a retro line of the managed block sources: ``<5 fields> . '<path>' && ...``
    where the path is POSIX single-quoted by ``cron.quote``."""
    found = _ENV_PREFIX.match(line)
    if found is None:
        return None
    index = found.end()
    parts: list[str] = []
    while True:
        end = line.find("'", index)
        if end < 0:
            return None
        parts.append(line[index:end])
        if line.startswith("'\"'\"'", end):
            parts.append("'")
            index = end + 5
            continue
        return "".join(parts) if line.startswith(" && ", end + 1) else None


def _managed_block(gateway: Gateway) -> list[str] | None:
    try:
        return cron.split_crontab(cron.read_crontab(gateway)).block
    except CliError:
        return None  # no crontab, one that cannot be read, or a malformed block: no block known


def _crontab_warnings(ctx: Context, report: Report, facts: Facts | None) -> None:
    block = _managed_block(ctx.gateway)
    if block is None:
        return
    for line in block[1:-1]:
        path = env_file_of(line)
        if path is None:
            continue
        try:
            cron.check_env_file(ctx.gateway, path)
        except (CliError, OSError):
            report.warn("env_file_unsafe")
    if facts is None:
        return
    interval = facts.interval_minutes or 0
    threshold = max(MIN_STALE_MS, 2 * interval * 60_000)
    now = int(ctx.gateway.now().timestamp() * 1000)
    if facts.last_complete is None or now - facts.last_complete > threshold:
        report.warn("ingest_stale")


# --- claude-session ----------------------------------------------------------------------------


def _claude_session(ctx: Context, report: Report, command: str) -> None:
    check_ = check_version(ctx.gateway, command)
    mode = ctx.settings.harness.enabled
    if check_.presence is Presence.OK:
        report.add("claude_session")
    elif check_.presence is Presence.MISSING:
        if mode == "on":
            report.add("claude_session", "claude_session_missing")
        else:
            report.add("claude_session")
            if mode == "auto" and ctx.settings.schedule.retro is not None:
                report.warn("claude_session_missing")
    else:  # too old, an unparsable first line or a failed call: not a usable claude-session
        report.add("claude_session", "claude_session_too_old")


def _agent_spawn(ctx: Context, report: Report, command: str) -> None:
    """The ``agent_spawn_too_old`` warning: only when the build names a ``MIN_AS`` and agent-spawn
    is installed, for a version below it, an unparseable first line, ``0.0.0`` or a failed call.
    It never affects ``ok``, and nothing agent-spawn printed is shown."""
    if not asversion.available():
        return
    check_ = asversion.check_version(ctx.gateway, command)
    if check_.presence not in (Presence.OK, Presence.MISSING):
        report.warn("agent_spawn_too_old")


def _profiles(result_ok: bool, text: str) -> dict[str, dict[str, Any]] | None:
    """The non-fallback profiles (by name) of a ``kinds --json`` document when it is usable and
    holds the ``audit`` profile: strict JSON, a claude that was found and is new enough."""
    if not result_ok:
        return None
    try:
        document = strict_loads(text)
    except Invalid:
        return None
    if not isinstance(document, dict):
        return None
    resolved = document.get("claude_bin_resolved")
    if not isinstance(resolved, str) or not resolved:
        return None
    if document.get("claude_version_ok") is not True:
        return None
    kinds = document.get("kinds")
    if not isinstance(kinds, list):
        return None
    found: dict[str, dict[str, Any]] = {}
    for one in kinds:
        if (
            isinstance(one, dict)
            and one.get("fallback") is False
            and isinstance(one.get("name"), str)
        ):
            found.setdefault(one["name"], one)
    return found if RETRO_KIND in found else None


def _sandbox_available(profiles: dict[str, dict[str, Any]]) -> bool | None:
    """``sandbox_available`` of the ``audit`` profile; null when its sandbox is off (a stock
    install), then the same field of the sandbox-capable built-in ``review`` profile."""
    for name in (RETRO_KIND, SANDBOX_FALLBACK_KIND):
        available = profiles.get(name, {}).get("sandbox_available")
        if isinstance(available, bool):
            return available
    return None


def _probe(ctx: Context, report: Report) -> None:
    if ctx.config_error is not None:
        reason: str | None = "config_invalid"
    elif ctx.config_issues:
        reason = "config_unsafe"  # exec-bearing config is not honored: nothing is run
    else:
        reason = None
    if reason is not None:
        report.add("probe_kinds", reason)
        report.add("probe_sandbox", reason)
        return
    result = ctx.gateway.run(
        [ctx.settings.harness.claude_session_cmd, "kinds", "--json"],
        timeout=PROBE_TIMEOUT,
        stdout_limit=PROBE_OUTPUT_LIMIT,
    )
    profiles = _profiles(result.ok, result.stdout)
    if profiles is None:
        report.add("probe_kinds", "probe_failed")
        report.add("probe_sandbox", "probe_failed")
        return
    report.add("probe_kinds")
    sandbox = ctx.settings.retro.sandbox
    available = _sandbox_available(profiles)
    if sandbox == "off" or available is True:
        report.add("probe_sandbox")
    elif sandbox == "preferred":
        report.add("probe_sandbox")  # without a sandbox the run is lowered, which is allowed
    elif available is False:
        report.add("probe_sandbox", "sandbox_unavailable")
    else:
        report.add("probe_sandbox", "probe_failed")


def _probe_records(ctx: Context, report: Report) -> None:
    """The informational ``probe_records`` check: each listed source's ``--version`` must start and
    reach its floor, else ``records_unusable``. Always ``ok``: no record state changes ``ok`` or
    the exit code. Under an unsafe config (exec-bearing commands are not honored) nothing is run."""
    listed = ctx.settings.harness.records
    if not listed:  # a config that does not parse leaves the default settings: nothing listed
        return
    report.add("probe_records")
    if ctx.config_issues:
        return
    harness = ctx.settings.harness
    for source in listed:
        if source == records.AGENT_SPAWN:
            found = asversion.check_version(
                ctx.gateway, harness.agent_spawn_cmd, asversion.MIN_AS_RECORDS
            )
        else:
            found = rrversion.check_version(ctx.gateway, harness.review_run_cmd)
        if found.presence is not Presence.OK:
            report.warn("records_unusable")


# --- the command -------------------------------------------------------------------------------


def build_report(ctx: Context, args: argparse.Namespace) -> Report:
    report = Report()
    broken = ctx.config_error is not None
    invalid = "config_invalid" if broken else None
    report.add("config", _config_reason(ctx))
    report.add("config_ownership", _ownership_reason(ctx.config_issues))

    report.add("transcript_roots", invalid or _roots(ctx, report))
    facts = _store(ctx, report)
    report.add("price_table", invalid)
    if not broken:
        _price_table(ctx, report)
    bundled = None if broken else plugins.bundled_plugin_dir(ctx.gateway)
    report.add("permission_profile", invalid or _permission_profile(ctx, bundled))
    report.add("plugin", invalid or _plugin(ctx, bundled))
    # An unsafe config's own claude-session command is never run.
    command = ctx.settings.harness.claude_session_cmd if not ctx.config_issues else DEFAULT_CS
    _claude_session(ctx, report, command)
    spawn = ctx.settings.harness.agent_spawn_cmd if not ctx.config_issues else DEFAULT_AS
    _agent_spawn(ctx, report, spawn)
    _publish(ctx, report, invalid)
    if args.probe:
        _probe(ctx, report)
        _probe_records(ctx, report)

    _warn_retro_state(report, facts)
    if not broken and ctx.settings.retro.sandbox != "required":
        report.warn("sandbox_lowered")
    _crontab_warnings(ctx, report, facts)
    return report


def run(ctx: Context, args: argparse.Namespace) -> int:
    report = build_report(ctx, args)
    document = report.document()
    if ctx.json:
        ctx.emit_json(document)
    else:
        for name, reason in report.checks:
            ctx.say(f"{name}: ok" if reason is None else f"{name}: failed ({reason})")
        for warning in document["warnings"]:
            ctx.say(f"warning: {warning}")
    if ctx.config_error is not None:
        return 2
    return 0 if report.ok else 12


COMMANDS = (
    Command(
        ("validate",),
        "check config, store, roots and claude-session",
        add_arguments,
        check,
        run,
        requires_config=False,
    ),
)
