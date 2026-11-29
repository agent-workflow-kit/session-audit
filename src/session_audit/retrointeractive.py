"""``retro run --mode interactive``, steps 16a to 16c (interface, Interactive retro, Launch, bind,
place and wait; issue #40).

16a  ``agent-spawn launch --defer-placement``: agent-spawn runs its Launch order steps 1 to 6 (the
     claude-session ``start`` included) and returns with the run still PENDING, so the ids are
     recorded before ``claude`` can write a transcript (the same order as the headless ``start``
     and adopting ``exec``). Its answer is parsed strictly; the ids are recorded in ONE
     transaction (``retros.agent_id`` and ``csession_id``, the ``retro_sessions`` row and the
     ``retro_agents`` row) only after they are validated. A failed launch records what can be
     verified (``launch_failed``'s own structured ids, or a scraped id only after ``agent-spawn
     show`` confirms it carries the tool's labels) and nothing else.
16b  the bind check: claude-session's OWN record of the pending run (``status``) must show the
     current run, interactive, third-party-reading, tainted, not implicit-done, in the plan's
     sandbox and session directory, with the tool's labels and ``agent=<agent id>``. Anything else:
     the pending run is stopped by its id, ``claude_session_error``.
16c  ``agent-spawn place <id> --wait``: placement (the window, the supervisor, adoption) and the
     wait, one child in its own process group. Its result object takes the place of the adopting
     ``exec``'s outcome; ``retrooutcome.map_exec`` maps it by the same table.

One refund test serves every path (``never_reached_model``): a recorded, valid csession id whose
``status`` shows the run pending, or ended in the launch phase with no session start. With no
verifiable id there is no refund.

Everything agent-spawn prints is untrusted data: strict JSON, every field the tool reads checked by
type and grammar, no text kept. agent-spawn's text is never echoed. The pure parsing is at the top;
``Interactive`` is the flow, run by ``retrolaunch.Launcher`` (which owns the final write, the
cleanup, the hooks and the exit) through the methods named below.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from . import interactiveplan, retrolaunch
from .gateway import CallResult
from .grammar import is_csession_id
from .harness import Invalid, strict_loads
from .launchplan import retryable
from .retrocleanup import OUTPUT_LIMIT, call, stop_session
from .retrooutcome import (
    CSID_TOKEN,
    Mapped,
    Outcome,
    map_exec,
    parse_shown_agent,
    validated_session,
)
from .retrostate import Retro

if TYPE_CHECKING:
    from .retrolaunch import Launcher

__all__ = [
    "AGENT_TOKEN",
    "BindStatus",
    "Deferred",
    "Interactive",
    "LaunchFailed",
    "PlaceResult",
    "parse_bind_status",
    "parse_deferred",
    "parse_launch_failed",
    "parse_place",
    "single_agent_id",
]

DEFER_TIMEOUT = (
    300.0  # ``launch --defer-placement``: agent-spawn's pre-launch hooks, dry run, start
)
SHOW_TIMEOUT = 60.0
AGENT_TOKEN = re.compile(r"(?<![A-Za-z0-9_-])ag-[a-z2-7]{8}(?![A-Za-z0-9_-])", re.ASCII)
_END_REASON = re.compile(r"[a-z][a-z0-9_]{0,63}", re.ASCII)
_TOKEN = re.compile(r"[a-z][a-z0-9_-]{0,63}", re.ASCII)
_OWNER = "owner=session-audit"


# --- parsing ----------------------------------------------------------------------------------


def _object(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise Invalid("not an object")
    return value


def _need(document: dict[str, Any], key: str) -> Any:
    if key not in document:
        raise Invalid("missing field")
    return document[key]


def _is_agent_id(value: object) -> bool:
    return isinstance(value, str) and interactiveplan.AGENT_ID.fullmatch(value) is not None


def _run_number(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value < (1 << 63):
        return None
    return value


def _labels(value: Any) -> tuple[str, ...]:
    if (
        not isinstance(value, list)
        or len(value) > 1024
        or not all(isinstance(v, str) for v in value)
    ):
        raise Invalid("labels is not a list of strings")
    return tuple(value)


def single_agent_id(*texts: str) -> str | None:
    """The one distinct agent id token in ``texts``, or None when there is none or more than one."""
    found = {m for text in texts for m in AGENT_TOKEN.findall(text)}
    return next(iter(found)) if len(found) == 1 else None


@dataclass(frozen=True)
class Deferred:
    """The agent a deferred launch returned."""

    agent_id: str
    csession_id: str
    run: int


def parse_deferred(text: str, retro_id: str) -> Deferred:
    """``{"agent": ...}`` of ``launch --defer-placement`` (exit 0), or ``Invalid``: the ids must
    have their grammars, the status must be ``launching`` and the labels must hold
    ``owner=session-audit`` and ``retro=<retro_id>``."""
    document = _object(strict_loads(text))
    agent = _object(_need(document, "agent"))
    aid, csid = _need(agent, "agent_id"), _need(agent, "csession_id")
    run = _run_number(_need(agent, "run"))
    if not _is_agent_id(aid) or not is_csession_id(csid) or run is None:
        raise Invalid("bad ids")
    if _need(agent, "status") != "launching":
        raise Invalid("not launching")
    labels = _labels(_need(agent, "labels"))
    if _OWNER not in labels or f"retro={retro_id}" not in labels:
        raise Invalid("not this retro's agent")
    assert isinstance(aid, str) and isinstance(csid, str)
    return Deferred(aid, csid, run)


@dataclass(frozen=True)
class LaunchFailed:
    """claude-session's ``launch_failed`` as agent-spawn passes it up: its own ``agent_id`` and the
    lower error's ``csession_id``, ``run`` and ``end_reason`` (None when absent or malformed)."""

    agent_id: str | None
    csession_id: str | None
    run: int | None
    end_reason: str | None


