"""The text pipeline of ``retro publish`` (interface, Retro publish, Text pipeline): pure, golden
and property tests. Secret-shaped fixtures are built at run time, never written out."""

from __future__ import annotations

import random
import re
import unicodedata

import pytest

from session_audit import publishtext
from session_audit.publishtext import display_safe, fence, neutralize, publish_string
from session_audit.redact import Redactor
from session_audit.textsafe import sanitize

AT = "[at]"
LT = "\u2039"
BANG = "\u01c3"
RATIO = "\u2236"
ORNAMENT = "\u2768"
DOT = "\u00b7"
REDACTOR = Redactor()
MARKER = re.compile(r"<U\+[0-9A-F]{4,6}>")


def pub(text: str, multi: bool = True) -> str:
    return publish_string(text, multi, REDACTOR)[0]


def counts(text: str, multi: bool = True) -> dict[str, int]:
    return {k: v for k, v in publish_string(text, multi, REDACTOR)[1].items() if v}


# --- the replacements are fixed points -----------------------------------------------------------

REPLACEMENTS = [AT, LT, BANG + "[", RATIO + "//", "]" + ORNAMENT, "www" + DOT]


@pytest.mark.parametrize("r", REPLACEMENTS)
def test_every_replacement_is_a_fixed_point_of_every_normalization(r: str) -> None:
    for form in ("NFC", "NFD", "NFKC", "NFKD"):
        assert unicodedata.normalize(form, r) == r, (r, form)
    assert r.casefold() == r
    assert r.lower() == r


@pytest.mark.parametrize(
    ("r", "removed"),
    [
        (AT, "@"),
        (LT, "<"),
        (BANG + "[", "!["),
        (RATIO + "//", "://"),
        ("]" + ORNAMENT, "]("),
        ("www" + DOT, "www."),
    ],
)
def test_no_replacement_holds_what_its_rule_removes(r: str, removed: str) -> None:
    assert removed not in r
    assert "<" not in r and ">" not in r.replace("[at]", "") or r == AT
    assert "@" not in r


# --- the steps, with their counts ----------------------------------------------------------------


def test_a_mention_becomes_at_text() -> None:
    assert pub("ping @alice and @here") == "ping [at]alice and [at]here"
    assert counts("@a @b") == {"mentions": 2}


@pytest.mark.parametrize(
    "ref",
    ["&#64;", "&#x40;", "&#X40;", "&#0064;", "&#x0040;", "&commat;", "&COMMAT;", "&Commat", "&#64"],
)
def test_references_of_at_are_mentions(ref: str) -> None:
    assert pub(f"a{ref}b") == "a[at]b"
    assert counts(f"a{ref}b") == {"mentions": 1}


def test_a_reference_followed_by_more_name_characters() -> None:
    assert pub("&#64cat") == "[at]cat"
    assert pub("&#64fa") == "[at]fa"
    assert pub("&#x40g") == "[at]g"
    assert pub("&#X0040") == "[at]"
    assert pub("&commat;x") == "[at]x"


@pytest.mark.parametrize("text", ["&#640", "&#x40a", "&#x40F", "&#6400;", "&#65;", "&comma;"])
def test_other_values_are_not_references_of_at(text: str) -> None:
    assert pub(text) == text
    assert counts(text) == {}


def test_every_angle_bracket_becomes_a_single_quotation_mark() -> None:
    assert pub("<b>x</b> <!here>") == f"{LT}b>x{LT}/b> {LT}!here>"
    assert counts("<<") == {"html": 2}


def test_an_image_start_is_broken() -> None:
    assert pub("![x](y)") == f"{BANG}[x]{ORNAMENT}y)"
    assert counts("![x](y)") == {"images": 1, "links": 1}


def test_a_scheme_separator_is_defanged() -> None:
    assert pub("https://example.org") == f"https{RATIO}//example.org"
    assert counts("a://b c://d") == {"links": 2}


def test_a_link_destination_is_defanged() -> None:
    assert pub("[x](http://e.org)") == f"[x]{ORNAMENT}http{RATIO}//e.org)"


def test_a_www_autolink_is_broken_after_a_non_alphanumeric() -> None:
    assert pub("see www.example.org") == f"see www{DOT}example.org"
    assert pub("WWW.Example.org") == f"WWW{DOT}Example.org"
    assert pub("(www.x.org)") == f"(www{DOT}x.org)"
    assert pub("awww.x") == "awww.x"
    assert pub("1www.x") == "1www.x"
    assert counts("www.a www.b") == {"links": 2}


