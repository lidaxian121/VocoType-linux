#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""DeepSeek online ASR backend with automatic fallback to local FunASR ONNX."""

from __future__ import annotations

import ctypes
import gc
import logging
import os
import threading
import time
import traceback
import wave
from pathlib import Path
from typing import Any, Callable

import requests

logger = logging.getLogger(__name__)

DEFAULT_ASR_URL = "https://api.deepseek.com/v1/tools/asr"
DEFAULT_ENV_FILE = "~/.config/vocotype/deepseek.env"
DEFAULT_CONNECT_TIMEOUT = 3.0
DEFAULT_READ_TIMEOUT = 12.0
DEFAULT_FALLBACK_IDLE_UNLOAD_SEC = 300.0  # 5 minutes without fallback use
MAX_FILE_BYTES = 8 * 1024 * 1024  # DeepSeek ASR limit: 8 MiB
MAX_DURATION_SEC = 120.0  # DeepSeek ASR limit: 120s


def _env_truthy(name: str, default: str = "1") -> bool:
    value = os.environ.get(name, default).strip().lower()
    return value not in ("", "0", "false", "no", "off")


def _env_float(name: str, default: float, *, allow_zero: bool = False) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
        if allow_zero:
            return value if value >= 0 else default
        return value if value > 0 else default
    except ValueError:
        logger.warning("无效的浮点环境变量 %s=%r，使用默认值 %s", name, raw, default)
        return default


def _trim_process_memory() -> None:
    """Trigger GC and ask glibc to return freed heap arenas back to the OS."""
    gc.collect()
    try:
        libc = ctypes.CDLL("libc.so.6")
        libc.malloc_trim(0)
    except Exception:
        pass


def _parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    try:
        content = path.read_text(encoding="utf-8")
    except OSError as exc:
        logger.warning("读取 DeepSeek 配置文件失败 (%s): %s", path, exc)
        return values

    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if key:
            values[key] = val
    return values


def load_deepseek_api_key(env_file: Path | str | None = None) -> str:
    """Resolve DeepSeek API key from environment variables or private env file."""
    for env_name in ("DEEPSEEK_API_KEY", "VOCOTYPE_DEEPSEEK_API_KEY"):
        val = os.environ.get(env_name, "").strip()
        if val:
            return val

    target = Path(
        os.path.expanduser(
            str(env_file if env_file is not None else os.environ.get("VOCOTYPE_DEEPSEEK_ENV_FILE", DEFAULT_ENV_FILE))
        )
    )
    parsed = _parse_env_file(target)
    for env_name in ("DEEPSEEK_API_KEY", "VOCOTYPE_DEEPSEEK_API_KEY"):
        val = parsed.get(env_name, "").strip()
        if val:
            return val
    return ""


def _is_stale_keepalive_error(exc: Exception) -> bool:
    """Detect dropped idle keep-alive sockets worth a single immediate retry."""
    text = repr(exc)
    return any(
        marker in text
        for marker in (
            "RemoteDisconnected",
            "ConnectionResetError",
            "BrokenPipeError",
            "Connection aborted",
        )
    )


def _default_fallback_factory() -> Any:
    from app.funasr_server import FunASRServer

    return FunASRServer()


