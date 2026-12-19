import importlib.util
import os
import struct
import tempfile
import time
import unittest
import wave
from pathlib import Path
from unittest import mock

import requests

MODULE_PATH = Path(__file__).resolve().parents[1] / "app" / "deepseek_asr_server.py"
SPEC = importlib.util.spec_from_file_location("deepseek_asr_server", MODULE_PATH)
deepseek_module = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(deepseek_module)

DeepSeekAsrServer = deepseek_module.DeepSeekAsrServer
load_deepseek_api_key = deepseek_module.load_deepseek_api_key


def _write_test_wav(path: Path, duration_sec: float = 0.5, sample_rate: int = 16000) -> None:
    num_frames = int(duration_sec * sample_rate)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(struct.pack("<h", 0) * num_frames)


class FakeResponse:
    def __init__(self, status_code=200, json_data=None, text="", reason="OK"):
        self.status_code = status_code
        self._json_data = json_data
        self.text = text
        self.reason = reason

    def json(self):
        if isinstance(self._json_data, Exception):
            raise self._json_data
        return self._json_data


class FakeSession:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = []
        self.closed = False

    def post(self, url, headers=None, files=None, timeout=None):
        self.calls.append({"url": url, "headers": headers, "timeout": timeout})
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def close(self):
        self.closed = True


class FakeFallbackServer:
    def __init__(self, text="本地回退识别结果"):
        self.text = text
        self.init_calls = 0
        self.transcribe_calls = []
        self.cleaned = False

    def initialize(self):
        self.init_calls += 1
        return {"success": True}

    def transcribe_audio(self, audio_path, options=None):
        self.transcribe_calls.append(audio_path)
        return {
            "success": True,
            "text": self.text,
            "raw_text": self.text,
            "model_type": "onnx",
        }

    def cleanup(self):
        self.cleaned = True


