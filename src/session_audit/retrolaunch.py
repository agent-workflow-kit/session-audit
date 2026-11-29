"""``retro run`` steps 13 to 16: the row, the ``pre-retro`` hook, the files, ``start``, the adopting
``exec``, the outcome mapping, the final state, cleanup and ``post-retro`` (issue #26).

The flow (every state write is a compare-and-set on the lease, ``retrostate.Retro.write``):

13. ``retrostate.insert_retro``: one ``BEGIN IMMEDIATE`` repeats step 10 and inserts the row
    (``digesting``). From here the lease is renewed by a thread until the retro is final, cleaned
    up and its post hooks ran; no write lock is held across a claude-session call or a hook.
14. The digest files (``digest.md``, ``manifest.json``, ``context.json``) are written and the row
    takes ``run_token``, ``digest_sha256`` and ``context_sha256`` (``retrofiles``,
    ``retrocontext``; a file that cannot be written ends ``failed/session_not_started``, exit 12
    ``store_unwritable``, with no hook run and nothing to refund); then ``pre-retro``: allow
    continues, escalate is ``escalated/hook_escalated`` (exit 13), a veto is
    ``canceled/hook_vetoed`` (exit 11); both fire ``post-retro`` once.
15. ``retro_starts`` row (``retro_resume_starts`` for a later attempt) and state ``running`` in
    one transaction, then the prompt file. A prompt that cannot be written ends ``failed/
    session_not_started`` (exit 12 ``store_unwritable``), refunds the start and keeps the digest.
    The digest directory is removed only for a retro that ends ``canceled`` with no recorded
    session; ``failed`` and ``escalated`` retros keep it until ``retention.digests``.
16. ``start --json`` (recorded before anything can write a transcript), the adopting ``exec`` with
    ``--outcome-file`` under the overall deadline, ``collect``, the Outcome mapping
    (``retrooutcome``), the sandbox rule, the artifact check (``retroartifact``), the final state,
    ``cleanup`` of the recorded session (``retrocleanup``: forget, purge check, transcripts and
    local files), ``post-retro`` and, for ``failed``, ``post-attention``.

What claude-session printed is parsed strictly; anything outside the mapping is
``claude_session_error``. A malformed id or directory records nothing and calls neither ``forget``
nor ``stop``. Untrusted text never reaches argv or the environment: the prompt and the inputs are
files.

Signals (#28). ``run_launch`` defers the first SIGHUP, SIGINT or SIGTERM (``interrupt.Signals``)
from step 13 on: the handler only records it, so a signal never lands inside a transaction, a
compare-and-set or a ``finally`` block, and the Launcher polls it at its safe points. What happens
per phase is the table in ``docs/design.md`` (Signals); in short: a signal before the row is an
exit by signal with nothing stored; during the ``pre-retro`` hook the hook's group is ended, during
``start`` the call finishes and the recorded session is stopped, during ``exec`` the same signal is
forwarded once to the exec child (``Gateway.spawn`` handle), then after ``FORWARD_WAIT`` the session
is stopped by its recorded id; every one of them then collects, ends ``canceled/interrupted``,
cleans up, fires ``post-retro`` once and exits 128 + the signal. A second signal raises
``Interrupted`` at once: the lease is released (compare-and-set) and recovery finishes the rest.
A process that dies or is interrupted leaves the row in the state of its last write;
``retrostate`` lists the states ``retrorecovery`` (#27) handles. On an exception the lease is
released so recovery can take the row at once.
"""

from __future__ import annotations

import hashlib
import os
import stat as statmod
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from . import (
    asversion,
    errors,
    fencing,
    hooks,
    launchplan,
    redact,
    retro,
    retroartifact,
    retrocontext,
    retrofiles,
    retroresume,
)
from .command import Context
from .config import home_dir, profile_issues
from .fencing import FencedDigest
from .gateway import CallResult, CallStatus, ProcessHandle
from .harness import Invalid
from .interrupt import Interrupted, Signals
from .retro import Prepared
from .retroartifact import ArtifactContext, validate_and_store_artifact
from .retrocleanup import (
    OUTPUT_LIMIT,
    cleanup,
    cleanup_agent,
    collect,
    load_agent_row,
    load_session_row,
    stop_session,
)
from .retrofiles import FilesError, RunFiles
from .retrooutcome import (
    Collected,
    Mapped,
    Outcome,
    Started,
    launch_failed_id,
    map_exec,
    map_start,
    names_a_malformed_id,
    parse_outcome,
    parse_start,
    single_csession_id,
    validated_session,
)
from .retrostate import Inserted, Retro, Reused, insert_retro, scope_object
from .retroview import load_retro
from .sessionquery import read_store

__all__ = [
    "CLEANUP_BOUND",
    "END_GRACE",
    "EXEC_SLACK",
    "FORWARD_WAIT",
    "START_TIMEOUT",
    "STOP_WAIT",
    "TERM_WAIT",
    "run_launch",
    "run_resume",
]

