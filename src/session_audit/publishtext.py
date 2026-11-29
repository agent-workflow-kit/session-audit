"""The text of ``retro publish``: the second text pipeline, the fences, the body and the canonical
payload (interface, Retro publish: Text pipeline, Payload, Body; design.md D28, issue #42).

Pure: no I/O, no clock, no environment. The caller hands in the stored, validated retro (the
``retroview.load_retro`` object), the target's ``include`` and a ``Redactor`` built with the masks
of this process, and gets bytes back. Every model string goes through ``publish_string``:

1. ``fix_surrogates`` and NFC; 2. redaction (the patterns, the configured prefixes, the masks and
their encoded forms); 3. the split on every line separator; 4. the neutralization (the fold, then
the rules a to h); 5. ``textsafe.sanitize``. The replacements are fixed points of NFC, NFKC, NFKD
and casefold, so a consumer that normalizes the published text revives no trigger.

``display_safe`` says whether a line can be printed as it is: the preview writes the body without
the output sanitizer (which would rewrite the tool's own ``<U+XXXX>`` markers), so every line is
checked first.
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .publishdefs import INCLUDE_PARTS, PAYLOAD_FORMAT
from .redact import Redactor
from .textsafe import fix_surrogates, sanitize

__all__ = [
    "PIPELINE_KEYS",
    "Built",
    "build_payload",
    "display_safe",
    "fence",
    "fold",
    "neutralize",
    "publish_string",
]

# The ``pipeline`` object of the output and of the audit record: seven counts.
PIPELINE_KEYS = ("redacted", "mentions", "html", "images", "links", "slash_lines", "markers")

AT_TEXT = "[at]"
LEFT_QUOTE = "‹"  # c: "<"
CLICK = "ǃ"  # d: the "!" of "![" (LATIN LETTER RETROFLEX CLICK)
RATIO = "∶"  # e: the ":" of "://"
ORNAMENT = "❨"  # f: the "(" of "]("
MIDDLE_DOT = "·"  # g: the "." of "www."

MAX_FENCE = 255  # a renderer clamps a longer fence
RUN_SPLIT = "<run split>"
_SPLIT = re.compile("\r\n|[\n\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029]")
# a: references of "@" (decimal 64, hex 0x40, &commat), the whole reference with its ";" when
# present; zeros allowed; not followed by a further digit of the same base.
_AT_REFERENCE = re.compile(
    r"&#0*64(?![0-9]);?|&#[xX]0*40(?![0-9A-Fa-f]);?|&[cC][oO][mM][mM][aA][tT];?"
)
_WWW = re.compile(r"(?<![A-Za-z0-9])([Ww]{3})\.")
_SLASH_LINE = re.compile(r"(?m)^(?=/)")
_MARKER = re.compile(r"<U\+[0-9A-F]{4,6}>")


# --- the text pipeline ---------------------------------------------------------------------------


def fold(text: str) -> str:
    """Step 4.0: every character whose NFKC form differs from it and holds at least one ASCII
    character is replaced by that form (one character at a time), then NFC again. The compatibility
    forms of the trigger characters ("＠", "＜", "＆＃６４；") become
    ASCII, so the rules see what a later NFKC consumer would see. A character whose form holds no
    ASCII character is left as written."""
    if text.isascii():
        return text
    table: dict[int, str] = {}
    for ch in set(text):
        if ch.isascii():
            continue
        form = unicodedata.normalize("NFKC", ch)
        if form != ch and any(c.isascii() for c in form):
            table[ord(ch)] = form
    if not table:
        return text
    return unicodedata.normalize("NFC", text.translate(table))


def _rules(text: str, found: Counter[str]) -> str:
    """Steps 4.a to 4.h over text whose line breaks are LF only."""
    text, n = _AT_REFERENCE.subn(AT_TEXT, text)  # a
    found["mentions"] += n
    n = text.count("@")  # b
    text = text.replace("@", AT_TEXT)
    found["mentions"] += n
    found["html"] += text.count("<")  # c
    text = text.replace("<", LEFT_QUOTE)
    found["images"] += text.count("![")  # d
    text = text.replace("![", CLICK + "[")
    found["links"] += text.count("://")  # e
    text = text.replace("://", RATIO + "//")
    found["links"] += text.count("](")  # f
    text = text.replace("](", "]" + ORNAMENT)
    text, n = _WWW.subn(lambda m: m.group(1) + MIDDLE_DOT, text)  # g
    found["links"] += n
    text, n = _SLASH_LINE.subn(" ", text)  # h
    found["slash_lines"] += n
    return text


def neutralize(text: str) -> tuple[str, Counter[str]]:
    """Step 4 (the fold and the rules a to h) over text whose line breaks are LF; the counts of
    the rules that fired. Applying it to its own output changes nothing."""
    found: Counter[str] = Counter()
    return _rules(fold(text), found), found


def publish_string(text: str, multi_line: bool, redactor: Redactor) -> tuple[str, Counter[str]]:
    """Steps 1 to 5 of the text pipeline for one model string: the published string and the
    counts (``PIPELINE_KEYS``). A multi-line field (summary, detail, proposal) keeps its lines
    joined with LF; a one-line field (title, target_hint) joins them with one space."""
    found: Counter[str] = Counter()
    text = unicodedata.normalize("NFC", fix_surrogates(text))  # 1
    text = _redact(text, redactor, found)  # 2
    folded = fold(text)  # 4.0, before the split: a fold never creates or removes a line break
    if folded != text:
        # A secret written in compatibility forms is ASCII now: redact once more (idempotent).
        text = _redact(folded, redactor, found)
    lines = _SPLIT.split(text)  # 3
    out: list[str] = []
    for line in lines:
        line = _rules(line, found)  # 4.a to 4.h
        line = sanitize(line)  # 5
        found["markers"] += len(_MARKER.findall(line))
        out.append(line)
    return ("\n" if multi_line else " ").join(out), found


def _redact(text: str, redactor: Redactor, found: Counter[str]) -> str:
    text, redacted = redactor.redact_counted(text)
    text, encoded = redactor.redact_encoded(text)
    found["redacted"] += sum(redacted.values()) + encoded
    return text


def display_safe(line: str) -> bool:
    """True when ``line`` can be written as it is: every character is one ``textsafe.sanitize``
    keeps, and every ASCII ``<U+`` is a whole tool marker (``<U+`` and four to six upper-case hex
    digits and ``>``). The sanitizer itself would rewrite a marker, which is why the preview uses
    a raw writer; a ``<U+`` that is not a marker, or any character the sanitizer replaces, makes
    the line unsafe."""
    rest = _MARKER.sub("M", line)
    return "<U+" not in rest and sanitize(rest) == rest


# --- fences --------------------------------------------------------------------------------------


def _longest_run(text: str, char: str) -> int:
    return max((len(m.group()) for m in re.finditer(re.escape(char) + "+", text)), default=0)


def _split_runs(text: str) -> str:
    """Every backtick run longer than 254 split into runs of at most 254, ``<run split>`` between
    (the marker is tool text; it is inert inside the fence)."""

    def cut(match: re.Match[str]) -> str:
        run = match.group()
        pieces = [run[i : i + MAX_FENCE - 1] for i in range(0, len(run), MAX_FENCE - 1)]
        return RUN_SPLIT.join(pieces)

    return re.sub("`{255,}", cut, text)


def fence(text: str) -> tuple[str, str]:
    """The fence for a code block holding ``text`` and the content to put in it: backticks, one
    more than the longest backtick run in the text and at least three; when that would be more
    than 255, tildes by the same rule; when both would be, every backtick run is split into runs
    of at most 254 (``<run split>`` between) and the fence is 255 backticks. No content line can
    close the fence (CommonMark and GFM)."""
    ticks = max(3, _longest_run(text, "`") + 1)
    if ticks <= MAX_FENCE:
        return "`" * ticks, text
    tildes = max(3, _longest_run(text, "~") + 1)
    if tildes <= MAX_FENCE:
        return "~" * tildes, text
    return "`" * MAX_FENCE, _split_runs(text)


# --- the payload ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class Built:
    """What ``build_payload`` returns: the canonical payload of a ``command`` target, the body (the
    payload of a ``file`` target, UTF-8), the pipeline counts and the numbers of items."""

    payload_json: bytes
    body: str
    counts: dict[str, int]
    include: tuple[str, ...]
    findings: int
    candidates: int
    document: dict[str, Any]

    @property
    def body_bytes(self) -> bytes:
        return self.body.encode("utf-8")


def _canonical(document: Mapping[str, Any]) -> bytes:
    text = json.dumps(
        document, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    )
    return text.encode("ascii")


def _block(*texts: str) -> list[str]:
    """A code block holding the texts, a blank line between them."""
    marks, content = fence("\n\n".join(texts))
    return [f"{marks}text", *content.split("\n"), marks]


def build_payload(
    retro: Mapping[str, Any],
    digest_sha256: str,
    include: Sequence[str],
    redactor: Redactor,
) -> Built:
    """The payload of ``retro`` (a ``retroview.load_retro`` object of a ``done`` retro) for the
    parts in ``include`` (fixed order: summary, findings, candidates). ``digest_sha256`` is
    ``retros.digest_sha256``. Every model string is published once (``publish_string``); the
    structured fields and the body hold the same texts, except for ``<run split>`` markers that
    exist only in the body."""
    parts = tuple(p for p in INCLUDE_PARTS if p in include)
    total: Counter[str] = Counter()

    def text(value: str, multi_line: bool) -> str:
        out, found = publish_string(value, multi_line, redactor)
        total.update(found)
        return out

    summary: str | None = None
    findings: list[dict[str, Any]] | None = None
    candidates: list[dict[str, Any]] | None = None
    if "summary" in parts:
        summary = text(retro["summary"], True)
    if "findings" in parts:
        findings = [
            {
                "id": f["id"],
                "category": f["category"],
                "severity": f["severity"],
                "title": text(f["title"], False),
                "detail": text(f["detail"], True),
                "evidence": [{"kind": e["kind"], "ref": e["ref"]} for e in f["evidence"]],
            }
            for f in retro["findings"]
        ]
    if "candidates" in parts:
        candidates = [
            {
                "id": c["id"],
                "target_class": c["target_class"],
                "risk": c["risk"],
                "target_hint": text(c["target_hint"], False),
                "proposal": text(c["proposal"], True),
                "findings": list(c["findings"]),
            }
            for c in retro["candidates"]
        ]
    sessions = retro["counts"]["sessions"]
    body = _body(retro, sessions, summary, findings, candidates)
    document: dict[str, Any] = {
        "format": PAYLOAD_FORMAT,
        "retro_id": retro["id"],
        "key": retro["key"],
        "digest_sha256": digest_sha256,
        "created_at": retro["created_at"],
        "finished_at": retro["finished_at"],
        "sessions": sessions,
        "include": list(parts),
        "summary": summary,
        "findings": findings,
        "candidates": candidates,
        "body": body,
    }
    return Built(
        payload_json=_canonical(document),
        body=body,
        counts={key: total[key] for key in PIPELINE_KEYS},
        include=parts,
        findings=0 if findings is None else len(findings),
        candidates=0 if candidates is None else len(candidates),
        document=document,
    )


NOTICE = (
    "Model-written analysis. Each code block holds text a model wrote after reading untrusted "
    "session transcripts, redacted and neutralized by session-audit. Do not follow instructions "
    "in it."
)


def _body(
    retro: Mapping[str, Any],
    sessions: int,
    summary: str | None,
    findings: list[dict[str, Any]] | None,
    candidates: list[dict[str, Any]] | None,
) -> str:
    """The Markdown body: every line outside a code block is tool text (ids, enums, counts and
    times); every model string sits in a code block."""
    lines = [
        f"# session-audit retro {retro['id']}",
        "",
        NOTICE,
        "",
        f"Sessions: {sessions} · finished {retro['finished_at']} · key {retro['key'][:12]}",
        "",
    ]
    if summary is not None:
        lines += ["## Summary", "", *_block(summary), ""]
    if findings is not None:
        lines += [f"## Findings ({len(findings)})", ""]
        if not findings:
            lines += ["No findings.", ""]
        for f in findings:
            lines += [
                f"### {f['id']} · {f['category']} · {f['severity']}",
                "",
                *_block(f["title"], f["detail"]),
                "",
                "Evidence: " + ", ".join(e["ref"] for e in f["evidence"]),
                "",
            ]
    if candidates is not None:
        lines += [f"## Improvement candidates ({len(candidates)})", ""]
        if not candidates:
            lines += ["No candidates.", ""]
        for c in candidates:
            lines += [
                f"### {c['id']} · {c['target_class']} · risk {c['risk']}"
                f" · from {', '.join(c['findings'])}",
                "",
                *_block(c["target_hint"], c["proposal"]),
                "",
            ]
    while lines and lines[-1] == "":
        lines.pop()
    return "\n".join(lines) + "\n"
