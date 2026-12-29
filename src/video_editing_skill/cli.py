"""Command line: the process boundary.

  video-editing skill [--json]                      manifest / contract
  video-editing contract [--json]                   same document
  video-editing doctor [--json] [--workspace D] [--allowed-input R]...
  video-editing validate <request.json | -> --json --workspace D [--allowed-input R]...
  video-editing plan     <request.json | -> --json --workspace D [--allowed-input R]...   (dry run)
  video-editing run      <request.json | -> --json --workspace D [--allowed-input R]...

stdout carries exactly one JSON document under --json; everything else goes to stderr. Exit codes are
the error table's (0 success). The workspace and the allowed input roots are CLI arguments, never
request fields: a caller that produces the request (an agent, an AI) cannot widen them.
"""
import argparse
import json
import os
import sys
from typing import Any, Dict, List, Optional

from . import PLAN_SCHEMA, RESPONSE_SCHEMA, SKILL_ID, VERSION
from .canonical import stable_hash
from .contract import skill_contract
from .contract_check import run_check
from .doctor import doctor_report, format_doctor
from .errors import EditError
from .executor import Executor, _Failed
from .ffmpeg_skill import ENV_DIR, MIN_VERSION, engine_doctor, has_scripts, install_signal_handlers, locate, native_program, tool_versions
from .paths import PathPolicy
from .project import parse_request
from .response import check_response

MAX_REQUEST_BYTES = 4 * 1024 * 1024


