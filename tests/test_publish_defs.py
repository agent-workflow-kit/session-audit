"""The ids, enums and error reasons of ``retro publish`` (issue #42) agree between the code and
``schemas/defs.json``: the tests pin the schema to the code, so neither can drift."""

from __future__ import annotations

import json
import re
from typing import Any

import pytest
from jsonschema import ValidationError

from session_audit import errors, publishdefs
from session_audit.errors import CliError
from session_audit.grammar import (
    GrammarUsageError,
    is_publication_id,
    parse_payload_sha256,
    parse_publication_id,
    parse_target_name,
)
from tests.schemas import OWN_SCHEMA_ROOT, validate

DEFS = json.loads((OWN_SCHEMA_ROOT / "defs.json").read_text(encoding="utf-8"))["$defs"]
ERROR = DEFS["error"]
F = "--target"

PUBLISH_REFUSALS = {
    "publish_disabled",
    "unattended_disabled",
    "target_unsafe",
    "not_publishable",
    "payload_too_large",
    "payload_changed",
    "previous_unknown",
    "publish_limit",
}


def refuses(call: Any) -> None:
    with pytest.raises(GrammarUsageError):
        call()


# --- grammars ------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["a", "0", "team-chat", "notes_2", "a" * 32, "9a-_"])
def test_a_target_name_in_the_grammar(name: str) -> None:
    assert parse_target_name(name, field=F) == name


@pytest.mark.parametrize(
    "bad", ["", "-a", "_a", "A", "a" * 33, "a b", "a.b", "a\n", "é", "a/b", " a", "a "]
)
def test_a_target_name_outside_the_grammar_is_refused(bad: str) -> None:
    refuses(lambda: parse_target_name(bad, field=F))


def test_a_target_name_that_is_not_text_is_refused() -> None:
    refuses(lambda: parse_target_name(None, field=F))
    refuses(lambda: parse_target_name(5, field=F))


def test_a_publication_id_is_pb_and_eight_base32_characters() -> None:
    assert parse_publication_id("pb-m4rq7c2d", field=F) == "pb-m4rq7c2d"
    for bad in [
        "pb-m4rq7c2",
        "pb-m4rq7c2dd",
        "PB-m4rq7c2d",
        "pb-m4rq7c21",
        "ra-m4rq7c2d",
        "pb-m4rq7c2d\n",
    ]:
        refuses(lambda bad=bad: parse_publication_id(bad, field=F))
        assert not is_publication_id(bad)
    assert is_publication_id("pb-aaaaaaaa") and not is_publication_id(5)


def test_a_payload_hash_is_64_lowercase_hex_characters() -> None:
    assert parse_payload_sha256("a" * 64, field="--expect-payload") == "a" * 64
    for bad in ["", "a" * 63, "a" * 65, "A" * 64, "g" * 64, "a" * 64 + "\n", " " + "a" * 63]:
        refuses(lambda bad=bad: parse_payload_sha256(bad, field="--expect-payload"))


def test_the_grammars_are_the_schema_patterns() -> None:
    probes = ["pb-m4rq7c2d", "pb-aaaaaaa1", "ab", "a" * 32, "a" * 33, "A", "-a", "a-_", "", "\n"]
    for name, parse in {
        "publication_id": lambda s: parse_publication_id(s, field=F),
        "publish_target_name": lambda s: parse_target_name(s, field=F),
        "sha256": lambda s: parse_payload_sha256(s, field=F),
    }.items():
        pattern = re.compile(DEFS[name]["pattern"])
        for probe in [*probes, "a" * 64, "A" * 64]:
            in_schema = bool(pattern.search(probe)) and len(probe) <= DEFS[name].get(
                "maxLength", 10**9
            )
            try:
                parse(probe)
                accepted = True
            except GrammarUsageError:
                accepted = False
            assert accepted == in_schema, (name, probe)


# --- states and reasons --------------------------------------------------------------------------


def test_the_states_are_the_schema_enum() -> None:
    assert list(publishdefs.STATES) == DEFS["publication_state"]["enum"]
    assert set(publishdefs.FINAL_STATES) == set(publishdefs.STATES) - {"sending"}


def test_the_reasons_are_the_schema_enum_and_the_union_of_the_states() -> None:
    union = {r for reasons in publishdefs.REASONS_BY_STATE.values() for r in reasons}
    assert union == set(DEFS["publication_reason"]["enum"]) == set(publishdefs.REASONS)
    assert len(publishdefs.REASONS) == 17
    assert set(publishdefs.REASONS_BY_STATE) == {"failed", "unknown", "canceled"}


