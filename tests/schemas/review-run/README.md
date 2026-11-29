# Pinned review-run schemas

Source: review-run 0.24.0 (tag `v0.24.0`, commit `2752a4e50f7851802299efeb68f564b8fc27d9bd`). review-run is in the same organization.

Copied by hand from `review-run/schemas/` at that tag and never imported: `defs.json`, `cli/list.json` (the document of `list --json`, which the record collection of #43 reads) and `cli/error.json` (the envelope `list` prints on a failure). They are taken from the release's own files, not written from its docs. The `repo`, `pr` and `skill` expressions of `defs.json` (`repo_id`, `pr`, `skill`) are the grammar `src/session_audit/records.py` enforces; `tests/test_records_review.py` pins the code's expressions to these files.

To update, copy the files again from a newer tag and change this text, `REVIEW_RUN_PINNED_VERSION` in `tests/schemas.py` and `MIN_RR` in `src/session_audit/rrversion.py`.