def _envelope_error(text: str) -> dict[str, Any] | None:
    try:
        return _object(_need(_object(strict_loads(text)), "error"))
    except Invalid:
        return None


def envelope_tool(text: str) -> str | None:
    error = _envelope_error(text)
    tool = None if error is None else error.get("tool")
    return tool if isinstance(tool, str) and _TOKEN.fullmatch(tool) else None


def parse_launch_failed(text: str) -> LaunchFailed | None:
    """The envelope of a ``launch_failed`` whose lower tool is claude-session, else None."""
    error = _envelope_error(text)
    if (
        error is None
        or error.get("code") != "launch_failed"
        or error.get("tool") != "claude-session"
    ):
        return None
    aid = error.get("agent_id")
    lower = error.get("lower_error")
    lower = lower if isinstance(lower, dict) else {}
    csid = lower.get("csession_id")
    end_reason = lower.get("end_reason")
    return LaunchFailed(
        aid if _is_agent_id(aid) else None,
        csid if is_csession_id(csid) else None,
        _run_number(lower.get("run")),
        end_reason if isinstance(end_reason, str) and _END_REASON.fullmatch(end_reason) else None,
    )


@dataclass(frozen=True)
class BindStatus:
    """The fields of claude-session's ``status --json`` the interactive path reads (the bind check,
    ``never_reached_model`` and the cwd re-check of collect). A member that is missing or of the
    wrong type is None, so no check passes on a guess."""

    current_run: int | None
    run: int | None
    pending: bool | None
    outcome: str | None
    phase: str | None
    session_started_at: str | None
    mode: str | None
    reads_third_party: bool | None
    implicit_done: bool | None
    sandbox: str | None
    tainted: bool | None
    csession_dir: str | None
    labels: tuple[str, ...]


def _bool_or_none(value: object) -> bool | None:
    return value if isinstance(value, bool) else None


def _str_or_none(value: object) -> str | None:
    return value if isinstance(value, str) else None


def parse_bind_status(text: str, csid: str) -> BindStatus:
    document = _object(strict_loads(text))
    if _need(document, "csession_id") != csid:
        raise Invalid("not this session")
    run = _object(_need(document, "run"))
    try:
        labels = _labels(_need(document, "labels"))
    except Invalid:
        labels = ()
    return BindStatus(
        _run_number(document.get("current_run")),
        _run_number(run.get("run")),
        _bool_or_none(run.get("pending")),
        _str_or_none(run.get("outcome")),
        _str_or_none(run.get("phase")),
        _str_or_none(run.get("session_started_at")),
        _str_or_none(run.get("mode")),
        _bool_or_none(run.get("reads_third_party")),
        _bool_or_none(run.get("implicit_done")),
        _str_or_none(run.get("sandbox")),
        _bool_or_none(document.get("tainted")),
        _str_or_none(document.get("csession_dir")),
        labels,
    )


