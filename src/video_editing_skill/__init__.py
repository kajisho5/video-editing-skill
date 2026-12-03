"""video-editing-skill: a deterministic, verifiable video editing Skill.

It turns a typed edit request (sources, operations, outputs) into an operation graph, compiles every
operation to a typed call of an ffmpeg-skill tool, runs it inside a workspace boundary and validates
the result. It holds no editing judgement: what to cut, which camera to use and why belong to the
caller (video-production-agent). See README.md.
"""

SKILL_ID = "video-editing"
PACKAGE_NAME = "video-editing-skill"
VERSION = "0.10.2"

# Two independent axes (docs/decisions.md ADR-007): VERSION is this package's own release
# version and can move on any release, including one that adds nothing a dependent needs to
# react to. CONTRACT_VERSION is the version of the *shape* the contract publishes (pinned
# blocks: operations, capabilities, schemas, execution guarantees, ...) and changes only when
# that shape changes in a breaking way - a dependent pins a range against CONTRACT_VERSION,
# never VERSION. Bumped to "6.0" for 0.6.0 (docs/decisions.md ADR-031): TRIM / CUT `precision` gained `smart`
# (a value in the pinned `operations` block's parameter docs). Before that, bumped to "5.0" for 0.5.0 (docs/decisions.md ADR-029): the pinned `operations` block
# gained PUNCH_IN and CONDENSE, TRIM / CUT `precision: auto` and CONCAT's `stinger` transition (0.4.8 to
# 0.4.18 shipped them under "4.0"), and `capability_names` / `request_shape` / `response_shape` changed with
# them. Before that, bumped to "4.0" for 0.4.0 (docs/decisions.md ADR-012): SPEED gained an
# optional `smooth` parameter (a new key in the pinned `operations` block's SPEED parameter
# doc) - breaking by this repo's own pinning convention, the same shape of change ADR-009's
# `FILL.anchor` was, even though a request that omits `smooth` compiles to the exact argv it
# always did. Previously bumped to "3.0" for 0.3.0 (docs/decisions.md ADR-011): a new `ROTATE`
# operation type (a new key in the pinned `operations` block, and a new `capabilities` entry)
# - breaking by this repo's own pinning convention, even though it removes or narrows nothing
# a 0.2.x caller relied on. Before that, bumped to "2.0" for 0.2.0 (ADR-009): FILL gained an
# `anchor` parameter and `outputs[].encoding` was formalized in `request_shape`.
CONTRACT_VERSION = "7.0"

REQUEST_SCHEMA = "video-editing/request@1"
RESPONSE_SCHEMA = "video-editing/response@1"
PLAN_SCHEMA = "video-editing/plan@1"
CONTRACT_SCHEMA = "video-editing/contract@1"
DOCTOR_SCHEMA = "video-editing/doctor@1"

__version__ = VERSION
