#!/usr/bin/env python3
"""云端流式 ASR 适配器（阿里云百炼 Fun-ASR-Realtime）。

对外接口：
    start() / stop() / reset()
    feed(chunk, speech=True, is_final=False, blocking=False)
    flush(tail=None, blocking=False)
    stats() -> AsrStats
    on_text(text, meta) 回调（在工作线程里调用）

为什么不是把云端结果直接显示：
    云端只返回识别文本（可能有同音错字）。对齐引擎拿它定位稿件，
    屏幕上显示的永远是稿件原文，识别错字绝不上屏。

阿里云协议（Fun-ASR-Realtime WebSocket，DashScope）：
    1. 连接 wss://dashscope.aliyuncs.com/api-ws/v1/inference
       Header: Authorization: Bearer <DASHSCOPE_API_KEY>
    2. 发送 run-task JSON（task_group=audio, task=asr, function=recognition,
       model=fun-asr-realtime, parameters={format:pcm, sample_rate:16000,...}）
    3. 收到 task-started 后，持续发送二进制 PCM（16k/16bit/单声道）帧
    4. 服务端推送 result-generated：
         payload.output.sentence = {
           text, sentence_begin, sentence_end, sentence_id, words[]...
         }
       sentence_end=false 是中间结果（整句累计文本，可能会修订）；
       sentence_end=true 是最终结果。
    5. 发 finish-task 结束；服务端回 task-finished

对齐消息：
    回调携带增量、整句快照、任务与句子 ID。有有效音频时间时同步给前端做估速。
    同句改字时由对齐器找已读边界，原始增量只用于活动检测和调试。

凭证只从环境变量 / .env 读，绝不写进项目文件或日志：
    DASHSCOPE_API_KEY   阿里云百炼 API Key
    ALIYUN_ASR_URL      可选，覆盖 endpoint（业务空间域名等）
    ALIYUN_ASR_WORKSPACE 可选，X-DashScope-WorkSpace
"""
from __future__ import annotations

import asyncio
import json
import os
import threading
import time
import uuid
from dataclasses import dataclass, field

import numpy as np


DEFAULT_ENDPOINT = "wss://dashscope.aliyuncs.com/api-ws/v1/inference"

@dataclass
class AsrStats:
    """给 /api/state 与日志用的运行状态（云端版）。"""
    loaded: bool = False
    load_s: float = 0.0
    device: str = ""
    n_chunks: int = 0
    n_silent_skipped: int = 0
    n_dropped: int = 0
    last_ms: float = 0.0
    mean_ms: float = 0.0
    p95_ms: float = 0.0
    rtf: float = 0.0
    backlog: int = 0
    text_chars: int = 0
    error: str = ""

    def as_dict(self) -> dict:
        return {
            "loaded": self.loaded, "loadS": round(self.load_s, 1),
            "device": self.device, "chunks": self.n_chunks,
            "skipped": self.n_silent_skipped, "dropped": self.n_dropped,
            "lastMs": round(self.last_ms), "meanMs": round(self.mean_ms),
            "p95Ms": round(self.p95_ms), "rtf": round(self.rtf, 3),
            "backlog": self.backlog, "chars": self.text_chars,
            "error": self.error,
        }



@dataclass
class CloudAsrConfig:
    provider: str = "aliyun"
    model: str = "fun-asr-realtime"
    endpoint: str = DEFAULT_ENDPOINT
    workspace_id: str = ""
    api_key_env: str = "DASHSCOPE_API_KEY"
    api_key: str = ""                 # 一般不填；systemd 用 EnvironmentFile
    sample_rate: int = 16000
    chunk_ms: int = 100
    queue_max: int = 60
    language_hints: list[str] = field(default_factory=lambda: ["zh"])
    max_sentence_silence: int = 1200
    heartbeat: bool = True
    connect_timeout_s: float = 8.0
    retry_min_s: float = 0.5
    retry_max_s: float = 8.0

    @classmethod
    def from_dict(cls, d: dict) -> "CloudAsrConfig":
        known = set(cls.__dataclass_fields__)
        cfg = cls(**{k: v for k, v in (d or {}).items() if k in known})
        cfg.provider = str(cfg.provider or "aliyun").lower()
        if not cfg.endpoint:
            cfg.endpoint = DEFAULT_ENDPOINT
        if not cfg.language_hints:
            cfg.language_hints = ["zh"]
        return cfg


