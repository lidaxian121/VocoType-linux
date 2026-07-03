#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Experimental live Qwen3-ASR streaming backend."""

from __future__ import annotations

import logging
import os
import queue
import signal
import subprocess
import threading
import time
import traceback
from pathlib import Path
from typing import Any

import numpy as np
import sounddevice as sd

from app.audio_utils import SAMPLE_RATE, load_audio_config, resample_audio


logger = logging.getLogger(__name__)

DEFAULT_BINARY = Path(
    os.environ.get("VOCOTYPE_QWEN_ASR_BINARY", "~/projects/qwen-asr/qwen_asr")
).expanduser()
DEFAULT_MODEL_DIR = Path(
    os.environ.get("VOCOTYPE_QWEN_ASR_MODEL_DIR", "~/projects/qwen-asr/qwen3-asr-0.6b")
).expanduser()
DEFAULT_LOG = Path(os.environ.get("VOCOTYPE_QWEN_STREAM_LOG", "/tmp/vocotype-qwen-stream.stderr"))
DEFAULT_QUANT = os.environ.get("VOCOTYPE_QWEN_ASR_QUANT", "int8")
DEFAULT_PROMPT = os.environ.get("VOCOTYPE_QWEN_ASR_PROMPT", "")
DEFAULT_LANGUAGE = os.environ.get("VOCOTYPE_QWEN_ASR_LANGUAGE", "")
DEFAULT_BLOCK_MS = int(os.environ.get("VOCOTYPE_QWEN_STREAM_BLOCK_MS", "200"))


