"""The media engine boundary: locating ffmpeg-skill and running one of its tools.

video-editing-skill never runs ffmpeg itself. Every media operation is a subprocess
    [python, <ffmpeg-skill>/scripts/<tool>.py, <typed argv>, --json]
or, for an explicitly selected native engine, [<program>, <tool>, <typed argv>, --json]
built from validated values, in its own process group, with a scrubbed environment and a timeout.
The reply is ffmpeg-skill's --json document ({"status": "completed" | "failed", ...}).

An explicit --ffmpeg-skill-dir or VIDEO_EDITING_FFMPEG_SKILL_DIR is authoritative.
Only without either do we search ~/.claude/skills/ffmpeg-skill,
./vendor/ffmpeg-skill, ../ffmpeg-skill, ../kajisho5/ffmpeg-skill. A directory counts when it has scripts/probe.py.
"""
import json
import os
import re
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Dict, FrozenSet, Iterable, List, Optional, Set, Tuple

from .errors import EditError
from .native_cut import inspect_engine

ENV_DIR = "VIDEO_EDITING_FFMPEG_SKILL_DIR"
# No version window (ADR-013). What differs between ffmpeg-skill releases - which tools exist, which flags each tool
# takes, which probe key carries which meaning - is detected from the installed checkout itself (its `contract --json`,
# or each tool's `--help` where an older checkout has no usable contract). The one number kept is a floor for the one
# requirement no flag reveals: 0.9.x's overlay.py (-loop 1 image + -shortest, no explicit -t) could run far longer than
# the source on an audio-less input; 0.10.0 added an explicit -t bound (verified against real, audio-less footage), so
# OVERLAY does not refuse those inputs up front (ADR-010). A version string that does not parse is not evidence of an
# old release and is not refused for it.
MIN_VERSION = (0, 10, 0)
FIT_BOUNDED_SINCE = (0, 16, 10)   # fit.py's aspect-only canvas rule changed here (FfmpegSkill.fit_bounds_by_source)
KEEP_HEVC_DEFAULT_SINCE = (3, 0, 0)   # cut.py re-encodes SDR HEVC as HEVC by default from here (FfmpegSkill.cut_keeps_hevc_by_default)
SQUARES_PIXELS_SINCE = (3, 1, 6)   # tools that scale, crop, join or draw first make non-square pixels square at the display aspect (FfmpegSkill.squares_pixels)
FREEZE_HOLDS_AT_SINCE = (3, 1, 6)   # freeze.py --at T holds the frame shown at T from here, before: the frame before T (FfmpegSkill.freeze_holds_frame_at_t)
REQUIRED_TOOLS = ("probe", "cut", "join", "fit", "overlay")
# Tools only their own operation type needs (ADR-014): FREEZE -> freeze.py (shipped from ffmpeg-skill 0.16.0; the
# pinned 0.11.0 has none), REVERSE -> reverse.py (from 0.11.0), IMAGE_INSERT -> insert.py (from 0.11.0, ADR-015). A
# checkout without one still runs every other operation; doctor reports that one type MISSING (`tool:ffmpeg-skill/<name>`,
# detected from the checkout, never inferred from its version) and a request using it is refused before anything runs.
# This is the capability gate for a type newer than MIN_VERSION: the floor itself is not raised for it. CROP -> crop.py
# (from 0.11.0, ADR-016) is optional the same way.
# broll / audio: a stinger's sound (ADR-023); silence / scenes: measured spans for `propose` (ADR-025)
# export: outputs[].max_size (ADR-028); look: a stinger's frame at its cut point, written with its alpha so the cover is measured (ADR-032)
OPTIONAL_TOOLS = ("freeze", "reverse", "insert", "crop", "broll", "audio", "silence", "scenes", "export", "look")
ENGINE_TOOLS = REQUIRED_TOOLS + OPTIONAL_TOOLS
# A typed flag whose CLI spelling changed between releases, with the spellings in order of preference: ffmpeg-skill
# 1.10 added --quality (same CRF scale and default) and 2.0 removed --crf from every re-encoding tool that takes it.
FLAG_SPELLINGS: Dict[str, Tuple[str, ...]] = {"--crf": ("--quality", "--crf")}
_FLAG_RE = re.compile(r"(?<![\w-])(--[a-z0-9][a-z0-9-]*)")
_ENV_KEEP = ("PATH", "HOME", "TMPDIR", "TEMP", "TMP", "LANG", "LC_ALL", "TERM", "SYSTEMROOT", "SYSTEMDRIVE", "PATHEXT",
             "COMSPEC", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "PROGRAMDATA")