START_TIMEOUT = 120.0  # ``start`` (Retro launch item 6)
EXEC_SLACK = 600.0  # the deadline is the exec spawn plus the retro timeout plus 10 minutes
TERM_WAIT = 30.0  # the exec child gets SIGTERM, then this long, then SIGKILL on its group
FORWARD_WAIT = 30.0  # after the forwarded signal the exec child has this long, then ``stop``
STOP_WAIT = 15.0  # after ``stop`` (its 5 s grace and some) the exec child's group is ended
END_GRACE = 5.0  # the SIGTERM of that group, then this long, then SIGKILL
EXEC_POLL = 0.1  # how often the wait for exec looks at the signals and the lease
CLEANUP_BOUND = (
    30.0  # the cleanup goes on this long after the signal or its start, whichever is later
)
OUTCOME_FILE_LIMIT = 1024 * 1024


class _SessionTaken(Exception):
    """``start`` named a session id that another retro already recorded: not ours to touch."""


@dataclass
class _Session:
    csession_id: str
    csession_dir: str
    project_dir: str


@dataclass
class _Identity:
    """What the rest of an attempt needs of its run files: the identity echoes, the tool-written
    figures of the artifact check and where the input files are. A run builds it from the digest it
    just fenced, a resume from the stored files it just checked."""

    run_token: str
    digest_sha256: str
    digest_bytes: int
    manifest: dict[str, Any]
    metrics: dict[str, int | float]
    skipped: list[dict[str, str]]
    digest_path: str
    manifest_path: str


Session = _Session  # the interactive path (``retrointeractive``) records the same row


def run_launch(
    ctx: Context,
    args: Any,
    prepared: Prepared,
    launch: launchplan.Launch,
    plan: launchplan.LaunchPlan,
    *,
    on_reused: Callable[[dict[str, Any]], None],
    on_done: Callable[[dict[str, Any]], None] | None = None,
) -> int:
    """Steps 13 to 16. Returns the exit code (0, or an exit by signal) and raises ``CliError`` for
    every other exit. ``on_reused`` prints a stored retro that step 13 found."""
    profile = ctx.settings.retro.permission_profile
    if profile is not None and profile_issues(ctx.gateway, profile, home_dir(os.environ)):
        raise errors.CliError(
            "refused",
            "the permission profile file is unsafe",
            details={"reason": "config_unsafe", "field": "retro.permission_profile"},
            hint="Its file and directories must be yours and not group or other writable.",
        )
    store = ctx.store()
    signals = ctx.interrupts or Signals()
    with signals.defer():
        try:
            inserted = insert_retro(ctx, store, args, prepared)
        except errors.CliError:
            signals.raise_if_pending()  # a signal in step 13 that stored nothing: exit by signal
            raise
        if isinstance(inserted, Reused):
            signals.raise_if_pending()  # interrupted at step 13: nothing is printed
            on_reused(inserted.retro)
            return 0
        assert isinstance(inserted, Inserted)
        return _drive(
            ctx,
            inserted.retro,
            on_done,
            lambda: Launcher(ctx, args, prepared, launch, plan, inserted.retro),
        )


def run_resume(
    ctx: Context,
    args: Any,
    prepared: retroresume.ResumePrepared,
    launch: launchplan.Launch,
    plan: launchplan.LaunchPlan,
    snapshot: retroresume.Snapshot,
    *,
    on_done: Callable[[dict[str, Any]], None] | None = None,
) -> int:
    """R12 to R16 of ``retro resume``: the transition of ``retroresume.begin_attempt`` (the archive
    of the current attempt, the new attempt's row and lease), then the same launcher as a run,
    which first checks the stored run files again (R13). Returns the exit code and raises
    ``CliError`` for every other exit."""
    profile = ctx.settings.retro.permission_profile
    if profile is not None and profile_issues(ctx.gateway, profile, home_dir(os.environ)):
        raise errors.CliError(
            "refused",
            "the permission profile file is unsafe",
            details={"reason": "config_unsafe", "field": "retro.permission_profile"},
            hint="Its file and directories must be yours and not group or other writable.",
        )
    store = ctx.store()
    signals = ctx.interrupts or Signals()
    with signals.defer():
        try:
            row = retroresume.begin_attempt(ctx, store, snapshot)
        except errors.CliError:
            signals.raise_if_pending()  # a signal at R12 that stored nothing: exit by signal
            raise
        return _drive(
            ctx,
            row,
            on_done,
            lambda: Launcher(ctx, args, prepared, launch, plan, row, resume=prepared.facts),
        )


def _drive(
    ctx: Context,
    row: Retro,
    on_done: Callable[[dict[str, Any]], None] | None,
    make: Callable[[], Launcher],
) -> int:
    """Run the launcher under the row's lease (a lease that is lost or an exception releases it so
    recovery can take the row at once), then print the stored retro of a ``done`` run."""
    with row.lease:
        try:
            code = make().run()
        except BaseException:
            row.release()  # compare-and-set; housekeeping may take the row at once
            raise
    if code == 0 and on_done is not None and row.state == "done":
        finished = _read_back(ctx, row.id)
        if finished is None:
            ctx.note("session-audit: warning: the stored retro could not be read back")
        else:
            on_done(finished)
    return code


def _read_back(ctx: Context, retro_id: str) -> dict[str, Any] | None:
    """The stored retro of a run that is already ``done``, read without the write lock. ANY
    failure is None: it must never change the exit code of a retro that is done."""
    try:
        return read_store(ctx, lambda conn: None if conn is None else load_retro(conn, retro_id))
    except Exception:
        return None


