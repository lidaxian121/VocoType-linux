#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Compare ASR backend that returns current, Nano, and Qwen results together."""

from __future__ import annotations

import logging
import os
import time
import traceback
import wave
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Iterable


logger = logging.getLogger(__name__)

BackendEntry = tuple[str, Any]


def format_compare_text(results: Iterable[tuple[str, dict[str, Any]]]) -> str:
    """Format backend results as prefixed lines suitable for direct insertion."""
    lines: list[str] = []
    for label, result in results:
        if result.get("success"):
            text = str(result.get("text", result.get("raw_text", "")))
        else:
            error = str(result.get("error", "transcription failed"))
            text = f"[ERROR] {error}"
        lines.append(f"{label}: {text}")
    return "\n".join(lines)


class CompareAsrServer:
    """Run multiple ASR backends on the same audio and combine their text output."""

    def __init__(
        self,
        backends: list[BackendEntry] | None = None,
        parallel: bool | None = None,
    ) -> None:
        self.backends = backends if backends is not None else self._default_backends()
        self.parallel = parallel if parallel is not None else _env_truthy("VOCOTYPE_COMPARE_ASR_PARALLEL", "1")
        self.initialized = False
        self.init_results: dict[str, dict[str, Any]] = {}
        self.transcription_count = 0

    def initialize(self) -> dict[str, Any]:
        if self.initialized:
            return {"success": True, "message": "Compare ASR 已初始化"}

        ok_labels: list[str] = []
        errors: dict[str, str] = {}
        for label, backend in self.backends:
            try:
                result = backend.initialize()
            except Exception as exc:  # noqa: BLE001
                logger.error("Compare ASR 初始化 %s 失败: %s", label, exc)
                logger.debug(traceback.format_exc())
                result = {"success": False, "error": str(exc), "type": "init_error"}

            self.init_results[label] = result
            if result.get("success"):
                ok_labels.append(label)
            else:
                errors[label] = str(result.get("error", "initialization failed"))

        self.initialized = True
        if ok_labels:
            return {
                "success": True,
                "message": "Compare ASR 初始化完成: " + ", ".join(ok_labels),
                "errors": errors,
            }

        return {
            "success": False,
            "error": "Compare ASR 所有后端初始化失败",
            "errors": errors,
            "type": "init_error",
        }

    def transcribe_audio(self, audio_path: str, options: dict[str, Any] | None = None) -> dict[str, Any]:
        if not self.initialized:
            init_result = self.initialize()
            if not init_result.get("success"):
                return init_result

        if not os.path.exists(audio_path):
            return {"success": False, "error": f"音频文件不存在: {audio_path}"}

        started = time.time()
        ordered_results = self._transcribe_backends(audio_path)
        text = format_compare_text(ordered_results)
        raw_results = {label: result for label, result in ordered_results}
        self.transcription_count += 1

        duration = 0.0
        for _, result in ordered_results:
            duration = float(result.get("duration") or 0.0)
            if duration > 0:
                break
        if duration <= 0:
            duration = self._get_audio_duration(audio_path)

        elapsed_ms = (time.time() - started) * 1000.0
        logger.info("Compare ASR 转写完成，耗时 %.3f 秒", elapsed_ms / 1000.0)
        return {
            "success": True,
            "text": text,
            "raw_text": text,
            "confidence": 0.0,
            "duration": duration,
            "language": "compare",
            "model_type": "compare",
            "models": {
                label: {
                    "model_type": result.get("model_type"),
                    "models": result.get("models"),
                }
                for label, result in ordered_results
            },
            "latency_ms": elapsed_ms,
            "raw_results": raw_results,
        }

    def cleanup(self) -> None:
        logger.info("清理 Compare ASR 子后端")
        for label, backend in self.backends:
            try:
                backend.cleanup()
            except Exception as exc:  # noqa: BLE001
                logger.warning("清理 Compare ASR 后端 %s 失败: %s", label, exc)
        self.initialized = False

    def _transcribe_backends(self, audio_path: str) -> list[tuple[str, dict[str, Any]]]:
        labels = [label for label, _ in self.backends]
        if not self.parallel:
            return [
                (label, self._transcribe_one(label, backend, audio_path))
                for label, backend in self.backends
            ]

        results: dict[str, dict[str, Any]] = {}
        with ThreadPoolExecutor(max_workers=len(self.backends)) as executor:
            futures = {
                executor.submit(self._transcribe_one, label, backend, audio_path): label
                for label, backend in self.backends
            }
            for future in as_completed(futures):
                label = futures[future]
                try:
                    results[label] = future.result()
                except Exception as exc:  # noqa: BLE001
                    logger.error("Compare ASR 转写 %s 失败: %s", label, exc)
                    logger.debug(traceback.format_exc())
                    results[label] = {
                        "success": False,
                        "error": str(exc),
                        "type": "transcription_error",
                    }

        return [(label, results[label]) for label in labels]

    def _transcribe_one(self, label: str, backend: Any, audio_path: str) -> dict[str, Any]:
        init_result = self.init_results.get(label, {"success": True})
        if not init_result.get("success"):
            return init_result
        return backend.transcribe_audio(audio_path)

    def _get_audio_duration(self, audio_path: str) -> float:
        try:
            with wave.open(audio_path, "rb") as wf:
                return wf.getnframes() / float(wf.getframerate())
        except Exception:
            return 0.0

    def _default_backends(self) -> list[BackendEntry]:
        from app.funasr_server import FunASRServer
        from app.nano_gguf_server import NanoGgufServer
        from app.qwen_asr_server import QwenAsrServer

        return [
            ("current", FunASRServer()),
            ("nano", NanoGgufServer()),
            ("qwen", QwenAsrServer()),
        ]


def _env_truthy(name: str, default: str = "1") -> bool:
    value = os.environ.get(name, default).strip().lower()
    return value not in ("", "0", "false", "no", "off")