def parse_version(text: str) -> Optional[Tuple[int, int, int]]:
    m = re.match(r"^(\d+)\.(\d+)\.(\d+)", text or "")
    return (int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None


@dataclass
class FfmpegSkill:
    root: str
    version: str
    tools: List[str]
    # CLI flags per tool, detected from the checkout on first use (detect_flags); None for a tool means "not detected",
    # and then flags are passed under their historical spelling exactly as before detection existed.
    flags: Optional[Dict[str, FrozenSet[str]]] = field(default=None, repr=False, compare=False)
    flag_source: Dict[str, str] = field(default_factory=dict, repr=False, compare=False)

    program: Optional[str] = None
    native_report: Optional[Dict[str, Any]] = None

    def script(self, tool: str) -> str:
        return os.path.join(self.root, "scripts", f"{tool}.py")

    def below_floor(self) -> bool:
        v = parse_version(self.version)
        return v is not None and v < MIN_VERSION

    def version_supported(self) -> bool:
        """Not below MIN_VERSION. There is no upper bound: a newer release is used through what it is detected to offer."""
        return not self.below_floor()

    def fit_bounds_by_source(self) -> bool:
        """fit.py's aspect-only canvas (no --width): from 0.16.10 it never exceeds the source in either dimension (a
        16:9 source at 9:16 keeps its height); before, it kept the source width for a narrower aspect and the height for
        a wider one (1280x720 at 9:16 came out 1280x2276). This is behaviour, not a flag, so it is the one rule chosen by
        the release that changed it; a version that does not parse gets the current rule."""
        v = parse_version(self.version)
        return v is None or v >= FIT_BOUNDED_SINCE

    def cut_keeps_hevc_by_default(self) -> bool:
        """cut.py re-encodes an SDR HEVC source as HEVC by default from 3.0.0 (before: x264, like every other re-encoding
        tool), and 3.0.0 added `--no-keep-hevc` to restore x264 (ADR-017). Read from the flag where flags were detected;
        where they were not, from the version (a version that does not parse is not evidence of 3.x)."""
        known = self.cli_flags("cut")
        if known is not None:
            return "--no-keep-hevc" in known
        v = parse_version(self.version)
        return v is not None and v >= KEEP_HEVC_DEFAULT_SINCE

    def cut_has_smart(self) -> bool:
        """cut.py --smart (ffmpeg-skill 3.2.3+): the keyframe-aware cut that re-encodes only the partial GOPs at each cut
        point and copies the whole GOPs between (ADR-031). Only a checkout whose flags were detected and list it counts:
        an undetected one is not assumed to have it, so a precision smart TRIM / CUT there re-encodes the whole cut."""
        known = self.cli_flags("cut")
        return known is not None and "--smart" in known

    def freeze_holds_frame_at_t(self) -> bool:
        """freeze.py --at T --mode insert holds the frame shown at T from 3.1.6 (ffmpeg-skill #411, shipped in #416); through
        3.1.5 it held the frame before T, which at a cut is the last frame of the previous shot. The timeline this skill
        reports for FREEZE (a speed-0 segment at source instant T) describes the 3.1.6 picture. This is behaviour, not a
        flag, so it is chosen by the release that changed it; a version that does not parse gets the current rule."""
        v = parse_version(self.version)
        return v is None or v >= FREEZE_HOLDS_AT_SINCE

    def squares_pixels(self) -> bool:
        """From 3.1.6 (ffmpeg-skill #411) every tool that scales, crops, joins or draws works on the displayed frame of a
        source with non-square pixels (HDV 1440x1080 at SAR 4:3 is 1920x1080); before, on the stored one, whose picture came out
        squashed. This is behaviour, not a flag, so it is chosen by the release that changed it; a version that does not parse
        gets the current rule."""
        v = parse_version(self.version)
        return v is None or v >= SQUARES_PIXELS_SINCE

    def missing_tools(self) -> List[str]:
        return [t for t in REQUIRED_TOOLS if t not in self.tools]

    def missing_optional_tools(self) -> List[str]:
        return [t for t in OPTIONAL_TOOLS if t not in self.tools]

    # ------------------------------------------------------------ flag detection
    def detect_flags(self, timeout: float = 60.0) -> Dict[str, FrozenSet[str]]:
        if self.flags is None:
            self.flags, self.flag_source = detect_flags(self, timeout)
        return self.flags

    def cli_flags(self, tool: str) -> Optional[FrozenSet[str]]:
        return self.detect_flags().get(tool)

    def resolve_flag(self, tool: str, flag: str) -> Optional[str]:
        """The spelling of `flag` this checkout's `tool` accepts (FLAG_SPELLINGS, most preferred first), or None when it
        accepts none of them. Undetected flags pass through unchanged."""
        known = self.cli_flags(tool)
        if known is None:
            return flag
        for spelling in FLAG_SPELLINGS.get(flag, (flag,)):
            if spelling in known:
                return spelling
        return None

    def missing_flags(self, tool: str, flags: Iterable[str]) -> List[str]:
        return [f for f in flags if self.resolve_flag(tool, f) is None]

    def to_dict(self) -> Dict[str, Any]:
        return {"id": "ffmpeg-skill", "version": self.version, "root": self.root, "tools": list(self.tools),
                "version_supported": self.version_supported(), "missing_tools": self.missing_tools()}


def _flags_from_contract(doc: Any) -> Dict[str, FrozenSet[str]]:
    """{tool: flags} from an ffmpeg-skill `contract --json` document (tools[].input_schema.properties[].cli)."""
    out: Dict[str, FrozenSet[str]] = {}
    if not isinstance(doc, dict) or not isinstance(doc.get("tools"), list):
        return out
    for spec in doc["tools"]:
        if not isinstance(spec, dict):
            continue
        name = str(spec.get("id") or spec.get("name") or "").split("/")[-1]
        props = (spec.get("input_schema") or {}).get("properties") if isinstance(spec.get("input_schema"), dict) else None
        if not name or not isinstance(props, dict):
            continue
        flags: Set[str] = set()
        for p in props.values():
            cli = p.get("cli") if isinstance(p, dict) else None
            if isinstance(cli, list):
                flags.update(c for c in cli if isinstance(c, str) and c.startswith("--"))
        if flags:
            out[name] = frozenset(flags)
    return out


def _run_quiet(cmd: List[str], timeout: float) -> Optional[str]:
    try:
        proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, env=clean_env(), timeout=timeout, **_group_kwargs())
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout.decode("utf-8", errors="replace") if proc.returncode == 0 else None