def test_a_line_starting_with_a_slash_gets_a_space() -> None:
    assert pub("/close\n/assign x\nok /no") == " /close\n /assign x\nok /no"
    assert counts("/a\n/b") == {"slash_lines": 2}


def test_inserted_text_never_forms_a_link_or_an_image() -> None:
    assert pub("@(x)") == f"{AT}{ORNAMENT}x)"
    assert pub("!@x") == f"{BANG}[at]x"
    assert pub("!!@") == f"!{BANG}[at]"


def test_a_typed_marker_prefix_is_neutralized_before_the_sanitizer() -> None:
    out = pub("<U+0041> and <U+202E>")
    assert out == f"{LT}U+0041> and {LT}U+202E>"
    assert counts("<U+0041>") == {"html": 1}


def test_a_secret_is_redacted_before_anything_else_and_counted() -> None:
    secret = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
    out, found = publish_string(f"token {secret} @bob", True, REDACTOR)
    assert secret not in out and "[REDACTED:token]" in out
    assert found["redacted"] == 1 and found["mentions"] == 1


def test_a_redaction_marker_survives() -> None:
    assert pub("x [REDACTED:token] y") == "x [REDACTED:token] y"
    assert counts("x [REDACTED:token] y") == {}


def test_a_mask_added_after_the_artifact_was_stored_is_redacted() -> None:
    value = "zq" + "Xv9" * 5
    redactor = Redactor([value])
    out, found = publish_string(f"the value is {value}.", True, redactor)
    assert value not in out and found["redacted"] == 1


def test_an_encoded_mask_is_redacted_too() -> None:
    import base64

    value = "zq" + "Xv9" * 5
    redactor = Redactor([value])
    encoded = base64.b64encode(value.encode()).decode()
    out, found = publish_string(f"b64 {encoded}", True, redactor)
    assert encoded not in out and found["redacted"] >= 1


def test_a_secret_written_in_compatibility_forms_is_redacted_after_the_fold() -> None:
    secret = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
    wide = "".join(chr(ord(c) + 0xFEE0) if "!" <= c <= "~" else c for c in "password: " + secret)
    out = pub(wide)
    assert secret not in out and "password: ghp" not in out


# --- the fold (step 4.0) -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("\uff20bob", f"{AT}bob"),
        ("\uff1cb\uff1e", f"{LT}b>"),
        ("\uff06\uff03\uff16\uff14\uff1b", AT),
        ("\uff01\uff3b", f"{BANG}["),
        ("a\uff1a\uff0f\uff0f", f"a{RATIO}//"),
        ("\uff57\uff57\uff57\uff0ex", f"www{DOT}x"),
        ("\uff3d\uff08", f"]{ORNAMENT}"),
        ("\uff0fcmd", " /cmd"),
        ("\u3231", "(\u682a)"),
    ],
)
def test_compatibility_forms_of_the_triggers_are_neutralized(model: str, expected: str) -> None:
    assert pub(model) == expected


def test_a_compatibility_form_counts_under_the_rule_that_fires() -> None:
    assert counts("\uff20") == {"mentions": 1}
    assert counts("\uff1c") == {"html": 1}


@pytest.mark.parametrize("text", ["x\u00b2", "\u2122", "\ufb01", "\u338f"])
def test_a_character_whose_compatibility_form_holds_ascii_is_folded(text: str) -> None:
    out = pub(text)
    assert out == unicodedata.normalize("NFKC", text)


@pytest.mark.parametrize("text", ["\u2160", "\u00bd", "\uff71", "\u00e9", "\u4e2d", "\u1100"])
def test_the_fold_leaves_characters_it_has_no_reason_to_touch(text: str) -> None:
    unfolded = unicodedata.normalize("NFC", text)
    if not any(c.isascii() for c in unicodedata.normalize("NFKC", unfolded)):
        assert pub(text) == unfolded


def test_the_fold_keeps_legitimate_non_compatibility_text() -> None:
    assert pub("caf\u00e9 \u4e2d\u6587 \u0434\u0430") == "caf\u00e9 \u4e2d\u6587 \u0434\u0430"


