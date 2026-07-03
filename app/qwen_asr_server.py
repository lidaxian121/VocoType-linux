#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Persistent Qwen3-ASR C backend using qwen_asr --stdio."""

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
    os.environ.get("VOCOTYPE_QWEN_ASR_BINARY", "~/projects/qwen-asr/qwen_asr")
).expanduser()
DEFAULT_MODEL_DIR = Path(
    os.environ.get("VOCOTYPE_QWEN_ASR_MODEL_DIR", "~/projects/qwen-asr/qwen3-asr-0.6b")
).expanduser()
DEFAULT_LOG = Path(os.environ.get("VOCOTYPE_QWEN_ASR_LOG", "/tmp/vocotype-qwen-asr-server.stderr"))
DEFAULT_QUANT = os.environ.get("VOCOTYPE_QWEN_ASR_QUANT", "int8")
DEFAULT_PROMPT = os.environ.get("VOCOTYPE_QWEN_ASR_PROMPT", "")
DEFAULT_LANGUAGE = os.environ.get("VOCOTYPE_QWEN_ASR_LANGUAGE", "")
DEFAULT_SEGMENT_SEC = os.environ.get("VOCOTYPE_QWEN_ASR_SEGMENT_SEC", "")


def _env_truthy(name: str, default: str = "1") -> bool:
    value = os.environ.get(name, default).strip().lower()
    return value not in ("", "0", "false", "no", "off")


class QwenAsrServer:
    """Small adapter exposing the same API shape as FunASRServer."""

    def __init__(self) -> None:
        self.binary = DEFAULT_BINARY
        self.model_dir = DEFAULT_MODEL_DIR
        self.log_path = DEFAULT_LOG
        self.quant = DEFAULT_QUANT
        self.prompt = DEFAULT_PROMPT
        self.language = DEFAULT_LANGUAGE
        self.segment_sec = DEFAULT_SEGMENT_SEC
        self.skip_silence = _env_truthy("VOCOTYPE_QWEN_ASR_SKIP_SILENCE", "1")
        self.process: subprocess.Popen[str] | None = None
        self.stderr_file = None
        self.initialized = False
        self.transcription_count = 0

    def initialize(self) -> dict[str, Any]:
        if self.initialized and self.process and self.process.poll() is None:
            return {"success": True, "message": "Qwen3-ASR 已初始化"}

        missing = [
            str(path)
            for path in (self.binary, self.model_dir)
            if not path.exists()
        ]
        if missing:
            return {
                "success": False,
                "error": "Qwen3-ASR 文件不存在: " + ", ".join(missing),
                "type": "init_error",
            }

        if self.quant not in ("none", "int8"):
            return {
                "success": False,
                "error": f"VOCOTYPE_QWEN_ASR_QUANT 只能是 none 或 int8，当前是: {self.quant}",
                "type": "init_error",
            }

        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            self.stderr_file = open(self.log_path, "w", encoding="utf-8")
            command = [
                str(self.binary),
                "-d",
                str(self.model_dir),
                "--stdio",
                "--silent",
                "--quant",
                self.quant,
            ]
            if self.skip_silence:
                command.append("--skip-silence")
            if self.segment_sec:
                command.extend(["-S", self.segment_sec])
            if self.prompt:
                command.extend(["--prompt", self.prompt])
            if self.language:
                command.extend(["--language", self.language])

            started = time.time()
            logger.info("启动 Qwen3-ASR 常驻进程: %s", " ".join(command))
            self.process = subprocess.Popen(
                command,
                cwd=str(self.binary.parent),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=self.stderr_file,
                text=True,
                bufsize=1,
            )

            timeout_s = float(os.environ.get("VOCOTYPE_QWEN_ASR_READY_TIMEOUT", "30"))
            while time.time() - started < timeout_s:
                if self.process.poll() is not None:
                    return {
                        "success": False,
                        "error": f"Qwen3-ASR 进程提前退出，日志: {self.log_path}",
                        "type": "init_error",
                    }
                try:
                    if "[ready] stdio mode" in self.log_path.read_text(encoding="utf-8", errors="ignore"):
                        self.initialized = True
                        elapsed = time.time() - started
                        logger.info("Qwen3-ASR 常驻进程初始化完成，耗时 %.2f 秒", elapsed)
                        return {
                            "success": True,
                            "message": f"Qwen3-ASR 初始化成功，耗时: {elapsed:.2f}秒",
                        }
                except OSError:
                    pass
                time.sleep(0.05)

            return {
                "success": False,
                "error": f"等待 Qwen3-ASR ready 超时，日志: {self.log_path}",
                "type": "timeout_error",
            }
        except Exception as exc:  # noqa: BLE001
            logger.error("Qwen3-ASR 初始化失败: %s", exc)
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
            return {"success": False, "error": "Qwen3-ASR 进程未运行", "type": "transcription_error"}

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
                    "error": f"Qwen3-ASR 无输出，进程状态: {self.process.poll()}",
                    "type": "transcription_error",
                }

            payload = json.loads(line)
            duration = self._get_audio_duration(audio_path)
            self.transcription_count += 1
            if not payload.get("success"):
                return {
                    "success": False,
                    "error": payload.get("error", "Qwen3-ASR 转写失败"),
                    "type": "transcription_error",
                    "duration": duration,
                }

            text = str(payload.get("text", ""))
            elapsed = time.time() - started
            logger.info("Qwen3-ASR 转写完成，耗时 %.3f 秒，文本: %s", elapsed, text[:100])
            return {
                "success": True,
                "text": text,
                "raw_text": text,
                "confidence": 0.0,
                "duration": duration,
                "language": self.language or "auto",
                "model_type": "qwen_asr",
                "models": {
                    "asr": str(self.model_dir),
                    "binary": str(self.binary),
                    "quant": self.quant,
                    "skip_silence": self.skip_silence,
                },
                "latency_ms": payload.get("elapsed_ms"),
            }
        except Exception as exc:  # noqa: BLE001
            logger.error("Qwen3-ASR 转写失败: %s", exc)
            logger.debug(traceback.format_exc())
            return {"success": False, "error": str(exc), "type": "transcription_error"}

    def cleanup(self) -> None:
        logger.info("清理 Qwen3-ASR 常驻进程")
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