def detect_flags(skill: FfmpegSkill, timeout: float = 60.0) -> Tuple[Dict[str, FrozenSet[str]], Dict[str, str]]:
    """Which CLI flags each ENGINE_TOOLS tool of this checkout takes, and where that was read. ffmpeg-skill's own
    machine-readable contract first (`scripts/_contract.py --json`; `scripts/contract.py --json` in a checkout that
    names it so); for a tool the contract does not describe, its argparse `--help`. A tool neither source describes
    is left out (undetected), never guessed."""
    flags: Dict[str, FrozenSet[str]] = {}
    source: Dict[str, str] = {}
    for name in ("_contract.py", "contract.py"):
        script = os.path.join(skill.root, "scripts", name)
        if not os.path.isfile(script):
            continue
        out = _run_quiet([sys.executable, script, "--json"], timeout)
        found = _flags_from_contract(_parse_json(out or ""))
        for tool in ENGINE_TOOLS:
            if tool in found and tool not in flags:
                flags[tool], source[tool] = found[tool], "contract"
        if all(t in flags for t in ENGINE_TOOLS if t in skill.tools):
            break
    for tool in ENGINE_TOOLS:
        if tool in flags or tool not in skill.tools:
            continue
        out = _run_quiet([sys.executable, skill.script(tool), "--help"], timeout)
        found_help = set(_FLAG_RE.findall(out or "")) - {"--help"}
        if found_help:
            flags[tool], source[tool] = frozenset(found_help), "help"
    return flags, source


