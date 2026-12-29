# Changelog

## v0.10.6 - 2026-12-29

- Keep offline ripple available when a mixed installation selects scripts (1436562)
- Compare canonical paths in the missing-engine check on Windows (56e44e1)
- Support verified frame CUT and ripple editing with a standalone ffmpeg-skill binary (2c25202)

## v0.10.5 - 2026-12-22

- ci: cancel a pull request's superseded test run (#75) (c845478)

## v0.10.4 - 2026-12-22

- fix: measure a source with non-square pixels at its display size (#74) (5c39424)
- docs: keep only standing rules in CLAUDE.md and move its history to docs (#73) (55b362a)

## v0.10.3 - 2026-12-22

- fix: a size-limited output (max_size) works again with the current ffmpeg-skill (#72) (e0e192d)

## v0.10.2 - 2026-12-03

- ci(release): push the release commit and tag atomically; count only tags main contains (#69) (51ce871)

## v0.10.1 - 2026-11-30

- build(deps): bump release-drafter/release-drafter from 7.10.0 to 7.11.0 (#66) (7bee133)
- build(deps): bump release-drafter/release-drafter/autolabeler (#65) (1b52b49)

## v0.10.0 - 2026-11-29

- feat(contract): publish propose in provides as video.propose (ADR-044, roadmap step 20) (#68) (299fe9c)

## v0.9.1 - 2026-11-28

- fix(concat): pass join --duration only with a transition (ffmpeg-skill 4.26.0 refuses it under --transition none) (ADR-043) (#67) (fc88a50)
- ci: a contract:breaking pull request on 1.x needs the major label (Velisa ADR-031 section 5) (#63) (2acdd7a)

## v0.9.0 - 2026-11-20

- ripple: cuts from a transcript selection, the transcript and subtitles retimed (ADR-042) (#64) (f68e7b5)
- ci: release gate leaves contract:* labels out of the count (#62) (b703379)

## v0.8.8 - 2026-11-20

- fix(timebase): read 29.97 as 30000/1001, compare rates exactly, round a half up (#59) (#60) (a0f5c00)

## v0.8.7 - 2026-11-20

- fix(segments): record join_copy_mismatch and AAC drift on a copy-join fallback; long-form test cuts on AAC frames (ADR-041) (#61) (409681e)
- ci: Velisa's reusable changelog-check/release-guard; dependencies PRs release a patch (D36, D37) (#58) (4ae9440)

## v0.8.6 - 2026-11-19

- ci(release): test the release commit before pushing; no release for chore/ci/docs-only changes (#57) (b8e6aa4)

## v0.8.5 - 2026-11-19

- ci: run contract-diff on every pull request (#55) (b312cf9)

## v0.8.4 - 2026-11-19

- ci: call Velisa's contract-diff on contract changes, one run per pull request (#54) (9210e7b)

## v0.8.3 - 2026-11-19

- fix(overlay): an image the engine refuses as still_unreadable is image_undecodable (ADR-038) (#53) (1c03a11)

## v0.8.2 - 2026-11-19

- fix(tests): always remove the tests' temporary directories (ADR-037) (#52) (454c218)

## v0.8.1 - 2026-11-19

- ci: commit the contract as contract/contract.json (#51) (2dd01e0)

## v0.8.0 - 2026-11-13

- OVERLAY refuses a video with INVALID_INPUT naming motion-graphics-skill video_overlay; contract 7.0 (ADR-036, roadmap step 19) (#50) (5134734)

## v0.7.4 - 2026-11-13

- docs: write down the overlay boundary (ADR-035, roadmap step 19, partly) (#49) (688bf8b)

## v0.7.3 - 2026-11-12

- docs(roadmap): overlay boundary and propose ownership from the 2026-11-12 decisions (#48) (bfa950d)

## v0.7.2 - 2026-11-12

- Fix xfade CONCAT of mixed or non-whole-frame inputs: join at whole frames (#47) (53c4032)

## v0.7.1 - 2026-11-12

- Fix plain CONCAT of mixed frame rates: join every input at whole frames (#46) (169f606)

## v0.7.0 - 2026-11-12

- Measure a stinger's cover at its cut point (roadmap step 13) (#45) (086242f)

## v0.6.2 - 2026-11-11

- fix(release): Dependabot labels cannot raise the release level (#44) (9496468)

## v0.6.1 - 2026-11-11

- Bump release-drafter/release-drafter from 6.4.0 to 7.10.0 (#22) (c3ee890)

## v0.6.0 - 2026-11-07

- Smart cut: precision smart re-encodes only the partial GOPs at each cut (roadmap step 9) (#43) (831a8dc)

## v0.5.1 - 2026-11-07

- fix(concat): join stinger clips at whole frames (#42) (1e57143)

## v0.5.0 - 2026-11-06

- fix(contract): contract_version 5.0 and version 0.5.0 for the shape 0.4.8-0.4.18 shipped (#41) (95e55e7)

## v0.4.18 - 2026-11-06

- Deliver an output under a target file size (roadmap step 18) (#40) (32f10bb)

## v0.4.17 - 2026-11-06

- Review file of the planned cuts: CONDENSE output removed (roadmap step 17) (#39) (5f62819)

## v0.4.16 - 2026-11-06

- CONDENSE: a rule per labelled span (roadmap step 16) (#38) (a3702f9)

## v0.4.15 - 2026-11-06

- Spans with no motion or no sound, combined by and / or (roadmap step 15) (#37) (5abaeb3)

## v0.4.14 - 2026-11-06

- Retake proposals from word timings; roadmap steps 14-18 (roadmap step 14) (#36) (ec51f7f)

## v0.4.13 - 2026-11-06

- Stinger transition for CONCAT (roadmap step 13) (#35) (182b833)

## v0.4.12 - 2026-11-06

- AI-generated sources: declared, conformed by CONCAT, marked downstream (roadmap step 12) (#34) (cf926d5)

## v0.4.11 - 2026-11-06

- One edit rendered in several aspects (roadmap step 11) (#33) (d96d46e)

## v0.4.10 - 2026-11-06

- PUNCH_IN: a hard-cut zoom on a subject box (roadmap step 10) (#32) (0403787)

## v0.4.9 - 2026-11-06

- Keyframe-aware TRIM / CUT: precision auto, reported per cut (roadmap step 9) (#31) (687b111)

## v0.4.8 - 2026-11-06

- Segment cache and partial re-render for CUT (roadmap step 8) (#30) (16e159a)

## v0.4.7 - 2026-11-06

- docs(roadmap): field review steps (2026-11-05) (#28) (cd06f2e)

## v0.4.6 - 2026-11-06

- test: FREEZE's held frame follows ffmpeg-skill 3.1.6 (the frame shown at T) (#29) (a732c7b)

## v0.4.5 - 2026-11-05

- docs(roadmap): bring status and wiring up to date (2026-11-05 review) (#27) (f27c0be)

## v0.4.4 - 2026-11-05

- Bump actions/setup-python from 5 to 7 (#24) (52c5fb0)

## v0.4.3 - 2026-11-05

- Bump actions/checkout from 4 to 7 (#23) (8795b27)

## v0.4.2 - 2026-10-31

- Support ffmpeg-skill 3.0.0: keep SDR HEVC TRIM/CUT re-encodes on H.264 (#26) (5f6e88d)

## v0.4.1 - 2026-10-31

- CROP via ffmpeg-skill crop.py: pixel-rectangle crops are owned here, not by the caller (roadmap step 5) (#25) (36f0092)

## v0.4.0 - 2026-10-31

- IMAGE_INSERT via ffmpeg-skill/insert; CHANGELOG, release workflow, dependabot (roadmap 4, 6) (#21) (f6e13a9)
- FREEZE and REVERSE via ffmpeg-skill; unsupported list from engine detection (roadmap 1-3) (#20) (3d65981)
- Add ECOSYSTEM_ROADMAP.md: gaps, wiring and PR-sized steps from the 2026-10-30 ecosystem audit (#19) (9616d56)
- Add the Sponsor badge and .github/FUNDING.yml (#18) (9d666e0)
- ci: keep CI green on Ubuntu 26.04 (Python 3.9, ffmpeg 8.0) (#17) (e580bf4)
- fix: align pyproject version with VERSION (0.4.0) (82f05c7)
- docs(readme): fresnel-style header with a Liquid Glass app icon (#15) (2656d9e)
- fix: work with any ffmpeg-skill version (capability detection, no version window) (#16) (4a6f7a4)
- Add SPEED.smooth (judder reduction via ffmpeg-skill/fit --smooth) (#14) (895f8b7)
- Add ROTATE operation (--rotate/--flip via ffmpeg-skill/fit) (#12) (9c82c72)
- OVERLAY no longer requires audio; bump SUPPORTED_MIN to ffmpeg-skill 0.10.0 (8faa726)
- Release 0.2.0: FILL.anchor and outputs[].encoding formalized in request_shape (5aeaee6)
- Verify ffmpeg-skill 0.10.0; correct RESIZE.height's documented status; flag FILL.anchor (c0322ea)
- Update CLAUDE.md status snapshot: PR #4 and PR #5 merged (8bad78f)
- Add dependencies: publish the ffmpeg-skill version range already enforced at runtime (7984029)
- Add CLAUDE.md: durable maintainer state for a session with no conversation memory (453d1dc)
- Add contract_version: a shape-version axis independent of the skill's release version (a751c7b)
- Add provides: publish Capability ids for cross-repository discovery (8b09041)
- Audit fixes: CONCAT single-dimension frame rule, odd-frame refusal for frame-keeping operations, engine-version and fixture notes (8a5e6c9)
- Frame semantics, typed encoding profile, media policy, real-media matrix (contract 0.1.0 additive; 0.2.0 designed in ADR-002) (94fd142)
- Production completeness: media compatibility, engine gaps, output validation, reuse re-validation, response self-check, doctor as capability discovery (347cf84)
- CI fixes: ffmpeg facts via ffmpeg-skill doctor, '.' path component, escape classification, ruff rule set (22161fa)
- Contract drift check, engine error-contract tests, CI on pull requests (b70de14)
- Implement video-editing-skill: typed edit requests executed through ffmpeg-skill (2c0619b)
- Initial commit (6438667)

## Before release automation (0.1.0 - 0.4.0, never tagged)

Later entries are written above this one by the release workflow, from the commits merged since the previous tag.

- 0.4.0: `SPEED.smooth` (`blend` / `interpolate`, ffmpeg-skill `fit.py --smooth`), ADR-012; then, unreleased on top
  of 0.4.0: no ffmpeg-skill version window (capability detection, ADR-013), `FREEZE` / `REVERSE` and an
  engine-neutral `unsupported` list (ADR-014), `IMAGE_INSERT` (ADR-015)
- 0.3.0: `ROTATE` (ffmpeg-skill `fit.py --rotate` / `--flip`), ADR-011
- 0.2.0: `FILL.anchor`, `outputs[].encoding` in the request shape (ADR-009); `OVERLAY` on audio-less video (ADR-010)
- 0.1.0: the typed edit graph (TRIM, CUT, CONCAT, SPEED, FIT, FILL, RESIZE, OVERLAY), contract, doctor, provenance,
  reuse, `provides` (ADR-006), `contract_version` (ADR-007), `dependencies` (ADR-008)