@dataclass(frozen=True)
class PlaceResult:
    """What ``place --wait --json`` printed: a result object (``outcome`` is the run's outcome
    object, parsed like ``exec``'s) or an error envelope (``code`` and ``tool`` tokens)."""

    outcome: Outcome | None
    agent_id: str | None
    code: str | None
    tool: str | None
    consistent: bool  # the top-level outcome members mirror the run's


def parse_place(text: str) -> PlaceResult:
    """A strict JSON object of a result or an envelope, else ``Invalid``."""
    document = _object(strict_loads(text))
    if "error" in document:
        error = _object(document["error"])
        code, tool = error.get("code"), error.get("tool")
        return PlaceResult(
            None,
            error.get("agent_id") if _is_agent_id(error.get("agent_id")) else None,
            code if isinstance(code, str) and _TOKEN.fullmatch(code) else None,
            tool if isinstance(tool, str) and _TOKEN.fullmatch(tool) else None,
            True,
        )
    agent = _object(_need(document, "agent"))
    aid = _need(agent, "agent_id")
    run_object = _need(document, "run")
    if not _is_agent_id(aid):
        raise Invalid("bad agent id")
    if run_object is None:
        return PlaceResult(None, aid, None, None, True)
    run = _object(run_object)
    csid, number = _need(run, "csession_id"), _run_number(_need(run, "run"))
    phase = _need(run, "phase")
    exit_code = _need(run, "exit_code")
    if not is_csession_id(csid) or number is None or phase not in ("launch", "session"):
        raise Invalid("bad run")
    if (
        isinstance(exit_code, bool)
        or not isinstance(exit_code, int)
        or not 0 <= exit_code <= 255
        or _need(run, "agent_id") != aid
    ):
        raise Invalid("bad exit code")
    outcome, end_reason = _need(run, "outcome"), _need(run, "end_reason")
    for token, pattern in ((outcome, _TOKEN), (end_reason, _END_REASON)):
        if token is not None and not (isinstance(token, str) and pattern.fullmatch(token)):
            raise Invalid("bad token")
    mirrors = (
        document.get("phase") == phase
        and document.get("outcome") == outcome
        and document.get("end_reason") == end_reason
        and document.get("exit_code") == exit_code
    )
    assert isinstance(csid, str) and isinstance(aid, str)
    return PlaceResult(
        Outcome(csid, number, phase, outcome, end_reason, exit_code, None, None),
        aid,
        None,
        None,
        mirrors,
    )


# --- the flow ----------------------------------------------------------------------------------


RECORDED, REFUSED, CSID_REJECTED, NOTHING = "recorded", "refused", "csid_rejected", "nothing"


def _document_agent_id(text: str) -> str | None:
    """The grammar-valid ``agent.agent_id`` of a document that is otherwise unusable, else None."""
    try:
        found = _object(_need(_object(strict_loads(text)), "agent")).get("agent_id")
    except Invalid:
        return None
    return found if isinstance(found, str) and _is_agent_id(found) else None


class _Refused(Exception):
    """An id another retro already recorded: not ours to touch."""