def has_scripts(path: str) -> bool:
    return os.path.isfile(os.path.join(path, "scripts", "probe.py"))


def _candidate(path: str) -> Optional[FfmpegSkill]:
    if not has_scripts(path):
        return None
    version = "unknown"
    pj = os.path.join(path, "package.json")
    if os.path.isfile(pj):
        try:
            with open(pj, encoding="utf-8") as fh:
                version = str(json.load(fh).get("version", "unknown"))
        except (OSError, ValueError):
            pass
    tools = sorted(f[:-3] for f in os.listdir(os.path.join(path, "scripts")) if f.endswith(".py") and not f.startswith("_"))
    return FfmpegSkill(os.path.realpath(path), version, tools)


def native_program(root: str) -> str:
    return os.path.join(root, "ffmpeg-skill.exe" if os.name == "nt" else "ffmpeg-skill")


def locate(explicit: Optional[str] = None) -> Optional[FfmpegSkill]:
    selected = explicit or os.environ.get(ENV_DIR)
    if selected:
        old = _candidate(selected)
        if old:
            return old
        root = os.path.realpath(selected)
        program = native_program(root)
        if not os.path.isfile(program):
            raise EditError("TOOL_ERROR", f"ffmpeg-skill not found at {program} or {root}/scripts/probe.py", retryable=False)
        native = inspect_engine(program, clean_env())
        return FfmpegSkill(root, native["doctor"]["version"], ["probe", "cut"], native["flags"],
                           {"probe": "tools", "cut": "tools"}, program, native["doctor"])
    candidates: List[str] = []
    candidates += [os.path.expanduser("~/.claude/skills/ffmpeg-skill"), os.path.join(os.getcwd(), "vendor", "ffmpeg-skill"),
                   os.path.join(os.getcwd(), "..", "ffmpeg-skill"), os.path.join(os.getcwd(), "..", "kajisho5", "ffmpeg-skill")]
    for c in candidates:
        found = _candidate(c)
        if found:
            return found
    return None


