# video-editing-skill

A deterministic, execution-only video editing Skill: a typed edit request becomes an operation graph, is compiled to typed
ffmpeg-skill calls, runs inside a workspace boundary, and its result is validated. **It holds no editing judgement** (what to
cut, which camera, why): that belongs to the caller. This is ADR-001, and every other decision defers to it.

If this file disagrees with the code or `docs/decisions.md`, they win; fix this file.

## Where to look

1. `src/video_editing_skill/`. `contract.py`'s `skill_contract()` is generated from `operations.py`, `errors.py`,
   `compiler.py` and `ffmpeg_skill.py`, never maintained beside them.
2. `docs/decisions.md`: the ADR log. Read the ADRs for the area before changing what looks like a design decision.
3. `docs/contract.md`: versioning, pinned and additive blocks, drift. Read it before touching `contract.py`.
4. `docs/operations.md`, `docs/security.md`: per-operation reference, security posture.
5. `README.md`, `SKILL.md`: `contract_check.verify_docs()` requires every operation type to be mentioned in them.
6. `ECOSYSTEM_ROADMAP.md`: open steps. `docs/maintainer-history.md`: how the repository got here, change by change.

## Contract discipline

- `version` is the package's release version. `contract_version` is the version of the pinned shape (`PINNED_BLOCKS` in
  `contract.py`, plus the pinned `ToolSpec` fields); a dependent pins a range against it.
- A change inside a pinned block is breaking: bump `contract_version` and `version` by hand in the same pull request, and
  expect video-production-agent to re-pin. New keys outside the pinned blocks are additive and need no bump.
- Regenerate both committed copies after any contract change:

```
video-editing contract --json > tests/contract/contract.json
video-editing contract --check tests/contract/contract.json   # must report "ok"
python contract/generate.py                                   # contract/contract.json, checked by tests/test_contract_file.py
```

## Testing

```
cd tests && PYTHONPATH=../src python3 -m unittest discover -s . -p "test_*.py" -v
```

- Run the tests for what you changed once, and the full suite once at the end. A fix comes with a test that fails without it.
- The offline suite needs only the standard library. `test_integration.py` needs a real ffmpeg-skill checkout
  (`VIDEO_EDITING_FFMPEG_SKILL_DIR`) and is skipped without one, so say when it was skipped. When rendered output changes, run
  its tests for that operation against a real checkout.
- CI (`.github/workflows/tests.yml`) also runs `ruff check`, `mypy` and `contract --check`, and the real-media suite against
  pinned ffmpeg-skill releases and `main`, daily as well.
- Temporary directories only through `helpers.tmp_dir(prefix, owner)` / `make_workspace(owner)` (ADR-037).
  `VIDEO_EDITING_TEST_TMPDIR` moves them, `VIDEO_EDITING_KEEP_TEST_TMP=1` keeps them.

## Releases

Every push to `main` runs `.github/workflows/release.yml`. `compute_version.sh` decides the version; the job bumps the
version files, regenerates both contract copies, writes `CHANGELOG.md`, commits, tags and creates the GitHub Release.

- When `pyproject.toml` equals the latest tag, the pull request labels decide: patch by default, minor for `feature` /
  `enhancement`, major only for a `major` / `breaking` label a person applied. Otherwise the version in `pyproject.toml` is
  released as written, which is how a breaking contract change ships (see "Contract discipline").
- Do not hand-edit `CHANGELOG.md`. On Dependabot pull requests, level labels count only when a person applied them.
- Third-party actions are pinned by commit SHA.

## Neighbours

- **ffmpeg-skill** is the only FFmpeg boundary. There is a floor (`ffmpeg_skill.MIN_VERSION`) and no upper bound (ADR-013):
  detect what differs from the installed checkout (flags, tools) and never add a ceiling. Choose by release only for behaviour
  that no flag reveals. Verify a flag's real behaviour before mapping it. Report engine defects there; do not mask them here.
- **video-production-agent** is the consumer. Never edit it from here. Before merging a contract change, run its
  `check_contract()` (`src/video_agent/tools/video_editing/adapter.py`) against the live `skill_contract()`.
- **Velisa** holds the shared specs, registry and ownership decisions. Read them there; do not trust a summary.

## Out of scope, however it is asked for

AI/LLM-driven editing decisions, automatic editing, a ProductionPlan or decision engine, a context/inference layer,
speaker/scene/slide detection, camera-switching logic, semantic editing, ranking or scoring of edits, cloud execution, an MCP
server, a plugin loader, an arbitrary FFmpeg-argument wrapper. When a request seems to need one, add a narrow typed operation
or capability here and leave the judgement in the caller.