class DeepSeekAsrServer:
    """Online DeepSeek ASR adapter with transparent local FunASR ONNX fallback."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        api_url: str | None = None,
        env_file: Path | str | None = None,
        connect_timeout: float | None = None,
        read_timeout: float | None = None,
        fallback_enabled: bool | None = None,
        fallback_preload: bool | None = None,
        fallback_idle_unload_sec: float | None = None,
        fallback_factory: Callable[[], Any] | None = None,
        session: requests.Session | None = None,
    ) -> None:
        self.env_file = Path(
            os.path.expanduser(
                str(env_file if env_file is not None else os.environ.get("VOCOTYPE_DEEPSEEK_ENV_FILE", DEFAULT_ENV_FILE))
            )
        )
        self._explicit_api_key = api_key
        self.api_key = api_key if api_key is not None else load_deepseek_api_key(self.env_file)
        self.api_url = (api_url or os.environ.get("VOCOTYPE_DEEPSEEK_ASR_URL") or DEFAULT_ASR_URL).strip()
        self.connect_timeout = (
            connect_timeout
            if connect_timeout is not None
            else _env_float("VOCOTYPE_DEEPSEEK_CONNECT_TIMEOUT", DEFAULT_CONNECT_TIMEOUT)
        )
        self.read_timeout = (
            read_timeout
            if read_timeout is not None
            else _env_float("VOCOTYPE_DEEPSEEK_READ_TIMEOUT", DEFAULT_READ_TIMEOUT)
        )
        self.fallback_enabled = (
            fallback_enabled
            if fallback_enabled is not None
            else _env_truthy("VOCOTYPE_DEEPSEEK_FALLBACK", "1")
        )
        self.fallback_preload = (
            fallback_preload
            if fallback_preload is not None
            else _env_truthy("VOCOTYPE_DEEPSEEK_FALLBACK_PRELOAD", "0")
        )
        self.fallback_idle_unload_sec = (
            fallback_idle_unload_sec
            if fallback_idle_unload_sec is not None
            else _env_float(
                "VOCOTYPE_DEEPSEEK_FALLBACK_IDLE_UNLOAD_SEC",
                DEFAULT_FALLBACK_IDLE_UNLOAD_SEC,
                allow_zero=True,
            )
        )
        self._fallback_factory = fallback_factory or _default_fallback_factory
        self._fallback_lock = threading.Lock()
        self._fallback_server: Any = None
        self._fallback_initialized = False
        self._last_fallback_used_at: float | None = None
        self._unload_timer: threading.Timer | None = None

        self._injected_session = session is not None
        self._session: requests.Session | None = session
        self.initialized = False
        self.transcription_count = 0

    def _get_session(self) -> requests.Session:
        if self._session is None:
            self._session = requests.Session()
        return self._session

    def _reset_session(self) -> None:
        if self._injected_session:
            return
        if self._session is not None:
            try:
                self._session.close()
            except Exception:
                pass
            self._session = None

    def _cancel_unload_timer_locked(self) -> None:
        if self._unload_timer is not None:
            self._unload_timer.cancel()
            self._unload_timer = None

    def _schedule_fallback_unload_locked(self, delay: float | None = None) -> None:
        self._cancel_unload_timer_locked()
        if self.fallback_preload or self.fallback_idle_unload_sec <= 0:
            return
        if self._fallback_server is None:
            return
        wait_sec = self.fallback_idle_unload_sec if delay is None else max(0.01, delay)
        timer = threading.Timer(wait_sec, self._unload_fallback_if_idle)
        timer.daemon = True
        timer.name = "DeepSeekFallbackIdleUnload"
        self._unload_timer = timer
        timer.start()

    def _unload_fallback_locked(self, reason: str) -> bool:
        self._cancel_unload_timer_locked()
        if self._fallback_server is None:
            self._fallback_initialized = False
            self._last_fallback_used_at = None
            return False

        logger.info("卸载本地 FunASR ONNX 回退模型（%s）", reason)
        server = self._fallback_server
        self._fallback_server = None
        self._fallback_initialized = False
        self._last_fallback_used_at = None
        try:
            server.cleanup()
        except Exception as exc:  # noqa: BLE001
            logger.warning("清理本地回退模型失败: %s", exc)
        del server
        _trim_process_memory()
        return True

    def _unload_fallback_if_idle(self) -> None:
        with self._fallback_lock:
            if self._fallback_server is None or self.fallback_preload or self.fallback_idle_unload_sec <= 0:
                self._unload_timer = None
                return
            if self._last_fallback_used_at is None:
                self._unload_fallback_locked("未记录最近回退时间")
                return
            idle_for = time.monotonic() - self._last_fallback_used_at
            remaining = self.fallback_idle_unload_sec - idle_for
            if remaining > 0.05:
                self._schedule_fallback_unload_locked(delay=remaining)
                return
            self._unload_fallback_locked(f"空闲 {idle_for:.0f} 秒未再使用本地回退")

    def _ensure_fallback_ready_locked(self) -> dict[str, Any]:
        if self._fallback_server is None:
            logger.info("按需加载本地 FunASR ONNX 回退模型...")
            self._fallback_server = self._fallback_factory()
        if not self._fallback_initialized:
            init_result = self._fallback_server.initialize()
            if not init_result.get("success"):
                return init_result
            self._fallback_initialized = True
        return {"success": True}

    def initialize(self) -> dict[str, Any]:
        if self.initialized:
            return {"success": True, "message": "DeepSeek ASR 已初始化"}

        if self._explicit_api_key is None:
            self.api_key = load_deepseek_api_key(self.env_file)

        if not self.api_key:
            msg = f"未找到 DEEPSEEK_API_KEY（环境变量或 {self.env_file}）"
            if not self.fallback_enabled:
                logger.error("DeepSeek ASR 初始化失败: %s", msg)
                return {"success": False, "error": msg, "type": "init_error"}
            logger.warning("%s；已启用本地 FunASR ONNX 回退", msg)
            with self._fallback_lock:
                fallback_init = self._ensure_fallback_ready_locked()
            if not fallback_init.get("success"):
                return fallback_init
            self.initialized = True
            return {"success": True, "message": "DeepSeek Key 缺失，已就绪本地 ONNX 回退"}

        self._get_session()

        if self.fallback_enabled and self.fallback_preload:
            with self._fallback_lock:
                fallback_init = self._ensure_fallback_ready_locked()
            if not fallback_init.get("success"):
                logger.warning("预加载本地回退模型失败，将在需要时重试: %s", fallback_init.get("error"))

        self.initialized = True
        logger.info(
            "DeepSeek ASR 初始化成功 (endpoint=%s, timeout=(%.1fs, %.1fs), fallback=%s, preload=%s, idle_unload=%.0fs)",
            self.api_url,
            self.connect_timeout,
            self.read_timeout,
            self.fallback_enabled,
            self.fallback_preload,
            self.fallback_idle_unload_sec,
        )
        return {"success": True, "message": "DeepSeek ASR 初始化成功"}

    def _post_once(self, audio_path: str) -> requests.Response:
        session = self._get_session()
        filename = Path(audio_path).name or "speech.wav"
        headers = {"Authorization": f"Bearer {self.api_key}"}
        with open(audio_path, "rb") as audio_file:
            return session.post(
                self.api_url,
                headers=headers,
                files={"file": (filename, audio_file, "audio/wav")},
                timeout=(self.connect_timeout, self.read_timeout),
            )

    def _call_deepseek_asr(self, audio_path: str) -> tuple[str, str, int | None]:
        started = time.time()
        try:
            response = self._post_once(audio_path)
        except (requests.exceptions.ConnectionError, requests.exceptions.ChunkedEncodingError) as exc:
            if not self._injected_session and (time.time() - started) < 1.0 and _is_stale_keepalive_error(exc):
                logger.debug("检测到空闲 keep-alive 连接断开，重建连接重试一次: %s", exc)
                self._reset_session()
                response = self._post_once(audio_path)
            else:
                raise

        if response.status_code != 200:
            body_preview = (response.text or "").strip().replace("\n", " ")[:200]
            raise RuntimeError(f"HTTP {response.status_code}: {body_preview or response.reason}")

        try:
            payload = response.json()
        except ValueError as exc:
            raise RuntimeError(f"响应不是有效 JSON: {exc}") from exc

        if not isinstance(payload, dict) or "text" not in payload:
            raise RuntimeError(f"响应缺少 text 字段: {str(payload)[:200]}")

        text = str(payload.get("text") or "")
        request_id = str(payload.get("request_id") or "")
        duration_ms = payload.get("duration_ms")
        return text, request_id, int(duration_ms) if isinstance(duration_ms, (int, float)) else None

    def _transcribe_with_fallback(
        self,
        audio_path: str,
        reason: str,
        options: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not self.fallback_enabled:
            logger.error("DeepSeek ASR 失败且未启用本地回退: %s", reason)
            return {
                "success": False,
                "error": f"DeepSeek ASR 失败: {reason}",
                "type": "transcription_error",
            }

        logger.warning("DeepSeek ASR 不可用（%s），自动回退到本地 FunASR ONNX 模型", reason)
        with self._fallback_lock:
            self._cancel_unload_timer_locked()
            fallback_init = self._ensure_fallback_ready_locked()
            if not fallback_init.get("success"):
                return {
                    "success": False,
                    "error": f"DeepSeek ASR 失败（{reason}），且本地回退初始化失败: {fallback_init.get('error')}",
                    "type": "transcription_error",
                }

            try:
                if options is not None:
                    result = self._fallback_server.transcribe_audio(audio_path, options)
                else:
                    result = self._fallback_server.transcribe_audio(audio_path)
            except Exception as exc:  # noqa: BLE001
                logger.error("本地 FunASR 回退转写异常: %s", exc)
                logger.debug(traceback.format_exc())
                return {
                    "success": False,
                    "error": f"DeepSeek ASR 失败（{reason}），本地回退异常: {exc}",
                    "type": "transcription_error",
                }
            finally:
                if self._fallback_server is not None:
                    self._last_fallback_used_at = time.monotonic()
                    self._schedule_fallback_unload_locked()

        self.transcription_count += 1
        annotated = dict(result)
        annotated["fallback_used"] = True
        annotated["fallback_reason"] = reason
        return annotated

    def transcribe_audio(
        self,
        audio_path: str,
        options: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not self.initialized:
            init_result = self.initialize()
            if not init_result.get("success"):
                return init_result

        if not os.path.exists(audio_path):
            return {"success": False, "error": f"音频文件不存在: {audio_path}"}

        duration = self._get_audio_duration(audio_path)
        try:
            file_size = os.path.getsize(audio_path)
        except OSError as exc:
            return {"success": False, "error": f"无法读取音频文件大小: {exc}"}

        if not self.api_key:
            return self._transcribe_with_fallback(audio_path, "未配置 DEEPSEEK_API_KEY", options)

        if file_size > MAX_FILE_BYTES:
            return self._transcribe_with_fallback(
                audio_path,
                f"音频文件大小 {file_size} 字节超过 8MiB 限制",
                options,
            )

        if duration > MAX_DURATION_SEC:
            return self._transcribe_with_fallback(
                audio_path,
                f"音频时长 {duration:.1f}s 超过 120s 限制",
                options,
            )

        started = time.time()
        try:
            text, request_id, api_duration_ms = self._call_deepseek_asr(audio_path)
            elapsed_ms = (time.time() - started) * 1000.0
            self.transcription_count += 1
            logger.info(
                "DeepSeek ASR 转写完成，耗时 %.0fms (audio=%.2fs, req=%s)，文本: %s",
                elapsed_ms,
                duration,
                request_id or "-",
                text[:100],
            )
            return {
                "success": True,
                "text": text,
                "raw_text": text,
                "confidence": 1.0,
                "duration": duration if duration > 0 else (api_duration_ms / 1000.0 if api_duration_ms else 0.0),
                "language": "auto",
                "model_type": "deepseek_asr",
                "models": {"asr": "deepseek/deepseek-asr"},
                "latency_ms": round(elapsed_ms, 1),
                "request_id": request_id,
                "fallback_used": False,
            }
        except requests.exceptions.Timeout as exc:
            return self._transcribe_with_fallback(audio_path, f"请求超时: {exc}", options)
        except requests.exceptions.RequestException as exc:
            return self._transcribe_with_fallback(audio_path, f"网络请求错误: {exc}", options)
        except (RuntimeError, OSError) as exc:
            return self._transcribe_with_fallback(audio_path, str(exc), options)
        except Exception as exc:  # noqa: BLE001
            logger.error("DeepSeek ASR 未预期异常: %s", exc)
            logger.debug(traceback.format_exc())
            return self._transcribe_with_fallback(audio_path, f"异常: {exc}", options)

    def cleanup(self) -> None:
        logger.info("清理 DeepSeek ASR 资源")
        self._reset_session()
        with self._fallback_lock:
            self._unload_fallback_locked("服务退出")
        self.initialized = False

    def _get_audio_duration(self, audio_path: str) -> float:
        try:
            with wave.open(audio_path, "rb") as wf:
                rate = wf.getframerate()
                return wf.getnframes() / float(rate) if rate else 0.0
        except Exception:
            return 0.0
