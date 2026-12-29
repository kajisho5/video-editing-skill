"""Execution: run the compiled steps in graph order inside the workspace, validate every output,
record provenance, reuse identical earlier results, and never leave a failed file behind as a result.

Layout under <workspace>/.video-editing/work/   (flat: operation_id is content-derived, so it is the key)
  <operation_id>.partial.<pid>.<ext>   the tool writes here
  <operation_id>.<ext>           moved here only after validation
  <operation_id>.json            record {idempotency_key, sha256, size, probe} used for reuse
Final outputs are copied from the validated intermediate to their path via a .partial file + rename.
"""
import math
import os
import shutil
import time
from typing import Any, Dict, List, Optional

from . import SKILL_ID, VERSION
from .alpha import OPAQUE_WITHIN, alpha_coverage
from .canonical import sha256_file, stable_hash
from fractions import Fraction

from .compiler import ALLOWED_FLAGS, Step, _fps_text, compile_project, output_extension
from .errors import EditError
from .ffmpeg_skill import FfmpegSkill, cancelled, missing_capabilities, probe, run_tool, tool_error
from .operations import ENCODING_DEFAULTS, MEDIA, condense_pieces, condense_played, even, params_to_json, punch_window
from .paths import is_within
from . import native_ripple
from .native_cut import cut_args, verify_streams
from .project import EditProject
from .timebase import RateError, Time, frames_at, parse_rate, probed_rate, transition_frames
from .timeline import Clip, build_timelines

DURATION_TOLERANCE = {"frame": 0.35, "keyframe": 1.5, "auto": 0.35, "smart": 0.35, "default": 0.35}
SMART_UNAVAILABLE = ("this ffmpeg-skill checkout's cut.py has no --smart (ffmpeg-skill 3.2.3+): the whole cut is re-encoded "
                     "frame-accurately, as precision frame (cut.py --accurate)")
ASPECT_TOLERANCE_PX = 2      # |height - width * ah / aw| for FIT / FILL without an explicit width


def _pixel_aspect(v: Dict[str, Any]) -> Fraction:
    """The stored pixel's width over its height (the probe's sample_aspect_ratio, "4:3"); 1 when it does not say."""
    try:
        sar = Fraction(str(v.get("sample_aspect_ratio") or "1").replace(":", "/"))
    except (ValueError, ZeroDivisionError):
        return Fraction(1)
    return sar if sar > 0 else Fraction(1)


def _square_frame(w: int, h: int, sar: Fraction) -> tuple:
    """ffmpeg-skill's display_size(): the frame in square pixels, its height kept, its width to the nearest even number."""
    return (max(2, int(round(w * sar / 2)) * 2), h) if sar != 1 else (w, h)


def _size_of(doc: Optional[Dict[str, Any]]) -> Optional[tuple]:
    v = (doc or {}).get("video") or {}
    w, h = v.get("width"), v.get("height")
    return (int(w), int(h)) if isinstance(w, int) and isinstance(h, int) and w > 0 and h > 0 else None


def _has_audio(doc: Optional[Dict[str, Any]]) -> Optional[bool]:
    if not doc:
        return None
    return bool(doc.get("audio"))


def _fps_of(doc: Optional[Dict[str, Any]]) -> Optional[float]:
    v = (doc or {}).get("video") or {}
    try:
        f = float(v.get("fps") or 0)
    except (TypeError, ValueError):
        return None
    return f if f > 0 else None


def _rate_of(fps: Any) -> Optional[Fraction]:
    """A measured or requested frame rate as an exact fraction (velisa/timebase@1, ADR-040): the probe's 3-decimal `fps` 29.97 is
    30000/1001, never limit_denominator's 2997/100. None when there is none or it is not a rate."""
    if fps is None or fps == 0:
        return None
    try:
        return parse_rate(fps)
    except RateError:
        return None


def _probed_rate_or_refuse(fps: Any, what: str) -> Fraction:
    """A probed rate the join or a frame index is computed at; a rate the timebase spec refuses (outside (0, 1000]) is the input's fault."""
    try:
        return parse_rate(fps)
    except RateError as e:
        raise EditError("INVALID_INPUT", f"{what}: frame rate {fps!r} is not usable ({e})", {"reason": "fps"}) from None


def _same_probed_rate(a: Any, b: Any) -> bool:
    """Whether two rates are one rate as ffmpeg-skill's probe can tell them apart (3 decimals): both are read back from their
    probe text and the exact fractions compared. 29.97 and 30000/1001 are one rate; 29.97 and 30 are not."""
    ra, rb = _rate_of(a), _rate_of(b)
    return ra is not None and rb is not None and probed_rate(ra) == probed_rate(rb)


def _hdr_of(video: Dict[str, Any]) -> bool:
    """The colour system ffmpeg-skill's encoders route on: BT.2020 primaries or a PQ/HLG transfer. ffmpeg-skill 2.0
    narrowed probe's `hdr` to PQ/HLG/Dolby Vision only and moved the wider meaning to `bt2020_or_hdr`; before 2.0, `hdr`
    carried it and `bt2020_or_hdr` did not exist. Whichever key the probe has is read with that one meaning."""
    if "bt2020_or_hdr" in video:
        return bool(video.get("bt2020_or_hdr"))
    return bool(video.get("hdr"))


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _remove(path: str) -> None:
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    except OSError:
        pass


def _join_copy_refusal(run: Any) -> Dict[str, Any]:
    """Why ffmpeg-skill/join --copy refused, for the segment record (ADR-041): the message, the engine's error.reason
    (join_copy_mismatch) when it gives one, and from ffmpeg-skill 4.0 the predicted AAC drift at the seams."""
    message = tool_error(run, "join --copy").message
    # the engine's own message already starts with "--copy:"; say it once
    if message.startswith("join --copy: --copy: "):
        message = "join --copy: " + message[len("join --copy: --copy: "):]
    out: Dict[str, Any] = {"fallback_reason": message}
    err = run.document.get("error") if isinstance(run.document, dict) else None
    if isinstance(err, dict):
        if isinstance(err.get("reason"), str):
            out["fallback_error_reason"] = err["reason"]
        details = err.get("details")
        drift = details.get("aac_drift_ms") if isinstance(details, dict) else None
        if isinstance(drift, (int, float)) and not isinstance(drift, bool):
            out["aac_drift_ms"] = drift
    return out


