"""The explicitly selected native engine. Frame CUT and the ripple@1 subset."""
import json
import subprocess
from typing import Any, Dict, List, Optional

from .errors import EditError


def inspect_engine(program: str, env: Dict[str, str]) -> Dict[str, Any]:
    def read(command: str) -> Dict[str, Any]:
        try:
            p = subprocess.run([program, command, "--json"], stdin=subprocess.DEVNULL, capture_output=True,
                               env=env, timeout=30)
            doc = json.loads(p.stdout)
            if p.returncode == 0 and isinstance(doc, dict):
                return doc
        except (OSError, subprocess.SubprocessError, ValueError) as e:
            raise EditError("TOOL_ERROR", f"{program}: {command} failed: {e}", retryable=False) from e
        raise EditError("TOOL_ERROR", f"{program}: {command} failed (exit {p.returncode})", retryable=False)

    doctor = read("doctor")
    if doctor.get("ready") is not True or not doctor.get("ffmpeg") or not isinstance(doctor.get("version"), str):
        raise EditError("TOOL_ERROR", f"{program}: doctor not ready: {doctor.get('missing')}", retryable=False)
    tools = read("tools").get("tools")
    if not isinstance(tools, list):
        raise EditError("TOOL_ERROR", f"{program}: tools must return a list", retryable=False)
    required = {"probe": {"--json": "nothing"},
                "cut": {"--json": "nothing", "--segments": "text", "--accurate": "nothing", "--no-keep-hevc": "nothing",
                        "-o": "text", "--dry-run": "nothing"}}
    flags = {}
    for name, needed in required.items():
        try:
            tool, = [t for t in tools if t["name"] == name]
            opts = {flag: o["takes"] for o in tool["options"] for flag in o["names"]}
            if "--cut-params" in opts and name == "cut":
                needed["--cut-params"] = "text"
            if "--ripple" in opts and name == "cut" and opts["--ripple"] != "text":
                del opts["--ripple"]
            missing = [key for key, kind in needed.items() if opts.get(key) != kind]
        except (TypeError, KeyError, ValueError) as e:
            raise EditError("TOOL_ERROR", f"{program}: missing or invalid tools entry for {name}", retryable=False) from e
        if missing:
            raise EditError("TOOL_ERROR", f"{program}: {name} needs {missing} with matching types", retryable=False)
        flags[name] = frozenset(opts)
    for t in tools:
        if isinstance(t, dict) and t.get("name") == "silence":
            try:
                opts = {flag: o["takes"] for o in t["options"] for flag in o["names"]}
            except (KeyError, TypeError):
                continue
            expected = {"--list": "nothing", "--threshold": "number", "--min-silence": "time", "--json": "nothing"}
            if expected.items() <= opts.items():
                flags["silence"] = frozenset(opts)
    return {"flags": flags, "doctor": doctor}


def check_request(project: Any, program: str, ripple: bool = False) -> None:
    from .native_ripple import supported
    if project is not None and len(project.operations) == 1 and not project.options.segment_cache:
        op = next(iter(project.operations.values()))
        if (((op.type == "CUT" and op.params["precision"] == "frame") or (ripple and supported(op))) and not op.encoding
                and all(out.max_bytes is None for out in project.outputs.values())):
            return
    modes = "one frame CUT or a ripple transcript cut" if ripple else "one frame CUT only"
    raise EditError("TOOL_ERROR", f"{program}: supports {modes}, without segment_cache, encoding or max_size",
                    {"reason": "unsupported_native_request"}, retryable=False)


def cut_args(op: Any, inputs: List[str], output: str) -> List[str]:
    keep = [{key: {"rational": t.to_dict()["rational"]} for key, t in r.items()} for r in op.params["keep"]]
    params = json.dumps({"keep": keep, "precision": "frame"}, separators=(",", ":"))
    return inputs + ["-o", output, "--cut-params", params]


def verify_streams(before: Dict[str, Any], after: Dict[str, Any]) -> None:
    """Require the native probe inventory here. Legacy conversion belongs to the engine."""
    def count(doc: Dict[str, Any], key: str) -> Optional[int]:
        counts = doc.get("stream_counts")
        n = counts.get(key) if isinstance(counts, dict) else None
        return n if type(n) is int and n >= 0 else None

    for key in ("video", "audio", "subtitle", "data"):
        start, end = count(before, key), count(after, key)
        if start is None or end is None or start != end:
            raise EditError("VALIDATION_ERROR", f"native CUT: {key} stream count {start} -> {end}",
                            {"reason": "unmeasured_streams" if None in (start, end) else "stream_count_changed"})