def test_each_reason_belongs_to_the_states_the_interface_names() -> None:
    by = publishdefs.REASONS_BY_STATE
    assert set(by["failed"]) == {
        "not_sent",
        "spawn_failed",
        "write_failed",
        "target_exists",
        "link_unsupported",
        "runner_lost",
    }
    assert set(by["unknown"]) == {
        "command_failed",
        "command_timeout",
        "command_signaled",
        "output_limit",
        "stdin_incomplete",
        "interrupted",
        "runner_lost",
    }
    assert set(by["canceled"]) == {
        "hook_vetoed",
        "hook_escalated",
        "interrupted",
        "audit_failed",
        "target_unsafe",
        "lease_lost",
        "runner_lost",
    }


def test_the_include_parts_and_target_types() -> None:
    assert publishdefs.INCLUDE_PARTS == ("summary", "findings", "candidates")
    assert publishdefs.DEFAULT_INCLUDE == ("summary", "findings")
    assert publishdefs.TARGET_TYPES == ("command", "file")


# --- the error envelope --------------------------------------------------------------------------


def test_the_publish_refusals_are_refused_reasons_in_code_and_schema() -> None:
    assert PUBLISH_REFUSALS <= errors.REASONS["refused"]
    schema_refused = next(
        c["then"]["properties"]["details"]["properties"]["reason"]["enum"]
        for c in ERROR["allOf"]
        if c["if"]["properties"]["code"]["const"] == "refused"
    )
    assert PUBLISH_REFUSALS <= set(schema_refused)
    assert PUBLISH_REFUSALS <= set(ERROR["properties"]["details"]["properties"]["reason"]["enum"])


def test_the_publish_failures_are_failed_reasons_in_code_and_schema() -> None:
    new = {"publish_failed", "publish_unknown"}
    assert new <= errors.REASONS["failed"]
    schema_failed = next(
        c["then"]["properties"]["details"]["properties"]["reason"]["enum"]
        for c in ERROR["allOf"]
        if c["if"]["properties"]["code"]["const"] == "failed"
    )
    assert new <= set(schema_failed)


def test_the_publication_id_is_a_detail_key_with_its_pattern() -> None:
    assert "publication_id" in errors.DETAIL_KEYS
    assert ERROR["properties"]["details"]["properties"]["publication_id"] == {
        "$ref": "defs.json#/$defs/publication_id"
    }
    error = CliError(
        "refused",
        "an earlier publication of this retro to this target has an unknown outcome",
        details={
            "reason": "previous_unknown",
            "publication_id": "pb-m4rq7c2d",
            "retro_id": "ra-k3v7q2xa",
        },
    )
    validate(error.envelope(), "session-audit/cli/error.json")
    assert error.envelope() == {
        "error": {
            "code": "refused",
            "message": "an earlier publication of this retro to this target has an unknown outcome",
            "details": {
                "reason": "previous_unknown",
                "publication_id": "pb-m4rq7c2d",
                "retro_id": "ra-k3v7q2xa",
            },
        }
    }


@pytest.mark.parametrize("bad", ["pb-short", "ra-aaaaaaaa", "", "pb-aaaaaaa1", 5])
def test_a_malformed_publication_id_in_details_is_refused(bad: object) -> None:
    with pytest.raises(ValueError):
        CliError(
            "refused",
            "refused",
            details={"reason": "previous_unknown", "publication_id": bad},
        )


def test_the_publish_hooks_are_hook_names() -> None:
    assert {"pre-publish", "post-publish"} <= set(errors._HOOKS)
    assert set(ERROR["properties"]["details"]["properties"]["hook"]["enum"]) == errors._HOOKS
    for hook in ("pre-publish", "post-publish"):
        error = CliError("vetoed", "vetoed", details={"reason": "hook_vetoed", "hook": hook})
        validate(error.envelope(), "session-audit/cli/error.json")


def test_the_target_unsafe_refusal_names_the_target_as_a_field() -> None:
    error = CliError(
        "refused",
        "the target failed its safety checks",
        details={"reason": "target_unsafe", "field": "publish.targets.team-chat"},
    )
    validate(error.envelope(), "session-audit/cli/error.json")


def test_an_unknown_reason_of_another_code_is_still_refused() -> None:
    with pytest.raises(ValueError):
        CliError("failed", "x", details={"reason": "publish_disabled", "retryable": False})
    with pytest.raises(ValueError):
        CliError("refused", "x", details={"reason": "publish_failed"})


# --- the definitions that came with the output schema (issue #42, step 2) ------------------------

OUTPUT = json.loads((OWN_SCHEMA_ROOT / "cli" / "retro-publish.json").read_text(encoding="utf-8"))


def test_the_pipeline_object_has_exactly_the_counts_of_the_code() -> None:
    from session_audit.publishtext import PIPELINE_KEYS

    definition = DEFS["publish_pipeline"]
    assert list(definition["properties"]) == list(PIPELINE_KEYS)
    assert definition["required"] == list(PIPELINE_KEYS) and len(PIPELINE_KEYS) == 7
    assert definition["additionalProperties"] is False


