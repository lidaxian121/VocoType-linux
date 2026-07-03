#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Persistent Fun-ASR-Nano GGUF backend using llama-funasr-cli --stdio."""

from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import time
import traceback
import wave
from pathlib import Path
from typing import Any


logger = logging.getLogger(__name__)

DEFAULT_BINARY = Path(
    os.environ.get(
        "VOCOTYPE_NANO_GGUF_BINARY",
        "~/projects/FunASR/runtime/llama.cpp/build/bin/llama-funasr-cli",
    )
).expanduser()
DEFAULT_ENCODER = Path(
    os.environ.get(
        "VOCOTYPE_NANO_GGUF_ENCODER",
        "~/projects/funasr-llamacpp/gguf-nano/funasr-encoder-f16.gguf",
    )
).expanduser()
DEFAULT_MODEL = Path(
    os.environ.get(
        "VOCOTYPE_NANO_GGUF_MODEL",
        "~/projects/funasr-llamacpp/gguf-nano/qwen3-0.6b-q4km.gguf",
    )
).expanduser()
DEFAULT_VAD = Path(
    os.environ.get(
        "VOCOTYPE_NANO_GGUF_VAD",
        "~/projects/funasr-llamacpp/gguf-nano/fsmn-vad.gguf",
    )
).expanduser()
DEFAULT_LOG = Path(
    os.environ.get("VOCOTYPE_NANO_GGUF_LOG", "/tmp/vocotype-nano-gguf-server.stderr")
)
DEFAULT_PROMPT = os.environ.get("VOCOTYPE_NANO_GGUF_PROMPT", "")


class NanoGgufServer:
    """Small adapter exposing the same API shape as FunASRServer."""

    def __init__(self) -> None:
        self.binary = DEFAULT_BINARY
        self.encoder = DEFAULT_ENCODER
        self.model = DEFAULT_MODEL
        self.vad = DEFAULT_VAD
        self.log_path = DEFAULT_LOG
        self.prompt = DEFAULT_PROMPT
        self.process: subprocess.Popen[str] | None = None
        self.stderr_file = None
        self.initialized = False
        self.transcription_count = 0

    def initialize(self) -> dict[str, Any]:
        if self.initialized and self.process and self.process.poll() is None:
            return {"success": True, "message": "Nano GGUF 已初始化"}

        missing = [
            str(path)
            for path in (self.binary, self.encoder, self.model, self.vad)
            if not path.exists()
        ]
        if missing:
            return {
                "success": False,
                "error": "Nano GGUF 文件不存在: " + ", ".join(missing),
                "type": "init_error",
            }

        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            self.stderr_file = open(self.log_path, "w", encoding="utf-8")
            command = [
                str(self.binary),
                "--enc",
                str(self.encoder),
                "-m",
                str(self.model),
                "--vad",
                str(self.vad),
                "--stdio",
            ]
            if self.prompt:
                command.extend(["--prompt", self.prompt])
            started = time.time()
            logger.info("启动 Nano GGUF 常驻进程: %s", " ".join(command))
            self.process = subprocess.Popen(
                command,
                cwd=str(self.binary.parent),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=self.stderr_file,
                text=True,
                bufsize=1,
            )

            timeout_s = float(os.environ.get("VOCOTYPE_NANO_GGUF_READY_TIMEOUT", "30"))
            while time.time() - started < timeout_s:
                if self.process.poll() is not None:
                    return {
                        "success": False,
                        "error": f"Nano GGUF 进程提前退出，日志: {self.log_path}",
                        "type": "init_error",
                    }
                try:
                    if "[ready] stdio mode" in self.log_path.read_text(encoding="utf-8", errors="ignore"):
                        self.initialized = True
                        elapsed = time.time() - started
                        logger.info("Nano GGUF 常驻进程初始化完成，耗时 %.2f 秒", elapsed)
                        return {
                            "success": True,
                            "message": f"Nano GGUF 初始化成功，耗时: {elapsed:.2f}秒",
                        }
                except OSError:
                    pass
                time.sleep(0.05)

            return {
                "success": False,
                "error": f"等待 Nano GGUF ready 超时，日志: {self.log_path}",
                "type": "timeout_error",
            }
        except Exception as exc:  # noqa: BLE001
            logger.error("Nano GGUF 初始化失败: %s", exc)
            logger.debug(traceback.format_exc())
            return {"success": False, "error": str(exc), "type": "init_error"}

    def transcribe_audio(self, audio_path: str, options: dict[str, Any] | None = None) -> dict[str, Any]:
        if not self.initialized:
            init_result = self.initialize()
            if not init_result.get("success"):
                return init_result

        if not os.path.exists(audio_path):
            return {"success": False, "error": f"音频文件不存在: {audio_path}"}

        if not self.process or self.process.poll() is not None:
            self.initialized = False
            return {"success": False, "error": "Nano GGUF 进程未运行", "type": "transcription_error"}

        assert self.process.stdin is not None
        assert self.process.stdout is not None

        started = time.time()
        try:
            self.process.stdin.write(audio_path + "\n")
            self.process.stdin.flush()
            line = self.process.stdout.readline()
            if not line:
                self.initialized = False
                return {
                    "success": False,
                    "error": f"Nano GGUF 无输出，进程状态: {self.process.poll()}",
                    "type": "transcription_error",
                }

            payload = json.loads(line)
            duration = self._get_audio_duration(audio_path)
            self.transcription_count += 1
            if not payload.get("success"):
                return {
                    "success": False,
                    "error": payload.get("error", "Nano GGUF 转写失败"),
                    "type": "transcription_error",
                    "duration": duration,
                }

            text = str(payload.get("text", ""))
            elapsed = time.time() - started
            logger.info("Nano GGUF 转写完成，耗时 %.3f 秒，文本: %s", elapsed, text[:100])
            return {
                "success": True,
                "text": text,
                "raw_text": text,
                "confidence": 0.0,
                "duration": duration,
                "language": "zh-CN",
                "model_type": "nano_gguf",
                "models": {
                    "asr": str(self.model),
                    "encoder": str(self.encoder),
                    "vad": str(self.vad),
                },
                "latency_ms": payload.get("elapsed_ms"),
            }
        except Exception as exc:  # noqa: BLE001
            logger.error("Nano GGUF 转写失败: %s", exc)
            logger.debug(traceback.format_exc())
            return {"success": False, "error": str(exc), "type": "transcription_error"}

    def cleanup(self) -> None:
        logger.info("清理 Nano GGUF 常驻进程")
        proc = self.process
        self.process = None
        self.initialized = False
        if proc and proc.poll() is None:
            try:
                proc.send_signal(signal.SIGTERM)
                proc.wait(timeout=3)
            except Exception:
                proc.kill()
        if self.stderr_file:
            try:
                self.stderr_file.close()
            except OSError:
                pass
            self.stderr_file = None

    def _get_audio_duration(self, audio_path: str) -> float:
        try:
            with wave.open(audio_path, "rb") as wf:
                return wf.getnframes() / float(wf.getframerate())
        except Exception:
            return 0.0
