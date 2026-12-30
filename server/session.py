#!/usr/bin/env python3
"""会话：一台手机、一份稿件、一个对齐指针（云端 ASR 版）。

生命周期（省费用）：
  * 页面点开始 / 继续朗读 → 前端发 `resume` → active=True，才建立阿里云会话；
  * 连续 30 秒没有识别到新的口播文字（纯标点、环境噪声不算），或单次到
    15 分钟，或 10 秒没收到音频帧，或页面全断开 1.5 秒 → 自动 pause：
      关掉阿里云连接（finish+close），广播 {"t":"paused"}，保留稿件与对齐位置；
  * 暂停后收到音频也不再启动云端，必须等前端再次 `resume`（用户点「继续」）。
"""
from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field

import numpy as np

from . import protocol as P
from .align import AlignConfig, Aligner, ScriptIndex
from .audio import AudioBuffer, AudioConfig, LevelMeter
from .cloud_asr import CloudAsr, CloudAsrConfig


_MEANINGFUL_TEXT = re.compile(r"[0-9A-Za-z\u4e00-\u9fff]")


@dataclass
class Snapshot:
    """给 /api/state 的状态快照。"""
    script_chars: int = 0
    norm_chars: int = 0
    clauses: int = 0
    p: int = 0
    clause: int = 0
    progress: float = 0.0
    conf: float = 0.0
    dbfs: float = -96.0
    gate_db: float = -45.0
    speaking: bool = False
    frames: int = 0
    chunks_fed: int = 0
    audio_ms: int = 0
    last_asr: str = ""
    asr: dict = field(default_factory=dict)
    clients: int = 0
    started_at: float = 0.0
    active: bool = False
    paused_reason: str = ""
    idle_for_s: float = 0.0

    def as_dict(self) -> dict:
        return {
            "scriptChars": self.script_chars, "normChars": self.norm_chars,
            "clauses": self.clauses, "p": self.p, "clause": self.clause,
            "progress": round(self.progress, 4), "conf": self.conf,
            "dbfs": self.dbfs, "gateDb": self.gate_db, "speaking": self.speaking,
            "frames": self.frames, "chunksFed": self.chunks_fed,
            "audioMs": self.audio_ms, "lastAsr": self.last_asr,
            "asr": self.asr, "clients": self.clients,
            "active": self.active, "pausedReason": self.paused_reason,
            "idleForS": self.idle_for_s,
        }