def engine_doctor(skill: FfmpegSkill, timeout: float = 60.0) -> Dict[str, Any]:
    """ffmpeg-skill's own doctor (`scripts/_contract.py doctor --json`): ffmpeg / ffprobe versions and whether
    its required capabilities are present. This skill never runs ffmpeg or ffprobe itself, not even for a
    version string; ffmpeg-skill is the only FFmpeg boundary."""
    if skill.native_report:
        # Rust doctor requires both executables but reports only FFmpeg's version.
        return {"ok": True, "ffmpeg": skill.native_report["ffmpeg"], "ffprobe": "present (version unknown)",
                "missing": [], "available": None, "detail": None}
    script = os.path.join(skill.root, "scripts", "_contract.py")
    result: Dict[str, Any] = {"ffmpeg": None, "ffprobe": None, "ok": False, "missing": [], "available": None, "detail": None}
    if not os.path.isfile(script):
        result["detail"] = "ffmpeg-skill has no scripts/_contract.py doctor"
        return result
    cmd = [sys.executable, script, "doctor", "--json"]
    try:
        proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, env=clean_env(), timeout=timeout, **_group_kwargs())
    except (OSError, subprocess.SubprocessError) as exc:
        result["detail"] = f"doctor could not run: {exc}"
        return result
    doc = _parse_json(proc.stdout.decode("utf-8", errors="replace"))
    if not isinstance(doc, dict):
        result["detail"] = "doctor printed no JSON: " + proc.stderr.decode("utf-8", errors="replace").strip()[-200:]
        return result
    result["ffmpeg"] = doc.get("ffmpeg") or None
    result["ffprobe"] = doc.get("ffprobe") or None
    result["missing"] = [m for m in doc.get("missing", []) if isinstance(m, str)]
    if isinstance(doc.get("available"), list):   # ffmpeg-skill >= 0.9 lists the encoders / filters it found
        result["available"] = sorted(a for a in doc["available"] if isinstance(a, str))
    result["ok"] = bool(doc.get("ok")) and bool(result["ffmpeg"]) and bool(result["ffprobe"])
    if not result["ok"]:
        result["detail"] = "ffmpeg-skill doctor: missing " + ", ".join(result["missing"] or ["ffmpeg / ffprobe"])
    return result


def tool_versions(doctor: Dict[str, Any]) -> Dict[str, Optional[str]]:
    return {"ffmpeg": doctor.get("ffmpeg"), "ffprobe": doctor.get("ffprobe")}


def missing_capabilities(doctor: Dict[str, Any], required: List[str]) -> List[str]:
    """Which of `required` (ffmpeg, ffprobe, encoder:x, filter:y) ffmpeg-skill's doctor did not find. When the doctor lists
    what is available, absence from that list counts; otherwise only its explicit `missing` entries do."""
    available = doctor.get("available")
    missing = set(doctor.get("missing") or [])
    out = []
    for cap in required:
        if cap in ("ffmpeg", "ffprobe"):
            if not doctor.get(cap):
                out.append(cap)
        elif cap in missing or (isinstance(available, list) and cap not in available):
            out.append(cap)
    return out


def clean_env() -> Dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k.upper() in _ENV_KEEP}
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


# ---------------------------------------------------------------- running a tool
@dataclass
class ToolRun:
    tool: str
    argv: List[str]
    exit_code: int
    document: Optional[Dict[str, Any]]
    stderr_tail: str
    seconds: float
    timed_out: bool = False
    interrupted: bool = False
    commands: List[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and isinstance(self.document, dict) and self.document.get("status") != "failed"


class Cancelled(Exception):
    pass


_CANCEL = {"flag": False}


def install_signal_handlers() -> None:
    def handler(signum, frame):  # noqa: ANN001
        _CANCEL["flag"] = True
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, handler)
        except (ValueError, OSError):  # not the main thread
            pass


def cancelled() -> bool:
    return _CANCEL["flag"]


def reset_cancel() -> None:
    _CANCEL["flag"] = False


def _group_kwargs() -> Dict[str, Any]:
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}
    return {"start_new_session": True}


def kill_tree(proc: subprocess.Popen) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        proc.kill()
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            proc.kill()
    try:
        proc.communicate(timeout=5)
    except Exception:
        pass


