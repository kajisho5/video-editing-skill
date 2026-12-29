import os
import unittest

from helpers import tmp_dir
from video_editing_skill.ffmpeg_skill import locate
from video_editing_skill.errors import EditError


class NativeCut(unittest.TestCase):
    def test_bad_explicit_directory_does_not_search_elsewhere(self):
        root = tmp_dir("no_engine_", self)
        with self.assertRaises(EditError) as raised:
            locate(root)
        self.assertIn(os.path.realpath(root), raised.exception.message)

    @unittest.skipUnless(os.getenv("TEST_NATIVE_ENGINE"), "needs a native engine directory")
    def test_binary_without_scripts(self):
        root = os.environ["TEST_NATIVE_ENGINE"]
        self.assertFalse(os.path.exists(os.path.join(root, "scripts")))
        engine = locate(root)
        self.assertIsNotNone(engine)
        self.assertEqual(engine.tools, ["probe", "cut"])
        self.assertIn("--accurate", engine.cli_flags("cut"))

    @unittest.skipUnless(os.getenv("TEST_NATIVE_ENGINE"), "needs a native engine directory")
    def test_doctor_reports_the_supported_subset(self):
        from helpers import cli, make_workspace

        root = os.environ["TEST_NATIVE_ENGINE"]
        rc, report, err = cli(["doctor", "--workspace", make_workspace(self), "--json", "--ffmpeg-skill-dir", root])
        self.assertEqual(rc, 1, (report, err))  # The full legacy catalog is unavailable.
        self.assertFalse(report["ok"])
        self.assertTrue(report["engine"]["ready"])
        self.assertEqual(report["engine"]["root"], os.path.realpath(root))
        self.assertEqual(report["engine"]["native_cut"]["precision"], ["frame"])
        self.assertEqual(report["supported_operations"], ["CUT"])
        self.assertIn("AVAILABLE", [r["status"] for r in report["checks"] if r["check"] == "path_policy"])

    def test_data_count_unknown_is_not_zero(self):
        from video_editing_skill.native_cut import verify_streams
        counts = {"audio": 1, "video": 1, "subtitle": 0}
        before = {"stream_counts": dict(counts, data=1)}
        after = {"stream_counts": dict(counts, data=0)}
        with self.assertRaises(EditError) as raised:
            verify_streams(before, after)
        self.assertEqual(raised.exception.details["reason"], "stream_count_changed")
        with self.assertRaises(EditError) as raised:
            verify_streams({"stream_counts": counts}, after)
        self.assertEqual(raised.exception.details["reason"], "unmeasured_streams")

    def test_doctor_does_not_prove_cut_flags(self):
        from unittest.mock import patch
        from video_editing_skill.native_cut import inspect_engine
        with patch("subprocess.run") as execute:
            execute.return_value.returncode = 0
            execute.return_value.stdout = b'{"ready":true,"ffmpeg":"7.1","version":"5.5.2","tools":[]}'
            with self.assertRaises(EditError) as raised:
                inspect_engine("/engine", {})
            self.assertIn("/engine", raised.exception.message)
            self.assertIn("probe", raised.exception.message)

    def test_verification_failure_is_not_retried(self):
        from video_editing_skill.ffmpeg_skill import ToolRun, tool_error
        run = ToolRun("cut", ["ffmpeg-skill", "cut", "--cut-params", "{}"], 1,
                      {"error": {"kind": "verification", "message": "lost data"}}, "", 1)
        failure = tool_error(run, "cut")
        self.assertEqual(failure.code, "VALIDATION_ERROR")
        self.assertFalse(failure.retryable)

    @unittest.skipUnless(os.getenv("TEST_NATIVE_ENGINE"), "needs a native engine directory")
    def test_silent_cut_and_precision_refusal(self):
        import json
        import subprocess
        from helpers import cli, request
        from video_editing_skill.response import check_response

        ws = tmp_dir("native_cut_", self)
        source = os.path.join(ws, "in.mp4")
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=25:duration=3",
                        "-c:v", "libx264", "-an", source], check=True)
        params = {"keep": [{"start": 2, "end": 3}, {"start": {"frames": 0, "fps": "25/1"}, "end": 1}]}
        doc = request([{"id": "A", "path": source}], [{"id": "x", "type": "CUT", "input": "A", "params": params}],
                      [{"id": "o", "operation": "x", "path": "out.mp4"}])
        args = ["run", "-", "--json", "--workspace", ws, "--ffmpeg-skill-dir", os.environ["TEST_NATIVE_ENGINE"]]
        params["precision"] = "smart"
        rc, report, _ = cli(args, stdin=json.dumps(doc).encode())
        self.assertNotEqual(rc, 0)
        self.assertEqual(report["error"]["details"]["reason"], "unsupported_native_request")
        self.assertFalse(os.path.exists(os.path.join(ws, "out.mp4")))
        params["precision"] = "frame"
        rc, report, err = cli(args, stdin=json.dumps(doc).encode())
        self.assertEqual(rc, 0, (report, err))
        self.assertEqual(check_response(report, "run"), [])
        output = report["execution"]["outputs"][0]
        segments = output["timeline"]["tracks"][0]["segments"]
        self.assertEqual([s["source_range"]["start"]["rational"] for s in segments], ["2/1", "0/1"])
        probe = subprocess.check_output(["ffprobe", "-v", "error", "-count_frames", "-show_entries",
                                         "stream=codec_type,nb_read_frames", "-of", "json", output["path"]])
        self.assertEqual(json.loads(probe)["streams"], [{"codec_type": "video", "nb_read_frames": "50"}])