# --- splitting and joining -----------------------------------------------------------------------

SPLITTERS = ["\n", "\r\n", "\r", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"]


@pytest.mark.parametrize("sep", SPLITTERS)
def test_every_line_separator_splits_and_a_multi_line_field_rejoins_with_lf(sep: str) -> None:
    assert pub(f"a{sep}b") == "a\nb"
    assert pub(f"a{sep}b", multi=False) == "a b"


def test_a_slash_after_a_split_character_is_a_slash_line() -> None:
    assert pub("a\x0b/cmd") == "a\n /cmd"
    assert pub("a\u2028/cmd") == "a\n /cmd"


def test_a_one_line_field_has_no_line_break_at_all() -> None:
    out = pub("a\nb\r\nc\u2029d", multi=False)
    assert out == "a b c d" and "\n" not in out


def test_tab_and_controls_become_markers() -> None:
    assert pub("a\tb") == "a<U+0009>b"
    assert pub("a\x00b\x1bc") == "a<U+0000>b<U+001B>c"
    assert counts("a\tb\x00") == {"markers": 2}


def test_bidi_and_tag_characters_become_markers() -> None:
    out = pub("a\u202eb\u2066c\U000e0041d\u200be")
    assert out == "a<U+202E>b<U+2066>c<U+E0041>d<U+200B>e"


def test_a_lone_surrogate_is_fixed() -> None:
    assert pub("a\ud800b") == "a\ufffdb"


def test_spaces_other_than_the_plain_one_become_plain() -> None:
    assert pub("a\u00a0b\u3000c") == "a b c"


def test_the_sanitizer_limit_on_combining_marks_applies() -> None:
    assert pub("e" + "\u0301" * 5).count("\u0301") <= 3


# --- the output is stable and safe ---------------------------------------------------------------


def strip_markers(text: str) -> str:
    return MARKER.sub("M", text).replace("<run split>", "R")


TRIGGERS = ("@", "<", "![", "](", "://")


def random_text(rng: random.Random) -> str:
    pool = [
        "@",
        "<",
        ">",
        "!",
        "[",
        "]",
        "(",
        ")",
        ":",
        "/",
        "//",
        "&#64;",
        "&commat;",
        "www.",
        "WWW.",
        ".",
        "a",
        "b",
        " ",
        "\n",
        "\t",
        "\uff20",
        "\uff1c",
        "\uff01",
        "\uff3b",
        "\uff1a",
        "\uff0f",
        "\uff57",
        "\uff0e",
        "\uff08",
        "\uff3d",
        "\u2122",
        "\u3231",
        "\u2039",
        "\u01c3",
        "\u2236",
        "\u2768",
        "\u00b7",
        "\u0301",
        "\u200b",
        "\u202e",
        "<U+",
        "U+0041>",
        "`",
        "~",
        "\u00e9",
        "\u4e2d",
        "\u2024",
        "\ufe6b",
        "\ufe64",
        "\u2100",
        "\u2474",
    ]
    return "".join(rng.choice(pool) for _ in range(rng.randint(0, 40)))


def test_property_re_applying_the_neutralization_changes_nothing() -> None:
    rng = random.Random(4200)
    for _ in range(3000):
        once, _found = neutralize(random_text(rng))
        twice, again = neutralize(once)
        assert twice == once
        assert not any(again.values())


def test_property_the_published_text_holds_no_live_trigger_after_nfkc() -> None:
    rng = random.Random(4201)
    for _ in range(3000):
        out = pub(random_text(rng))
        folded = unicodedata.normalize("NFKC", strip_markers(out))
        for trigger in TRIGGERS:
            assert trigger not in folded, (out, trigger)
        again, found = neutralize(folded.replace("\n", " ") if False else folded)
        # re-running the rules on NFKC(published) changes nothing but a leading slash
        assert not any(found[k] for k in ("mentions", "html", "images", "links")), out


def test_property_no_ascii_angle_bracket_outside_a_tool_marker() -> None:
    rng = random.Random(4202)
    for _ in range(3000):
        out = pub(random_text(rng))
        assert "<" not in MARKER.sub("", out), out
        assert "@" not in out


def test_property_every_pipeline_output_line_is_display_safe() -> None:
    rng = random.Random(4203)
    for _ in range(3000):
        for line in pub(random_text(rng)).split("\n"):
            assert display_safe(line), line


def test_property_a_line_never_starts_with_a_slash() -> None:
    rng = random.Random(4204)
    for _ in range(2000):
        for line in pub(random_text(rng)).split("\n"):
            assert not line.startswith("/")


def test_property_publishing_is_deterministic() -> None:
    rng = random.Random(4205)
    for _ in range(300):
        text = random_text(rng)
        assert publish_string(text, True, REDACTOR) == publish_string(text, True, REDACTOR)


# --- display_safe --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "line",
    [
        "",
        "plain text",
        "a <U+200B> b",
        "<U+0009>",
        "<U+E0041>",
        "<U+003C>",
        f"{LT}b>",
        "<run split>",
        "caf\u00e9",
    ],
)
def test_display_safe_accepts_what_the_pipeline_can_write(line: str) -> None:
    assert display_safe(line)


