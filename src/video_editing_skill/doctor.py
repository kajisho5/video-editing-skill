"""Environment report: python, ffmpeg-skill (location, version, tools), ffmpeg / ffprobe, path policy.

Prints no environment variables and no secrets. Exit 1 when the skill cannot run here.
"""
import platform
from typing import Any, Dict, List, Optional

from . import CONTRACT_SCHEMA, CONTRACT_VERSION, DOCTOR_SCHEMA, PLAN_SCHEMA, REQUEST_SCHEMA, RESPONSE_SCHEMA, SKILL_ID, VERSION
from .contract import TOOL_REQUIREMENTS
from .errors import EditError
from .compiler import OPERATION_FLAGS
from .ffmpeg_skill import ENGINE_TOOLS, ENV_DIR, FLAG_SPELLINGS, MIN_VERSION, OPTIONAL_TOOLS, REQUIRED_TOOLS, engine_doctor, locate, missing_capabilities
from .operations import OPERATIONS, unsupported_list
from .paths import PathPolicy


def operation_availability(skill, eng: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Per operation type: AVAILABLE only when its ffmpeg-skill tool exists, takes every flag the type always passes
    (detected from the checkout), and every encoder / filter it needs is reported present by ffmpeg-skill's doctor;
    otherwise MISSING with the gaps named. Nothing is reported available on a guess."""
    rows = []
    for t in sorted(OPERATIONS):
        spec = OPERATIONS[t]
        script = spec["tool"].split("/", 1)[1]
        missing: List[str] = []
        if skill is None:
            missing.append("ffmpeg-skill")
        else:
            if not skill.version_supported():
                missing.append(f"ffmpeg-skill version {skill.version} (needs >={_floor()})")
            if skill.program and t != "CUT":
                missing.append("native engine does not support this general operation")
            if script not in skill.tools:
                missing.append(f"tool:{spec['tool']}")
            else:
                missing += [f"flag:{spec['tool']} {f}" for f in skill.missing_flags(script, OPERATION_FLAGS[t])]
            missing += missing_capabilities(eng or {}, TOOL_REQUIREMENTS[spec["tool"]]) if eng is not None else ["ffmpeg-skill doctor did not run"]
        rows.append({"type": t, "tool_id": f"{SKILL_ID}/{t.lower()}", "capability": spec["capability"], "executed_by": spec["tool"],
                     "required_capabilities": list(TOOL_REQUIREMENTS[spec["tool"]]),
                     "status": "AVAILABLE" if not missing else "MISSING", "missing": missing})
    return rows


def unsupported_detected(skill) -> List[Dict[str, Any]]:
    """The contract's declared gaps, each with whether the detected checkout ships the ffmpeg-skill tool that would execute
    it (AVAILABLE / MISSING; None when the type has no engine tool or no checkout was found). A gap is this Skill's: the
    contract never says the engine lacks a tool, the checkout is asked (ADR-014)."""
    rows = []
    for u in unsupported_list():
        tool = u.get("engine_tool")
        status = None
        if tool and skill is not None:
            status = "AVAILABLE" if tool.split("/", 1)[1] in skill.tools else "MISSING"
        rows.append(dict(u, engine_tool_status=status))
    return rows


def _only_optional_tool_missing(row: Dict[str, Any]) -> bool:
    """MISSING only because the checkout does not ship the optional tool the type runs on (ADR-014): the type is unavailable
    here, the rest of the Skill is not affected."""
    optional = {f"tool:ffmpeg-skill/{t}" for t in OPTIONAL_TOOLS}
    return bool(row["missing"]) and all(m in optional for m in row["missing"])


def _floor() -> str:
    return ".".join(map(str, MIN_VERSION))


def engine_compatibility(skill) -> Dict[str, Any]:
    """What was detected about the installed ffmpeg-skill, per tool: where its flags were read (contract / help / None
    when undetected) and the spelling each renamed flag resolves to. Reported as found, never inferred from the version."""
    tools: Dict[str, Any] = {}
    skill.detect_flags()
    for t in ENGINE_TOOLS:
        if t not in skill.tools:
            continue
        known = skill.cli_flags(t)
        tools[t] = {"flags_from": skill.flag_source.get(t), "flag_count": len(known) if known is not None else None,
                    "spellings": {f: skill.resolve_flag(t, f) for f in FLAG_SPELLINGS if t != "probe"}}
    # cut.py --smart (3.2.3+): what precision smart runs as on this checkout (ADR-031)
    return {"version_floor": ">=" + _floor(), "upper_bound": None, "tools": tools,
            "smart_cut": not skill.program and "cut" in skill.tools and skill.cut_has_smart()}


def doctor_report(ffmpeg_skill_dir: Optional[str] = None, workspace: Optional[str] = None, allowed_inputs: Optional[List[str]] = None) -> Dict[str, Any]:
    checks: List[Dict[str, Any]] = []
    problems: List[str] = []
    checks.append({"check": "python", "status": "AVAILABLE", "version": platform.python_version(), "platform": platform.system()})
    checks.append({"check": "skill", "status": "AVAILABLE", "id": SKILL_ID, "version": VERSION})

    try:
        skill = locate(ffmpeg_skill_dir)
    except EditError as exc:
        skill = None
        problems.append(exc.message)
    if skill is None:
        checks.append({"check": "ffmpeg-skill", "status": "MISSING",
                       "detail": f"not found; set {ENV_DIR} or --ffmpeg-skill-dir to a directory containing ffmpeg-skill or scripts/probe.py"})
        problems.append("ffmpeg-skill not found")
    else:
        missing = skill.missing_tools()
        ok = skill.version_supported() and not missing
        checks.append({"check": "ffmpeg-skill", "status": "AVAILABLE" if ok else "DEGRADED", "version": skill.version, "root": skill.root,
                       "version_supported": skill.version_supported(), "missing_tools": missing,
                       "detail": None if ok else (f"version below the {_floor()} floor" if not skill.version_supported() else f"missing tools {missing}")})
        if not ok:
            problems.append("ffmpeg-skill version or tools unsupported")
        skill.detect_flags()
        for t in ENGINE_TOOLS:
            row: Dict[str, Any] = {"check": f"tool:ffmpeg-skill/{t}", "status": "AVAILABLE" if t in skill.tools else "MISSING"}
            if t in OPTIONAL_TOOLS:
                row["optional"] = True
            if t in skill.tools:
                row["flags_from"] = skill.flag_source.get(t) or "undetected"
                for f in FLAG_SPELLINGS:
                    if t != "probe":
                        row["uses_" + f.lstrip("-")] = skill.resolve_flag(t, f)
            checks.append(row)

    eng: Optional[Dict[str, Any]] = None
    if skill is not None:
        eng = engine_doctor(skill)
        for name in ("ffmpeg", "ffprobe"):
            v = eng.get(name)
            checks.append({"check": name, "status": "AVAILABLE" if v else "MISSING", "version": v, "source": "ffmpeg-skill doctor"})
            if not v:
                problems.append(f"{name} not available to ffmpeg-skill")
        if eng.get("missing"):
            checks.append({"check": "ffmpeg-skill:capabilities", "status": "DEGRADED", "missing": eng["missing"], "detail": eng.get("detail")})
            problems.append("ffmpeg-skill reports missing capabilities")
    else:
        for name in ("ffmpeg", "ffprobe"):
            checks.append({"check": name, "status": "UNKNOWN", "detail": "reported by ffmpeg-skill doctor once ffmpeg-skill is found"})

    if workspace:
        try:
            policy = PathPolicy(workspace, allowed_inputs)
            checks.append({"check": "path_policy", "status": "AVAILABLE", **policy.describe()})
        except EditError as exc:
            checks.append({"check": "path_policy", "status": "MISSING", "detail": exc.message})
            problems.append("path policy: " + exc.message)
    else:
        checks.append({"check": "path_policy", "status": "UNKNOWN", "detail": "pass --workspace to check a workspace"})

    operations = operation_availability(skill, eng)
    notes: List[str] = []
    if skill and skill.program:
        notes.append("native: one CUT with precision frame, no segment_cache, encoding or max_size")
    for row in operations:
        if row["status"] == "AVAILABLE":
            continue
        if _only_optional_tool_missing(row):
            notes.append(f"operation {row['type']} unavailable with this ffmpeg-skill checkout: " + ", ".join(row["missing"]))
        else:
            problems.append(f"operation {row['type']} unavailable: " + ", ".join(row["missing"]))
    supported = [r["type"] for r in operations if r["status"] == "AVAILABLE"]
    return {"schema": DOCTOR_SCHEMA, "ok": not problems, "skill": {"id": SKILL_ID, "version": VERSION},
            "contract": {"schema": CONTRACT_SCHEMA, "version": VERSION, "contract_version": CONTRACT_VERSION,
                         "request": REQUEST_SCHEMA, "response": RESPONSE_SCHEMA, "plan": PLAN_SCHEMA, "doctor": DOCTOR_SCHEMA},
            "engine": {"id": "ffmpeg-skill", "found": skill is not None, "version": skill.version if skill else None, "root": skill.root if skill else None,
                       "version_supported": skill.version_supported() if skill else None, "tools_required": list(REQUIRED_TOOLS),
                       "tools_missing": skill.missing_tools() if skill else list(REQUIRED_TOOLS),
                       "tools_optional": list(OPTIONAL_TOOLS), "tools_optional_missing": skill.missing_optional_tools() if skill else list(OPTIONAL_TOOLS),
                       "ffmpeg": (eng or {}).get("ffmpeg"), "ffprobe": (eng or {}).get("ffprobe"), "ready": bool((eng or {}).get("ok")),
                       "capabilities_missing": list((eng or {}).get("missing") or []), "capabilities_reported": isinstance((eng or {}).get("available"), list),
                       **({"native_cut": {"precision": ["frame"]}} if skill and skill.program else {}),
                       **({"native_ripple": {"rule": "ripple@1", "silence": bool(skill.cli_flags("silence")),
                                             "subtitles": ["srt", "vtt"], "render": "transcript cut only"}}
                          if skill and skill.program and "--ripple" in (skill.cli_flags("cut") or ()) else {}),
                       "compatibility": engine_compatibility(skill) if skill else None},
            "operations": operations, "supported_operations": supported,
            "unsupported": unsupported_detected(skill),
            "checks": checks, "problems": problems, "notes": notes,
            "summary": ("ready to edit" + (" (" + "; ".join(notes) + ")" if notes else "")) if not problems else "not ready: " + "; ".join(problems),
            "secrets_shown": False}


def format_doctor(rep: Dict[str, Any]) -> str:
    lines = [f"video-editing-skill {rep['skill']['version']}: {rep['summary']}",
             "  operations: " + ", ".join(f"{r['type']}={r['status']}" for r in rep.get("operations", []))]
    for c in rep["checks"]:
        extra = " ".join(f"{k}={v}" for k, v in c.items() if k not in ("check", "status", "detail") and v not in (None, [], {}))
        line = f"  {c['check']:<28} {c['status']:<10} {extra}"
        if c.get("detail"):
            line += f"  ({c['detail']})"
        lines.append(line.rstrip())
    return "\n".join(lines)
