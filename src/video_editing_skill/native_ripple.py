"""Bridge an explicit native engine to ripple@1, including its approved CONDENSE."""
import json
import os
import tempfile
from typing import Any, Dict, Optional

from .errors import EditError
from .ffmpeg_skill import FfmpegSkill, ToolRun, run_tool, tool_error


def supported(op: Any) -> bool:
    # Only the single, cut-only CONDENSE emitted by ripple. Never discard a speed rule or a review request.
    return bool(op.type == "CONDENSE" and op.params["rules"] == {"transcript": {"action": "cut"}}
                and op.params["default"] == {"action": "keep"} and op.params["output"] == "result")


def call(skill: FfmpegSkill, workspace: str, src: str, job: Dict[str, Any],
         output: Optional[str] = None, timeout: float = 3600) -> ToolRun:
    if "--ripple" not in (skill.cli_flags("cut") or ()):
        raise EditError("TOOL_ERROR", f"{skill.program}: missing cut --ripple", retryable=False)
    with tempfile.TemporaryDirectory(prefix=".ripple-", dir=workspace) as tmp:
        path = os.path.join(tmp, "job.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(job, fh, ensure_ascii=False, allow_nan=False)
        argv = [src, "--ripple", path, "-o", output or os.path.join(tmp, "preview.mp4")]
        return run_tool(skill, "cut", argv, timeout, dry_run=output is None)


def approved(op: Any) -> Dict[str, Any]:
    if not supported(op):
        raise EditError("INVALID_REQUEST", "unsupported native CONDENSE")
    return {"spans": [{k: str(s[k].value) for k in ("start", "end")} for s in op.params["segments"]]}


def plan(skill: FfmpegSkill, workspace: str, src: str, job: Dict[str, Any]) -> Dict[str, Any]:
    run = call(skill, workspace, src, job)
    if not run.ok or not run.document:
        raise tool_error(run, f"{skill.program}: ripple planning")
    result = run.document.get("ripple")
    if (run.document.get("dry_run") is not True or not isinstance(result, dict) or result.get("rule") != "ripple@1"
            or not result.get("cuts") or not result.get("events") or len(result.get("subtitles", [])) != len(job["subtitles"])
            or bool(result.get("transcript")) != ("transcript" in job)):
        raise EditError("TOOL_ERROR", f"{skill.program}: incomplete ripple plan")
    return result
