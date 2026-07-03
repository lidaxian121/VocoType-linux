import tempfile
import unittest
import importlib.util
from pathlib import Path


MODULE_PATH = Path(__file__).resolve().parents[1] / "app" / "compare_asr_server.py"
SPEC = importlib.util.spec_from_file_location("compare_asr_server", MODULE_PATH)
compare_module = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(compare_module)

CompareAsrServer = compare_module.CompareAsrServer
format_compare_text = compare_module.format_compare_text


class FakeAsrServer:
    def __init__(self, result):
        self.result = result
        self.initialized = False
        self.cleaned = False

    def initialize(self):
        self.initialized = True
        return {"success": True}

    def transcribe_audio(self, audio_path):
        return dict(self.result)

    def cleanup(self):
        self.cleaned = True


class CompareAsrServerTests(unittest.TestCase):
    def test_format_compare_text_keeps_order_and_marks_errors(self):
        text = format_compare_text(
            [
                ("current", {"success": True, "text": "hello"}),
                ("nano", {"success": True, "text": "你好"}),
                ("qwen", {"success": False, "error": "transcription failed"}),
            ]
        )

        self.assertEqual(text, "current: hello\nnano: 你好\nqwen: [ERROR] transcription failed")

    def test_transcribe_audio_combines_three_backend_results(self):
        current = FakeAsrServer({"success": True, "text": "current result", "duration": 1.5})
        nano = FakeAsrServer({"success": True, "text": "nano result", "latency_ms": 123.0})
        qwen = FakeAsrServer({"success": False, "error": "qwen failed"})
        server = CompareAsrServer(
            backends=[
                ("current", current),
                ("nano", nano),
                ("qwen", qwen),
            ],
            parallel=False,
        )

        init_result = server.initialize()
        with tempfile.NamedTemporaryFile(suffix=".wav") as audio_file:
            result = server.transcribe_audio(audio_file.name)

        self.assertTrue(init_result["success"])
        self.assertTrue(result["success"])
        self.assertEqual(result["model_type"], "compare")
        self.assertEqual(
            result["text"],
            "current: current result\nnano: nano result\nqwen: [ERROR] qwen failed",
        )
        self.assertEqual(result["raw_results"]["nano"]["latency_ms"], 123.0)

    def test_cleanup_cleans_child_backends(self):
        current = FakeAsrServer({"success": True, "text": "current result"})
        nano = FakeAsrServer({"success": True, "text": "nano result"})
        qwen = FakeAsrServer({"success": True, "text": "qwen result"})
        server = CompareAsrServer(
            backends=[
                ("current", current),
                ("nano", nano),
                ("qwen", qwen),
            ],
            parallel=False,
        )

        server.cleanup()

        self.assertTrue(current.cleaned)
        self.assertTrue(nano.cleaned)
        self.assertTrue(qwen.cleaned)


if __name__ == "__main__":
    unittest.main()