class QwenStreamServer:
    """Live streaming adapter controlled through stream_start/poll/stop IPC calls."""

    def __init__(self) -> None:
        self.binary = DEFAULT_BINARY
        self.model_dir = DEFAULT_MODEL_DIR
        self.log_path = DEFAULT_LOG
        self.quant = DEFAULT_QUANT
        self.prompt = DEFAULT_PROMPT
        self.language = DEFAULT_LANGUAGE
        self.block_ms = max(20, DEFAULT_BLOCK_MS)

        self.initialized = False
        self._lock = threading.RLock()
        self._process: subprocess.Popen[str] | None = None
        self._stderr_file = None
        self._stream: sd.InputStream | None = None
        self._audio_queue: queue.Queue[np.ndarray | None] = queue.Queue(maxsize=200)
        self._writer_thread: threading.Thread | None = None
        self._stdout_thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._partial_text = ""
        self._started_at = 0.0
        self._last_error = ""
        self._sample_rate = SAMPLE_RATE
        self._device: int | str | None = None

    def initialize(self) -> dict[str, Any]:
        missing = [str(path) for path in (self.binary, self.model_dir) if not path.exists()]
        if missing:
            return {
                "success": False,
                "error": "Qwen stream 文件不存在: " + ", ".join(missing),
                "type": "init_error",
            }
        if self.quant not in ("none", "int8"):
            return {
                "success": False,
                "error": f"VOCOTYPE_QWEN_ASR_QUANT 只能是 none 或 int8，当前是: {self.quant}",
                "type": "init_error",
            }
        self.initialized = True
        return {"success": True, "message": "Qwen stream 已初始化"}

    def transcribe_audio(self, audio_path: str, options: dict[str, Any] | None = None) -> dict[str, Any]:
        return {
            "success": False,
            "error": "qwen_stream 是实时流式后端，请使用 stream_start/stream_poll/stream_stop",
            "type": "unsupported",
        }

    def stream_start(self, audio_path: str | None = None) -> dict[str, Any]:
        if not self.initialized:
            init_result = self.initialize()
            if not init_result.get("success"):
                return init_result

        with self._lock:
            if self._process and self._process.poll() is None:
                return {"success": True, "message": "Qwen stream 已在录音"}
            self._reset_session_state()

            try:
                self.log_path.parent.mkdir(parents=True, exist_ok=True)
                self._stderr_file = open(self.log_path, "w", encoding="utf-8")
                command = [
                    str(self.binary),
                    "-d",
                    str(self.model_dir),
                    "--stdin",
                    "--stream",
                    "--quant",
                    self.quant,
                ]
                if self.prompt:
                    command.extend(["--prompt", self.prompt])
                if self.language:
                    command.extend(["--language", self.language])

                logger.info("启动 Qwen stream 进程: %s", " ".join(command))
                self._process = subprocess.Popen(
                    command,
                    cwd=str(self.binary.parent),
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=self._stderr_file,
                    text=False,
                    bufsize=0,
                )

                self._start_stdout_reader()
                if audio_path:
                    self._start_file_stream(Path(audio_path))
                else:
                    self._start_audio_stream()
                self._started_at = time.time()
                return {"success": True, "message": "Qwen stream started"}
            except Exception as exc:  # noqa: BLE001
                logger.error("启动 Qwen stream 失败: %s", exc)
                logger.debug(traceback.format_exc())
                self._last_error = str(exc)
                self.cleanup()
                return {"success": False, "error": str(exc), "type": "stream_start_error"}

    def stream_poll(self) -> dict[str, Any]:
        with self._lock:
            running = bool(self._process and self._process.poll() is None and not self._stop_event.is_set())
            partial = self._partial_text.strip()
            return {
                "success": True,
                "running": running,
                "partial": partial,
                "text": partial,
                "error": self._last_error,
                "elapsed_ms": (time.time() - self._started_at) * 1000.0 if self._started_at else 0.0,
            }

    def stream_stop(self) -> dict[str, Any]:
        with self._lock:
            process = self._process
            if not process:
                return {"success": True, "text": self._partial_text, "partial": self._partial_text}
            self._stop_event.set()

        self._stop_audio_stream()
        self._join_writer_and_close_stdin()

        if process.poll() is None:
            try:
                process.wait(timeout=float(os.environ.get("VOCOTYPE_QWEN_STREAM_STOP_TIMEOUT", "90")))
            except subprocess.TimeoutExpired:
                logger.warning("Qwen stream 停止超时，强制结束")
                process.kill()
                self._last_error = "Qwen stream stop timeout"

        if self._stdout_thread:
            self._stdout_thread.join(timeout=2)

        text = self._partial_text.strip()
        elapsed_ms = (time.time() - self._started_at) * 1000.0 if self._started_at else 0.0
        self._close_session_files()
        with self._lock:
            self._process = None
        return {
            "success": not self._last_error,
            "text": text,
            "partial": text,
            "error": self._last_error,
            "elapsed_ms": elapsed_ms,
            "model_type": "qwen_stream",
        }

    def cleanup(self) -> None:
        logger.info("清理 Qwen stream")
        self._stop_event.set()
        self._stop_audio_stream()
        self._join_writer_and_close_stdin()
        proc = self._process
        self._process = None
        if proc and proc.poll() is None:
            try:
                proc.send_signal(signal.SIGTERM)
                proc.wait(timeout=3)
            except Exception:
                proc.kill()
        if self._stdout_thread:
            self._stdout_thread.join(timeout=1)
        self._close_session_files()

    def _reset_session_state(self) -> None:
        self._stop_event.clear()
        self._audio_queue = queue.Queue(maxsize=200)
        self._partial_text = ""
        self._last_error = ""
        self._started_at = 0.0
        self._writer_thread = None
        self._stdout_thread = None

    def _start_audio_stream(self) -> None:
        device, configured_sr = load_audio_config()
        if isinstance(device, str) and device.isdigit():
            device = int(device)
        self._device = device
        self._sample_rate = configured_sr or SAMPLE_RATE
        block_size = max(1, int(self._sample_rate * self.block_ms / 1000))

        def audio_callback(indata, frame_count, time_info, status):  # noqa: ANN001
            if status:
                logger.warning("Qwen stream 音频状态: %s", status)
            try:
                self._audio_queue.put_nowait(indata.copy())
            except queue.Full:
                self._last_error = "audio queue overflow"

        self._stream = sd.InputStream(
            samplerate=self._sample_rate,
            blocksize=block_size,
            device=self._device,
            channels=1,
            dtype="int16",
            callback=audio_callback,
        )
        self._stream.start()
        self._writer_thread = threading.Thread(
            target=self._audio_writer_loop,
            name="QwenStreamAudioWriter",
            daemon=True,
        )
        self._writer_thread.start()

    def _start_file_stream(self, audio_path: Path) -> None:
        if not audio_path.exists():
            raise FileNotFoundError(str(audio_path))
        self._writer_thread = threading.Thread(
            target=self._file_writer_loop,
            args=(audio_path,),
            name="QwenStreamFileWriter",
            daemon=True,
        )
        self._writer_thread.start()

    def _start_stdout_reader(self) -> None:
        self._stdout_thread = threading.Thread(
            target=self._stdout_reader_loop,
            name="QwenStreamStdoutReader",
            daemon=True,
        )
        self._stdout_thread.start()

    def _audio_writer_loop(self) -> None:
        proc = self._process
        if not proc or proc.stdin is None:
            return
        try:
            while not self._stop_event.is_set():
                try:
                    frame = self._audio_queue.get(timeout=0.1)
                except queue.Empty:
                    continue
                if frame is None:
                    break
                audio = frame.reshape(-1)
                if self._sample_rate != SAMPLE_RATE:
                    audio = resample_audio(audio, self._sample_rate, SAMPLE_RATE)
                proc.stdin.write(audio.astype(np.int16, copy=False).tobytes())
                proc.stdin.flush()
        except BrokenPipeError:
            pass
        except Exception as exc:  # noqa: BLE001
            logger.error("Qwen stream 写入音频失败: %s", exc)
            logger.debug(traceback.format_exc())
            self._last_error = str(exc)

    def _file_writer_loop(self, audio_path: Path) -> None:
        proc = self._process
        if not proc or proc.stdin is None:
            return
        sleep_s = float(os.environ.get("VOCOTYPE_QWEN_STREAM_FILE_CHUNK_SLEEP", "0"))
        chunk_size = int(os.environ.get("VOCOTYPE_QWEN_STREAM_FILE_CHUNK_BYTES", "64000"))
        try:
            with open(audio_path, "rb") as audio_file:
                while not self._stop_event.is_set():
                    chunk = audio_file.read(chunk_size)
                    if not chunk:
                        break
                    proc.stdin.write(chunk)
                    proc.stdin.flush()
                    if sleep_s > 0:
                        time.sleep(sleep_s)
        except BrokenPipeError:
            pass
        except Exception as exc:  # noqa: BLE001
            logger.error("Qwen stream 写入测试音频失败: %s", exc)
            logger.debug(traceback.format_exc())
            self._last_error = str(exc)
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass

    def _stdout_reader_loop(self) -> None:
        proc = self._process
        if not proc or proc.stdout is None:
            return
        try:
            while True:
                chunk = proc.stdout.read(64)
                if not chunk:
                    break
                text = chunk.decode("utf-8", errors="ignore")
                if not text:
                    continue
                with self._lock:
                    self._partial_text += text
        except Exception as exc:  # noqa: BLE001
            logger.error("Qwen stream 读取输出失败: %s", exc)
            logger.debug(traceback.format_exc())
            self._last_error = str(exc)

    def _stop_audio_stream(self) -> None:
        stream = self._stream
        self._stream = None
        if stream:
            try:
                stream.stop()
                stream.close()
            except Exception as exc:  # noqa: BLE001
                logger.warning("关闭 Qwen stream 音频流失败: %s", exc)

    def _join_writer_and_close_stdin(self) -> None:
        try:
            self._audio_queue.put_nowait(None)
        except queue.Full:
            pass
        if self._writer_thread:
            self._writer_thread.join(timeout=3)
            self._writer_thread = None
        proc = self._process
        if proc and proc.stdin:
            try:
                proc.stdin.close()
            except OSError:
                pass

    def _close_session_files(self) -> None:
        if self._stderr_file:
            try:
                self._stderr_file.close()
            except OSError:
                pass
            self._stderr_file = None