def _utf8_streams() -> None:
    """stdout carries JSON with ensure_ascii=False; never let a legacy console code page (cp932, cp1252) break it."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except (AttributeError, ValueError):
            pass


def _print_json(doc: Any) -> None:
    sys.stdout.write(json.dumps(doc, indent=2, ensure_ascii=False, sort_keys=False) + "\n")
    sys.stdout.flush()


def _emit(doc: Dict[str, Any], command: str) -> None:
    """Print a response document only after it passed the response self-check; a document that does not conform is a bug
    and is reported as INTERNAL_ERROR rather than printed as a success."""
    problems = check_response(doc, command)
    if problems:
        raise EditError("INTERNAL_ERROR", "response self-check failed: " + "; ".join(problems[:5]), {"problems": problems, "command": command})
    _print_json(doc)


def _log(msg: str) -> None:
    sys.stderr.write(msg + "\n")
    sys.stderr.flush()


def _read_request(arg: str) -> Dict[str, Any]:
    if arg == "-":
        raw = sys.stdin.buffer.read(MAX_REQUEST_BYTES + 1)
    else:
        try:
            with open(arg, "rb") as fh:
                raw = fh.read(MAX_REQUEST_BYTES + 1)
        except OSError as exc:
            raise EditError("INVALID_REQUEST", f"cannot read request file: {exc.strerror}") from exc
    if len(raw) > MAX_REQUEST_BYTES:
        raise EditError("INVALID_REQUEST", f"request larger than {MAX_REQUEST_BYTES} bytes", {"reason": "oversized"})
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise EditError("INVALID_REQUEST", f"request is not valid UTF-8 JSON: {exc}") from exc
    return doc


def _engine(args: argparse.Namespace, project=None, *, ripple=False):
    skill = locate(args.ffmpeg_skill_dir)
    if skill is None:
        raise EditError("TOOL_ERROR", "ffmpeg-skill not found (set VIDEO_EDITING_FFMPEG_SKILL_DIR or --ffmpeg-skill-dir)", retryable=False)
    if skill.program:
        from .native_cut import check_request
        has_ripple = "--ripple" in (skill.cli_flags("cut") or ())
        if ripple:
            if not has_ripple:
                raise EditError("TOOL_ERROR", f"{skill.program}: missing cut --ripple", retryable=False)
            if skill.cli_flags("silence"):
                skill.tools.append("silence")
        else:
            check_request(project, skill.program, has_ripple)
    elif skill.missing_tools():
        raise EditError("TOOL_ERROR", f"ffmpeg-skill {skill.version} at {skill.root} lacks required tools {skill.missing_tools()}",
                        {"missing": [f"tool:ffmpeg-skill/{t}" for t in skill.missing_tools()]}, retryable=False)
    if skill.below_floor():
        raise EditError("TOOL_ERROR", f"ffmpeg-skill {skill.version} at {skill.root} is older than {'.'.join(map(str, MIN_VERSION))} "
                        "(its overlay.py has no -t bound for an audio-less input; ADR-010)", {"reason": "below_floor"}, retryable=False)
    doctor = engine_doctor(skill)
    if not doctor["ok"]:
        raise EditError("TOOL_ERROR", doctor.get("detail") or "ffmpeg-skill is not ready (ffmpeg / ffprobe missing)",
                        {"ffmpeg_skill_error": "missing_tool", "missing": doctor.get("missing", [])}, retryable=False)
    return skill, tool_versions(doctor), doctor


def _policy(args: argparse.Namespace) -> PathPolicy:
    if not args.workspace:
        raise EditError("INVALID_REQUEST", "--workspace is required")
    return PathPolicy(args.workspace, args.allowed_input or None)


def _envelope(project, extra: Dict[str, Any]) -> Dict[str, Any]:
    doc: Dict[str, Any] = {"ok": True, "schema": RESPONSE_SCHEMA, "skill": {"id": SKILL_ID, "version": VERSION}}
    doc.update(extra)
    doc["project"] = project.to_dict()
    doc["warnings"] = list(project.warnings)
    return doc


# ---------------------------------------------------------------- commands
def cmd_skill(args: argparse.Namespace) -> int:
    if getattr(args, "check", None) is not None:
        saved = _read_request(args.check) if args.check else None
        rep = run_check(saved)
        if args.json:
            _print_json(rep)
        else:
            print(f"contract check: {rep['status']}")
            for p in rep["implementation"]["problems"] + (rep.get("drift", {}).get("problems", [])):
                print("  - " + p)
        return 0 if rep["ok"] else 1
    doc = skill_contract()
    if args.json:
        _print_json(doc)
    else:
        print(f"{doc['name']} {doc['version']} ({doc['skill_id']})")
        for c in doc["capabilities"]:
            print(f"  {c['capability']:<20} {', '.join(c['operations'])}")
        for u in doc["unsupported"]:
            print(f"  {u['capability']:<20} NOT IMPLEMENTED: {u['reason']}")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    rep = doctor_report(args.ffmpeg_skill_dir, args.workspace, args.allowed_input or None)
    if args.json:
        _print_json(rep)
    else:
        print(format_doctor(rep))
    return 0 if rep["ok"] else 1


def cmd_validate(args: argparse.Namespace) -> int:
    policy = _policy(args)
    raw = _read_request(args.request)
    project = parse_request(raw, policy)
    _emit(_envelope(project, {"status": "valid", "command": "validate", "request_sha256": stable_hash(raw)}), "validate")
    return 0


def cmd_plan(args: argparse.Namespace) -> int:
    policy = _policy(args)
    raw = _read_request(args.request)
    project = parse_request(raw, policy)
    skill, versions, doctor = _engine(args, project)
    ex = Executor(project, skill, versions, _log if args.verbose else None, engine_doctor=doctor)
    ex.request_sha256 = stable_hash(raw)
    ex.probe_sources()
    plan = ex.plan(preview=not args.no_preview)
    doc = _envelope(project, {"status": "planned", "command": "plan", "schema": PLAN_SCHEMA, "dry_run": True, "request_sha256": ex.request_sha256,
                              "engine": {"ffmpeg-skill": skill.version, **versions}, "plan": plan})
    _emit(doc, "plan")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    policy = _policy(args)
    raw = _read_request(args.request)
    project = parse_request(raw, policy)
    skill, versions, doctor = _engine(args, project)
    install_signal_handlers()
    ex = Executor(project, skill, versions, _log if args.verbose else None, engine_doctor=doctor)
    ex.request_sha256 = stable_hash(raw)
    ex.probe_sources()
    try:
        execution = ex.run()
    except _Failed as failed:
        doc = failed.error.envelope()
        doc.update({"schema": RESPONSE_SCHEMA, "skill": {"id": SKILL_ID, "version": VERSION}, "status": failed.doc["status"], "command": "run",
                    "request_sha256": ex.request_sha256, "engine": {"ffmpeg-skill": skill.version, **versions},
                    "execution": failed.doc, "project": project.to_dict(), "warnings": list(project.warnings)})
        _emit(doc, "run")
        return failed.error.exit_code
    _emit(_envelope(project, {"status": execution["status"], "command": "run", "request_sha256": ex.request_sha256,
                              "engine": {"ffmpeg-skill": skill.version, **versions}, "execution": execution}), "run")
    return 0


def cmd_propose(args: argparse.Namespace) -> int:
    """Cut proposals with reasons (ADR-024): nothing is written or applied; the caller approves by id."""
    from .proposals import PROPOSALS_SCHEMA, check_proposals_doc, propose
    policy = _policy(args)
    raw = _read_request(args.request)
    skill = None
    if isinstance(raw, dict) and ("silence" in raw or "static" in raw):
        skill, _versions, _doctor = _engine(args)
    body = propose(raw, policy, skill)
    doc = {"ok": True, "schema": PROPOSALS_SCHEMA, "skill": {"id": SKILL_ID, "version": VERSION}, "command": "propose", "request_sha256": stable_hash(raw)}
    doc.update(body)
    problems = check_proposals_doc(doc)
    if problems:
        raise EditError("INTERNAL_ERROR", "response self-check failed: " + "; ".join(problems[:5]), {"problems": problems, "command": "propose"})
    _print_json(doc)
    return 0


# ---------------------------------------------------------------- parser
def cmd_ripple(args: argparse.Namespace) -> int:
    """Ripple cuts from a transcript selection (ADR-042): the frame cut list, a JSON EDL, the retimed transcript / subtitles and a
    CONDENSE request for `run`. The media is not cut here."""
    from .ripple import RESULT_SCHEMA, check_ripple_doc, ripple
    policy = _policy(args)
    raw = _read_request(args.request)
    skill = None
    offline = isinstance(raw, dict) and raw.get("fps") is not None and raw.get("duration") is not None and raw.get("silence") is False
    selected = args.ffmpeg_skill_dir or os.getenv(ENV_DIR)
    if not offline or (selected and not has_scripts(selected) and os.path.isfile(native_program(selected))):
        skill, _versions, _doctor = _engine(args, ripple=True)
    body = ripple(raw, policy, skill, overwrite=args.overwrite)
    doc = {"ok": True, "schema": RESULT_SCHEMA, "skill": {"id": SKILL_ID, "version": VERSION}, "command": "ripple", "request_sha256": stable_hash(raw)}
    doc.update(body)
    problems = check_ripple_doc(doc)
    if problems:
        raise EditError("INTERNAL_ERROR", "response self-check failed: " + "; ".join(problems[:5]), {"problems": problems, "command": "ripple"})
    _print_json(doc)
    return 0


def _add_common(p: argparse.ArgumentParser, request: bool) -> None:
    if request:
        p.add_argument("request", help="request JSON file, or - for stdin")
    p.add_argument("--json", action="store_true", help="print one JSON document on stdout")
    p.add_argument("--workspace", help="the only directory outputs may be written to (required for validate/plan/run)")
    p.add_argument("--allowed-input", action="append", metavar="ROOT", help="directory inputs may be read from (repeatable; default: the workspace)")
    p.add_argument("--ffmpeg-skill-dir", help="ffmpeg-skill checkout (default: VIDEO_EDITING_FFMPEG_SKILL_DIR or the usual locations)")
    p.add_argument("--verbose", action="store_true", help="progress on stderr")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="video-editing", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", action="version", version=f"video-editing-skill {VERSION}")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("skill", "contract"):
        s = sub.add_parser(name, help="machine-readable contract")
        _add_common(s, request=False)
        s.add_argument("--check", nargs="?", const="", metavar="FILE", default=None,
                       help="verify the contract against the implementation and docs; with FILE (or -) also report drift from that saved contract; exit 1 on any problem")
        s.set_defaults(func=cmd_skill)
    d = sub.add_parser("doctor", help="environment report")
    _add_common(d, request=False)
    d.set_defaults(func=cmd_doctor)
    v = sub.add_parser("validate", help="validate a request (no engine needed)")
    _add_common(v, request=True)
    v.set_defaults(func=cmd_validate, json=True)
    pl = sub.add_parser("plan", help="dry run: operation graph, timeline, tool calls; writes no media")
    _add_common(pl, request=True)
    pl.add_argument("--no-preview", action="store_true", help="skip ffmpeg-skill --dry-run command previews")
    pl.set_defaults(func=cmd_plan, json=True)
    pr = sub.add_parser("propose", help="cut proposals with reasons (retakes); writes and applies nothing")
    _add_common(pr, request=True)
    pr.set_defaults(func=cmd_propose, json=True)
    rp = sub.add_parser("ripple", help="cuts from a transcript selection: frame cut list, EDL, retimed transcript / subtitles, a CONDENSE request; cuts no media")
    _add_common(rp, request=True)
    rp.add_argument("--overwrite", action="store_true", help="replace the EDL / retimed files when they exist")
    rp.set_defaults(func=cmd_ripple, json=True)
    r = sub.add_parser("run", help="execute the request")
    _add_common(r, request=True)
    r.set_defaults(func=cmd_run, json=True)
    return ap


def main(argv: Optional[List[str]] = None) -> int:
    _utf8_streams()
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except EditError as exc:
        if getattr(args, "json", False):
            _print_json(exc.envelope())
        _log(f"error: [{exc.code}] {exc.message}")
        return exc.exit_code
    except KeyboardInterrupt:
        cancelled = EditError("CANCELLED", "interrupted")
        if getattr(args, "json", False):
            _print_json(cancelled.envelope())
        _log("interrupted")
        return cancelled.exit_code
    except Exception as exc:  # a bug: still one parseable document, never a traceback on stdout
        err = EditError("INTERNAL_ERROR", f"{type(exc).__name__}: {exc}")
        if getattr(args, "json", False):
            _print_json(err.envelope())
        import traceback
        _log("".join(traceback.format_exc().splitlines(True)[-8:]))
        return err.exit_code


if __name__ == "__main__":
    sys.exit(main())