def run_tool(skill: FfmpegSkill, tool: str, argv: List[str], timeout: float, dry_run: bool = False) -> ToolRun:
    """Run one ffmpeg-skill tool. `argv` is the typed argument list (no --json, no --dry-run)."""
    if tool not in skill.tools:
        raise EditError("TOOL_ERROR", f"ffmpeg-skill has no tool {tool!r}", retryable=False)
    for a in argv:
        if not isinstance(a, str) or "\x00" in a:
            raise EditError("INTERNAL_ERROR", "argument is not a clean string")
    prefix = [skill.program, tool] if skill.program else [sys.executable, skill.script(tool)]
    cmd = prefix + list(argv) + ["--json"] + (["--dry-run"] if dry_run else [])
    t0 = time.monotonic()
    try:
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=clean_env(), **_group_kwargs())
    except OSError as exc:
        raise EditError("TOOL_ERROR", f"cannot start ffmpeg-skill/{tool}: {exc}", retryable=False) from exc
    out_b = err_b = b""
    timed_out = interrupted = False
    deadline = t0 + timeout
    try:
        while True:
            try:
                out_b, err_b = proc.communicate(timeout=0.25)
                break
            except subprocess.TimeoutExpired:
                if cancelled():
                    interrupted = True
                    kill_tree(proc)
                    break
                if time.monotonic() > deadline:
                    timed_out = True
                    kill_tree(proc)
                    break
    except KeyboardInterrupt:
        kill_tree(proc)
        raise
    out = out_b.decode("utf-8", errors="replace")
    err = err_b.decode("utf-8", errors="replace")
    doc = _parse_json(out)
    return ToolRun(tool, cmd, proc.returncode if proc.returncode is not None else -1, doc,
                   "\n".join(err.strip().splitlines()[-12:]), round(time.monotonic() - t0, 3), timed_out, interrupted,
                   list((doc or {}).get("commands", [])) if isinstance(doc, dict) else [])


def _parse_json(text: str) -> Optional[Dict[str, Any]]:
    text = text.strip()
    if not text:
        return None
    try:
        v = json.loads(text)
        return v if isinstance(v, dict) else None
    except ValueError:
        pass
    start = text.find("{")
    if start >= 0:
        try:
            v = json.loads(text[start:])
            return v if isinstance(v, dict) else None
        except ValueError:
            return None
    return None


def probe(skill: FfmpegSkill, path: str, timeout: float = 120.0) -> Dict[str, Any]:
    """ffmpeg-skill/probe measurement document for one file."""
    run = run_tool(skill, "probe", [path], timeout)
    if run.exit_code != 0 or not isinstance(run.document, dict) or run.document.get("status") == "failed":
        raise tool_error(run, f"probe failed on {os.path.basename(path)}")
    return run.document


def tool_error(run: ToolRun, what: str) -> EditError:
    if run.interrupted:
        return EditError("CANCELLED", f"{what}: interrupted", {"tool": run.tool})
    if run.timed_out:
        return EditError("CANCELLED", f"{what}: timed out", {"tool": run.tool, "reason": "timeout"}, retryable=True)
    kind = None
    msg = ""
    reason = None
    if isinstance(run.document, dict) and isinstance(run.document.get("error"), dict):
        kind = run.document["error"].get("kind")
        msg = str(run.document["error"].get("message", ""))
        reason = run.document["error"].get("reason")      # ffmpeg-skill's documented error.reason, when it gives one
    if kind == "input":
        details: Dict[str, Any] = {"tool": run.tool, "ffmpeg_skill_error": "input"}
        if isinstance(reason, str):
            details["ffmpeg_skill_reason"] = reason
        return EditError("INVALID_INPUT", f"{what}: {msg or run.stderr_tail}", details, retryable=False)
    if kind == "verification" and run.tool == "cut" and "--cut-params" in run.argv:
        return EditError("VALIDATION_ERROR", f"{what}: {msg or run.stderr_tail}",
                         {"tool": run.tool, "ffmpeg_skill_error": kind}, retryable=False)
    if kind == "missing_tool" or run.exit_code == 127:
        return EditError("TOOL_ERROR", f"{what}: ffmpeg/ffprobe missing", {"tool": run.tool, "ffmpeg_skill_error": "missing_tool"}, retryable=False)
    return EditError("TOOL_ERROR", f"{what}: {msg or run.stderr_tail or f'exit {run.exit_code}'}",
                     {"tool": run.tool, "exit_code": run.exit_code, "ffmpeg_skill_error": kind}, retryable=True)