class Interactive:
    """Steps 16a to 16c of one interactive retro. ``launcher`` is the ``retrolaunch.Launcher`` that
    holds the row, the files, the signal controller and the end of the run; this class calls its
    ``_end``, ``_canceled``, ``_conclude`` and ``_collect``."""

    def __init__(self, launcher: Launcher) -> None:
        self.launcher = launcher
        self.ctx = launcher.ctx
        self.gw = launcher.gw
        self.row: Retro = launcher.row
        self.signals = launcher.signals
        self.command = self.ctx.settings.harness.agent_spawn_cmd
        self.aid: str | None = None
        self.csid: str | None = None
        self.run: int | None = None

    # -- calls ----------------------------------------------------------------------------------

    def _as(self, *argv: str, timeout: float) -> CallResult:
        return self.gw.run(
            [self.command, *argv],
            timeout=timeout,
            stdout_limit=OUTPUT_LIMIT,
            cancel=self.ctx.call_cancel,
        )

    def _status(self, csid: str) -> BindStatus | None:
        result = call(self.ctx, "status", csid, "--json")
        if not result.exit_is(0):
            return None
        try:
            return parse_bind_status(result.stdout, csid)
        except Invalid:
            return None

    def _owned(self, found: BindStatus) -> bool:
        """The session carries this retro's labels: claude-session's own record says it is ours."""
        return _OWNER in found.labels and f"retro={self.row.id}" in found.labels

    def _confirm(self, csid: str) -> bool:
        """``status`` shows the labels of this retro on ``csid`` (an id out of agent-spawn's text is
        not ours until then: it gets no ``stop``, no refund test and no purge)."""
        found = self._status(csid)
        if found is None or not self._owned(found):
            return False
        self.launcher.confirmed_csid = csid
        return True

    def _stop_if_confirmed(self, csid: str) -> None:
        if self._confirm(csid):
            stop_session(self.ctx, csid)

    def never_reached_model(self) -> bool:
        """The one refund test of every interactive path. A recorded, valid csession id and run
        whose ``status`` shows the run pending, or ended in the launch phase with no session start,
        never reached the model; anything else (no id, a failed call, a started run) did not
        prove it."""
        if self.csid is None or self.run is None:
            return False
        found = self._status(self.csid)
        if found is None or found.current_run != self.run or found.run != self.run:
            return False
        if not self._owned(found):
            return False  # not provably ours: no refund
        if found.pending is True:
            return True
        return (
            found.outcome is not None
            and found.phase == "launch"
            and found.session_started_at is None
        )

    # -- 16a ------------------------------------------------------------------------------------

    def run_all(self) -> int:
        launcher = self.launcher
        files = launcher.files
        assert files is not None
        flags = interactiveplan.interactive_flags(
            launcher.launch,
            self.row.id,
            prompt_file=files.prompt,
            input_files=[files.digest, files.manifest],
            actor=self.ctx.actor or "auto:unknown",
            decision_ids=launcher.hook.decision_ids,
        )
        result = self._as("launch", *flags, "--defer-placement", "--json", timeout=DEFER_TIMEOUT)
        deferred, mapped = self._after_deferred(result)
        if self.signals.pending:
            # the call finished (its 300 s timeout bounds it) and its ids are recorded: a recorded
            # pending run is stopped by its id and the retro ends canceled
            if self.csid is not None:
                self._stop_if_confirmed(self.csid)
            return launcher._canceled(
                refund=self.never_reached_model(), delete_files=launcher.session is None
            )
        if mapped is not None:
            return launcher._end(
                mapped, refund=self.never_reached_model(), delete_files=launcher.session is None
            )
        assert deferred is not None
        return self._bind_and_place(deferred)

    def _after_deferred(self, result: CallResult) -> tuple[Deferred | None, Mapped | None]:
        """Record what the launch gave (when it is valid) and map a launch that did not succeed."""
        error = Mapped("failed", "agent_spawn_error", 12)
        if result.exit_is(0):
            try:
                deferred = parse_deferred(result.stdout, self.row.id)
            except Invalid:
                self._warn("agent-spawn printed no usable agent")
                # an unusable document with a well-formed agent id may still name a real agent
                # (and a pending run): the scraped path records it after ``show`` confirms it
                aid = _document_agent_id(result.stdout)
                if aid is not None:
                    self._record_scraped(result, aid)
                return None, error
            recorded = self._record(deferred.agent_id, deferred.csession_id, deferred.run)
            if recorded != RECORDED:
                if recorded == CSID_REJECTED:  # a session id that is not ours to bind or place
                    self._stop_if_confirmed(deferred.csession_id)
                return None, error
            return deferred, None
        failed = parse_launch_failed(result.stdout) if result.exit_is(12) else None
        if failed is not None:
            # an id out of the lower error is used only after claude-session says it is ours
            confirmed = failed.csession_id is None or self._confirm(failed.csession_id)
            self._record(
                failed.agent_id, failed.csession_id, failed.run, quiet=True, confirmed=confirmed
            )
            if failed.end_reason is None:
                return None, error
            return None, Mapped(
                "failed",
                "session_not_started",
                12,
                end_reason=failed.end_reason,
                retryable=retryable(failed.end_reason),
            )
        if result.exit_is(11, 13) and envelope_tool(result.stdout) == "agent-spawn":
            # agent-spawn's own pre-launch hook vetoed or escalated: no agent record exists
            return None, Mapped("failed", "session_not_started", 12)
        self._record_scraped(result)
        return None, error

    def _record(
        self,
        aid: str | None,
        csid: str | None,
        run: int | None,
        *,
        quiet: bool = False,
        confirmed: bool = True,
    ) -> str:
        """One transaction: ``retros.agent_id`` and ``csession_id``, the ``retro_sessions`` row (the
        csession id must pass ``validated_session``) and the ``retro_agents`` row (``pending``).
        ``RECORDED``; ``REFUSED`` (nothing written) when an id belongs to another retro;
        ``CSID_REJECTED`` when the csession id failed ``validated_session`` (the agent id, if any,
        is recorded without it); ``NOTHING``. An id that is not ``confirmed`` as ours is recorded
        ``skipped`` (never stopped, forgotten or purged, never refunded) and is not used by the
        run. ``quiet`` silences the refusal warning (the paths that expect refusals)."""
        launcher = self.launcher
        directory = os.path.join(launcher.sessions_root, csid) if csid is not None else None
        checked = (
            validated_session(csid, directory, launcher.sessions_root)
            if csid is not None and directory is not None
            else None
        )
        rejected = csid is not None and checked is None
        if rejected:
            csid = None
        if aid is None and csid is None:
            return CSID_REJECTED if rejected else NOTHING
        now = int(self.gw.now().timestamp() * 1000)
        private = (
            os.path.join(os.path.dirname(launcher.sessions_root), "private", csid)
            if csid is not None
            else None
        )
        state = "pending" if confirmed else "skipped"

        def insert(conn: Any) -> None:
            if (
                csid is not None
                and conn.execute(
                    "SELECT 1 FROM retro_sessions WHERE csession_id = ?", (csid,)
                ).fetchone()
            ):
                raise _Refused
            if aid is not None:
                if conn.execute("SELECT 1 FROM retro_agents WHERE agent_id = ?", (aid,)).fetchone():
                    raise _Refused
                if conn.execute(
                    "SELECT 1 FROM retros WHERE agent_id = ? AND id <> ?", (aid, self.row.id)
                ).fetchone():
                    raise _Refused
            if csid is not None and checked is not None:
                conn.execute(
                    "INSERT INTO retro_sessions (csession_id, retro_id, csession_dir, "
                    "private_dir, project_dir, cleanup_state, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (csid, self.row.id, checked[1], private, checked[2], state, now),
                )
            if aid is not None:
                conn.execute(
                    "INSERT INTO retro_agents (agent_id, retro_id, csession_id, teardown_state, "
                    "created_at) VALUES (?, ?, ?, ?, ?)",
                    (aid, self.row.id, csid, state, now),
                )

        columns: dict[str, Any] = {}
        if aid is not None:
            columns["agent_id"] = aid
        if csid is not None:
            columns["csession_id"] = csid
        try:
            self.row.write("running", columns=columns, also=insert)
        except _Refused:
            if not quiet:
                self._warn("agent-spawn printed an id that was refused")
            return REFUSED
        if csid is not None and checked is not None:
            launcher.session = retrolaunch.Session(csid, checked[1], checked[2])
        if not confirmed and csid is not None:
            self._warn("agent-spawn printed a session that is not this retro's; it is left alone")
            return RECORDED  # recorded skipped: the run never uses it
        self.aid, self.csid, self.run = aid, csid, run
        return CSID_REJECTED if rejected else RECORDED

    def _record_scraped(self, result: CallResult, aid: str | None = None) -> None:
        """Any other result (an exit, an envelope of another kind, a timeout or a signal): the one
        distinct agent id and the one distinct claude-session id in what it printed are candidates
        (an id there may belong to another agent). They are recorded only after ``show`` confirms
        the agent carries this retro's labels and its session is no other than the candidate."""
        if aid is None:
            aid = single_agent_id(result.stdout, result.stderr)
        if aid is None:
            return
        shown = self._as("show", aid, "--no-liveness", "--json", timeout=SHOW_TIMEOUT)
        if not shown.exit_is(0):
            return
        try:
            found = parse_shown_agent(shown.stdout, aid)
        except Invalid:
            return
        if _OWNER not in found.labels or f"retro={self.row.id}" not in found.labels:
            return
        ids = {m for text in (result.stdout, result.stderr) for m in CSID_TOKEN.findall(text)}
        csid = next(iter(ids)) if len(ids) == 1 else None
        if found.csession_id is not None and found.csession_id != csid:
            return
        # a candidate csession id is recorded only with a verified agent whose session it is
        self._record(aid, csid if found.csession_id == csid else None, None, quiet=True)

    def _warn(self, text: str) -> None:
        self.ctx.note(f"session-audit: warning: {text}")

    # -- 16b ------------------------------------------------------------------------------------

    def _bind_and_place(self, deferred: Deferred) -> int:
        launcher = self.launcher
        settings = launcher.launch.settings
        csid, run = deferred.csession_id, deferred.run
        found = self._status(csid)
        ours = found is not None and self._owned(found)
        if ours:
            launcher.confirmed_csid = csid
        if not self._bound(found, csid, run, settings.sandbox, deferred.agent_id):
            if ours:  # a session without this retro's labels is never stopped
                stop_session(self.ctx, csid)
            return launcher._end(
                Mapped("failed", "claude_session_error", 12), refund=self.never_reached_model()
            )
        if self.signals.pending:
            stop_session(self.ctx, csid)
            return launcher._canceled(refund=self.never_reached_model())
        return self._place(deferred)

    def _bound(self, found: BindStatus | None, csid: str, run: int, sandbox: str, aid: str) -> bool:
        """The bind check of 16b: claude-session's own record of the pending run."""
        if found is None:
            return False
        real = os.path.realpath
        return (
            found.current_run == run
            and found.run == run
            and found.pending is True
            and found.outcome is None
            and found.mode == "interactive"
            and found.reads_third_party is True
            and found.tainted is True
            and found.implicit_done is False
            and found.sandbox == sandbox
            and found.csession_dir is not None
            and "\x00" not in found.csession_dir
            and real(found.csession_dir) == real(os.path.join(self.launcher.sessions_root, csid))
            and _OWNER in found.labels
            and f"retro={self.row.id}" in found.labels
            and f"agent={aid}" in found.labels
        )

    # -- 16c ------------------------------------------------------------------------------------

    def _place(self, deferred: Deferred) -> int:
        launcher = self.launcher
        csid = deferred.csession_id
        deadline = launcher.launch.timeout.total_seconds() + retrolaunch.EXEC_SLACK
        backstop = (
            deadline + retrolaunch.FORWARD_WAIT + retrolaunch.STOP_WAIT + retrolaunch.END_GRACE + 60
        )
        handle = self.gw.spawn(
            [self.command, "place", deferred.agent_id, "--wait", "--json"],
            timeout=backstop,
            stdout_limit=OUTPUT_LIMIT,
            kill_grace=retrolaunch.TERM_WAIT,
        )
        try:
            forwarded, deadline_hit = self._await_place(handle, csid, deadline)
        except retrolaunch.Interrupted:
            handle.abandon()  # a second signal: exit at once, the child is left to recovery
            raise
        except BaseException:
            handle.close()  # the lease was lost or something broke: no child outlives the tool
            raise
        result = handle.result()
        handle.close()
        self.row.lease.raise_if_lost()
        return self._after_place(result, deferred, forwarded=forwarded, deadline_hit=deadline_hit)

    def _await_place(self, handle: Any, csid: str, deadline: float) -> tuple[int | None, bool]:
        """Wait for the ``place`` child, serving its pipes. The first signal (whatever it was) and
        the deadline run the same sequence: SIGTERM, once, to the exact child (agent-spawn's waiter
        treats SIGINT and SIGHUP as "stop waiting" and leaves the agent running; SIGTERM is
        forwarded along its cancellation chain); ``FORWARD_WAIT`` later, when it still runs,
        ``claude-session stop`` by the recorded id; ``STOP_WAIT`` after that its group is ended."""
        import signal as signalmod

        forwarded: int | None = None
        deadline_hit = False
        sent_at = 0.0
        stopped_at: float | None = None
        started = self.gw.monotonic()
        launched = False
        while not handle.wait(retrolaunch.EXEC_POLL):
            self.row.lease.raise_if_lost()
            now = self.gw.monotonic()
            first = self.signals.first
            if not launched and (
                (first is not None and forwarded is None)
                or (not deadline_hit and forwarded is None and now - started >= deadline)
            ):
                launched = True
                sent_at = now
                if first is not None:
                    forwarded = first
                    self.ctx.note("session-audit: interrupted: stopping the retro session")
                else:
                    deadline_hit = True
                handle.signal(signalmod.SIGTERM)
            elif launched and stopped_at is None and now - sent_at >= retrolaunch.FORWARD_WAIT:
                stop_session(self.ctx, csid)
                stopped_at = self.gw.monotonic()
            elif stopped_at is not None and now - stopped_at >= retrolaunch.STOP_WAIT:
                handle.end_group(retrolaunch.END_GRACE)
        return forwarded, deadline_hit

    def _after_place(
        self,
        result: CallResult,
        deferred: Deferred,
        *,
        forwarded: int | None,
        deadline_hit: bool,
    ) -> int:
        launcher = self.launcher
        csid, run, aid = deferred.csession_id, deferred.run, deferred.agent_id
        code = result.returncode if result.exited else None
        try:
            placed = parse_place(result.stdout) if result.exited else None
        except Invalid:
            placed = None
        outcome = placed.outcome if placed is not None else None
        agrees = (
            placed is not None
            and placed.consistent
            and placed.agent_id == aid
            and outcome is not None
            and outcome.csession_id == csid
            and outcome.run == run
            and code is not None
            and outcome.exit_code == code
            and (code == 0 or 11 <= code <= 18)
        )
        if not agrees:
            outcome = None
        if (
            not deadline_hit
            and forwarded is None
            and not agrees
            and placed is not None
            and placed.outcome is None
            and (placed.code == "handoff_failed" or placed.tool == "termctl")
        ):
            return self._window_failed()
        mapped = map_exec(result, outcome, deadline=deadline_hit, forwarded=forwarded)
        if mapped.reason == "claude_session_error" and not deadline_hit and not agrees:
            mapped = Mapped("failed", "agent_spawn_error", 12)  # anything else agent-spawn printed
        return launcher._conclude(
            outcome,
            mapped=mapped,
            collect=deadline_hit
            or forwarded is not None
            or (outcome is not None and outcome.phase == "session"),
            refund=self._refund_after,
        )

    def _refund_after(self, mapped: Mapped) -> bool:
        """The refund of a run that is over: only a failure or a cancel that the status shows never
        reached the model (a run that ended ``done``, ``blocked`` and so on reached it)."""
        if mapped.state in ("done", "escalated") or mapped.reason == "session_failed":
            return False
        return self.never_reached_model()

    def _window_failed(self) -> int:
        """``handoff_failed`` or a termctl envelope: the window could not be opened (agent-spawn
        cancels the pending run itself when no supervisor exists). Stop first (a no-op on an ended
        run), then judge by ``never_reached_model``: a pending or launch-ended run is
        ``session_not_started`` and refunded; a started or unreadable run is collected and is
        ``agent_spawn_error``, not refunded."""
        launcher = self.launcher
        assert self.csid is not None
        stop_session(self.ctx, self.csid)
        if self.never_reached_model():
            return launcher._end(Mapped("failed", "session_not_started", 12), refund=True)
        collected = launcher._collect(self.csid)
        columns = launcher._collected_columns(collected, None)
        return launcher._end(Mapped("failed", "agent_spawn_error", 12), columns=columns)
