# Pinned agent-spawn schemas

Source: agent-spawn 0.38.2 (tag `v0.38.2`, commit `435472d7985ad68137ba6f3b423dcf1d77cd4416`; `schemas/` is identical at agent-spawn main `ac30552`). agent-spawn is MIT licensed and in the same organization.

Copied by hand from `agent-spawn/schemas/` and never imported: `defs.json` and `cli/launch.json`, `cli/launch-dry-run.json`, `cli/show.json`, `cli/teardown.json` and `cli/error.json`, the documents of the interactive retro's calls. To update, copy the files again from a newer tag and change this text and `AGENT_SPAWN_PINNED_VERSION` in `tests/schemas.py`.

## Proposed, not yet real

PR 1 of #40 (the interactive retro) runs against the PROPOSED interface of `docs/design.md` (Interactive retro, agent-spawn requirements). No agent-spawn release has it yet (requested in agent-workflow-kit/agent-spawn#132), so these schemas do not describe it:

- `launch --tools <name>...` (ask A1): `tests/fakebin/agent-spawn` accepts it and lists it in the dry run's `session_start_argv`.
- `launch --defer-placement` (ask A2) prints `{"agent": <agent object>}` with the agent in status `launching`: the fake checks the agent against the pinned `$defs/agent` and the wrapper by hand (`tests/fake_agent_spawn.py`), not by a pinned schema.
- `place <agent_id> [--wait] [--json]` (ask A2) prints the result object of `launch --wait`, which is the pinned `cli/launch.json`.

PR 2 re-pins these files from the release that ships both asks and replaces the hand-written checks with the pinned ones.