def test_the_publication_object_has_the_keys_a_run_writes() -> None:
    from session_audit.publish import publication_document

    document = publication_document(
        None,
        retro_id="ra-aaaaaaaa",
        target="chat",
        target_type="command",
        include=("summary",),
        payload_sha256="a" * 64,
        payload_bytes=1,
        actor="human:me",
        confirmed="prompt",
        again_of=None,
    )
    assert set(document) == set(DEFS["publication"]["properties"])
    assert set(DEFS["publication"]["required"]) == set(document)
    validate(document, "session-audit/defs.json#/$defs/publication")
    assert set(DEFS["publication"]["properties"]["target_type"]["enum"]) == set(
        publishdefs.TARGET_TYPES
    )
    assert set(DEFS["publication"]["properties"]["include"]["items"]["enum"]) == set(
        publishdefs.INCLUDE_PARTS
    )


def test_the_payload_definition_matches_the_document_the_code_builds() -> None:
    from session_audit.publishtext import build_payload
    from session_audit.redact import Redactor

    from .test_publish_payload import retro

    built = build_payload(retro(), "5" * 64, ("summary", "findings", "candidates"), Redactor())
    document = json.loads(built.payload_json)
    definition = DEFS["publish_payload"]
    assert set(definition["properties"]) == set(document) == set(definition["required"])
    assert definition["properties"]["format"]["const"] == publishdefs.PAYLOAD_FORMAT
    validate(document, "session-audit/defs.json#/$defs/publish_payload")
    findings = definition["properties"]["findings"]["anyOf"][0]["items"]
    assert set(findings["properties"]) == set(document["findings"][0])
    candidates = definition["properties"]["candidates"]["anyOf"][0]["items"]
    assert set(candidates["properties"]) == set(document["candidates"][0])


def test_the_untrusted_fields_of_the_payload_are_marked() -> None:
    definition = DEFS["publish_payload"]["properties"]
    assert definition["body"]["x-untrusted"] is True
    assert definition["summary"]["anyOf"][0]["x-untrusted"] is True
    finding = definition["findings"]["anyOf"][0]["items"]["properties"]
    assert finding["title"]["x-untrusted"] and finding["detail"]["x-untrusted"]
    candidate = definition["candidates"]["anyOf"][0]["items"]["properties"]
    assert candidate["target_hint"]["x-untrusted"] and candidate["proposal"]["x-untrusted"]
    assert OUTPUT["properties"]["payload"]["x-untrusted"] is True
    assert DEFS["publication"]["properties"]["ref"]["anyOf"][0]["x-untrusted"] is True


def test_the_output_enums_are_the_ones_the_code_produces() -> None:
    from session_audit import publish

    assert OUTPUT["properties"]["would_refuse"]["enum"] == [
        None,
        "already_running",
        "previous_unknown",
        "publish_limit",
    ]
    assert set(OUTPUT["properties"]["warnings"]["items"]["enum"]) == {
        "retro_superseded",
        "publish_ref_ignored",
        "audit_incomplete",
    }
    decided = {"already_running", "previous_unknown", "publish_limit"}
    assert decided <= set(publish.DECISIONS)
    assert set(publish.DECISIONS) - decided == {"already"}


def test_a_dry_run_document_needs_its_extra_keys_and_a_real_one_may_not_have_them() -> None:
    base = {
        "dry_run": True,
        "already": False,
        "retro": {"id": "ra-aaaaaaaa", "key": "a" * 64, "superseded": False},
        "payload_sha256": "a" * 64,
        "payload_bytes": 5,
        "pipeline": dict.fromkeys(
            ("redacted", "mentions", "html", "images", "links", "slash_lines", "markers"), 0
        ),
        "publication": {
            "id": None,
            "retro_id": "ra-aaaaaaaa",
            "target": "chat",
            "target_type": "command",
            "state": None,
            "reason": None,
            "payload_sha256": "a" * 64,
            "payload_bytes": 5,
            "payload_format": 1,
            "include": ["summary"],
            "again_of": None,
            "actor": "human:me",
            "confirmed": "prompt",
            "ref": None,
            "created_at": None,
            "finished_at": None,
        },
        "would_refuse": None,
        "warnings": [],
    }
    schema = "session-audit/cli/retro-publish.json"
    with pytest.raises(ValidationError):
        validate(base, schema)  # a dry run carries payload and publish_remaining
    validate({**base, "payload": "x", "publish_remaining": 3}, schema)
    real = {**base, "dry_run": False}
    validate(real, schema)
    with pytest.raises(ValidationError):
        validate({**real, "payload": "x"}, schema)
    with pytest.raises(ValidationError):
        validate({**real, "would_refuse": "publish_limit"}, schema)
    with pytest.raises(ValidationError):
        validate({**base, "payload": "x", "publish_remaining": 3, "extra": 1}, schema)