@pytest.mark.parametrize(
    "line",
    [
        "a\tb",
        "a\x1bb",
        "a\nb",
        "a\u202eb",
        "a\u200bb",
        "a\x00b",
        "a\ud800b",
        "a\u00a0b",
        "<U+U+0041>",
        "<U+41>",
        "<U+0041",
        "<U+zzzz>",
        "x<U+",
        "a\u2028b",
        "e" + "\u0301" * 4,
        "\U000e0041",
    ],
)
def test_display_safe_rejects_what_the_sanitizer_would_replace_or_forge(line: str) -> None:
    assert display_safe(line) is (sanitize(line) == line and "<U+" not in line)


def test_display_safe_matches_the_sanitizer_on_text_without_markers() -> None:
    rng = random.Random(4206)
    for _ in range(2000):
        text = "".join(
            chr(rng.choice([0x41, 0x20, 0x7F, 0x200B, 0x202E, 0xE9, 0x301, 0x9, 0xA]))
            for _ in range(rng.randint(0, 8))
        )
        assert display_safe(text) == (sanitize(text) == text)


# --- fences --------------------------------------------------------------------------------------


def longest(text: str, char: str) -> int:
    runs = re.findall(re.escape(char) + "+", text)
    return max((len(r) for r in runs), default=0)


@pytest.mark.parametrize("run", [0, 1, 2, 3, 4, 100, 253, 254])
def test_a_backtick_fence_is_one_longer_than_the_longest_run_and_at_least_three(run: int) -> None:
    text = "x" + "`" * run + "y"
    marks, content = fence(text)
    assert marks == "`" * max(3, run + 1) and content == text


@pytest.mark.parametrize("run", [255, 300, 1000])
def test_a_long_backtick_run_falls_back_to_tildes(run: int) -> None:
    text = "`" * run
    marks, content = fence(text)
    assert marks == "~~~" and content == text


def test_the_tilde_fence_is_longer_than_any_tilde_run() -> None:
    text = "`" * 300 + "\n" + "~" * 10
    marks, content = fence(text)
    assert marks == "~" * 11 and content == text


def test_when_both_overflow_runs_are_split_and_a_255_fence_is_used() -> None:
    text = "`" * 300 + "x" + "~" * 255
    marks, content = fence(text)
    assert marks == "`" * 255
    assert longest(content, "`") <= 254
    assert content.replace("<run split>", "") == text
    assert "<run split>" in content


def test_split_runs_in_the_boundary_case() -> None:
    marks, content = fence("`" * 255 + "~" * 255)
    assert marks == "`" * 255 and content == "`" * 254 + "<run split>" + "`" + "~" * 255


def test_property_no_content_line_can_close_its_fence() -> None:
    rng = random.Random(4207)
    for _ in range(1500):
        parts = [
            rng.choice(["`", "~", "``", "```", "a", "\n", " ", "~~~"]) * rng.randint(0, 40)
            for _ in range(rng.randint(0, 6))
        ]
        text = "".join(parts)
        marks, content = fence(text)
        char = marks[0]
        for line in content.split("\n"):
            stripped = line.lstrip(" ")
            run = len(stripped) - len(stripped.lstrip(char))
            assert run < len(marks), (marks, line[:30])
        assert 3 <= len(marks) <= 255


def test_the_module_has_the_documented_names() -> None:
    for name in ("publish_string", "fence", "display_safe", "build_payload", "neutralize"):
        assert hasattr(publishtext, name)