class DeepSeekAsrServerTests(unittest.TestCase):
    def test_load_api_key_from_env_file_when_env_unset(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            env_file = Path(tmpdir) / "deepseek.env"
            env_file.write_text("# comment\nexport DEEPSEEK_API_KEY='sk-file-key'\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {}, clear=True):
                self.assertEqual(load_deepseek_api_key(env_file), "sk-file-key")

    def test_online_transcription_success_does_not_initialize_fallback(self):
        session = FakeSession(
            [
                FakeResponse(
                    status_code=200,
                    json_data={"request_id": "req-1", "text": "Tailscale 和 OpenVPN", "duration_ms": 500},
                )
            ]
        )
        fallback = FakeFallbackServer()
        server = DeepSeekAsrServer(
            api_key="sk-test",
            session=session,
            fallback_enabled=True,
            fallback_preload=False,
            fallback_factory=lambda: fallback,
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            wav_path = Path(tmpdir) / "sample.wav"
            _write_test_wav(wav_path)
            init_res = server.initialize()
            result = server.transcribe_audio(str(wav_path))

        self.assertTrue(init_res["success"])
        self.assertTrue(result["success"])
        self.assertEqual(result["text"], "Tailscale 和 OpenVPN")
        self.assertEqual(result["model_type"], "deepseek_asr")
        self.assertFalse(result["fallback_used"])
        self.assertEqual(fallback.init_calls, 0)
        self.assertEqual(len(session.calls), 1)
        self.assertEqual(session.calls[0]["headers"]["Authorization"], "Bearer sk-test")

    def test_timeout_falls_back_to_local_onnx(self):
        session = FakeSession([requests.exceptions.ConnectTimeout("connect timed out")])
        fallback = FakeFallbackServer(text="离线本地转写")
        server = DeepSeekAsrServer(
            api_key="sk-test",
            session=session,
            fallback_enabled=True,
            fallback_preload=False,
            fallback_factory=lambda: fallback,
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            wav_path = Path(tmpdir) / "sample.wav"
            _write_test_wav(wav_path)
            result = server.transcribe_audio(str(wav_path))

        self.assertTrue(result["success"])
        self.assertEqual(result["text"], "离线本地转写")
        self.assertTrue(result["fallback_used"])
        self.assertIn("请求超时", result["fallback_reason"])
        self.assertEqual(fallback.init_calls, 1)
        self.assertEqual(len(fallback.transcribe_calls), 1)

    def test_network_error_falls_back_to_local_onnx(self):
        session = FakeSession([requests.exceptions.ConnectionError("DNS resolution failed")])
        fallback = FakeFallbackServer(text="断网回退成功")
        server = DeepSeekAsrServer(
            api_key="sk-test",
            session=session,
            fallback_enabled=True,
            fallback_preload=False,
            fallback_factory=lambda: fallback,
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            wav_path = Path(tmpdir) / "sample.wav"
            _write_test_wav(wav_path)
            result = server.transcribe_audio(str(wav_path))

        self.assertTrue(result["success"])
        self.assertEqual(result["text"], "断网回退成功")
        self.assertTrue(result["fallback_used"])
        self.assertIn("网络请求错误", result["fallback_reason"])

    def test_http_500_falls_back_to_local_onnx(self):
        session = FakeSession([FakeResponse(status_code=500, text="Internal Server Error", reason="Server Error")])
        fallback = FakeFallbackServer(text="500回退成功")
        server = DeepSeekAsrServer(
            api_key="sk-test",
            session=session,
            fallback_enabled=True,
            fallback_factory=lambda: fallback,
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            wav_path = Path(tmpdir) / "sample.wav"
            _write_test_wav(wav_path)
            result = server.transcribe_audio(str(wav_path))

        self.assertTrue(result["success"])
        self.assertEqual(result["text"], "500回退成功")
        self.assertTrue(result["fallback_used"])
        self.assertIn("HTTP 500", result["fallback_reason"])

    def test_fallback_disabled_returns_error_on_timeout(self):
        session = FakeSession([requests.exceptions.ReadTimeout("read timed out")])
        fallback = FakeFallbackServer()
        server = DeepSeekAsrServer(
            api_key="sk-test",
            session=session,
            fallback_enabled=False,
            fallback_factory=lambda: fallback,
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            wav_path = Path(tmpdir) / "sample.wav"
            _write_test_wav(wav_path)
            result = server.transcribe_audio(str(wav_path))

        self.assertFalse(result["success"])
        self.assertEqual(fallback.init_calls, 0)

    def test_cleanup_cleans_fallback(self):
        session = FakeSession([requests.exceptions.ConnectionError("offline")])
        fallback = FakeFallbackServer()
        server = DeepSeekAsrServer(
            api_key="sk-test",
            session=session,
            fallback_enabled=True,
            fallback_factory=lambda: fallback,
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            wav_path = Path(tmpdir) / "sample.wav"
            _write_test_wav(wav_path)
            server.transcribe_audio(str(wav_path))

        server.cleanup()
        self.assertTrue(fallback.cleaned)

    def test_idle_auto_unload_frees_fallback_after_recovery_and_can_reload(self):
        created = []

        def make_fallback():
            inst = FakeFallbackServer(text=f"回退#{len(created) + 1}")
            created.append(inst)
            return inst

        session = FakeSession(
            [
                requests.exceptions.ConnectionError("offline 1"),
                FakeResponse(status_code=200, json_data={"request_id": "req-ok", "text": "网络已恢复"}),
                requests.exceptions.ConnectionError("offline 2"),
            ]
        )
        server = DeepSeekAsrServer(
            api_key="sk-test",
            session=session,
            fallback_enabled=True,
            fallback_preload=False,
            fallback_idle_unload_sec=0.15,
            fallback_factory=make_fallback,
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            wav_path = Path(tmpdir) / "sample.wav"
            _write_test_wav(wav_path)

            # 1. Offline -> loads fallback #1
            r1 = server.transcribe_audio(str(wav_path))
            self.assertTrue(r1["fallback_used"])
            self.assertEqual(r1["text"], "回退#1")
            self.assertEqual(len(created), 1)
            self.assertFalse(created[0].cleaned)

            # 2. Network recovers -> DeepSeek handles request; fallback timer continues counting down
            r2 = server.transcribe_audio(str(wav_path))
            self.assertFalse(r2["fallback_used"])
            self.assertEqual(r2["text"], "网络已恢复")

            # Wait past idle unload window
            deadline = time.monotonic() + 2.0
            while not created[0].cleaned and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(created[0].cleaned)
            self.assertIsNone(server._fallback_server)

            # 3. Offline again -> lazily reloads fallback #2 cleanly
            r3 = server.transcribe_audio(str(wav_path))
            self.assertTrue(r3["fallback_used"])
            self.assertEqual(r3["text"], "回退#2")
            self.assertEqual(len(created), 2)

        server.cleanup()
        self.assertTrue(created[1].cleaned)

    def test_idle_auto_unload_disabled_when_zero(self):
        fallback = FakeFallbackServer(text="常驻回退")
        session = FakeSession([requests.exceptions.ConnectionError("offline")])
        server = DeepSeekAsrServer(
            api_key="sk-test",
            session=session,
            fallback_enabled=True,
            fallback_preload=False,
            fallback_idle_unload_sec=0.0,
            fallback_factory=lambda: fallback,
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            wav_path = Path(tmpdir) / "sample.wav"
            _write_test_wav(wav_path)
            server.transcribe_audio(str(wav_path))
            time.sleep(0.1)
            self.assertFalse(fallback.cleaned)
            self.assertIsNotNone(server._fallback_server)

        server.cleanup()
        self.assertTrue(fallback.cleaned)


if __name__ == "__main__":
    unittest.main()