def sentence_delta(state: dict, sentence_id, text: str, final: bool) -> str:
    """把云端「整句累计文本」变成事件：增量尾巴，或修订后的整句替换。

    云端的中间结果会修订前面的字（实测真实口播 25s 里 38 个中间结果有 11 个
    不是前缀扩展）。旧实现用「历史最大长度」当游标，只喂变长出来的尾巴：
    一旦修订发生在旧最大长度之前，修正过的字永远送不到对齐器；而末尾字数
    又没有超过旧长度时，这一段就等于凭空消失，指针会停住不动。

    现在的规则（按文本内容而不是长度判断）：
      * 新文本是上一版的严格扩展 → 只喂新增后缀；
      * 修订了前面的字 / 变短 / 换了句子 → 把新版文本作为「替换」事件送去，
        对齐器先清掉还没消化的旧尾巴，再从新版文本重新对表。
    这样既不会重喂整句，也不会丢掉修正后的尾巴。

    state: {"sid": 句号, "prev": 上一版整句文本, "replace": 本次是否替换,
            "tainted": 本次替换是不是同句修订（可能带已读前缀）}
    返回本次应喂的文本（可能为空串）；是否替换/是否带旧前缀看 state。
    """
    text = text or ""
    if state.get("sid") != sentence_id:
        state["sid"] = sentence_id
        state["prev"] = ""
        state["replace"] = False
        state["tainted"] = False
    prev = str(state.get("prev") or "")
    replace = False
    tainted = False
    if not prev:
        delta = text
        replace = bool(text)
    elif text.startswith(prev):
        delta = text[len(prev):]
    else:
        # 同句修订（包括变短、改字）：整句重送，让对齐器清掉旧尾巴。
        # 这不是新的一句，带回来的前缀里可能有已经确认过的字，标记 tainted。
        delta = text
        replace = bool(text)
        tainted = bool(text)
    state["prev"] = text
    state["replace"] = replace
    state["tainted"] = tainted
    return delta


class _Reset(Exception):
    """对齐重置：断开重连（新的识别任务从头开始）。"""