class Launcher:
    def __init__(
        self,
        ctx: Context,
        args: Any,
        prepared: Prepared | retroresume.ResumePrepared,
        launch: launchplan.Launch,
        plan: launchplan.LaunchPlan,
        row: Retro,
        resume: retroresume.RowFacts | None = None,
    ) -> None:
        self.ctx = ctx
        self.gw = ctx.gateway
        self.args = args
        # a ``retro resume`` attempt (``retroresume.ResumePrepared``): the stored run files replace
        # step 14, ``resume`` holds the row facts they are checked against
        self.prepared: Prepared | retroresume.ResumePrepared = prepared
        self.resume = resume
        self.stored: retroresume.StoredRun | None = None
        self.launch = launch
        self.plan = plan
        self.row = row
        self.state_dir = ctx.state_path()
        self.command = ctx.settings.harness.claude_session_cmd
        self.sessions_root = os.path.dirname(os.path.dirname(plan.cwd))
        self.signals = ctx.interrupts or Signals()
        self.session: _Session | None = None
        # the csession id ``claude-session status`` showed with this retro's labels (interactive
        # mode); any other recorded id is verified again by its cleanup
        self.confirmed_csid: str | None = None
        self.files: RunFiles | None = None
        self.hook = hooks.HookOutcome()
        self.fenced: FencedDigest | None = None
        self.run_token: str | None = None
        self.identity: _Identity | None = None
        # ``digests/<id>/`` is this attempt's to remove when the retro ends ``canceled`` with no
        # recorded session: the files step 14 wrote, or the stored files a resume validated (set
        # only after its run files check passed, so a directory that failed it is never removed)
        self.digest_owned = False
        self.reached_running = False  # step 15 wrote ``running``: the hook's ids were logged then

    # -- steps 14 and 15 ------------------------------------------------------------------

    def run(self) -> int:
        row, ctx, gw = self.row, self.ctx, self.gw
        if self.resume is not None:
            early = self._resume_files()
        elif self.signals.pending:  # a signal during step 13: the row exists, nothing else does
            return self._canceled(delete_files=True)
        else:
            early = self._write_files()
        if early is not None:
            return early
        identity = self.identity
        assert identity is not None
        self.hook = self._pre_retro(identity)
        row.lease.raise_if_lost()
        if self.signals.pending:  # the hook was ended by the signal (or the signal came after it)
            return self._canceled(delete_files=True)
        if self.hook.decision is hooks.Decision.VETO:
            return self._end(Mapped("canceled", "hook_vetoed", 11), delete_files=True)
        if self.hook.decision is hooks.Decision.ESCALATE:
            return self._end(Mapped("escalated", "hook_escalated", 13), delete_files=True)
        self._mark_running()
        try:
            if self.resume is not None:
                # the earlier attempt's prompt directory and outcome file (``write_prompt_file``
                # refuses a directory that exists): removed first, and only when provably gone
                if not retrofiles.delete_local(gw, self.state_dir, row.id):
                    raise FilesError("a file of an earlier attempt cannot be removed")
            prompt = retrofiles.write_prompt_file(
                gw,
                self.state_dir,
                row.id,
                retrofiles.prompt_text(row.id, identity.run_token, identity.digest_sha256),
            )
        except FilesError as exc:
            if self.signals.pending:  # a signal wins over the error
                return self._canceled(refund=True, delete_files=False)
            ctx.note("session-audit: error: the retro's files cannot be written")
            return self._end(
                Mapped(
                    "failed",
                    "session_not_started",
                    12,
                    retryable=exc.retryable,
                    error_reason="store_unwritable",
                ),
                refund=True,
                # write_prompt_file removed what it created; a path it refused is not ours to
                # delete; the digest stays (the retro can be resumed)
                delete_files=False,
            )
        self.files = RunFiles(
            prompt,
            identity.digest_path,
            identity.manifest_path,
            retrofiles.outcome_path(self.state_dir, row.id),
        )
        row.lease.raise_if_lost()
        if self.signals.pending:  # canceled before ``start``: the model was never reached
            return self._canceled(refund=True, delete_files=True)
        return self._launch()

    def _write_files(self) -> int | None:
        """Step 14 of a run: the token, the fence, the three files and the identity columns. None
        when it went on, else the exit code the run ends with."""
        row, ctx, gw = self.row, self.ctx, self.gw
        prepared = self.prepared
        assert isinstance(prepared, Prepared)
        run_token = gw.token_urlsafe(24)
        fenced = fencing.finish_digest(
            prepared.digest, row.id, run_token, gw, prepared.csession_ids
        )
        if fenced.section_hashes != prepared.hashes:
            raise errors.CliError("internal", "the digest sections changed after the key")
        retrofiles.check_digest_hash(fenced)
        self.fenced, self.run_token = fenced, run_token
        metrics = retroartifact.digest_metrics(prepared.digest)
        skipped = retroartifact.digest_skipped(prepared.digest)
        context = retrocontext.build_context(
            row.id, fenced, marker=self._expected_marker(), metrics=metrics, skipped=skipped
        )
        try:
            digest_files = retrofiles.write_digest_files(
                gw, self.state_dir, row.id, fenced, context.data
            )
        except FilesError as exc:
            if self.signals.pending:  # a signal wins over the error
                return self._canceled(delete_files=False)
            ctx.note("session-audit: error: the retro's files cannot be written")
            return self._end(
                Mapped(
                    "failed",
                    "session_not_started",
                    12,
                    retryable=exc.retryable,
                    error_reason="store_unwritable",
                ),
                # write_digest_files removed what it created; a path it refused is not ours
                delete_files=False,
            )
        self.digest_owned = True
        # the identity columns are written with the files, before the hook: a retro that ends at
        # its hook (or crashes in ``digesting``) keeps a digest the row anchors (a resume reads it)
        try:
            row.set_columns(
                {
                    "run_token": run_token,
                    "digest_sha256": fenced.digest_sha256,
                    "context_sha256": context.sha256,
                }
            )
        except BaseException:
            # the row does not anchor the directory (lease lost, disk error): it is this call's
            # own, so it goes before the exception does
            retrofiles.remove_digest(gw, self.state_dir, row.id)
            raise
        self.identity = _Identity(
            run_token,
            fenced.digest_sha256,
            len(fenced.digest_bytes),
            fenced.manifest,
            metrics,
            skipped,
            digest_files.digest,
            digest_files.manifest,
        )
        return None

    def _resume_files(self) -> int | None:
        """R13 of a resume: the run files check again, now under the lease (the files were checked
        at R9, before the row changed hands). A refusal ends the attempt ``failed/
        session_not_started`` with exit 20 and the reason of the check, an I/O error with exit 12
        ``store_unwritable``; a signal wins over either. Passing makes the stored digest this
        attempt's to remove should the retro end ``canceled`` before a session."""
        assert self.resume is not None
        try:
            stored = retroresume.check_run_files(
                self.gw, self.state_dir, self.resume, marker=self._expected_marker()
            )
        except retroresume.RunFilesError as exc:
            if self.signals.pending:
                return self._canceled(delete_files=False)
            return self._end(
                Mapped("failed", "session_not_started", 20, error_reason=exc.reason),
                delete_files=False,
            )
        except FilesError as exc:
            if self.signals.pending:
                return self._canceled(delete_files=False)
            self.ctx.note("session-audit: error: the retro's files cannot be read")
            return self._end(
                Mapped(
                    "failed",
                    "session_not_started",
                    12,
                    retryable=exc.retryable,
                    error_reason="store_unwritable",
                ),
                delete_files=False,
            )
        self.digest_owned = True
        self.stored = stored
        self.run_token = stored.run_token
        self.identity = _Identity(
            stored.run_token,
            stored.digest_sha256,
            stored.digest_bytes,
            stored.manifest,
            stored.metrics,
            stored.skipped,
            stored.digest_path,
            stored.manifest_path,
        )
        if self.signals.pending:  # a signal since the transition: the hook never starts
            return self._canceled(delete_files=True)
        return None

    def _pre_retro(self, identity: _Identity) -> hooks.HookOutcome:
        if self.signals.pending:  # a signal since the top of ``run``: the hook is never started
            return hooks.HookOutcome()
        prepared = self.prepared
        if isinstance(prepared, Prepared):
            scope, sessions, items = (
                scope_object(self.args, prepared),
                prepared.kept,
                prepared.digest.items_kept,
            )
        else:  # a resume: the stored values
            scope, sessions, items = prepared.scope, prepared.kept, prepared.items
        payload = hooks.pre_retro_payload(
            self.gw,
            retro_id=self.row.id,
            scope=scope,
            sessions=sessions,
            digest_bytes=identity.digest_bytes,
            items=items,
            skill=prepared.skill,
            model=prepared.model,
            key=prepared.key,
            max_turns=self.launch.max_turns,
            timeout_seconds=int(self.launch.timeout.total_seconds()),
            mode=prepared.mode,
            attempt=self.row.attempt,
        )
        # a signal ends the hook's group (SIGTERM, 5 s, KILL); one already pending starts none
        with self.signals.watch(preset=True) as cancel:
            outcome = hooks.run_hooks(
                self.gw,
                self.ctx.settings.hooks,
                payload,
                flag_decision_ids=tuple(self.args.decision_id or ()),
                cancel=cancel,
            )
        for line in hooks.warning_text(outcome, hooks.PRE_RETRO):
            self.ctx.note(f"session-audit: {line}")
        return outcome

    def _mark_running(self) -> None:
        """Step 15: the start row and state ``running`` in one transaction. Attempt 1 counts in
        ``retro_starts``; a later attempt (``retro resume``, #44) in ``retro_resume_starts``."""
        now = self.gw.now()
        day = retro.day_of(self.ctx, now)
        row = self.row

        def starts(conn: Any) -> None:
            if row.attempt == 1:
                conn.execute(
                    "INSERT INTO retro_starts (day, retro_id) VALUES (?, ?)", (day, row.id)
                )
            else:
                conn.execute(
                    "INSERT INTO retro_resume_starts (day, retro_id, attempt) VALUES (?, ?, ?)",
                    (day, row.id, row.attempt),
                )

        row.write(
            "running",
            columns={"started_at": int(now.timestamp() * 1000)},
            also=starts,
            decision_ids=self.hook.decision_ids,
            output_ignored=self.hook.output_ignored,
        )
        self.reached_running = True

    # -- step 16 --------------------------------------------------------------------------

    def _launch(self) -> int:
        assert self.files is not None
        if self.prepared.mode == "interactive":
            if self.resume is not None:  # pragma: no cover - refused at R7 until PR 3
                raise errors.CliError("internal", "an interactive resume is not supported yet")
            # TODO(#44): PR 3 runs 16a to 16d for a resume (the staged-input hash check of R16
            # goes after 16a)
            # 16a to 16c: the deferred launch, the bind check, ``place --wait`` (the module imports
            # this one for its constants, so it is imported here)
            from .retrointeractive import Interactive

            return Interactive(self).run_all()
        files = self.files
        flags = launchplan.launch_flags(
            self.launch,
            self.row.id,
            prompt_file=files.prompt,
            input_files=[files.digest, files.manifest],
        )
        result = self.gw.run(
            [self.command, "start", *flags, "--json"],
            timeout=START_TIMEOUT,
            stdout_limit=OUTPUT_LIMIT,
        )
        started, mapped = self._after_start(result)
        if self.signals.pending:
            # The start call finished (it is not interrupted); the session it allocated, when it
            # is recorded, is stopped by its id, and the retro ends canceled before any exec.
            if self.session is not None:
                stop_session(self.ctx, self.session.csession_id)
            return self._canceled(refund=True, delete_files=self.session is None)
        if mapped is not None:
            return self._end(mapped, refund=True, delete_files=self.session is None)
        assert started is not None
        if self.resume is not None and not self._staged_inputs_unchanged():
            # R16: the stored files could have been swapped between R13 and claude-session's
            # staging; the session never ran, so the start is refunded
            stop_session(self.ctx, started.csession_id)
            self.ctx.note("session-audit: error: the staged inputs differ from the stored files")
            return self._end(
                Mapped("failed", "session_not_started", 12), refund=True, delete_files=False
            )
        return self._exec(started)

    def _staged_inputs_unchanged(self) -> bool:
        """The inputs claude-session staged in the new session (``inputs/1/digest.md`` and
        ``manifest.json``) are the stored ones: size and SHA-256 equal those of the run context. A
        file that cannot be read as a regular file of this user is a change."""
        assert self.session is not None and self.identity is not None and self.stored is not None
        stored = self.stored
        for name, size, sha in (
            ("digest.md", stored.digest_bytes, stored.digest_sha256),
            ("manifest.json", stored.manifest_bytes, stored.manifest_sha256),
        ):
            path = os.path.join(self.session.csession_dir, "inputs", "1", name)
            try:
                content = self.gw.read_file(path, size)
            except OSError:
                return False
            info = content.stat
            if (
                content.truncated
                or not statmod.S_ISREG(info.st_mode)
                or info.st_uid != self.gw.uid()
                or len(content.data) != size
                or hashlib.sha256(content.data).hexdigest() != sha
            ):
                return False
        return True

    def _after_start(self, result: CallResult) -> tuple[Started | None, Mapped | None]:
        """Record the session ``start`` allocated (when its id, directory and project directory
        name are valid) and map a ``start`` that did not succeed. Nothing is recorded, forgotten
        or stopped for an id, directory or name that fails ``validated_session``."""
        error = Mapped("failed", "claude_session_error", 12)
        started: Started | None = None
        failed: tuple[str, str, int | None] | None = None
        if result.exit_is(0):
            try:
                started = parse_start(result.stdout)
            except Invalid:
                started = None  # the one id token of the output may still be cleaned up below
                if names_a_malformed_id(result.stdout):
                    self.ctx.note("session-audit: warning: claude-session printed no usable id")
                    return None, error
        elif result.exit_is(12):
            failed = launch_failed_id(result.stdout)
        # The document, else the launch_failed envelope, else the one distinct id token of the
        # output (a start that timed out, failed some other way or printed a document that does not
        # parse may still have printed its id: it is validated, recorded and forgotten like any).
        if started is not None:
            csid = started.csession_id
        elif failed is not None:
            csid = failed[0]
        else:
            csid = single_csession_id(result.stdout, result.stderr)
        if csid is None:
            if result.exit_is(0):
                self.ctx.note("session-audit: warning: claude-session printed no usable id")
            return None, error
        directory = (
            started.csession_dir if started is not None else os.path.join(self.sessions_root, csid)
        )
        checked = validated_session(csid, directory, self.sessions_root)
        if checked is None or not self._record(_Session(*checked)):
            self.ctx.note("session-audit: warning: claude-session printed an id that was refused")
            return None, error
        if started is not None:
            return (started, None) if self._adoptable(started) else (None, error)
        return None, map_start(result, launch_failed=failed)

    def _adoptable(self, started: Started) -> bool:
        """The ``argv`` of ``start`` must be exactly ``<path> exec --session-id <id> --run <n>``."""
        return list(started.argv[1:]) == [
            "exec",
            "--session-id",
            started.csession_id,
            "--run",
            str(started.run),
        ]

    def _record(self, session: _Session) -> bool:
        """One transaction: ``retros.csession_id`` and the ``retro_sessions`` row (cleanup
        ``pending``). False (and nothing written) when the id belongs to another retro."""
        now = int(self.gw.now().timestamp() * 1000)
        private = os.path.join(os.path.dirname(self.sessions_root), "private", session.csession_id)

        def insert(conn: Any) -> None:
            if conn.execute(
                "SELECT 1 FROM retro_sessions WHERE csession_id = ?", (session.csession_id,)
            ).fetchone():
                raise _SessionTaken
            conn.execute(
                "INSERT INTO retro_sessions (csession_id, retro_id, csession_dir, private_dir, "
                "project_dir, cleanup_state, created_at) VALUES (?, ?, ?, ?, ?, 'pending', ?)",
                (
                    session.csession_id,
                    self.row.id,
                    session.csession_dir,
                    private,
                    session.project_dir,
                    now,
                ),
            )

        try:
            self.row.write("running", columns={"csession_id": session.csession_id}, also=insert)
        except _SessionTaken:
            return False
        self.session = session
        return True

    def _exec(self, started: Started) -> int:
        assert self.session is not None and self.files is not None
        csid = self.session.csession_id
        deadline = self.launch.timeout.total_seconds() + EXEC_SLACK
        handle = self.gw.spawn(
            [
                self.command,
                "exec",
                "--session-id",
                csid,
                "--run",
                str(started.run),
                "--outcome-file",
                self.files.outcome,
                "--json",
            ],
            timeout=deadline,
            stdout_limit=OUTPUT_LIMIT,
            kill_grace=TERM_WAIT,
        )
        try:
            forwarded = self._await_exec(handle, csid)
        except Interrupted:
            handle.abandon()  # a second signal: exit at once, the child is left to recovery
            raise
        except BaseException:
            handle.close()  # the lease was lost or something broke: no child outlives the tool
            raise
        result = handle.result()
        handle.close()
        self.row.lease.raise_if_lost()
        timed_out = result.status is CallStatus.TIMEOUT
        if timed_out:
            stop_session(self.ctx, csid)
        outcome = None if timed_out else self._read_outcome(result, csid, started.run)
        mapped = map_exec(result, outcome, deadline=timed_out, forwarded=forwarded)
        # A start is refunded only when the run never reached the model: the outcome says the
        # launch phase ended it and agrees with the process exit (11, 12 or 13). An outcome that
        # did not parse or disagrees proves nothing, so it is not.
        refund = (
            outcome is not None
            and outcome.phase == "launch"
            and result.exited
            and result.returncode == outcome.exit_code
            and outcome.exit_code in (11, 12, 13)
        )
        return self._conclude(
            outcome,
            mapped=mapped,
            collect=timed_out
            or forwarded is not None
            or (outcome is not None and outcome.phase == "session"),
            refund=refund,
        )

    def _conclude(
        self,
        outcome: Outcome | None,
        *,
        mapped: Mapped,
        collect: bool,
        refund: bool | Callable[[Mapped], bool],
    ) -> int:
        """What follows a finished run (the adopting ``exec``, or ``place --wait`` for an
        interactive one): collect, the sandbox rule, the signal rule, the artifact check and the
        end. ``refund`` is a bool, or a function of the mapping (the interactive refund test reads
        claude-session's record once the mapping is final)."""
        assert self.session is not None
        csid = self.session.csession_id
        collected = self._collect(csid) if collect else None
        columns = self._collected_columns(collected, outcome)
        if (
            self.launch.settings.sandbox == "required"
            and collected is not None
            and mapped.state in ("done", "escalated")
            and collected.sandbox_active is not True
        ):
            # Retro launch item 7: a collected session-phase run (done, blocked, needs-input)
            # whose status does not show an active sandbox is failed; exits 14-18 keep their own
            # rows and the artifact is never read.
            mapped = Mapped("failed", "claude_session_error", 12)
        if (
            self.prepared.mode == "interactive"
            and collected is not None
            and mapped.state in ("done", "escalated")
            and not self._adopted_in_place(collected, csid)
        ):
            # collect: the adopted run's cwd must be the session's own work directory (a pending
            # run's cwd is null, so the bind check could not pin it)
            mapped = Mapped("failed", "claude_session_error", 12)
        refunded = refund(mapped) if callable(refund) else refund
        if self.signals.pending and mapped.state != "canceled":
            # The retro ends canceled whatever the child answered (a signal during exec, collect
            # or before the artifact check); a signal that arrives during the artifact check
            # itself lets that verdict stand (it is local and bounded, and may have stored the
            # artifact).
            return self._canceled(columns=columns, refund=refunded)
        if mapped.validate:
            done = self._done(collected, columns)
            if done is None:  # a signal as the validating write began: no artifact check
                return self._canceled(columns=columns, refund=refunded)
            mapped = done
        return self._end(mapped, columns=columns, refund=refunded)

    def _adopted_in_place(self, collected: Collected, csid: str) -> bool:
        """``realpath(st.run.cwd) == realpath(sessions_root/csid/work)`` (Collect and cleanup)."""
        if collected.cwd is None or "\x00" in collected.cwd:
            return False
        work = os.path.join(self.sessions_root, csid, "work")
        return os.path.realpath(collected.cwd) == os.path.realpath(work)

    def _await_exec(self, handle: ProcessHandle, csid: str) -> int | None:
        """Wait for the exec child, serving its pipes, and run the signal rules of the Signals
        section: the first signal is forwarded ONCE to the child (the handle refuses once it is
        reaped); ``FORWARD_WAIT`` later, when it still runs, the session is stopped by its recorded
        id; ``STOP_WAIT`` after that its group is ended. Returns the forwarded signal or None."""
        forwarded: int | None = None
        sent_at = 0.0
        stopped_at: float | None = None
        while not handle.wait(EXEC_POLL):
            self.row.lease.raise_if_lost()
            now = self.gw.monotonic()
            first = self.signals.first
            if first is not None and forwarded is None:
                forwarded, sent_at = first, now
                self.ctx.note("session-audit: interrupted: stopping the retro session")
                handle.signal(first)
            elif forwarded is not None and stopped_at is None and now - sent_at >= FORWARD_WAIT:
                stop_session(self.ctx, csid)
                stopped_at = self.gw.monotonic()
            elif stopped_at is not None and now - stopped_at >= STOP_WAIT:
                handle.end_group(END_GRACE)
        return forwarded

    def _read_outcome(self, result: CallResult, csid: str, run: int) -> Outcome | None:
        """The outcome from stdout, the outcome file when stdout is not a complete outcome."""
        if not result.exited:
            return None
        try:
            return parse_outcome(result.stdout, csid, run)
        except Invalid:
            pass
        assert self.files is not None
        try:
            content = self.gw.read_file(self.files.outcome, OUTCOME_FILE_LIMIT)
            info = content.stat
            if (
                content.truncated
                or not statmod.S_ISREG(info.st_mode)
                or info.st_uid != self.gw.uid()
                or info.st_nlink != 1
            ):
                return None
            return parse_outcome(content.data.decode("utf-8"), csid, run)
        except (Invalid, OSError, UnicodeDecodeError):
            return None

    def _collect(self, csid: str) -> Collected | None:
        """``status`` of the finished run (Collect and cleanup): None when the call or the
        document fails."""
        return collect(self.ctx, csid)

    def _collected_columns(
        self, collected: Collected | None, outcome: Outcome | None
    ) -> dict[str, Any]:
        # claude-session reports no cost and no turn count for an interactive run: stored null
        interactive = self.prepared.mode == "interactive"
        if collected is not None:
            sandbox = None if collected.sandbox_active is None else int(collected.sandbox_active)
            return {
                "cost_usd": None if interactive else collected.cost_usd,
                "turns": None if interactive else collected.num_turns,
                "sandbox": sandbox,
                "outcome": collected.outcome,
            }
        if outcome is not None:
            return {
                "cost_usd": None if interactive else outcome.cost_usd,
                "turns": None if interactive else outcome.num_turns,
                "outcome": outcome.outcome,
            }
        return {}

    def _done(self, collected: Collected | None, columns: dict[str, Any]) -> Mapped | None:
        """A run that ended ``done``: ``status`` must have answered (the sandbox rule already ran
        in ``_exec``), then the artifact check (``retroartifact``) on a retro in state
        ``validating``. None when a signal is pending right after the validating write: the check
        never starts."""
        if collected is None:
            return Mapped("failed", "claude_session_error", 12)
        self.row.write("validating", columns=columns)
        if self.signals.pending:
            return None
        return validate_and_store_artifact(collected, self._artifact_context())

    def _expected_marker(self) -> str | None:
        """The marker the artifact check expects (Retro validation, check 6): the bundled skill's
        line when the skill is the bundled one, else ``retro.skill_marker``."""
        prepared = self.prepared
        return retroartifact.expected_marker(
            self.gw,
            prepared.plugin_dirs,
            prepared.bundled_plugin,
            self.ctx.settings.retro.skill_marker,
        )

    def _artifact_context(self) -> ArtifactContext:
        identity = self.identity
        assert identity is not None
        settings = self.ctx.settings
        prepared = self.prepared

        def redactor() -> redact.Redactor:
            # The digest's masks (built once from the env that ``retro.prepare`` got), so the
            # model text is redacted with exactly the values the digest was.
            return redact.Redactor(list(prepared.masks), settings.redaction.extra_token_prefixes)

        return ArtifactContext(
            self.gw,
            self.row.id,
            identity.run_token,
            identity.digest_sha256,
            identity.manifest,
            identity.metrics,
            identity.skipped,
            self._expected_marker,
            redactor,
        )

    # -- the end --------------------------------------------------------------------------

    def _end(
        self,
        mapped: Mapped,
        *,
        columns: dict[str, Any] | None = None,
        refund: bool = False,
        delete_files: bool = False,
    ) -> int:
        """Final state, cleanup, post hooks, release; then the exit (an error for every code but
        0 and an exit by signal)."""
        row = self.row
        running = self.reached_running

        def refunded(conn: Any) -> None:
            # only this attempt's start: attempt 1 owns the retro_starts row, a later attempt its
            # own retro_resume_starts row (the earlier attempts' rows are never touched)
            if row.attempt == 1:
                conn.execute("DELETE FROM retro_starts WHERE retro_id = ?", (row.id,))
            else:
                conn.execute(
                    "DELETE FROM retro_resume_starts WHERE retro_id = ? AND attempt = ?",
                    (row.id, row.attempt),
                )

        stored = mapped.artifact

        def store_artifact(conn: Any) -> None:
            assert stored is not None
            retroartifact.write_artifact(conn, row.id, stored)

        row.write(
            mapped.state,
            mapped.reason,
            columns=columns,
            also=store_artifact if stored is not None else (refunded if refund else None),
            findings=None if stored is None else stored.findings,
            candidates=None if stored is None else stored.candidates,
            # A retro that ended at its pre-retro hook logs the hook's ids here (a running one
            # logged them when it started).
            decision_ids=() if running else self.hook.decision_ids,
            output_ignored=0 if running else self.hook.output_ignored,
        )
        if self.session is not None:
            csid = self.session.csession_id
            interactive = self.prepared.mode == "interactive"
            self._cleanup(csid, verify=interactive and self.confirmed_csid != csid)
        if self.prepared.mode == "interactive":
            self._cleanup_agents()  # after the session row: its purge comes first
        if delete_files:
            retrofiles.delete_local(self.gw, self.state_dir, row.id)
        if mapped.state == "canceled" and self.session is None and self.digest_owned:
            # a retro that ends canceled before a session was recorded has no use for its digest;
            # a failed or escalated one keeps it until ``retention.digests``, so it can be resumed
            retrofiles.remove_digest(self.gw, self.state_dir, row.id)
        self._post_hooks(mapped)
        row.release()
        if self.signals.pending:
            return self.signals.exit_code()  # exit by signal: no envelope
        error = mapped.error(row.id)
        if error is not None:
            raise error
        return mapped.exit_code

    def _cleanup(self, csid: str, *, verify: bool = False) -> None:
        """The step list of ``cleanup`` for the recorded session, under this retro's lease. An
        exception other than a lost lease leaves the row ``pending`` for housekeeping."""
        row = self.row
        session = load_session_row(row.store, csid)
        if session is None:
            return
        # A signal (earlier or during the cleanup) lets it go on until CLEANUP_BOUND seconds after
        # the signal or the start of the cleanup, whichever is later: a claude-session call in
        # flight past that is ended and the row stays pending (housekeeping).
        self.ctx.call_cancel = self.signals.bound(CLEANUP_BOUND)
        try:
            cleanup(self.ctx, row.store, session, row.lease, verify=verify)
        except errors.CliError:
            row.lease.raise_if_lost()  # the lease was taken over: stop
            self.ctx.note("session-audit: warning: the cleanup did not finish")
        finally:
            self.ctx.call_cancel = None

    def _cleanup_agents(self) -> None:
        """``cleanup_agent`` of the retro's pending ``retro_agents`` rows, under this retro's lease
        and within the same bound as the session row's cleanup. An exception other than a lost
        lease leaves the row ``pending`` for housekeeping."""
        row = self.row
        ids = [
            r[0]
            for r in row.store.conn.execute(
                "SELECT agent_id FROM retro_agents "
                "WHERE retro_id = ? AND teardown_state = 'pending'",
                (row.id,),
            )
        ]
        if not ids:
            return
        self.ctx.call_cancel = self.signals.bound(CLEANUP_BOUND)
        try:
            for agent_id in ids:
                found = load_agent_row(row.store, agent_id)
                if found is None:
                    continue
                try:
                    cleanup_agent(
                        self.ctx,
                        row.store,
                        found,
                        row.lease,
                        actor=self.ctx.actor or "auto:unknown",
                        as_ok=self._agent_spawn_ok,
                    )
                except errors.CliError:
                    row.lease.raise_if_lost()
                    self.ctx.note("session-audit: warning: the agent cleanup did not finish")
        finally:
            self.ctx.call_cancel = None

    def _agent_spawn_ok(self) -> bool:
        """agent-spawn is present and at least ``MIN_AS`` (the run checked it at step 3; it may
        have gone since)."""
        return asversion.check_version(self.gw, self.ctx.settings.harness.agent_spawn_cmd).ok

    def _post_hooks(self, mapped: Mapped) -> None:
        with self.signals.watch() as cancel:  # a first signal here ends the hooks' groups
            stored = mapped.artifact
            self.row.post_hooks(
                mapped.state,
                mapped.reason,
                findings=0 if stored is None else stored.findings,
                candidates=0 if stored is None else stored.candidates,
                cancel=cancel,
            )

    def _canceled(
        self,
        *,
        columns: dict[str, Any] | None = None,
        refund: bool = False,
        delete_files: bool = False,
    ) -> int:
        """End ``canceled/interrupted`` (exit 128 + the first signal) with ``_end``'s cleanup and
        ``post-retro``."""
        self.ctx.note("session-audit: interrupted: the retro is canceled")
        return self._end(
            Mapped("canceled", "interrupted", self.signals.exit_code()),
            columns=columns,
            refund=refund,
            delete_files=delete_files,
        )