class Executor:
    def __init__(self, project: EditProject, skill: FfmpegSkill, tool_versions: Dict[str, Optional[str]], log=None,
                 engine_doctor: Optional[Dict[str, Any]] = None):
        self.project = project
        self.skill = skill
        self.tool_versions = {"ffmpeg-skill": skill.version, **tool_versions}
        self.engine_doctor = engine_doctor or {}
        self.log = log or (lambda msg: None)
        self.steps: Dict[str, Step] = compile_project(project)
        self.work = project.policy.work_dir(create=False)
        self.durations: Dict[str, Optional[Time]] = {}
        self.source_probes: Dict[str, Dict[str, Any]] = {}
        self.clips: Dict[str, Clip] = {}
        self.results: List[Dict[str, Any]] = []
        self.produced: Dict[str, str] = {}          # op ref -> validated intermediate path
        self.keys: Dict[str, str] = {}              # op ref -> idempotency key
        self.request_sha256: Optional[str] = None   # sha256 of the canonical request document (set by the CLI)
        self.smart_unavailable: Dict[str, str] = {}  # op ref -> why a precision smart TRIM / CUT runs as --accurate (ADR-031)
        self.stinger_cover: Dict[str, Dict[str, Any]] = {}  # stinger CONCAT ref -> the cover measured at its cut point (ADR-032)
        self.whole_frames: Dict[str, Dict[str, Any]] = {}   # CONCAT ref -> how each input (and an xfade) was joined at whole frames (ADR-033, ADR-034)

    # ------------------------------------------------------------ preparation
    def probe_sources(self) -> None:
        """Every source is probed by ffmpeg-skill before anything runs: a video needs a video stream and a duration, an image
        must decode to a frame. What the probe says is the source's OBSERVED profile (frame size, fps, audio) used for
        the media-compatibility checks and for validating outputs."""
        for ref in sorted(self.project.sources):
            src = self.project.sources[ref]
            try:
                doc = probe(self.skill, src.path)
            except EditError as e:
                # ffmpeg-skill 3.8.17+ refuses a file with an image name that does not decode (kind input, reason
                # still_unreadable) where older releases reported it as a picture with no frame size (ADR-038)
                if src.kind == "image" and e.code == "INVALID_INPUT" and e.details.get("ffmpeg_skill_reason") == "still_unreadable":
                    raise EditError("INVALID_INPUT", f"source {ref!r} does not decode as an image ({e.message})",
                                    {"source": ref, "reason": "image_undecodable", "ffmpeg_skill_reason": "still_unreadable"}) from e
                raise
            if src.kind == "image":
                if _size_of(doc) is None:
                    raise EditError("INVALID_INPUT", f"source {ref!r} does not decode as an image", {"source": ref, "reason": "image_undecodable"})
                self.source_probes[ref] = doc
                continue
            if not doc.get("video") or _size_of(doc) is None:
                raise EditError("INVALID_INPUT", f"source {ref!r} has no video stream", {"source": ref, "reason": "no_video_stream"})
            d = doc.get("duration")
            if not d or float(d) <= 0:
                raise EditError("INVALID_INPUT", f"source {ref!r} has no duration (a still image or a broken container is not a video source)",
                                {"source": ref, "reason": "no_duration"})
            self.source_probes[ref] = doc
            self.durations[ref] = Time.from_float(float(d))
        self.clips = build_timelines(self.project, self.durations, joined_length=self._joined_length, joined_transition=self._joined_transition)
        self._hold_transitions()
        self._check_engine()
        self._check_size_outputs()
        self._check_ranges()
        self._check_media()
        self._compute_keys()

    def _check_engine(self) -> None:
        """Every operation's engine tool and its encoders / filters must be present (ffmpeg-skill doctor) before anything runs;
        a gap is TOOL_ERROR (not retryable), never a late ffmpeg failure."""
        from .contract import TOOL_REQUIREMENTS
        self._gate_smart()
        for ref in self.project.order:
            op = self.project.operations[ref]
            script = op.tool.split("/", 1)[1]
            if script not in self.skill.tools:
                raise EditError("TOOL_ERROR", f"operation {ref!r} ({op.type}) needs {op.tool}, which this ffmpeg-skill checkout does not provide",
                                {"operation": ref, "tool": op.tool, "missing": [f"tool:{op.tool}"]}, retryable=False)
            gaps = missing_capabilities(self.engine_doctor, TOOL_REQUIREMENTS[op.tool]) if self.engine_doctor else []
            gaps += [f"flag:{f}" for f in self.skill.missing_flags(script, self.steps[ref].flags())]   # detected, not version-guessed
            if op.stinger is not None:   # butt join, then the stinger over each join, then (with sound) its audio mixed in (ADR-023)
                # look.py writes the stinger's frame at the cut point with its alpha: the cover there is measured (ADR-032)
                needs = [("look", ["--at", "--width", "--no-timecode"]), ("overlay", ["--video", "--place", "--position", "--margin", "--scale"])]
                if self.profile(op.stinger).get("audio"):
                    needs += [("broll", ["--insert", "--at", "--duration", "--audio"]), ("audio", ["--replace"])]
                for tool, flags in needs:
                    if tool not in self.skill.tools:
                        gaps.append(f"tool:ffmpeg-skill/{tool}")
                    else:
                        gaps += [f"flag:ffmpeg-skill/{tool} {f}" for f in self.skill.missing_flags(tool, flags)]
            if self.joins_whole_frames(ref):   # an input not whole frames of the edit's rate is cut, one at another rate conformed (ADR-030, ADR-033, ADR-034)
                needs = [("cut", ["--start", "--end", "--accurate"])]
                if any(self._input_conform(ref, r) == "rate" for r in op.video_inputs):
                    needs.append(("fit", ["--fps", "--duration", "--method"]))
                for tool, flags in needs:
                    gaps += [f"flag:ffmpeg-skill/{tool} {f}" for f in self.skill.missing_flags(tool, flags)]
            if op.type == "CONDENSE" and not self.skill.program:   # cut each piece, fit --duration a sped one, join them (ADR-026)
                needs = [("cut", ["--start", "--end", "--accurate"]), ("join", ["--transition", "--width", "--height", "--fps"])]
                if any("factor" in r for r in list(op.params["rules"].values()) + [op.params["default"]]):
                    needs.append(("fit", ["--duration", "--method", "--max-speed"]))
                for tool, flags in needs:
                    if tool not in self.skill.tools:
                        gaps.append(f"tool:ffmpeg-skill/{tool}")
                    else:
                        gaps += [f"flag:ffmpeg-skill/{tool} {f}" for f in self.skill.missing_flags(tool, flags)]
            if op.type == "PUNCH_IN":   # cut the range out, crop and scale it back, join the parts (ADR-020)
                for tool, flags in (("cut", ["--start", "--end", "--accurate"]), ("fit", ["--aspect", "--fit", "--width"]),
                                    ("join", ["--transition", "--width", "--height", "--fps"]), ("crop", ["--x", "--y", "--width", "--height"])):
                    if tool not in self.skill.tools:
                        gaps.append(f"tool:ffmpeg-skill/{tool}")
                    else:
                        gaps += [f"flag:ffmpeg-skill/{tool} {f}" for f in self.skill.missing_flags(tool, flags)]
            if self.segmented(ref):   # each keep range is cut alone and the parts joined by stream copy (ADR-018)
                if "join" not in self.skill.tools:
                    gaps.append("tool:ffmpeg-skill/join")
                else:
                    gaps += [f"flag:ffmpeg-skill/join {f}" for f in self.skill.missing_flags("join", ["--transition", "--copy"])]
            if gaps:
                raise EditError("TOOL_ERROR", f"operation {ref!r} ({op.type}) needs {', '.join(gaps)}, which ffmpeg-skill's doctor did not find",
                                {"operation": ref, "tool": op.tool, "missing": gaps}, retryable=False)

    def _gate_smart(self) -> None:
        """precision smart compiles to cut.py --smart. A checkout whose cut.py does not offer it (detected, ADR-013) runs the
        same cut as precision frame does (--accurate): the result is the same frames, re-encoded whole. The record and
        the plan say so (smart.applied false, reason_code engine_without_smart), and a warning is added (ADR-031)."""
        for ref in self.project.order:
            op = self.project.operations[ref]
            st = self.steps[ref]
            if op.type not in ("TRIM", "CUT") or op.params.get("precision") != "smart" or not st.args.get("smart"):
                continue
            if self.skill.cut_has_smart():
                continue
            st.args.pop("smart")
            st.args["accurate"] = True
            self.smart_unavailable[ref] = SMART_UNAVAILABLE
            self.project.warnings.append(f"operation {ref!r}: precision smart: {SMART_UNAVAILABLE}")

    def smart_plan(self, ref: str) -> Optional[Dict[str, Any]]:
        """What a precision smart TRIM / CUT will ask the engine for: None for any other operation."""
        op = self.project.operations[ref]
        if op.type not in ("TRIM", "CUT") or op.params.get("precision") != "smart":
            return None
        if ref in self.smart_unavailable:
            return {"engine_flag": "--accurate", "available": False, "reason_code": "engine_without_smart", "reason": self.smart_unavailable[ref]}
        return {"engine_flag": "--smart", "available": True, "reason_code": None, "reason": None}

    # ------------------------------------------------------------ media compatibility
    def profile(self, ref: str) -> Dict[str, Any]:
        """Media profile of a source or of an operation's result: {audio, width, height, fps}. Sources and already
        produced intermediates come from probes (OBSERVED); a not-yet-produced operation is derived from its inputs and
        parameters (EXPECTED). Unknown facts are None, never guessed."""
        if ref in self.project.sources:
            return self._profile_of_doc(self.source_probes.get(ref), "OBSERVED")
        rec = next((r for r in self.results if r["operation"] == ref and r.get("probe")), None)
        if rec is not None:
            return self._profile_of_doc(rec["probe"], "OBSERVED")
        op = self.project.operations[ref]
        first = self.profile(op.inputs[0])
        prof: Dict[str, Any] = {"audio": first["audio"], "width": first["width"], "height": first["height"], "fps": first["fps"],
                                "hdr": first["hdr"], "vfr": False, "provenance": "EXPECTED", "stored": first["stored"], "sar": first["sar"]}
        if op.type == "CONCAT":
            ins = [self.profile(r) for r in op.video_inputs]
            audios = [i["audio"] for i in ins]
            prof["audio"] = True if any(a is True for a in audios) else (False if all(a is False for a in audios) else None)
        if op.type == "IMAGE_INSERT":   # insert.py writes a silent SDR clip whatever the still is
            prof["audio"], prof["hdr"] = False, False
        frame = self.target_frame(ref)
        if frame is not None:
            prof["width"], prof["height"] = frame
        if op.type == "ROTATE":
            prof["stored"], prof["sar"] = self._turned(first, op.params.get("degrees"))
        elif op.type not in ("TRIM", "CUT", "SPEED", "FREEZE", "REVERSE"):   # those only re-encode: the stored frame and its SAR are kept
            prof["stored"], prof["sar"] = (prof["width"], prof["height"]) if prof["width"] and prof["height"] else None, Fraction(1)
        fps = self.target_fps(ref)
        if fps is not None:
            prof["fps"] = fps
        return prof

    # ------------------------------------------------------------ normalization (frame_semantics)
    def target_frame(self, ref: str) -> Optional[tuple]:
        """The frame an operation must deliver, computed before execution from its parameters and the (measured or expected)
        input frame (the image's, for IMAGE_INSERT) with ffmpeg-skill's own rule; None when it is the input's frame (TRIM / CUT / SPEED /
        OVERLAY / FREEZE / REVERSE) and that is not known yet."""
        op = self.project.operations[ref]
        p = op.params
        first = self.profile(op.inputs[0])
        sw, sh = first["width"], first["height"]
        if op.type == "IMAGE_INSERT":   # insert.py: both given -> as given; one given -> the other from the image aspect; none -> the image; each even()
            if "width" in p and "height" in p:
                return (even(p["width"]), even(p["height"]))
            if "width" in p:
                return (even(p["width"]), even(p["width"] * sh / sw) if sw and sh else None)
            if "height" in p:
                return (even(p["height"] * sw / sh) if sw and sh else None, even(p["height"]))
            return (even(sw), even(sh)) if sw and sh else None
        if op.type == "CROP":   # crop.py: exactly the rectangle (ADR-016)
            return (p["width"], p["height"])
        if op.type == "PUNCH_IN":   # zoomed and scaled back: the input frame
            return (sw, sh) if sw and sh else None
        if op.type == "ROTATE":
            if p.get("degrees") in (90, 270) and sw and sh:
                stored, sar = self._turned(first, p["degrees"])
                return _square_frame(stored[0], stored[1], sar)
            return (sw, sh) if sw and sh else None
        if op.type == "CONCAT":   # join.py: both given -> as given; one given -> the other from the first input's aspect (round); none -> the first input; floored to even
            if "width" in p and "height" in p:
                w, h = p["width"], p["height"]
            elif "width" in p and sw and sh:
                w, h = p["width"], int(round(p["width"] * sh / sw))
            elif "height" in p and sw and sh:
                w, h = int(round(p["height"] * sw / sh)), p["height"]
            elif sw and sh:
                w, h = sw, sh
            else:
                return None
            return (w - (w % 2), h - (h % 2))
        if op.type == "RESIZE":
            if sw and sh:
                return (even(p["width"]), even(p["width"] * sh / sw))
            return (even(p["width"]), None)
        if op.type in ("FIT", "FILL"):
            aw, ah = (int(x) for x in p["aspect"].split(":"))
            ratio = aw / ah
            if "width" in p:
                w = even(p["width"])
            elif sw and sh and self.skill.fit_bounds_by_source():
                # fit.py from 0.16.10: the canvas takes the aspect without exceeding the source in either dimension
                if ratio <= sw / sh:
                    h = even(sh)
                    return (even(h * ratio), h)
                w = even(sw)
            elif sw and sh:
                # fit.py before 0.16.10: the canvas keeps the source width (narrower aspect) or height (wider aspect)
                w = even(sw if ratio <= sw / sh else sh * ratio)
            else:
                return None
            return (w, even(w / ratio))
        return (sw, sh) if sw and sh else None

    def target_fps(self, ref: str) -> Optional[float]:
        op = self.project.operations[ref]
        if "fps" in op.params:
            return float(op.params["fps"])
        return None

    def normalized(self, ref: str) -> Dict[str, Any]:
        """Normalized parameters: what the request means once the sources are measured (frame_semantics, SPEED duration, audio
        expectation, encoding). Reported in plan steps and execution records; verified on the output."""
        op = self.project.operations[ref]
        first = self.profile(op.inputs[0])
        frame = self.target_frame(ref)
        clip = self.clips.get(ref)
        d: Dict[str, Any] = {"params": params_to_json(op.params),
                             "source_frame": [first["width"], first["height"]] if first["width"] and first["height"] else None,
                             "target_frame": [frame[0], frame[1]] if frame and frame[0] and frame[1] else None,
                             "target_fps": self.target_fps(ref),
                             "target_duration": clip.duration.to_dict() if clip is not None and clip.duration is not None else None,
                             "audio": self.profile_expected_audio(op),
                             "hdr": first["hdr"],
                             "video_codec": "hevc" if first["hdr"] else ("h264" if first["hdr"] is False else None),
                             "encoding": {**ENCODING_DEFAULTS, **(op.encoding or {})} if self._reencodes(op) else None}
        return d

    @staticmethod
    def _reencodes(op) -> bool:
        """False only for the lossless-first cuts (keyframe / auto), whose result may be the source's codec as stored. A
        precision smart cut counts as a re-encode: what it encodes (the partial GOPs and the sound, or the whole cut when
        the engine falls back) follows the re-encode codec rule, and what it copies is H.264 like that rule's SDR output."""
        return not (op.type in ("TRIM", "CUT") and op.params.get("precision") in ("keyframe", "auto"))

    @staticmethod
    def _turned(prof: Dict[str, Any], degrees: Optional[int]) -> tuple:
        """The stored frame and pixel aspect after a clockwise turn: both are turned over by 90 / 270."""
        stored, sar = prof["stored"], prof["sar"]
        if degrees in (90, 270) and stored:
            return (stored[1], stored[0]), 1 / sar
        return stored, sar

    def _profile_of_doc(self, doc: Optional[Dict[str, Any]], provenance: str) -> Dict[str, Any]:
        """A probe document as a profile. A source whose rotation metadata is ±90 / 270 is measured with width and height
        swapped, and one with non-square pixels at its display size (from ffmpeg-skill 3.1.6), exactly as ffmpeg-skill's fit.py /
        join.py do before they compute a target frame. `stored` and `sar` are what the file holds."""
        stored = _size_of(doc)
        v = (doc or {}).get("video") or {}
        sar = _pixel_aspect(v) if self.skill.squares_pixels() else Fraction(1)
        if stored and v.get("rotation") in (90, -90, 270, -270):
            stored, sar = (stored[1], stored[0]), 1 / sar
        size = _square_frame(stored[0], stored[1], sar) if stored else None
        return {"stored": stored, "sar": sar, "audio": _has_audio(doc), "width": size[0] if size else None, "height": size[1] if size else None, "fps": _fps_of(doc),
                "hdr": _hdr_of(v) if doc else None, "vfr": bool(v.get("variable_frame_rate_suspected")) if doc else None,
                "provenance": provenance if doc else None}

    def _check_media(self) -> None:
        """Refuse, before any tool runs, every input the operation cannot take (operations.MEDIA, contract.media_policy); warn
        about what the engine will convert on its own (VFR conform, HDR -> HEVC)."""
        for ref in sorted(self.project.sources):
            prof = self.profile(ref)
            if prof.get("vfr"):
                self.project.warnings.append(f"source {ref!r} looks variable-frame-rate; ffmpeg-skill conforms it to constant fps")
            if prof.get("hdr"):
                self.project.warnings.append(f"source {ref!r} is HDR; ffmpeg-skill encodes it as HEVC 10-bit (output codec hevc)")
        for ref in self.project.order:
            op = self.project.operations[ref]
            req = MEDIA[op.type]["requires"]
            video_inputs = [] if op.type == "IMAGE_INSERT" else op.video_inputs
            if op.stinger is not None:
                self._check_stinger(ref)
            if op.type == "CONCAT":
                hdrs = {r: self.profile(r).get("hdr") for r in video_inputs}
                if any(h is True for h in hdrs.values()) and any(h is False for h in hdrs.values()):
                    raise EditError("INVALID_INPUT", f"operation {ref!r} (CONCAT): HDR and SDR inputs cannot be joined (the engine encodes from the first input's colour system)",
                                    {"operation": ref, "inputs": hdrs, "reason": "hdr_mismatch"})
            if op.type in ("TRIM", "CUT", "SPEED", "OVERLAY", "ROTATE", "FREEZE", "REVERSE", "PUNCH_IN", "CONDENSE"):   # these keep the input frame; the engine's encoders need even sizes
                prof = self.profile(video_inputs[0])
                stored = prof["stored"]
                if stored and (stored[0] % 2 or stored[1] % 2):
                    raise EditError("INVALID_INPUT", f"operation {ref!r} ({op.type}): input {video_inputs[0]!r} frame {stored[0]}x{stored[1]} has an odd dimension; "
                                    f"{op.type} keeps the input frame and the engine's encoder needs even sizes; run RESIZE, FIT, FILL or CONCAT on it first",
                                    {"operation": ref, "input": video_inputs[0], "frame": [stored[0], stored[1]], "reason": "odd_frame"})
            for r in video_inputs:
                prof = self.profile(r)
                if req["audio"] and prof["audio"] is False:
                    raise EditError("INVALID_INPUT", f"operation {ref!r} ({op.type}): input {r!r} has no audio stream and {op.type} needs one; "
                                    "add audio upstream or use a source with audio",
                                    {"operation": ref, "input": r, "reason": "audio_required"})
            if op.type == "CROP":   # crop.py refuses a rectangle outside the frame; refuse it here before anything runs
                prof = self.profile(op.inputs[0])
                p = op.params
                if prof["width"] and prof["height"] and (p["x"] + p["width"] > prof["width"] or p["y"] + p["height"] > prof["height"]):
                    raise EditError("INVALID_REQUEST", f"operation {ref!r} (CROP): rectangle ({p['x']},{p['y']},{p['width']}x{p['height']}) does not lie inside the "
                                    f"input frame {prof['width']}x{prof['height']} of {op.inputs[0]!r}",
                                    {"operation": ref, "input": op.inputs[0], "frame": [prof["width"], prof["height"]],
                                     "rectangle": {k: p[k] for k in ("x", "y", "width", "height")}, "reason": "crop_outside_frame"})
            if op.type == "PUNCH_IN":   # the window must hold the subject box: refused before anything runs
                prof = self.profile(op.inputs[0])
                if prof["width"] and prof["height"]:
                    try:
                        punch_window(prof["width"], prof["height"], op.params["scale"], op.params["subject"])
                    except EditError as exc:
                        exc.details = dict(exc.details or {}, operation=ref, input=op.inputs[0])
                        raise
            if op.type in ("OVERLAY", "IMAGE_INSERT"):
                img = self.profile(op.inputs[-1])
                if img["width"] is None:
                    raise EditError("INVALID_INPUT", f"operation {ref!r}: image {op.inputs[-1]!r} has no frame size", {"reason": "image_undecodable"})

    def _check_ranges(self) -> None:
        for ref in self.project.order:
            op = self.project.operations[ref]
            inp = op.inputs[0]
            limit = self.clips[inp].duration if inp in self.clips else self.durations.get(inp)
            if limit is None:
                continue
            ranges = []
            if op.type in ("TRIM", "PUNCH_IN"):
                ranges = [(op.params["start"], op.params["end"])]
            elif op.type == "CUT":
                ranges = [(r["start"], r["end"]) for r in op.params["keep"]]
            elif op.type == "CONDENSE":
                ranges = [(r["start"], r["end"]) for r in op.params["segments"]]
                if not condense_played(op.params, condense_pieces(op.params, limit)):
                    if op.params.get("output") == "removed":
                        raise EditError("INVALID_REQUEST", f"operation {ref!r} (CONDENSE output removed): no span is cut, so there is nothing to review",
                                        {"reason": "nothing_removed"})
                    raise EditError("INVALID_REQUEST", f"operation {ref!r} (CONDENSE): every span is cut; nothing would be kept", {"reason": "nothing_kept"})
            elif op.type == "FREEZE" and "at" in op.params:
                at = op.params["at"]
                if not at.value < limit.value:   # the last frame is held by omitting `at`
                    raise EditError("INVALID_TIME_RANGE", f"operation {ref!r}: at {at.text(3)}s is at or beyond the input duration {limit.text(3)}s; "
                                    "omit at to hold the last frame")
            elif op.type == "OVERLAY":
                for k in ("start", "end"):
                    t = op.params.get(k)
                    if t is not None and not t.value <= limit.value:
                        raise EditError("INVALID_TIME_RANGE", f"operation {ref!r}: {k} {t.text(3)}s is beyond the input duration {limit.text(3)}s")
            for a, b in ranges:
                if not a.value < limit.value:
                    raise EditError("INVALID_TIME_RANGE", f"operation {ref!r}: start {a.text(3)}s is at or beyond the input duration {limit.text(3)}s")
                if b.value > limit.value + 0.1:  # 100 ms: container duration vs last frame fuzz
                    raise EditError("INVALID_TIME_RANGE", f"operation {ref!r}: end {b.text(3)}s is beyond the input duration {limit.text(3)}s")
                if b.value > limit.value:
                    self.project.warnings.append(f"operation {ref!r}: end {b.text(3)}s clamped to the input duration {limit.text(3)}s")
            if self.joins_whole_frames(ref):   # an input with no whole frame of the edit's rate would join as nothing (ADR-033)
                for i in op.video_inputs:
                    d = self._planned_length(i)
                    j = self._joined_length(ref, i, d)
                    if d is not None and j is not None and j.value <= 0:
                        rate = self._edit_rate(ref)
                        raise EditError("INVALID_TIME_RANGE", f"operation {ref!r}: input {i!r} ({d.text(6)}s) is shorter than one frame of the edit's "
                                        f"{float(rate or 0):g} fps, so it would be joined as nothing", {"operation": ref, "input": i, "reason": "shorter_than_a_frame"})
            if op.type == "CONCAT" and op.stinger is not None:
                self._check_stinger_ranges(ref)
            elif op.type == "CONCAT" and op.params.get("transition"):
                # what join.py is given (ADR-034): every input and the transition at whole frames of the edit's rate
                jt = self._joined_transition(ref)
                overlap = (jt if jt is not None else op.params["transition"]["duration"]).value
                for i in op.inputs:
                    dur = self._joined_length(ref, i, self._planned_length(i))
                    if dur is not None and dur.value <= overlap * 2:
                        raise EditError("INVALID_TIME_RANGE", f"operation {ref!r}: input {i!r} ({dur.text(3)}s) is too short for a {float(overlap):g}s transition")

    def _compute_keys(self) -> None:
        for ref in self.project.order:
            op = self.project.operations[ref]
            key: Dict[str, Any] = {"operation_id": op.operation_id, "tool": op.tool, "tool_versions": self.tool_versions,
                                   "skill_version": VERSION, "container": output_extension(self.project, ref)}
            if self.skill.program:
                key["native_cut"] = "ripple@1" if op.type == "CONDENSE" else "cut-params" if "--cut-params" in (self.skill.cli_flags("cut") or ()) else "segments"
            if op.encoding:
                key["encoding"] = dict(op.encoding)
            if self.segmented(ref):   # a segment render is other bytes than the single-pass one: never reused for it
                key["render"] = "segments"
            if op.stinger is not None:   # made only after its cover was measured (ADR-032): a result made without that never matches
                key["stinger_cover"] = f"measured, opaque within {OPAQUE_WITHIN}/255"
            if self.joins_whole_frames(ref):   # every input joined at whole frames (ADR-033, ADR-034): a result joined without that never matches
                key["joins"] = "whole frames of the edit's rate"
            # the keys of the operations it takes: a rule that changes how an upstream result is made (its key, not its
            # operation_id) invalidates every result made from it too, not only its own (project.order is upstream first)
            upstream = [self.keys[r] for r in op.inputs if r in self.keys]
            if upstream:
                key["upstream"] = upstream
            self.keys[ref] = stable_hash(key)

    # ------------------------------------------------------------ segment cache (ADR-018)
    def segmented(self, ref: str) -> bool:
        """options.segment_cache: a frame-precision CUT renders every keep range on its own (cut.py --start / --end --accurate),
        keeps each part in a content-keyed cache and joins the parts by stream copy (join.py --copy). A keyframe-precision CUT
        already stream-copies, and every other type is one engine call, so only this case changes."""
        op = self.project.operations[ref]
        return bool(self.project.options.segment_cache) and op.type == "CUT" and op.params.get("precision") == "frame"

    def _segments_dir(self) -> str:
        return os.path.join(self.work, "segments")

    def segment_key(self, ref: str, rng: Dict[str, Time]) -> str:
        """What a cached part depends on, and nothing else: the input's identity (the source's bytes or the upstream
        operation's id), the range, the encoding asked for, the container, the tool and its versions, and the flags the
        installed engine release adds. The rest of the keep list is not part of it, so changing one range leaves the others'
        keys as they were."""
        op = self.project.operations[ref]
        inp = op.inputs[0]
        ident = self.project.sources[inp].identity if inp in self.project.sources else self.project.operations[inp].operation_id
        return stable_hash({"kind": "segment", "input": ident, "start": rng["start"].to_dict()["rational"], "end": rng["end"].to_dict()["rational"],
                            "tool": "ffmpeg-skill/cut", "tool_versions": self.tool_versions, "skill_version": VERSION,
                            "container": output_extension(self.project, ref), "encoding": dict(op.encoding) if op.encoding else None,
                            "engine_args": sorted(self._engine_args(op))})

    def _segment_paths(self, ref: str, key: str) -> tuple:
        base = os.path.join(self._segments_dir(), "seg_" + key[:24])
        return base + output_extension(self.project, ref), base + ".json"

    def _cached_segment(self, ref: str, key: str) -> Optional[Dict[str, Any]]:
        if not self.project.options.reuse:
            return None
        media, rec_path = self._segment_paths(ref, key)
        if not (os.path.isfile(media) and os.path.isfile(rec_path)):
            return None
        try:
            import json
            with open(rec_path, encoding="utf-8") as fh:
                rec = json.load(fh)
        except (OSError, ValueError):
            return None
        if rec.get("key") != key or rec.get("size") != os.path.getsize(media) or rec.get("sha256") != sha256_file(media):
            return None
        return rec

    def segments_plan(self, ref: str) -> List[Dict[str, Any]]:
        op = self.project.operations[ref]
        out = []
        for i, rng in enumerate(op.params["keep"]):
            key = self.segment_key(ref, rng)
            out.append({"index": i, "range": {"start": rng["start"].to_dict(), "end": rng["end"].to_dict()}, "key": key,
                        "cached": self._cached_segment(ref, key) is not None})
        return out

    # ------------------------------------------------------------ plan
    def plan(self, preview: bool = True) -> Dict[str, Any]:
        # ffmpeg-skill from 1.x refuses a dry run whose output directory does not exist ("this tool never creates
        # directories"); the work directory is created for the previews and removed again, so a plan still writes nothing
        created = self._make_missing_dirs(self.work) if preview else []
        try:
            return self._plan(preview)
        finally:
            for d in reversed(created):
                try:
                    os.rmdir(d)
                except OSError:
                    pass

    def _make_missing_dirs(self, path: str) -> List[str]:
        missing: List[str] = []
        d = path
        while not os.path.isdir(d) and is_within(self.project.policy.workspace, d) and d != os.path.dirname(d):
            missing.append(d)
            d = os.path.dirname(d)
        created: List[str] = []
        for d in reversed(missing):
            try:
                os.mkdir(d)
            except OSError:
                break
            created.append(d)
        return created

    def _plan(self, preview: bool) -> Dict[str, Any]:
        steps: List[Dict[str, Any]] = []
        for ref in self.project.order:
            st = self.steps[ref]
            d: Dict[str, Any] = st.to_dict()
            d["idempotency_key"] = self.keys.get(ref)
            d["normalized"] = self.normalized(ref) if self.source_probes else None
            enc = self.project.operations[ref].encoding
            d["encoding"] = dict(enc) if enc else None
            d["timeline"] = self.clips[ref].to_dict() if ref in self.clips else None
            d["intermediate"] = os.path.join(self.work, self.project.operations[ref].operation_id + output_extension(self.project, ref))
            d["reusable"] = self._reusable(ref) is not None
            if self.segmented(ref):
                d["segments"] = self.segments_plan(ref)
            if self.project.operations[ref].type == "PUNCH_IN" and self.source_probes:
                d["punch_in"] = self.punch_plan(ref)
            if self.project.operations[ref].type == "CONDENSE" and self.source_probes:
                d["condense"] = self.condense_plan(ref)
            if self.project.operations[ref].stinger is not None and self.source_probes:
                d["stinger"] = self.stinger_plan(ref)
            if self.joins_whole_frames(ref) and self.source_probes:
                d["whole_frames"] = self.whole_frames_plan(ref)
            smart = self.smart_plan(ref)
            if smart is not None:
                d["smart"] = smart
            if preview:
                d["preview"] = self._preview(ref)
            steps.append(d)
        return {"work_dir": self.work, "steps": steps}

    def _preview(self, ref: str) -> Dict[str, Any]:
        """ffmpeg-skill --dry-run for one step: the commands it would run. Nothing is written."""
        if self.project.operations[ref].type == "CONDENSE":
            if self.skill.program:
                run = self._native_ripple(ref)
                return {"ok": run.ok, "commands": run.commands, "note": None if run.ok else run.stderr_tail}
            return {"ok": True, "commands": [], "note": "CONDENSE runs ffmpeg-skill cut per piece, fit --duration per sped piece and join; each call's commands are recorded when it runs"}
        if self.project.operations[ref].type == "PUNCH_IN":
            return {"ok": True, "commands": [], "note": "PUNCH_IN runs ffmpeg-skill cut, crop, fit and join in turn; each call's commands are recorded when it runs"}
        if self.project.operations[ref].stinger is not None:
            return {"ok": True, "commands": [], "note": "a stinger CONCAT runs ffmpeg-skill join, overlay (and broll + audio for its sound) in turn; "
                                                         "each call's commands are recorded when it runs"}
        try:
            argv = self._argv(ref, dry_run=True)
            run = run_tool(self.skill, self.steps[ref].script, argv, timeout=120, dry_run=True)
            doc = run.document if isinstance(run.document, dict) else {}
            note = None if run.ok else (run.stderr_tail or "dry-run failed")
            if run.ok and self.joins_whole_frames(ref) and self.source_probes:
                rows = self.whole_frames_plan(ref)["inputs"]
                if any(r["action"] != "none" for r in rows):
                    note = ("the join as previewed; before it, an input at another frame rate is conformed (ffmpeg-skill fit --fps --duration "
                            "--method trim) and one whose length is not whole frames of the edit's rate is cut (ffmpeg-skill cut --accurate): "
                            "plan.steps[].whole_frames")
            return {"ok": run.ok, "commands": list(doc.get("commands", [])), "note": note}
        except EditError as exc:
            return {"ok": False, "commands": [], "note": exc.message}

    # ------------------------------------------------------------ run
    def run(self) -> Dict[str, Any]:
        started = now_iso()
        status = "completed"
        error: Optional[EditError] = None
        done: List[str] = []
        try:
            self.work = self.project.policy.work_dir(create=True)
            self._measure_stinger_covers()   # a stinger that does not cover its cut frame is refused before anything runs (ADR-032)
            for ref in self.project.order:
                if cancelled():
                    raise EditError("CANCELLED", "interrupted before operation " + ref)
                self._run_step(ref)
                done.append(ref)
            self._deliver()
        except EditError as exc:
            status = "cancelled" if exc.code == "CANCELLED" else "failed"
            error = exc
            for ref in self.project.order:   # every operation is accounted for: the ones after a failure are recorded as skipped
                if ref not in done and not any(r["operation"] == ref for r in self.results):
                    self.results.append(self._record(self.project.operations[ref], self.steps[ref], "skipped", now_iso(), None, None, None, [], 0.0,
                                                     note="not run: an earlier operation failed" if status == "failed" else "not run: cancelled"))
        if status == "completed" and self.results and all(r["status"] == "reused" for r in self.results):
            status = "reused"
        doc: Dict[str, Any] = {"status": status, "started_at": started, "finished_at": now_iso(), "work_dir": self.work,
                               "request_sha256": self.request_sha256, "engine": self.skill.to_dict(),
                               "reused": status == "reused",
                               "sources": self._sources_doc(),
                               "operations": self.results, "outputs": self._outputs_doc(status in ("completed", "reused"))}
        if error is not None:
            doc["error"] = error.to_dict()
            raise _Failed(error, doc)
        return doc

    def _sources_doc(self) -> List[Dict[str, Any]]:
        docs = []
        for ref in sorted(self.project.sources):
            src = self.project.sources[ref]
            d = src.to_dict()
            d["observation"] = {"kind": "media.probe", "provenance": "OBSERVED", "source": f"ffmpeg-skill/probe@{self.skill.version}",
                                "data": self.source_probes.get(ref)} if ref in self.source_probes else None
            docs.append(d)
        return docs

    def _argv(self, ref: str, dry_run: bool = False) -> List[str]:
        st = self.steps[ref]
        op = self.project.operations[ref]
        inputs = [self._path_of(r, dry_run) for r in st.positional_inputs]
        image = self._path_of(st.image_input, dry_run) if st.image_input else None
        out = self._partial(ref)
        dur = None
        if st.needs_input_duration:
            c = self.clips.get(op.inputs[0])
            dur = c.duration if c else self.durations.get(op.inputs[0])
            if dur is None and not dry_run:
                dur = self._probe_duration(inputs[0])
            if dur is None:
                dur = Time.from_float(10.0)  # dry-run placeholder only; the real run probes
        if self.skill.program and "--cut-params" in (self.skill.cli_flags("cut") or ()):
            return cut_args(op, inputs, out)
        return st.argv_for(inputs, out, image, dur, resolve=lambda flag: self.skill.resolve_flag(st.script, flag), engine_args=self._engine_args(op))

    def _engine_args(self, op) -> Dict[str, Any]:
        """Flags that depend on the installed release, not on the request. ffmpeg-skill 3.0 made cut.py keep an SDR HEVC
        source as HEVC when it re-encodes; every other re-encoding tool (and cut.py before 3.0) writes H.264 for SDR, which
        is what output validation and the contract's one-codec-per-colour rule expect. A re-encoding TRIM / CUT on such a
        checkout passes --no-keep-hevc (ADR-017); a keyframe-precision one stream-copies and keeps the source codec."""
        if op.tool == "ffmpeg-skill/cut" and self._reencodes(op) and self.skill.cut_keeps_hevc_by_default():
            return {"no_keep_hevc": True}
        return {}

    def _partial(self, ref: str) -> str:
        op = self.project.operations[ref]
        return os.path.join(self.work, f"{op.operation_id}.partial.{os.getpid()}{output_extension(self.project, ref)}")

    def _path_of(self, ref: str, dry_run: bool) -> str:
        if ref in self.project.sources:
            return self.project.sources[ref].path
        if ref in self.produced:
            return self.produced[ref]
        if dry_run:
            return os.path.join(self.work, self.project.operations[ref].operation_id + output_extension(self.project, ref))
        raise EditError("INTERNAL_ERROR", f"input {ref!r} has not been produced")

    def _probe_duration(self, path: str) -> Time:
        doc = probe(self.skill, path)
        if not doc.get("duration"):
            raise EditError("VALIDATION_ERROR", f"{os.path.basename(path)}: no duration")
        return Time.from_float(float(doc["duration"]))

    def _reusable(self, ref: str) -> Optional[Dict[str, Any]]:
        if not self.project.options.reuse:
            return None
        op = self.project.operations[ref]
        final = os.path.join(self.work, op.operation_id + output_extension(self.project, ref))
        rec_path = os.path.join(self.work, op.operation_id + ".json")
        if not (os.path.isfile(final) and os.path.isfile(rec_path)):
            return None
        try:
            import json
            with open(rec_path, encoding="utf-8") as fh:
                rec = json.load(fh)
        except (OSError, ValueError):
            return None
        if rec.get("idempotency_key") != self.keys.get(ref) or rec.get("size") != os.path.getsize(final):
            return None
        return rec

    def _run_step(self, ref: str) -> None:
        op = self.project.operations[ref]
        st = self.steps[ref]
        ext = output_extension(self.project, ref)
        final = os.path.join(self.work, op.operation_id + ext)
        partial = self._partial(ref)
        t0 = now_iso()
        rec = self._reusable(ref)
        if rec is not None and sha256_file(final) == rec.get("sha256"):
            # a candidate for reuse is re-validated like a fresh output (exists, non-empty, probe, expected duration / frame /
            # audio); a record that no longer validates is discarded and the operation runs again
            try:
                doc = self._validate(ref, final)
            except EditError as exc:
                self.log(f"reuse candidate for {ref} no longer validates ({exc.message}); running again")
                rec = None
            else:
                self.produced[ref] = final
                self.results.append(self._record(op, st, "reused", t0, final, rec["sha256"], doc, [], 0.0))
                self.log(f"reused {ref} ({op.operation_id})")
                return
        _remove(partial)
        _remove(final)
        _remove(os.path.join(self.work, op.operation_id + ".json"))
        self._sweep_partials(op.operation_id)
        segments: Optional[Dict[str, Any]] = None
        engine_doc: Optional[Dict[str, Any]] = None
        if self.segmented(ref):
            commands, seconds, segments = self._run_segments(ref, partial, t0)
        elif op.type == "PUNCH_IN":
            commands, seconds = self._run_punch_in(ref, partial, t0)
        elif op.type == "CONDENSE" and not self.skill.program:
            commands, seconds = self._run_condense(ref, partial, t0)
        elif op.stinger is not None:
            commands, seconds = self._run_stinger(ref, partial, t0)
        elif self.joins_whole_frames(ref):
            commands, seconds = self._run_concat(ref, partial, t0)
        else:
            self.log(f"run {ref}: {st.tool}")
            if op.type == "CONDENSE":
                run = self._native_ripple(ref, partial)
            else:
                run = run_tool(self.skill, st.script, self._argv(ref), timeout=self.project.options.timeout_seconds)
            commands, seconds = run.commands, run.seconds
            engine_doc = run.document if isinstance(run.document, dict) else None
            if not run.ok:
                _remove(partial)
                err = tool_error(run, f"operation {ref!r} ({st.tool})")
                self.results.append(self._record(op, st, "failed", t0, None, None, None, run.commands, run.seconds, err))
                raise err
        try:
            doc = self._validate(ref, partial)
        except EditError as exc:
            _remove(partial)
            self.results.append(self._record(op, st, "failed", t0, None, None, None, commands, seconds, exc, segments=segments))
            raise
        os.replace(partial, final)
        digest = sha256_file(final)
        record = {"idempotency_key": self.keys[ref], "operation_id": op.operation_id, "sha256": digest, "size": os.path.getsize(final), "probe": doc}
        import json
        tmp = os.path.join(self.work, op.operation_id + ".json.partial")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(record, fh, sort_keys=True)
        os.replace(tmp, os.path.join(self.work, op.operation_id + ".json"))
        self.produced[ref] = final
        self.results.append(self._record(op, st, "completed", t0, final, digest, doc, commands, seconds, segments=segments))
        if op.type == "PUNCH_IN":
            self.results[-1]["punch_in"] = self.punch_plan(ref)
        if op.type == "CONDENSE":
            self.results[-1]["condense"] = self.condense_plan(ref)
        if op.stinger is not None:
            self.results[-1]["stinger"] = self.stinger_plan(ref)
        if self.joins_whole_frames(ref):
            self.results[-1]["whole_frames"] = self.whole_frames.get(ref) or self.whole_frames_plan(ref)
        if engine_doc is not None and op.type in ("TRIM", "CUT") and op.params.get("precision") in ("keyframe", "auto", "smart"):
            self.results[-1]["cuts"] = self._cut_report(op, engine_doc)

    def _cut_report(self, op, doc: Dict[str, Any]) -> Dict[str, Any]:
        """What cut.py measured and chose for a lossless-first TRIM / CUT (ADR-019): copy, accurate (re-encoded) or hybrid
        (a copy that missed the tolerance and was re-encoded), why, and how far the result is from the asked range; for a
        precision smart one (ADR-031) also mode smart / accurate and the `smart` document. The engine's own keys, passed
        through as OBSERVED; a key an older release does not report is null, never guessed. `fallbacks` is the engine's
        diagnostics.fallbacks ([] when it reports none)."""
        keys = ("mode", "reencoded", "reencode_reason", "precision", "segment_precision", "segment_end_snap_seconds", "duration_delta_seconds",
                "nearest_keyframes", "edit_list", "keyframe_snapped")
        rep: Dict[str, Any] = {"requested_precision": op.params.get("precision"), "provenance": "OBSERVED", "source": f"ffmpeg-skill/cut@{self.skill.version}"}
        rep.update({k: doc.get(k) for k in keys})
        rep["ranges"] = len(op.params["keep"]) if op.type == "CUT" else 1
        fallbacks = (doc.get("diagnostics") or {}).get("fallbacks") if isinstance(doc.get("diagnostics"), dict) else None
        rep["fallbacks"] = fallbacks if isinstance(fallbacks, list) else []
        rep["smart"] = self._smart_report(op, doc)
        return rep

    def _smart_report(self, op, doc: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """precision smart (ADR-031): cut.py's own `smart` document (applied, parts [{segment, kind: reencode | copy, start,
        end, frames}], reencoded_frames, copied_frames, checks; or applied false with reason / reason_code when it fell back
        to the whole re-encode), passed through as OBSERVED. A checkout without --smart: applied false, reason_code
        engine_without_smart, from this skill (nothing was asked of the engine). None for keyframe / auto."""
        if op.params.get("precision") != "smart":
            return None
        if op.ref in self.smart_unavailable:
            return {"applied": False, "reason_code": "engine_without_smart", "reason": self.smart_unavailable[op.ref], "source": f"{SKILL_ID}@{VERSION}"}
        smart = doc.get("smart")
        if not isinstance(smart, dict):
            return {"applied": False, "reason_code": "not_reported", "reason": "cut.py --smart returned no smart document", "source": f"ffmpeg-skill/cut@{self.skill.version}"}
        return {**smart, "source": f"ffmpeg-skill/cut@{self.skill.version}"}

    def _run_segments(self, ref: str, partial: str, t0: str) -> tuple:
        """The segment render of a CUT (ADR-018): every keep range is taken from the cache when its key is there, else cut on
        its own and validated before it is cached; then the parts are joined by stream copy into `partial`. Returns
        (commands, seconds, report). When the engine refuses the copy join (its parts' streams do not line up), the
        operation is rendered in one pass as without the cache, and the report says so."""
        op = self.project.operations[ref]
        st = self.steps[ref]
        os.makedirs(self._segments_dir(), exist_ok=True)
        commands: List[str] = []
        seconds = 0.0
        parts: List[Dict[str, Any]] = []
        files: List[str] = []
        src_path = self._path_of(op.inputs[0], False)
        want_audio = self.profile(op.inputs[0]).get("audio")
        for i, rng in enumerate(op.params["keep"]):
            if cancelled():
                raise EditError("CANCELLED", f"interrupted in operation {ref} (segment {i})")
            key = self.segment_key(ref, rng)
            media, rec_path = self._segment_paths(ref, key)
            part = {"index": i, "range": {"start": rng["start"].to_dict(), "end": rng["end"].to_dict()}, "key": key}
            cached = self._cached_segment(ref, key)
            if cached is not None:
                part.update({"status": "reused", "sha256": cached["sha256"], "seconds": 0.0})
                parts.append(part)
                files.append(media)
                continue
            seg_partial = os.path.join(self._segments_dir(), f"seg_{key[:24]}.partial.{os.getpid()}{output_extension(self.project, ref)}")
            for stale in (seg_partial, media, rec_path):
                _remove(stale)
            args: Dict[str, Any] = {"start": rng["start"].tool_arg(), "end": rng["end"].tool_arg(), "accurate": True}
            for k in ("crf", "preset"):
                if op.encoding and k in op.encoding:
                    args[k] = op.encoding[k]
            seg_step = Step(op, "ffmpeg-skill/cut", args, [op.inputs[0]])
            argv = seg_step.argv_for([src_path], seg_partial, resolve=lambda flag: self.skill.resolve_flag("cut", flag), engine_args=self._engine_args(op))
            self.log(f"run {ref} segment {i}: ffmpeg-skill/cut")
            run = run_tool(self.skill, "cut", argv, timeout=self.project.options.timeout_seconds)
            commands += run.commands
            seconds += run.seconds
            if not run.ok:
                _remove(seg_partial)
                err = tool_error(run, f"operation {ref!r} segment {i} (ffmpeg-skill/cut)")
                self.results.append(self._record(op, st, "failed", t0, None, None, None, commands, seconds, err, segments=self._segments_report(parts, None)))
                raise err
            try:
                doc = self._validate_segment(ref, i, seg_partial, (rng["end"] - rng["start"]).seconds, want_audio)
            except EditError as exc:
                _remove(seg_partial)
                self.results.append(self._record(op, st, "failed", t0, None, None, None, commands, seconds, exc, segments=self._segments_report(parts, None)))
                raise
            os.replace(seg_partial, media)
            digest = sha256_file(media)
            import json
            tmp = rec_path + ".partial"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"key": key, "sha256": digest, "size": os.path.getsize(media), "probe": doc}, fh, sort_keys=True)
            os.replace(tmp, rec_path)
            part.update({"status": "encoded", "sha256": digest, "seconds": run.seconds})
            parts.append(part)
            files.append(media)
        if len(files) == 1:
            shutil.copyfile(files[0], partial)
            return commands, seconds, self._segments_report(parts, "single")
        join = Step(op, "ffmpeg-skill/join", {"transition": "none", "copy": True}, [])
        argv = join.argv_for(files, partial, resolve=lambda flag: self.skill.resolve_flag("join", flag))
        self.log(f"run {ref}: ffmpeg-skill/join --copy ({len(files)} segments)")
        run = run_tool(self.skill, "join", argv, timeout=self.project.options.timeout_seconds)
        commands += run.commands
        seconds += run.seconds
        if run.ok:
            return commands, seconds, self._segments_report(parts, "stream_copy")
        _remove(partial)
        refusal = _join_copy_refusal(run)
        reason = refusal["fallback_reason"]
        self.log(f"{ref}: the engine refused the stream-copy join ({reason}); rendering in one pass")
        argv = self._argv(ref)
        run = run_tool(self.skill, st.script, argv, timeout=self.project.options.timeout_seconds)
        commands += run.commands
        seconds += run.seconds
        report = self._segments_report(parts, "single_pass_fallback")
        report.update(refusal)
        if not run.ok:
            _remove(partial)
            err = tool_error(run, f"operation {ref!r} ({st.tool})")
            self.results.append(self._record(op, st, "failed", t0, None, None, None, commands, seconds, err, segments=report))
            raise err
        return commands, seconds, report

    # ------------------------------------------------------------ stinger transition (ADR-023)
    _ALPHA_FORMATS = ("yuva", "rgba", "bgra", "argb", "abgr", "gbrap", "ya8", "ya16", "pal8")

    def stinger_plan(self, ref: str) -> Dict[str, Any]:
        """Where each stinger goes: for every join, the cut (the first frame of the next clip), the stinger's start (cut - cut_point)
        and end, all on the output timeline; plus what the stinger is."""
        op = self.project.operations[ref]
        tr = op.params["transition"]
        sd = self.durations.get(op.stinger) if op.stinger else None
        joins = []
        t = Time(Fraction(0))
        known = True
        for r in op.video_inputs[:-1]:
            d = self._joined_length(ref, r, self._planned_length(r))
            if d is None:
                known = False
                break
            t = t + d
            joins.append({"cut_at": t.to_dict(), "stinger_start": (t - tr["cut_point"]).to_dict(),
                          "stinger_end": (t - tr["cut_point"] + sd).to_dict() if sd is not None else None})
        prof = self.profile(op.stinger) if op.stinger else {}
        return {"source": op.stinger, "cut_point": tr["cut_point"].to_dict(), "cover": {k: tr["cover"][k].to_dict() for k in ("start", "end")},
                "duration": sd.to_dict() if sd is not None else None, "audio": prof.get("audio"), "joins": joins if known else None,
                "cover_check": "declared and measured: the caller's covered window (stinger.json) must contain cut_point, and the stinger's own frame "
                               "at cut_point must be opaque in every pixel (cover_measured)",
                "cover_measured": self.stinger_cover.get(ref) or self._cover_pending(ref)}

    def _cover_frame(self, ref: str) -> tuple:
        """The stinger frame at the cut point (its index at the stinger's rate) and the time look.py is asked for: a quarter frame
        before that frame, so that the seek (which shows the first frame at or after the time) lands on it whatever look.py rounds
        the time to (milliseconds)."""
        op = self.project.operations[ref]
        cp = op.params["transition"]["cut_point"]
        fps = self.profile(op.stinger).get("fps") if op.stinger else None
        if not fps:
            return None, cp
        rate = _probed_rate_or_refuse(fps, f"operation {ref!r} (stinger)")
        n = frames_at(cp, rate, "nearest")
        at = max(Fraction(0), (Fraction(n) - Fraction(1, 4)) / rate)
        return n, Time(at)

    def _cover_pending(self, ref: str) -> Dict[str, Any]:
        n, _at = self._cover_frame(ref)
        return {"tool": "ffmpeg-skill/look", "frame": n, "measured": False, "covered": None,
                "note": "measured before execution, on the stinger's frame at cut_point"}

    def _measure_stinger_covers(self) -> None:
        """Measure the cover of every stinger CONCAT that will run. One whose result is reused was measured when it was made: its
        idempotency key carries the measurement rule (_compute_keys), so a result made before the cover was measured never matches."""
        for ref in self.project.order:
            if self.project.operations[ref].stinger is not None and ref not in self.stinger_cover and self._reusable(ref) is None:
                self._measure_stinger_cover(ref)

    def _measure_stinger_cover(self, ref: str) -> Dict[str, Any]:
        """ffmpeg-skill look.py writes the stinger's frame at the cut point as a PNG, alpha kept (at the stinger's own width), and
        every pixel's alpha is read from it (alpha.alpha_coverage). Covered: no pixel below 253 of 255 (ffmpeg-skill's alpha
        tolerance). A stinger that does not cover its cut frame, or whose alpha there cannot be read, is refused: INVALID_INPUT
        stinger_not_covering / stinger_cover_unmeasured."""
        op = self.project.operations[ref]
        st = op.stinger
        assert st is not None
        for other, m in self.stinger_cover.items():   # the same stinger cut at the same point is measured once
            o = self.project.operations[other]
            if o.stinger == st and o.params["transition"]["cut_point"].value == op.params["transition"]["cut_point"].value:
                self.stinger_cover[ref] = m
                return m
        what = f"operation {ref!r} (CONCAT stinger {st!r})"
        n, at = self._cover_frame(ref)
        width = self.profile(st).get("width")
        png = os.path.join(self.work, f"{op.operation_id}.cover.partial.{os.getpid()}.png")
        _remove(png)
        argv = [self._path_of(st, False)]
        for flag, val in (("--at", at.tool_arg()), ("--width", str(width) if width else None), ("--no-timecode", None)):
            if flag[2:].replace("-", "_") not in ALLOWED_FLAGS["look"]:
                raise EditError("INTERNAL_ERROR", f"flag {flag} is not allowed for ffmpeg-skill/look")
            if flag == "--width" and val is None:
                continue
            spelled = self.skill.resolve_flag("look", flag)
            if spelled is None:
                raise EditError("TOOL_ERROR", f"ffmpeg-skill/look has no {flag} flag", {"tool": "ffmpeg-skill/look", "missing": [f"flag:{flag}"]}, retryable=False)
            argv += [spelled] if val is None else [spelled, val]
        argv += ["-o", png]
        self.log(f"measure {ref}: ffmpeg-skill/look (stinger frame {n} at its cut point)")
        try:
            run = run_tool(self.skill, "look", argv, timeout=min(600.0, float(self.project.options.timeout_seconds)))
            if not run.ok:
                raise tool_error(run, f"{what}: measuring the cover at the cut point (ffmpeg-skill/look)")
            cov = alpha_coverage(png) if os.path.isfile(png) else None
        finally:
            _remove(png)
        cp = op.params["transition"]["cut_point"]
        if cov is None:
            raise EditError("INVALID_INPUT", f"{what}: the alpha of the stinger's frame at its cut point ({cp.text(3)}s, frame {n}) could not be read from "
                            "the frame ffmpeg-skill look.py wrote, so the cover there cannot be shown; it is not taken as opaque",
                            {"operation": ref, "input": st, "reason": "stinger_cover_unmeasured"})
        m = {"tool": "ffmpeg-skill/look", "frame": n, "at": cp.to_dict(), "measured": True, "covered": cov["below"] == 0,
             "pixels": cov["pixels"], "pixels_below": cov["below"], "min_alpha": cov["min_alpha"], "threshold": cov["threshold"],
             "opaque_within": OPAQUE_WITHIN, "frame_size": [cov["width"], cov["height"]], "provenance": "OBSERVED", "commands": list(run.commands)}
        if not m["covered"]:
            share = cov["below"] / cov["pixels"]
            raise EditError("INVALID_INPUT", f"{what}: at its cut point ({cp.text(3)}s, frame {n}) the stinger does not cover the whole picture: "
                            f"{cov['below']} of {cov['pixels']} pixels ({share:.1%}) have an alpha under {cov['threshold']} of 255 (lowest "
                            f"{cov['min_alpha']:g}), so the clips would switch where the picture shows through; give the cut point of a frame the "
                            "graphic covers completely", {"operation": ref, "input": st, "reason": "stinger_not_covering", "measured": m})
        self.stinger_cover[ref] = m
        return m

    # ------------------------------------------------------------ CONCAT at whole frames (ADR-030, ADR-033, ADR-034)
    def joins_whole_frames(self, ref: str) -> bool:
        """Every CONCAT: plain or stinger (butt-joined) and xfade (overlapped by its transition) alike, each input is joined at whole
        frames of the edit's rate (ADR-030, ADR-033, ADR-034)."""
        return self.project.operations[ref].type == "CONCAT"

    def _xfade(self, ref: str) -> Optional[Dict[str, Any]]:
        op = self.project.operations[ref]
        tr = op.params.get("transition") if op.type == "CONCAT" else None
        return tr if tr and tr["type"] != "stinger" else None

    def _joined_transition(self, ref: str) -> Optional[Time]:
        """An xfade CONCAT's transition duration at whole frames of the edit's rate: the nearest frame (a half rounds up), at least
        one. join.py starts each transition at the clips' lengths less the transitions before it, and xfade can start one only on a
        frame: a duration that is not whole frames (0.5 s at 29.97 or 23.976 fps is 14.985 or 11.988 frames) put every offset after
        the first between frames, so the picture of the next clip started a frame after its sound and after the timeline (ADR-034).
        None when there is no xfade transition or the rate is not known (the requested duration is joined)."""
        tr = self._xfade(ref)
        rate = self._edit_rate(ref) if tr else None
        if tr is None or rate is None:
            return None
        frames = transition_frames(tr["duration"], rate)
        return Time(Fraction(frames) / rate)

    def _hold_transitions(self) -> None:
        """The compiled join step of an xfade CONCAT is given its transition at whole frames (plan, preview and run alike)."""
        for ref in self.project.order:
            jt = self._joined_transition(ref)
            if jt is not None:
                self.steps[ref].args["duration"] = jt.tool_arg()

    def _edit_rate(self, ref: str) -> Optional[Fraction]:
        """The CONCAT's frame rate: params.fps, else its first input's (as join.py chooses it)."""
        op = self.project.operations[ref]
        if "fps" in op.params:
            return op.params["fps"]   # read once by parse_rate (operations._frame); an explicit N/D is kept as written
        return _rate_of(self.profile(op.video_inputs[0]).get("fps"))

    def _input_conform(self, ref: str, r: str) -> Optional[str]:
        """How input `r` of a whole-frame CONCAT reaches the edit's rate: "rate" when it runs at another rate or is variable-rate
        (conformed by ffmpeg-skill fit --fps), "length" when it runs at that rate (cut only if its length is not whole frames),
        None when a rate is not known (joined as it is)."""
        rate = self._edit_rate(ref)
        prof = self.profile(r)
        if rate is None or not prof.get("fps"):
            return None
        if not _same_probed_rate(prof["fps"], rate) or prof.get("vfr"):
            return "rate"
        return "length"

    def _planned_length(self, r: str) -> Optional[Time]:
        c = self.clips.get(r)
        return c.duration if c is not None and c.duration is not None else self.durations.get(r)

    def _joined_length(self, ref: str, r: str, d: Optional[Time]) -> Optional[Time]:
        """The length input `r` (planned length `d`) takes in a plain or stinger CONCAT: whole frames of the edit's rate, so every
        join is on a frame and the timeline places each clip where it lands. join.py trims every clip to its length and starts the
        next one after it: a length that is not whole frames of the output rate (a stream-copied segment, or any clip at another
        rate) left a one-frame hole in the picture where the remainders added up to half a frame, and placed the clips after it
        off the reported timeline (ADR-030, ADR-033). At the edit's rate the length is rounded down (a clip is never held past
        its last whole frame); at another rate it is rounded to the nearest frame, as the engine's fps conversion does (no
        content is dropped for it). Called while the timelines are built."""
        kind = self._input_conform(ref, r) if d is not None and self.joins_whole_frames(ref) else None
        if kind is None or d is None:
            return d
        rate = self._edit_rate(ref)
        assert rate is not None
        # at the edit's rate a length within 1 ms of the next whole frame keeps that frame (the same 1 ms as the measured-length check)
        frames = frames_at(d, rate, "nearest" if kind == "rate" else "down")
        return Time(Fraction(frames) / rate)

    def whole_frames_plan(self, ref: str) -> Dict[str, Any]:
        """The edit's rate and, per input, its planned length, the whole-frame length it is joined at and what is done to reach it
        (none | cut | conform; a cut is decided on the measured length, so a plan says cut_if_needed); for an xfade CONCAT also its
        transition, requested and at whole frames."""
        op = self.project.operations[ref]
        rate = self._edit_rate(ref)
        rows = []
        for r in op.video_inputs:
            kind = self._input_conform(ref, r)
            d = self._planned_length(r)
            j = self._joined_length(ref, r, d)
            rows.append({"input": r, "fps": self.profile(r).get("fps"), "length": d.to_dict() if d is not None else None,
                         "joined_length": j.to_dict() if j is not None else None,
                         "action": {"rate": "conform", "length": "cut_if_needed"}.get(kind or "", "none")})
        out: Dict[str, Any] = {"rate": {"fps": float(rate), "rational": f"{rate.numerator}/{rate.denominator}"} if rate else None, "inputs": rows}
        tr = self._xfade(ref)
        if tr is not None:
            jt = self._joined_transition(ref)
            out["transition"] = {"type": tr["type"], "duration": tr["duration"].to_dict(), "joined_duration": jt.to_dict() if jt is not None else None,
                                 "frames": int(jt.value * rate) if jt is not None and rate is not None else None}
        return out

    def _whole_frame_inputs(self, ref: str, call, enc: List[str]) -> List[str]:
        """The paths join.py gets: each input held to its whole-frame length. One at another rate (or variable-rate) is conformed to
        the edit's rate and that length (ffmpeg-skill fit --fps --duration --method trim); one at the edit's rate whose measured
        length is not that length is cut to it (ffmpeg-skill cut --start 0 --end --accurate); one already that length is joined as
        it is, with no extra encode. What was done is recorded in self.whole_frames[ref]."""
        op = self.project.operations[ref]
        report = self.whole_frames_plan(ref)
        rate = self._edit_rate(ref)
        paths: List[str] = []
        for r, row in zip(op.video_inputs, report["inputs"]):
            path = self._path_of(r, False)
            kind = self._input_conform(ref, r)
            want = self._joined_length(ref, r, self._planned_length(r))
            row["action"] = "none"
            if kind is None or want is None or rate is None:
                paths.append(path)
                continue
            if kind == "rate":
                # fit.py --method trim cuts at -t <duration, milliseconds>: a whole millisecond at or before the last frame's end
                # keeps exactly the planned frames (a time rounded up would let the next frame in)
                until = Time(Fraction(math.floor(want.value * 1000), 1000))
                self.log(f"run {ref}: input {r!r} ({row['fps']} fps) conformed to {float(rate):g} fps, {want.text(6)}s (whole frames)")
                path = call("fit", ["--fps", _fps_text(rate), "--duration", until.tool_arg(), "--method", "trim"] + enc, [path])
                row["action"] = "conform"
            else:
                end = Time(Fraction(math.floor(want.value * 1_000_000), 1_000_000))   # not rounded up past the last whole frame
                doc = probe(self.skill, path)
                have = (doc.get("video") or {}).get("duration") or doc.get("duration")
                row["measured_length"] = float(have) if have is not None else None
                if have is None or abs(float(have) - want.seconds) > 0.001:
                    self.log(f"run {ref}: input {r!r} is {have}s, joined as {want.text(6)}s (whole frames)")
                    path = call("cut", ["--start", "0", "--end", end.tool_arg(), "--accurate"] + enc, [path])
                    row["action"] = "cut"
            paths.append(path)
        self.whole_frames[ref] = report
        return paths

    def _flag_call(self, ref: str, tag: str, what: str, t0: str, temps: List[str], acc: Dict[str, Any], tool: str, argv_tail: List[str],
                   inputs: List[str]) -> str:
        """One ffmpeg-skill call writing a temporary file of this operation (<op>.<tag><n>.partial.<pid><ext>), its flags held to
        ALLOWED_FLAGS and spelled as the installed engine spells them; a failure removes every temporary file and is recorded."""
        op = self.project.operations[ref]
        out = os.path.join(self.work, f"{op.operation_id}.{tag}{len(temps)}.partial.{os.getpid()}{output_extension(self.project, ref)}")
        _remove(out)
        temps.append(out)
        argv = list(inputs) + ["-o", out]
        i = 0
        while i < len(argv_tail):
            flag = argv_tail[i]
            if flag[2:].replace("-", "_") not in ALLOWED_FLAGS[tool]:
                raise EditError("INTERNAL_ERROR", f"flag {flag} is not allowed for ffmpeg-skill/{tool}")
            spelled = self.skill.resolve_flag(tool, flag)
            if spelled is None:
                raise EditError("TOOL_ERROR", f"ffmpeg-skill/{tool} has no {flag} flag", {"tool": f"ffmpeg-skill/{tool}", "missing": [f"flag:{flag}"]}, retryable=False)
            val = argv_tail[i + 1] if i + 1 < len(argv_tail) and not argv_tail[i + 1].startswith("--") else None
            if val is None:
                argv.append(spelled)
                i += 1
            else:
                argv += [f"{spelled}={val}"] if val.startswith("-") else [spelled, val]
                i += 2
        self.log(f"run {ref}: ffmpeg-skill/{tool}")
        run = run_tool(self.skill, tool, argv, timeout=self.project.options.timeout_seconds)
        acc["commands"].extend(run.commands)
        acc["seconds"] += run.seconds
        if not run.ok:
            err = tool_error(run, f"operation {ref!r} ({what}, ffmpeg-skill/{tool})")
            for t in temps:
                _remove(t)
            self.results.append(self._record(op, self.steps[ref], "failed", t0, None, None, None, acc["commands"], acc["seconds"], err))
            raise err
        return out

    def _encoding_flags(self, op) -> List[str]:
        enc: List[str] = []
        for k in ("crf", "preset"):
            if op.encoding and k in op.encoding:
                enc += ["--" + k, str(op.encoding[k])]
        return enc

    def _run_concat(self, ref: str, partial: str, t0: str) -> tuple:
        """A plain or xfade CONCAT: every input held to whole frames of the edit's rate (_whole_frame_inputs), then one join.py call,
        as the compiled step describes it (an xfade's duration at whole frames too: _hold_transitions), on those files."""
        op = self.project.operations[ref]
        st = self.steps[ref]
        temps: List[str] = []
        acc: Dict[str, Any] = {"commands": [], "seconds": 0.0}

        def call(tool: str, argv_tail: List[str], inputs: List[str]) -> str:
            return self._flag_call(ref, "wf", "CONCAT", t0, temps, acc, tool, argv_tail, inputs)
        try:
            clips = self._whole_frame_inputs(ref, call, self._encoding_flags(op))
            argv = st.argv_for(clips, partial, resolve=lambda f: self.skill.resolve_flag("join", f))
            self.log(f"run {ref}: ffmpeg-skill/join")
            run = run_tool(self.skill, "join", argv, timeout=self.project.options.timeout_seconds)
            acc["commands"].extend(run.commands)
            acc["seconds"] += run.seconds
            if not run.ok:
                _remove(partial)
                err = tool_error(run, f"operation {ref!r} ({st.tool})")
                self.results.append(self._record(op, st, "failed", t0, None, None, None, acc["commands"], acc["seconds"], err))
                raise err
        finally:
            for t in temps:
                _remove(t)
        return acc["commands"], acc["seconds"]

    def _check_stinger(self, ref: str) -> None:
        op = self.project.operations[ref]
        st = op.stinger
        assert st is not None
        doc = self.source_probes.get(st) or {}
        v = doc.get("video") or {}
        what = f"operation {ref!r} (CONCAT stinger {st!r})"
        pix = str(v.get("pix_fmt") or "")
        if not pix.startswith(self._ALPHA_FORMATS):
            raise EditError("INVALID_INPUT", f"{what}: the stinger has no alpha plane (pixel format {pix or 'unknown'}); a stinger is laid over the join and must be "
                            "transparent outside its graphic (ProRes 4444, QuickTime Animation, PNG / QTRLE in MOV)",
                            {"operation": ref, "input": st, "pix_fmt": pix or None, "reason": "stinger_no_alpha"})
        frame = self.target_frame(ref)
        sp = self.profile(st)
        if frame and frame[0] and frame[1] and sp["width"] and sp["height"] and sp["width"] * frame[1] != sp["height"] * frame[0]:
            raise EditError("INVALID_INPUT", f"{what}: the stinger frame {sp['width']}x{sp['height']} is not the edit's aspect {frame[0]}x{frame[1]}, so it could "
                            "not cover the frame", {"operation": ref, "input": st, "reason": "stinger_aspect"})
        fps = self.target_fps(ref) or self.profile(op.video_inputs[0]).get("fps")
        sfps = sp.get("fps")
        if fps and sfps and not _same_probed_rate(fps, sfps):
            raise EditError("INVALID_INPUT", f"{what}: the stinger runs at {sfps:g} fps and the edit at {fps:g} fps; its cut point would fall between frames",
                            {"operation": ref, "input": st, "reason": "stinger_fps"})
        if sfps:
            cp = op.params["transition"]["cut_point"].value
            frames = cp * _probed_rate_or_refuse(sfps, what)
            if abs(frames - round(frames)) > Fraction(1, 1000):
                raise EditError("INVALID_REQUEST", f"{what}: cut_point {float(cp):.4f}s is not on a frame of the stinger ({sfps:g} fps)",
                                {"operation": ref, "reason": "cut_point_not_on_frame"})

    def _check_stinger_ranges(self, ref: str) -> None:
        op = self.project.operations[ref]
        tr = op.params["transition"]
        sd = self.durations.get(op.stinger) if op.stinger else None
        cp = tr["cut_point"]
        if sd is not None and not (cp.value < sd.value and tr["cover"]["end"].value <= sd.value + Fraction(1, 1000)):
            raise EditError("INVALID_TIME_RANGE", f"operation {ref!r}: the stinger is {sd.text(3)}s; its cut point and covered window must lie inside it")
        ins = op.video_inputs
        for i, r in enumerate(ins):
            c = self.clips.get(r)
            d = c.duration if c is not None and c.duration is not None else self.durations.get(r)
            if d is None:
                continue
            if i < len(ins) - 1 and d.value < cp.value:
                raise EditError("INVALID_TIME_RANGE", f"operation {ref!r}: input {r!r} ({d.text(3)}s) is shorter than the stinger's lead-in ({cp.text(3)}s)")
            if i > 0 and sd is not None and d.value < (sd - cp).value:
                raise EditError("INVALID_TIME_RANGE", f"operation {ref!r}: input {r!r} ({d.text(3)}s) is shorter than the stinger's tail ({(sd - cp).text(3)}s)")

    def _run_stinger(self, ref: str, partial: str, t0: str) -> tuple:
        """The clips are butt-joined (join.py, no transition: the cut at each join is the first frame of the next clip); the stinger
        is composited over each join from cut - cut_point (overlay.py --video --place, alpha respected), so the frame at the
        cut is the stinger's covered frame; with sound, the stinger's audio is mixed under each join (broll.py --audio mix) and
        that track replaces the composite's (audio.py --replace). Every call is an ffmpeg-skill tool."""
        op = self.project.operations[ref]
        st = self.steps[ref]
        if ref not in self.stinger_cover:   # a reuse candidate that no longer validated: measured now, before the join
            self._measure_stinger_cover(ref)
        plan = self.stinger_plan(ref)
        if not plan["joins"] or plan["duration"] is None:
            raise EditError("INVALID_INPUT", f"operation {ref!r}: the join times or the stinger's length are not known", {"operation": ref})
        assert op.stinger is not None
        ext = output_extension(self.project, ref)
        stinger_path = self._path_of(op.stinger, False)
        sd = self.durations.get(op.stinger)
        assert sd is not None
        frame = self.target_frame(ref)
        temps: List[str] = []
        acc: Dict[str, Any] = {"commands": [], "seconds": 0.0}

        def call(tool: str, argv_tail: List[str], inputs: List[str]) -> str:
            return self._flag_call(ref, "stg", "CONCAT stinger", t0, temps, acc, tool, argv_tail, inputs)

        enc = self._encoding_flags(op)
        try:
            # every clip is joined at whole frames of the edit's rate (ADR-030, ADR-033): one at another rate is conformed to it, one whose
            # measured length is not its planned length in whole frames (a stream-copied segment, as a rule) is first cut to it
            clips = self._whole_frame_inputs(ref, call, enc)
            joined = os.path.join(self.work, f"{op.operation_id}.stg-join.partial.{os.getpid()}{ext}")
            temps.append(joined)
            join_argv = st.argv_for(clips, joined, resolve=lambda f: self.skill.resolve_flag("join", f))
            self.log(f"run {ref}: ffmpeg-skill/join")
            run = run_tool(self.skill, "join", join_argv, timeout=self.project.options.timeout_seconds)
            acc["commands"].extend(run.commands)
            acc["seconds"] += run.seconds
            if not run.ok:
                err = tool_error(run, f"operation {ref!r} (ffmpeg-skill/join)")
                self.results.append(self._record(op, st, "failed", t0, None, None, None, acc["commands"], acc["seconds"], err))
                raise err
            places: List[str] = []
            for j in plan["joins"]:
                start = Time.parse(j["stinger_start"]["seconds"])
                places += ["--place", f"0-{sd.tool_arg()}@{start.tool_arg()}"]
            width = frame[0] if frame and frame[0] else self.profile(op.video_inputs[0])["width"]
            picture = call("overlay", ["--video", stinger_path] + places + ["--position", "0,0", "--margin", "0", "--scale", str(width)] + enc, [joined])
            if plan["audio"]:
                inserts: List[str] = []
                for j in plan["joins"]:
                    inserts += ["--insert", stinger_path, "--at", Time.parse(j["stinger_start"]["seconds"]).tool_arg(), "--duration", sd.tool_arg(),
                                "--audio", "mix"]
                mixed = call("broll", inserts, [joined])
                final = call("audio", ["--replace", mixed], [picture])
            else:
                final = picture
            os.replace(final, partial)
        finally:
            for t in temps:
                if t != partial:
                    _remove(t)
        return acc["commands"], acc["seconds"]

    # ------------------------------------------------------------ CONDENSE (ADR-026)
    def _input_duration(self, op) -> Optional[Time]:
        c = self.clips.get(op.inputs[0])
        return c.duration if c is not None and c.duration is not None else self.durations.get(op.inputs[0])

    def condense_plan(self, ref: str) -> Optional[Dict[str, Any]]:
        op = self.project.operations[ref]
        d = self._input_duration(op)
        if d is None:
            return None
        pieces = condense_pieces(op.params, d)
        rows = []
        for pc in pieces:
            length = pc["end"] - pc["start"]
            f = pc.get("factor")
            rows.append({"start": pc["start"].to_dict(), "end": pc["end"].to_dict(), "label": pc["label"], "action": pc["action"],
                         "factor": params_to_json({"f": f})["f"] if f is not None else None,
                         "output_seconds": "0.000000" if pc["action"] == "cut" else length.scale(1 / (f or Fraction(1))).to_dict()["seconds"]})
        removed = sum(((pc["end"] - pc["start"]).value for pc in pieces if pc["action"] == "cut"), Fraction(0))
        doc: Dict[str, Any] = {"output": op.params.get("output", "result"), "pieces": rows, "removed": Time(removed).to_dict(), "input_duration": d.to_dict()}
        if op.params.get("output") == "removed":   # the review list: each removed span and where it plays in the review file
            t = Time(Fraction(0))
            review = []
            for pc in condense_played(op.params, pieces):
                length = pc["end"] - pc["start"]
                review.append({"label": pc["label"], "source_range": {"start": pc["start"].to_dict(), "end": pc["end"].to_dict()},
                               "review_range": {"start": t.to_dict(), "end": (t + length).to_dict()}})
                t = t + length
            doc["review"] = review
        return doc

    def _engine_call(self, op, st: Step, t0: str, tool: str, args: Dict[str, Any], inputs: List[str], temps: List[str], acc: Dict[str, Any],
                     engine_args: Optional[Dict[str, Any]] = None) -> str:
        """One typed ffmpeg-skill call writing a temporary file of this operation (removed by the caller)."""
        out = os.path.join(self.work, f"{op.operation_id}.t{len(temps)}.partial.{os.getpid()}{output_extension(self.project, op.ref)}")
        _remove(out)
        temps.append(out)
        enc = {k: op.encoding[k] for k in ("crf", "preset") if op.encoding and k in op.encoding}
        argv = Step(op, "ffmpeg-skill/" + tool, dict(args, **enc), []).argv_for(inputs, out, resolve=lambda f: self.skill.resolve_flag(tool, f),
                                                                               engine_args=engine_args)
        self.log(f"run {op.ref}: ffmpeg-skill/{tool}")
        run = run_tool(self.skill, tool, argv, timeout=self.project.options.timeout_seconds)
        acc["commands"].extend(run.commands)
        acc["seconds"] += run.seconds
        if not run.ok:
            err = tool_error(run, f"operation {op.ref!r} ({op.type}, ffmpeg-skill/{tool})")
            for t in temps:
                _remove(t)
            self.results.append(self._record(op, st, "failed", t0, None, None, None, acc["commands"], acc["seconds"], err))
            raise err
        return out

    def _native_ripple(self, ref: str, output: Optional[str] = None):
        op = self.project.operations[ref]
        return native_ripple.call(self.skill, self.project.policy.workspace, self._path_of(op.inputs[0], False),
                                  native_ripple.approved(op), output, self.project.options.timeout_seconds)

    def _run_condense(self, ref: str, partial: str, t0: str) -> tuple:
        """Each piece that is kept is cut out frame-accurately; a sped one is then retimed by fit.py --duration (method speed:
        picture and pitch-preserved sound, as SPEED); the pieces are joined in order with no transition."""
        op = self.project.operations[ref]
        st = self.steps[ref]
        d = self._input_duration(op)
        src = self._path_of(op.inputs[0], False)
        if d is None:
            d = self._probe_duration(src)
        prof = self.profile(op.inputs[0])
        cut_args = {"no_keep_hevc": True} if self.skill.cut_keeps_hevc_by_default() else {}
        temps: List[str] = []
        acc: Dict[str, Any] = {"commands": [], "seconds": 0.0}
        try:
            parts: List[str] = []
            for pc in condense_played(op.params, condense_pieces(op.params, d)):
                part = self._engine_call(op, st, t0, "cut", {"start": pc["start"].tool_arg(), "end": pc["end"].tool_arg(), "accurate": True}, [src], temps, acc,
                                         cut_args)
                if pc["action"] == "speed":
                    target = (pc["end"] - pc["start"]).scale(1 / pc["factor"])
                    part = self._engine_call(op, st, t0, "fit", {"duration": target.tool_arg(), "method": "speed", "max_speed": "4"}, [part], temps, acc)
                parts.append(part)
            if len(parts) == 1:
                os.replace(parts[0], partial)
            else:
                fps = prof.get("fps")
                args: Dict[str, Any] = {"transition": "none", "width": prof["width"], "height": prof["height"]}
                if fps:
                    args["fps"] = _fps_text(_probed_rate_or_refuse(fps, f"operation {ref!r}"))
                os.replace(self._engine_call(op, st, t0, "join", args, parts, temps, acc), partial)
        finally:
            for t in temps:
                if t != partial:
                    _remove(t)
        return acc["commands"], acc["seconds"]

    # ------------------------------------------------------------ PUNCH_IN (ADR-020)
    def punch_plan(self, ref: str) -> Optional[Dict[str, Any]]:
        op = self.project.operations[ref]
        prof = self.profile(op.inputs[0])
        if not (prof["width"] and prof["height"]):
            return None
        win = punch_window(prof["width"], prof["height"], op.params["scale"], op.params["subject"])
        return {"window": win, "frame": [prof["width"], prof["height"]], "subject": dict(op.params["subject"]),
                "scale": params_to_json({"s": op.params["scale"]})["s"], "transition": "cut",
                "range": {"start": op.params["start"].to_dict(), "end": op.params["end"].to_dict()}}

    def _run_punch_in(self, ref: str, partial: str, t0: str) -> tuple:
        """A zoom on a range: the range is cut out frame-accurately, cropped to the window and scaled back to the input frame
        (fit.py --fit crop: the window's aspect is the frame's to within one even step, so nothing is stretched), and joined
        with the untouched parts before and after it (join.py, no transition). Each call is an ffmpeg-skill tool."""
        op = self.project.operations[ref]
        st = self.steps[ref]
        prof = self.profile(op.inputs[0])
        plan = self.punch_plan(ref)
        if plan is None or not prof.get("fps"):
            raise EditError("INVALID_INPUT", f"operation {ref!r} (PUNCH_IN): the input frame or frame rate is not known", {"operation": ref})
        win, (fw, fh) = plan["window"], plan["frame"]
        ext = output_extension(self.project, ref)
        src = self._path_of(op.inputs[0], False)
        c = self.clips.get(op.inputs[0])
        total = c.duration if c is not None and c.duration is not None else self.durations.get(op.inputs[0])
        if total is None:
            total = self._probe_duration(src)
        start, end = op.params["start"], op.params["end"]
        enc = {k: op.encoding[k] for k in ("crf", "preset") if op.encoding and k in op.encoding}
        temps: List[str] = []
        commands: List[str] = []
        seconds = 0.0

        def call(tool: str, args: Dict[str, Any], inputs: List[str], engine_args: Optional[Dict[str, Any]] = None) -> str:
            nonlocal seconds
            out = os.path.join(self.work, f"{op.operation_id}.pin{len(temps)}.partial.{os.getpid()}{ext}")
            _remove(out)
            temps.append(out)
            argv = Step(op, "ffmpeg-skill/" + tool, dict(args, **enc), []).argv_for(inputs, out, resolve=lambda f: self.skill.resolve_flag(tool, f),
                                                                                       engine_args=engine_args)
            self.log(f"run {ref}: ffmpeg-skill/{tool}")
            run = run_tool(self.skill, tool, argv, timeout=self.project.options.timeout_seconds)
            commands.extend(run.commands)
            seconds += run.seconds
            if not run.ok:
                err = tool_error(run, f"operation {ref!r} (PUNCH_IN, ffmpeg-skill/{tool})")
                for t in temps:
                    _remove(t)
                self.results.append(self._record(op, st, "failed", t0, None, None, None, commands, seconds, err))
                raise err
            return out

        cut_args = {"no_keep_hevc": True} if self.skill.cut_keeps_hevc_by_default() else {}
        try:
            parts: List[str] = []
            if start.value > 0:
                parts.append(call("cut", {"start": "0", "end": start.tool_arg(), "accurate": True}, [src], cut_args))
            mid = call("cut", {"start": start.tool_arg(), "end": end.tool_arg(), "accurate": True}, [src], cut_args)
            cropped = call("crop", {"x": win["x"], "y": win["y"], "width": win["width"], "height": win["height"]}, [mid])
            parts.append(call("fit", {"aspect": f"{fw}:{fh}", "fit": "crop", "width": fw}, [cropped]))
            if end.value < total.value - Time.from_float(0.5 / prof["fps"]).value:
                parts.append(call("cut", {"start": end.tool_arg(), "end": total.tool_arg(), "accurate": True}, [src], cut_args))
            if len(parts) == 1:
                os.replace(parts[0], partial)
            else:
                joined = call("join", {"transition": "none", "width": fw, "height": fh, "fps": _fps_text(_probed_rate_or_refuse(prof["fps"], f"operation {ref!r}"))}, parts)
                os.replace(joined, partial)
        finally:
            for t in temps:
                if t != partial:
                    _remove(t)
        return commands, seconds

    @staticmethod
    def _segments_report(parts: List[Dict[str, Any]], join: Optional[str]) -> Dict[str, Any]:
        return {"mode": "segments", "join": join, "parts": parts,
                "encoded": sum(1 for p in parts if p.get("status") == "encoded"), "reused": sum(1 for p in parts if p.get("status") == "reused")}

    def _validate_segment(self, ref: str, index: int, path: str, expected: float, want_audio: Optional[bool]) -> Dict[str, Any]:
        what = f"operation {ref!r} segment {index}"
        if not os.path.isfile(path) or os.path.getsize(path) == 0:
            raise EditError("OUTPUT_ERROR", f"{what}: the tool reported success but wrote nothing")
        doc = probe(self.skill, path)
        if not doc.get("video") or not doc.get("duration"):
            raise EditError("VALIDATION_ERROR", f"{what}: no video stream or duration")
        tol = DURATION_TOLERANCE["frame"]
        if abs(float(doc["duration"]) - expected) > tol:
            raise EditError("VALIDATION_ERROR", f"{what}: duration {float(doc['duration']):.3f}s differs from the expected {expected:.3f}s by more than {tol}s",
                            {"observed": float(doc["duration"]), "expected": expected, "tolerance": tol})
        if want_audio is True and not doc.get("audio"):
            raise EditError("VALIDATION_ERROR", f"{what}: the audio stream was lost", {"reason": "audio_lost"})
        return doc

    def _sweep_partials(self, operation_id: str) -> None:
        """Partial files of this operation left by a crashed earlier process (any pid). One run per workspace at a time is
        the rule; a partial of the same operation is never a live one of another run."""
        try:
            names = os.listdir(self.work)
        except OSError:
            return
        for name in names:
            if name.startswith(operation_id + ".partial.") or name == operation_id + ".json.partial":
                _remove(os.path.join(self.work, name))

    def _validate(self, ref: str, path: str) -> Dict[str, Any]:
        """Output validation: exists, non-empty, readable, probe says video + duration, duration as expected."""
        what = f"operation {ref!r} output"
        if not os.path.isfile(path):
            raise EditError("OUTPUT_ERROR", f"{what}: the tool reported success but wrote nothing")
        if os.path.getsize(path) == 0:
            raise EditError("OUTPUT_ERROR", f"{what}: empty file")
        if not os.access(path, os.R_OK):
            raise EditError("OUTPUT_ERROR", f"{what}: not readable")
        doc = probe(self.skill, path)
        if not doc.get("video"):
            raise EditError("VALIDATION_ERROR", f"{what}: no video stream")
        dur = doc.get("duration")
        if not dur or float(dur) <= 0:
            raise EditError("VALIDATION_ERROR", f"{what}: no valid duration")
        v = doc["video"]
        if not v.get("width") or not v.get("height"):
            raise EditError("VALIDATION_ERROR", f"{what}: no frame size")
        clip = self.clips.get(ref)
        op = self.project.operations[ref]
        if clip is not None and clip.duration is not None:
            tol = DURATION_TOLERANCE.get(op.params.get("precision", "default"), DURATION_TOLERANCE["default"])
            if op.type == "SPEED":
                tol = max(tol, 0.35)
            if abs(float(dur) - clip.duration.seconds) > tol:
                raise EditError("VALIDATION_ERROR", f"{what}: duration {float(dur):.3f}s differs from the expected {clip.duration.seconds:.3f}s by more than {tol}s",
                                {"observed": float(dur), "expected": clip.duration.seconds, "tolerance": tol})
        if self.skill.program:
            verify_streams(self.source_probes[op.inputs[0]], doc)
        self._validate_media(op, doc, what)
        return doc

    def _validate_media(self, op, doc: Dict[str, Any], what: str) -> None:
        """Frame size, aspect, frame rate and audio presence against what the request and the inputs imply (operations.MEDIA)."""
        p = op.params
        v = doc["video"]
        got = (int(v["width"]), int(v["height"]))
        if self.skill.squares_pixels():   # compared as displayed, as the targets are: a TRIM keeps the stored frame and its SAR
            got = _square_frame(got[0], got[1], _pixel_aspect(v))
        first = self.profile(op.inputs[0])
        target = self.target_frame(op.ref)
        if target and target[0] and target[1]:
            if got != tuple(target):
                raise EditError("VALIDATION_ERROR", f"{what}: frame {got[0]}x{got[1]} is not the normalized target {target[0]}x{target[1]}",
                                {"observed": list(got), "expected": list(target), "reason": "frame_size"})
        elif op.type in ("FIT", "FILL"):
            aw, ah = (int(x) for x in p["aspect"].split(":"))
            if abs(got[1] - got[0] * ah / aw) > ASPECT_TOLERANCE_PX:
                raise EditError("VALIDATION_ERROR", f"{what}: frame {got[0]}x{got[1]} is not at the requested aspect {p['aspect']}",
                                {"observed": list(got), "expected": p["aspect"], "reason": "aspect"})
        elif op.type == "RESIZE" and got[0] != even(p["width"]):
            raise EditError("VALIDATION_ERROR", f"{what}: width {got[0]} is not the requested {p['width']}", {"observed": list(got), "reason": "frame_size"})
        codec = str(v.get("codec") or "")
        if first.get("hdr") is not None and self._reencodes(op):
            want = "hevc" if first["hdr"] else "h264"
            if codec and codec != want:
                raise EditError("VALIDATION_ERROR", f"{what}: video codec {codec} is not the engine's {want} for this source",
                                {"observed": codec, "expected": want, "reason": "codec"})
        fps = _fps_of(doc)
        if "fps" in p and fps is not None and not _same_probed_rate(fps, p["fps"]):
            raise EditError("VALIDATION_ERROR", f"{what}: frame rate {fps:g} is not the requested {float(p['fps']):g}",
                            {"observed": fps, "expected": float(p["fps"]), "reason": "fps"})
        rate = self._edit_rate(op.ref) if "fps" not in p and self.joins_whole_frames(op.ref) else None
        if rate is not None and fps is not None and not _same_probed_rate(fps, rate):   # the contract's "else the first input" (ADR-033)
            raise EditError("VALIDATION_ERROR", f"{what}: frame rate {fps:g} is not the first input's {float(rate):g}",
                            {"observed": fps, "expected": round(float(rate), 6), "reason": "fps"})
        expected_audio = self.profile_expected_audio(op)
        if expected_audio is True and not doc.get("audio"):
            raise EditError("VALIDATION_ERROR", f"{what}: the audio stream was lost", {"reason": "audio_lost"})

    def profile_expected_audio(self, op) -> Optional[bool]:
        if op.type == "IMAGE_INSERT":
            return False
        if op.type == "CONCAT":
            audios = [self.profile(r).get("audio") for r in op.video_inputs + ([op.stinger] if op.stinger else [])]
            return True if any(a is True for a in audios) else (False if all(a is False for a in audios) else None)
        return self.profile(op.inputs[0]).get("audio")

    def _check_size_outputs(self) -> None:
        """outputs[].max_size needs ffmpeg-skill export --max-mb (2.x+), detected; refused before execution without it."""
        if not any(o.max_bytes for o in self.project.outputs.values()):
            return
        if "export" not in self.skill.tools:
            raise EditError("TOOL_ERROR", "max_size needs ffmpeg-skill/export, which this checkout does not provide", {"missing": ["tool:ffmpeg-skill/export"]},
                            retryable=False)
        gaps = self.skill.missing_flags("export", ["--preset", "--no-scale", "--max-mb"])
        if gaps:
            raise EditError("TOOL_ERROR", f"max_size needs ffmpeg-skill/export {' '.join(gaps)}", {"missing": [f"flag:ffmpeg-skill/export {g}" for g in gaps]},
                            retryable=False)

    SIZE_ATTEMPTS = 5
    SIZE_FLOOR = 0.90   # an output under 90 % of its limit is encoded again at a larger target

    @staticmethod
    def next_size_target(target_mib: float, size: int, limit: int) -> Optional[float]:
        """The next --max-mb after an encode of `size` bytes against `limit`: smaller when over (with 3 % room), larger when under
        SIZE_FLOOR of it (aiming at 95 %), None when it landed between."""
        if size > limit:
            return target_mib * limit / size * 0.97
        if size < Executor.SIZE_FLOOR * limit:
            return target_mib * 0.95 * limit / size
        return None

    def _deliver_sized(self, ref: str, src: str, partial: str, limit: int) -> Dict[str, Any]:
        """Two-pass H.264 into `limit` bytes through ffmpeg-skill export --max-mb (it works out the video bitrate from the
        duration and the audio's), at the source's frame size; measured and retried until it lands in [90 %, 100 %] of the limit."""
        target = limit * 0.97 / (1024 * 1024)
        attempts: List[Dict[str, Any]] = []
        for _ in range(self.SIZE_ATTEMPTS):
            _remove(partial)
            argv = [src, "-o", partial]
            for flag, val in (("--preset", "youtube"), ("--no-scale", None), ("--max-mb", f"{target:.4f}")):
                spelled = self.skill.resolve_flag("export", flag) or flag
                argv += [spelled] + ([val] if val is not None else [])
            self.log(f"output {ref}: ffmpeg-skill/export --max-mb {target:.3f}")
            run = run_tool(self.skill, "export", argv, timeout=self.project.options.timeout_seconds)
            if not run.ok:
                _remove(partial)
                err = tool_error(run, f"output {ref!r} (ffmpeg-skill/export --max-mb)")
                if err.code == "CANCELLED":   # an interrupt or a timeout says nothing about the size
                    raise err
                raise EditError("OUTPUT_ERROR", f"output {ref!r}: cannot fit {limit} bytes: {err.message}",
                                {"reason": "size_limit_unreachable", "limit_bytes": limit, "attempts": attempts, "engine": err.details}, retryable=False)
            size = os.path.getsize(partial)
            attempts.append({"target_mib": round(target, 4), "bytes": size, "ratio": round(size / limit, 4)})
            nxt = self.next_size_target(target, size, limit)
            done = {"limit_bytes": limit, "bytes": size, "ratio": round(size / limit, 4), "attempts": attempts, "two_pass": True,
                    "engine": "ffmpeg-skill/export --preset youtube --no-scale --max-mb", "under_floor": False}
            if nxt is None:
                return done
            if size <= limit and len(attempts) >= 2 and abs(size - attempts[-2]["bytes"]) <= 0.01 * size:
                # a larger target no longer makes a larger file: the picture needs fewer bits than the limit allows. Under the limit is
                # what was asked; it is delivered and said so, never padded
                done.update(under_floor=True, note="the encoder uses fewer bits than the limit allows for this picture; a larger target did not grow the file")
                return done
            target = nxt
        _remove(partial)
        raise EditError("OUTPUT_ERROR", f"output {ref!r}: no encode landed between {int(self.SIZE_FLOOR * 100)} % and 100 % of {limit} bytes in "
                        f"{self.SIZE_ATTEMPTS} attempts", {"reason": "size_limit_unreachable", "limit_bytes": limit, "attempts": attempts}, retryable=False)

    def _deliver(self) -> None:
        self.sized: Dict[str, Dict[str, Any]] = {}
        for ref in sorted(self.project.outputs):
            out = self.project.outputs[ref]
            src = self.produced[out.operation]
            os.makedirs(os.path.dirname(out.path), exist_ok=True)
            if out.max_bytes:
                partial = os.path.splitext(out.path)[0] + ".partial.mp4"
                self.sized[ref] = self._deliver_sized(ref, src, partial, out.max_bytes)
                os.replace(partial, out.path)
                continue
            partial = out.path + ".partial"
            try:
                shutil.copyfile(src, partial)
                os.replace(partial, out.path)
            except OSError as exc:
                _remove(partial)
                raise EditError("OUTPUT_ERROR", f"output {ref!r}: cannot write {os.path.basename(out.path)}: {exc.strerror}") from exc

    def _outputs_doc(self, delivered: bool) -> List[Dict[str, Any]]:
        docs = []
        for ref in sorted(self.project.outputs):
            out = self.project.outputs[ref]
            d: Dict[str, Any] = {"id": ref, "operation": out.operation, "path": out.path, "delivered": delivered and os.path.isfile(out.path)}
            if d["delivered"]:
                rec = next((r for r in self.results if r["operation"] == out.operation), None)
                d["sha256"] = sha256_file(out.path)
                d["size"] = os.path.getsize(out.path)
                d["container"] = os.path.splitext(out.path)[1].lower()
                d["reused"] = bool(rec and rec["status"] == "reused")
                d["operation_id"] = self.project.operations[out.operation].operation_id
                d["timeline"] = self.clips[out.operation].to_dict() if out.operation in self.clips else None
                if ref in getattr(self, "sized", {}):
                    d["size_limit"] = self.sized[ref]
                mark = self.ai_mark(out.operation)
                if mark:
                    d["marks"], d["ai_generated"] = ["AI_GENERATED"], mark
                d["observation"] = {"kind": "media.probe", "provenance": "OBSERVED", "source": f"ffmpeg-skill/probe@{self.skill.version}",
                                    "data": rec["probe"] if rec else None}
            docs.append(d)
        return docs

    def _record(self, op, st: Step, status: str, started: str, path: Optional[str], digest: Optional[str], doc: Optional[Dict[str, Any]],
                commands: List[str], seconds: float, err: Optional[EditError] = None, note: Optional[str] = None,
                segments: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        inputs = []
        for r in op.inputs:
            if r in self.project.sources:
                inputs.append({"ref": r, "kind": "source", "sha256": self.project.sources[r].sha256})
            else:
                rec = next((x for x in self.results if x["operation"] == r), None)
                inputs.append({"ref": r, "kind": "operation", "operation_id": self.project.operations[r].operation_id,
                               "sha256": (rec.get("output") or {}).get("sha256") if rec else None})
        rec = {"operation": op.ref, "operation_id": op.operation_id, "type": op.type, "capability": op.capability, "status": status,
               "skill": SKILL_ID, "skill_version": VERSION, "tool": st.tool, "tool_versions": self.tool_versions,
               "idempotency_key": self.keys.get(op.ref), "parameters": st.to_dict()["arguments"],
               "params": params_to_json(op.params), "encoding": dict(op.encoding) if op.encoding else None,
               "normalized": self.normalized(op.ref) if self.source_probes else None,
               "depends_on": list(op.depends_on), "inputs": inputs,
               "output": {"path": path, "sha256": digest} if path else None,
               "probe": doc, "commands": commands, "started_at": started, "finished_at": now_iso(), "seconds": seconds,
               "provenance": "OBSERVED" if doc else None}
        if err is not None:
            rec["error"] = err.to_dict()
        if note is not None:
            rec["note"] = note
        if segments is not None:
            rec["segments"] = segments
        mark = self.ai_mark(op.ref)
        if mark:
            rec["marks"], rec["ai_generated"] = ["AI_GENERATED"], mark
        return rec

    def ai_mark(self, ref: str) -> List[Dict[str, str]]:
        """Every caller-declared AI-generated source an operation's result contains (ADR-022), in source order."""
        op = self.project.operations[ref]
        return [{"source": s, **self.project.sources[s].ai_generated, "provenance": "DECLARED"}   # type: ignore[dict-item]
                for s in op.source_refs if self.project.sources[s].ai_generated is not None]


class _Failed(Exception):
    def __init__(self, error: EditError, doc: Dict[str, Any]):
        super().__init__(error.message)
        self.error = error
        self.doc = doc