class Session:
    def __init__(self, cfg: dict, allow_asr: bool = True) -> None:
        self.cfg = cfg
        self.allow_asr = allow_asr
        self.acfg = AudioConfig.from_dict(cfg["audio"])

        # 稿件
        self.script_text = ""
        self.script_locked = False
        self.index: ScriptIndex | None = None
        self.aligner: Aligner | None = None

        # 云端 ASR（阿里云百炼 Fun-ASR-Realtime），密钥只从环境变量读
        acl = dict(cfg["asr"])
        ccl = dict(acl.get("cloud") or {})
        ccl.setdefault("provider", acl.get("provider", "aliyun"))
        ccl.setdefault("model", acl.get("model") or "fun-asr-realtime")
        ccl.setdefault("chunk_ms", self.acfg.chunk_ms)
        ccl.setdefault("queue_max", self.acfg.queue_max)
        ccl.setdefault("sample_rate", self.acfg.sample_rate)
        self.asr = CloudAsr(CloudAsrConfig.from_dict(ccl),
                            on_text=self._on_text, on_stats=self._on_stats)

        self.buf = AudioBuffer(self.acfg.chunk_samples)
        self.meter = LevelMeter(self.acfg)

        # ---- 会话/计费生命周期 ----
        sc = cfg.get("session", {}) or {}
        self.idle_stop_s = float(sc.get("idle_stop_s", 30))
        self.max_session_s = float(sc.get("max_session_s", 900))
        self.no_audio_s = float(sc.get("no_audio_s", 10))
        self.active = False
        self.paused_reason = ""
        self.active_since = 0.0
        self.last_voice_at = 0.0
        self.last_audio_at = 0.0
        self._empty_since: float | None = None

        self.snap = Snapshot(gate_db=self.acfg.gate_db)
        self.frozen = True
        self._quiet_ms = self._resume_gap_ms = 0
        self._last_live_audio_ms = 0
        self._loop: asyncio.AbstractEventLoop | None = None
        self._subs: list[asyncio.Queue] = []
        self._last_state_pub = 0.0
        self._pending = np.zeros(0, dtype=np.int16)
        self._watchdog_task: asyncio.Task | None = None

    # ---------------- 生命周期 ----------------

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def start(self) -> None:
        """启动看门狗（不立即连接云端；等前端 resume 才连）。"""
        self.snap.started_at = time.time()
        if (self._loop is not None and self.allow_asr
                and (self._watchdog_task is None or self._watchdog_task.done())):
            self._watchdog_task = self._loop.create_task(self._watchdog())

    def stop(self) -> None:
        if self._watchdog_task is not None:
            self._watchdog_task.cancel()
            self._watchdog_task = None
        self.asr.stop()

    def _reset_audio_pipeline(self) -> None:
        self._quiet_ms = self._resume_gap_ms = 0
        self._last_live_audio_ms = 0
        self.buf.reset()
        self.meter.reset()
        self._pending = np.zeros(0, dtype=np.int16)
        self.frozen = True
        self.snap.speaking = False

    def resume_reading(self) -> None:
        """用户开始/继续朗读：建立（或重建）云端识别会话。"""
        if not self.allow_asr:
            return
        now = time.monotonic()
        if self.active:
            self.last_audio_at = now
            return
        self.active = True
        self.paused_reason = ""
        self.snap.active = True
        self.snap.paused_reason = ""
        self.active_since = now
        self.last_voice_at = now
        self.last_audio_at = now
        self._reset_audio_pipeline()
        self.asr.start()
        self.broadcast(self.state_msg())
        print("▶ 开始/继续识别（已建立云端会话）")

    async def pause_reading(self, reason: str = "") -> None:
        """自动暂停：关掉云端会话并通知前端停采集/等用户点继续。"""
        if not self.active:
            return
        self.active = False
        self.paused_reason = reason
        self.snap.active = False
        self.snap.paused_reason = reason
        await asyncio.to_thread(self.asr.stop)
        self._reset_audio_pipeline()
        self.broadcast(P.paused_msg(reason))
        self.broadcast(self.state_msg())
        print(f"⏸ 自动暂停（{reason}）：云端会话已关闭")

    async def _watchdog(self) -> None:
        """每 0.4s 检查：30s 没有新口播 / 单次 15min / 无音频 10s / 页面全断开。"""
        try:
            while True:
                await asyncio.sleep(0.4)
                if not self.active:
                    continue
                now = time.monotonic()
                reason = ""
                if self.max_session_s > 0 and now - self.active_since >= self.max_session_s:
                    reason = "max"
                elif self.idle_stop_s > 0 and now - self.last_voice_at >= self.idle_stop_s:
                    reason = "idle"
                elif self.no_audio_s > 0 and now - self.last_audio_at >= self.no_audio_s:
                    reason = "no-audio"
                elif (not self._subs and self._empty_since is not None
                      and now - self._empty_since >= 1.5):
                    reason = "client-gone"
                if reason:
                    await self.pause_reading(reason)
                elif self.active:
                    self.snap.idle_for_s = round(now - self.last_voice_at, 1)
        except asyncio.CancelledError:
            raise

    # ---------------- 稿件 ----------------

    def set_script(self, text: str, locked: bool = False) -> dict:
        self.script_text = text or ""
        self.script_locked = locked or self.script_locked
        self.index = ScriptIndex.build(self.script_text) if self.script_text else None
        self.aligner = (Aligner(self.index, AlignConfig.from_dict(self.cfg["align"]))
                        if self.index else None)
        self.snap.script_chars = len(self.script_text)
        self.snap.norm_chars = len(self.index.norm) if self.index else 0
        self.snap.clauses = len(self.index.clauses) if self.index else 0
        self.snap.p = self.snap.clause = 0
        self.snap.progress = 0.0
        self._last_live_audio_ms = 0
        return {
            "text": self.script_text,
            "chars": self.snap.script_chars,
            "clauses": [
                {"i": i, "start": c.start, "end": c.end, "text": c.text,
                 "normStart": self.index.clause_start_norm(i),
                 "normEnd": (self.index.clause_start_norm(i + 1)
                             if i + 1 < len(self.index.clauses)
                             else len(self.index.norm))}
                for i, c in enumerate(self.index.clauses)
            ] if self.index else [],
        }

    def reset_position(self, clause: int = 0) -> dict | None:
        """「重来」：回到某一句开头；如果正在朗读，重建云端识别任务。"""
        if not self.aligner:
            return None
        r = self.aligner.jump_to_clause(clause)
        self._restart_after_manual_jump()
        self.snap.p, self.snap.clause = r.p, r.clause
        self.snap.progress = self.aligner.progress
        return self._manual_cursor(r)

    def seek_position(self, p: int) -> dict | None:
        """手指滑动后从新位置开始读：对齐指针跳到该字，并重建云端识别任务。"""
        if not self.aligner:
            return None
        r = self.aligner.jump_to_position(p)
        self._restart_after_manual_jump()
        self.snap.p, self.snap.clause = r.p, r.clause
        self.snap.progress = self.aligner.progress
        return self._manual_cursor(r)

    def _restart_after_manual_jump(self) -> None:
        """手动改位置后让云端口播从新位置重新开始，避免旧句子尾巴干扰。"""
        if self.active:
            now = time.monotonic()
            self.active_since = now
            self.last_voice_at = now
            self.last_audio_at = now
            self._reset_audio_pipeline()
            self.asr.reset()
            self.asr.start()

    def _manual_cursor(self, r) -> dict:
        msg = self._cursor_msg(r)
        msg["manual"] = True
        return msg

    # ---------------- 音频 ----------------

    def feed_pcm(self, data: bytes) -> int:
        """收一帧 PCM（int16 LE）。未 resume/已暂停时直接丢弃，不再启动云端。"""
        if not self.active or not data:
            return 0
        now = time.monotonic()
        self.last_audio_at = now
        pcm = np.frombuffer(data, dtype="<i2")
        if not pcm.size:
            return 0
        pcm = pcm.astype(np.int16)

        fsz = self.acfg.frame_samples
        self._pending = np.concatenate([self._pending, pcm]) if self._pending.size else pcm
        while self._pending.size >= fsz:
            frame = self._pending[:fsz]
            self._pending = self._pending[fsz:]
            st = self.meter.push(frame)
            if not st.speech:
                self._quiet_ms += self.acfg.frame_ms
            if st.resumed:
                self._resume_gap_ms = self._quiet_ms
            if self.meter.speaking and st.speech:
                self._quiet_ms = 0
            self.snap.frames += 1
            self.snap.dbfs = st.dbfs
            self.snap.gate_db = st.threshold_db
            was = self.frozen
            self.frozen = not self.meter.speaking
            self.snap.speaking = self.meter.speaking
            if self.frozen != was:
                self._publish_cursor_now()

        for chunk in self.buf.push(pcm):
            self.asr.feed(chunk, speech=self.meter.speaking)
            self.snap.chunks_fed += 1
            self.snap.audio_ms += self.acfg.chunk_ms

        self._maybe_pub_state()
        return int(pcm.size)

    def end_utterance(self) -> None:
        """收工：把残余补零，通知云端 finish-task。"""
        if not self.active:
            return
        tail = self.buf.flush()
        self.asr.flush(tail)

    # ---------------- 订阅 / 广播 ----------------

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=256)
        self._subs.append(q)
        self.snap.clients = len(self._subs)
        self._empty_since = None
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        if q in self._subs:
            self._subs.remove(q)
        self.snap.clients = len(self._subs)
        if not self._subs:
            self._empty_since = time.monotonic()

    def broadcast(self, msg: dict) -> None:
        """只在事件循环线程里调用。"""
        data = P.dumps(msg)
        for q in list(self._subs):
            try:
                q.put_nowait(data)
            except asyncio.QueueFull:
                pass

    def broadcast_threadsafe(self, msg: dict) -> None:
        """从 ASR 工作线程调用。"""
        if self._loop is None:
            return
        self._loop.call_soon_threadsafe(self.broadcast, msg)

    def state_msg(self) -> dict:
        self.snap.asr = self.asr.stats().as_dict()
        self.snap.active = self.active
        self.snap.paused_reason = self.paused_reason
        return P.state_msg(
            audio={"dbfs": self.snap.dbfs, "gateDb": self.snap.gate_db,
                   "speaking": self.snap.speaking, "frozen": self.frozen,
                   "frames": self.snap.frames, "audioMs": self.snap.audio_ms},
            asr=self.snap.asr,
            align={"p": self.snap.p, "clause": self.snap.clause,
                   "progress": round(self.snap.progress, 4),
                   "conf": self.snap.conf, "lastAsr": self.snap.last_asr},
        )

    def _maybe_pub_state(self, interval: float = 0.5) -> None:
        now = time.monotonic()
        if now - self._last_state_pub < interval:
            return
        self._last_state_pub = now
        self.broadcast(self.state_msg())

    def _publish_cursor_now(self) -> None:
        if not self.aligner:
            return
        self.broadcast(self._cursor_msg(None))

    # ---------------- ASR 回调（在 ASR 线程里） ----------------

    def _on_text(self, text: str, meta: dict) -> None:
        if not self.active or self.aligner is None:
            return
        # 只有识别出新的口播文字才算「还在读」；纯标点（句末的「。」）和
        # 环境噪声（电平门控的偶发尖峰）都不能重置 30 秒无声计时，否则
        # 手机开着麦克风时会被背景声一直续命。电平门控仍然负责滚动冻结。
        meaningful = bool(_MEANINGFUL_TEXT.search(text or ""))
        audio_ms = meta.get("audio_ms") or 0
        final = bool(meta.get("final"))
        if meaningful:
            self.last_voice_at = time.monotonic()
            # 弱声连续口播时，只要云端仍在持续吐出音频时间向前的非最终文本，
            # 就说明没有真正停顿，清零静音累计避免误触发 800ms 停顿切分。
            if not final and (not audio_ms or audio_ms > self._last_live_audio_ms):
                self._quiet_ms = 0
                if audio_ms:
                    self._last_live_audio_ms = audio_ms
        if "sentence" in meta:
            gap = self._resume_gap_ms
            if meaningful:
                self._resume_gap_ms = 0
            r = self.aligner.feed_partial(meta["sentence"], meta["key"], gap)
        else:
            r = self.aligner.feed(text, replace=bool(meta.get("replace")),
                                  tainted=bool(meta.get("tainted")))
        self.snap.p = r.p
        self.snap.clause = r.clause
        self.snap.progress = self.aligner.progress
        self.snap.conf = r.conf
        self.snap.last_asr = text
        cursor = self._cursor_msg(r)
        cursor.update(audioEndMs=meta.get("audio_ms"), lagMs=meta.get("lag_ms"),
                      final=bool(meta.get("final")))
        self.broadcast_threadsafe(cursor)
        self.broadcast_threadsafe(P.chunk_msg(text, meta.get("ms", 0)))

    def _on_stats(self, stats: dict) -> None:
        self.snap.asr = stats
        self.broadcast_threadsafe(P.state_msg(
            audio={"dbfs": self.snap.dbfs, "gateDb": self.snap.gate_db,
                   "speaking": self.snap.speaking, "frozen": self.frozen,
                   "frames": self.snap.frames, "audioMs": self.snap.audio_ms},
            asr=stats, align={"p": self.snap.p, "clause": self.snap.clause,
                              "progress": round(self.snap.progress, 4),
                              "conf": self.snap.conf, "lastAsr": self.snap.last_asr},
        ))

    def _cursor_msg(self, r) -> dict:
        if r is None:
            assert self.aligner is not None
            from .align import AlignResult
            idx = self.aligner.index
            p = self.aligner.p
            ci = idx.clause_at(p)
            c = idx.clauses[ci] if idx.clauses else None
            r = AlignResult(p=p, orig=idx.orig_of(p), clause=ci,
                            clause_from=c.start if c else 0,
                            clause_to=c.end if c else 0)
        return self.aligner.cursor_json(r, frozen=self.frozen)


def load_config(path: str) -> dict:
    import json
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)