class CloudAsr:
    def __init__(self, cfg: CloudAsrConfig, on_text, on_stats=None) -> None:
        self.cfg = cfg
        self.on_text = on_text
        self.on_stats = on_stats
        self._q: asyncio.Queue | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._stats = AsrStats(device=f"cloud:{cfg.provider}")
        self._delta_state: dict = {"sid": None, "prev": "", "replace": False,
                                   "tainted": False}
        # 手动重来/滑动会重建任务。旧连接上在途的结果必须丢弃，避免把刚
        # 跳到的位置又拉回旧句子；新任务 task-started 后才重新接收。
        self._drop_results = False
        self._epoch = 0
        self._api_key = cfg.api_key or os.environ.get(cfg.api_key_env, "")
        self._workspace = (cfg.workspace_id
                           or os.environ.get("ALIYUN_ASR_WORKSPACE", "")).strip()
        url_env = os.environ.get("ALIYUN_ASR_URL", "").strip()
        self._endpoint = (url_env or cfg.endpoint).strip()
        # 百炼新域名按业务空间分流：有 WorkspaceId 就用官方推荐的新域名；
        # 没有则退回旧的 dashscope 公共 endpoint（已弃用但 SDK/文档示例仍可见）。
        if (not url_env and self._workspace
                and "dashscope.aliyuncs.com" in self._endpoint):
            self._endpoint = (f"wss://{self._workspace}.cn-beijing.maas.aliyuncs.com"
                              f"/api-ws/v1/inference")

    # ---------------- 对外接口 ----------------

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._thread_main,
                                        name="cloud-asr", daemon=True)
        self._thread.start()
        # 等新线程把 asyncio loop / 队列建好再返回，避免刚 resume 时
        # 开头几帧音频因为 loop 还没就绪被丢掉。
        t0 = time.time()
        while (self._thread.is_alive() and self._loop is None
               and time.time() - t0 < 1.0):
            time.sleep(0.005)

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        loop = self._loop
        if loop is not None and loop.is_running():
            try:
                loop.call_soon_threadsafe(loop.stop)
            except RuntimeError:
                pass
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            self._thread = None
        self._loop = None

    def reset(self) -> None:
        """新的一场：清掉当前排队的音频并重建云端识别任务。"""
        self._drop_results = True
        self._epoch += 1
        self._delta_state = {"sid": None, "prev": "", "replace": False,
                             "tainted": False}
        loop = self._loop
        if loop is None or not loop.is_running():
            return
        try:
            loop.call_soon_threadsafe(self._schedule_reset)
        except RuntimeError:
            pass

    def feed(self, chunk, speech: bool = True, is_final: bool = False,
             blocking: bool = False) -> bool:
        """塞一块音频（int16 单声道 16k）。线程安全，可从任意线程调用。"""
        loop = self._loop
        if loop is None or not loop.is_running():
            return False
        if isinstance(chunk, (bytes, bytearray, memoryview)):
            data = bytes(chunk)
        else:
            data = np.asarray(chunk, dtype="<i2").tobytes()
        if not data and not is_final:
            return True
        try:
            if data:
                loop.call_soon_threadsafe(self._enqueue, ("audio", data))
            if is_final:
                loop.call_soon_threadsafe(self._enqueue, ("finish", None))
        except RuntimeError:
            return False
        return True

    def flush(self, tail=None, blocking: bool = False) -> None:
        """收工：有尾音就补发，然后通知服务端 finish-task。"""
        loop = self._loop
        if loop is None or not loop.is_running():
            return
        try:
            if tail is not None and np.size(tail):
                data = np.asarray(tail, dtype="<i2").tobytes()
                loop.call_soon_threadsafe(self._enqueue, ("audio", data))
            loop.call_soon_threadsafe(self._enqueue, ("finish", None))
        except RuntimeError:
            pass

    def stats(self) -> AsrStats:
        with self._lock:
            s = self._stats
            s.backlog = self._q.qsize() if self._q is not None else 0
            s.device = f"cloud:{self.cfg.provider}"
            return s

    # ---------------- 事件循环线程里 ----------------

    def _enqueue(self, item) -> None:
        q = self._q
        if q is None:
            return
        try:
            q.put_nowait(item)
            return
        except asyncio.QueueFull:
            pass
        if item[0] == "audio":
            # 丢最旧的一块；但如果最旧的是控制消息，就丢新来的音频
            try:
                dropped = q.get_nowait()
            except asyncio.QueueEmpty:
                dropped = None
            if dropped is not None and dropped[0] != "audio":
                try:
                    q.put_nowait(dropped)
                except asyncio.QueueFull:
                    pass
                with self._lock:
                    self._stats.n_dropped += 1
                return
            try:
                q.put_nowait(item)
            except asyncio.QueueFull:
                pass
            with self._lock:
                self._stats.n_dropped += 1
        else:
            # finish / reset 优先级更高：挤掉一块音频也要放进去
            try:
                dropped = q.get_nowait()
            except asyncio.QueueEmpty:
                dropped = None
            if dropped is not None and dropped[0] != "audio":
                try:
                    q.put_nowait(dropped)
                except asyncio.QueueFull:
                    pass
            try:
                q.put_nowait(item)
            except asyncio.QueueFull:
                pass

    def _schedule_reset(self) -> None:
        q = self._q
        if q is None:
            return
        while True:
            try:
                q.get_nowait()
            except asyncio.QueueEmpty:
                break
        try:
            q.put_nowait(("reset", None))
        except asyncio.QueueFull:
            pass

    def _thread_main(self) -> None:
        try:
            asyncio.run(self._main())
        except Exception as exc:  # noqa: BLE001
            if not self._stop.is_set():
                msg = f"云端 ASR 线程异常：{type(exc).__name__}: {exc}"
                self._set_error(msg)
                print(f"✗ {msg}")

    async def _main(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._q = asyncio.Queue(maxsize=self.cfg.queue_max)
        if not self._api_key:
            msg = f"缺少云端 ASR API Key：请设置环境变量 {self.cfg.api_key_env}"
            self._set_error(msg)
            print(f"✗ {msg}")
            return
        if not self._endpoint:
            self._set_error("云端 ASR endpoint 为空")
            return
        retry = self.cfg.retry_min_s
        while not self._stop.is_set():
            try:
                await self._connection()
                retry = self.cfg.retry_min_s
            except _Reset:
                retry = self.cfg.retry_min_s
                continue
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                if self._stop.is_set():
                    break
                msg = f"云端 ASR 连接失败：{type(exc).__name__}: {exc}"
                self._set_error(msg)
                print(f"✗ {msg}（{retry:.1f}s 后重连）")
                try:
                    await asyncio.sleep(retry)
                except asyncio.CancelledError:
                    raise
                retry = min(self.cfg.retry_max_s, retry * 2)

    def _headers(self) -> dict:
        h = {
            "Authorization": f"Bearer {self._api_key}",
            "user-agent": "ai-teleprompter/1.0",
        }
        if self._workspace:
            h["X-DashScope-WorkSpace"] = self._workspace
        return h

    def _run_task(self, task_id: str) -> dict:
        params = {
            "format": "pcm",
            "sample_rate": int(self.cfg.sample_rate),
            "language_hints": list(self.cfg.language_hints)[:1],
            "max_sentence_silence": int(self.cfg.max_sentence_silence),
            "heartbeat": bool(self.cfg.heartbeat),
        }
        return {
            "header": {"action": "run-task", "task_id": task_id,
                       "streaming": "duplex"},
            "payload": {
                "task_group": "audio",
                "task": "asr",
                "function": "recognition",
                "model": self.cfg.model,
                "parameters": params,
                "input": {},
            },
        }

    def _finish_task(self, task_id: str) -> dict:
        return {
            "header": {"action": "finish-task", "task_id": task_id,
                       "streaming": "duplex"},
            "payload": {"input": {}},
        }

    async def _connection(self) -> None:
        import websockets

        task_id = str(uuid.uuid4())
        async with websockets.connect(
            self._endpoint,
            additional_headers=self._headers(),
            open_timeout=self.cfg.connect_timeout_s,
            max_size=8 * 1024 * 1024,
        ) as ws:
            self._drop_results = True
            self._delta_state = {"sid": None, "prev": "", "replace": False,
                                 "tainted": False}
            await ws.send(json.dumps(self._run_task(task_id), ensure_ascii=False))

            started = asyncio.Event()
            finished = asyncio.Event()
            errors: list[str] = []

            async def recv_loop() -> None:
                try:
                    async for raw in ws:
                        if isinstance(raw, (bytes, bytearray)):
                            continue
                        try:
                            msg = json.loads(raw)
                        except json.JSONDecodeError:
                            continue
                        header = msg.get("header") or {}
                        event = header.get("event") or ""
                        if event == "task-started":
                            self._drop_results = False
                            started.set()
                        elif event == "result-generated":
                            self._handle_result(msg, sent_audio_ms)
                        elif event == "task-finished":
                            finished.set()
                            return
                        elif event == "task-failed":
                            ec = header.get("error_code") or ""
                            em = header.get("error_message") or ""
                            errors.append(f"task-failed {ec} {em}".strip())
                            finished.set()
                            return
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"接收中断：{type(exc).__name__}: {exc}")
                    finished.set()

            sent_audio_ms = 0
            recv = asyncio.create_task(recv_loop())
            try:
                try:
                    await asyncio.wait_for(started.wait(),
                                           timeout=self.cfg.connect_timeout_s)
                except asyncio.TimeoutError as exc:
                    raise RuntimeError("等待 task-started 超时") from exc
                if errors:
                    raise RuntimeError(errors[0])

                with self._lock:
                    self._stats.loaded = True
                    self._stats.error = ""
                print(f"云端 ASR 就绪：{self.cfg.model} @ {self.cfg.provider} "
                      f"（任务 {task_id[:8]}）")

                while True:
                    item = await self._q.get()
                    kind = item[0]
                    if kind == "reset":
                        raise _Reset()
                    if kind == "finish":
                        await ws.send(json.dumps(self._finish_task(task_id),
                                                 ensure_ascii=False))
                        break
                    if kind == "audio":
                        data = item[1]
                        if not data:
                            continue
                        await ws.send(data)
                        sent_audio_ms += len(data) * 1000 // (
                            self.cfg.sample_rate * 2)
                        with self._lock:
                            self._stats.n_chunks += 1
                            self._stats.last_ms = 0.0
                            n = self._stats.n_chunks
                        if self.on_stats is not None and n % 25 == 0:
                            try:
                                self.on_stats(self.stats().as_dict())
                            except Exception:  # noqa: BLE001
                                pass

                # 等最终结果（task-finished）；给一点时间，别卡死
                deadline = time.monotonic() + 15.0
                while (not finished.is_set() and time.monotonic() < deadline
                       and not self._stop.is_set()):
                    await asyncio.sleep(0.05)
                if errors:
                    raise RuntimeError(errors[0])
            finally:
                recv.cancel()
                try:
                    await recv
                except (asyncio.CancelledError, Exception):  # noqa: B014
                    pass

    def _handle_result(self, msg: dict, sent_ms: int = 0) -> None:
        if self._drop_results:
            return
        epoch = self._epoch
        out = (msg.get("payload") or {}).get("output") or {}
        s = out.get("sentence") or {}
        if s.get("heartbeat"):
            return
        text = s.get("text") or ""
        final = bool(s.get("sentence_end"))
        sid = s.get("sentence_id")
        # 识别引擎可能重放旧结果。回读会产生新音频，时间仍然向前。
        state = self._delta_state
        old_sid = state.get("sid")
        if isinstance(old_sid, int) and isinstance(sid, int) and sid < old_sid:
            return
        times = [w.get("end_time") for w in (s.get("words") or []) if isinstance(w, dict)]
        end = max((v for v in times + [s.get("end_time")] if isinstance(v, (int, float))
                   and 0 < v < 86400000), default=0)
        frontier = state.get("end_ms", 0)
        if end and end <= frontier and old_sid != sid:
            return
        state["end_ms"] = max(frontier, end)
        delta = sentence_delta(self._delta_state, sid, text, final)
        if not delta:
            return
        if self._drop_results or epoch != self._epoch:
            return
        replace = bool(self._delta_state.get("replace"))
        tainted = bool(self._delta_state.get("tainted"))
        with self._lock:
            self._stats.text_chars += len(delta)
        try:
            lag = sent_ms - end if end and sent_ms >= end else None
            self.on_text(delta, {"ms": lag or 0, "final": final, "audio_ms": end,
                                 "lag_ms": lag,
                                 "sentence": text, "key": ((msg.get("header") or {}).get("task_id"), sid),
                                 "replace": replace, "tainted": tainted})
        except Exception as exc:  # noqa: BLE001
            print(f"⚠️ on_text 回调异常：{type(exc).__name__}: {exc}")

    def _set_error(self, msg: str) -> None:
        with self._lock:
            self._stats.error = msg
