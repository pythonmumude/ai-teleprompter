#!/usr/bin/env python3
"""会话生命周期单测：resume 才连云；无声/超时自动 pause；pause 后忽略音频。"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time

import numpy as np

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, ROOT)

from server.cloud_asr import AsrStats  # noqa: E402
from server.session import Session, load_config  # noqa: E402


class FakeAsr:
    def __init__(self) -> None:
        self.started = False
        self.stop_count = 0
        self.reset_count = 0
        self.fed: list[int] = []
        self._stats = AsrStats(device="fake")

    def start(self) -> None:
        self.started = True

    def stop(self, timeout: float = 5.0) -> None:
        self.started = False
        self.stop_count += 1

    def reset(self) -> None:
        self.reset_count += 1

    def feed(self, chunk, speech: bool = True, is_final: bool = False,
             blocking: bool = False) -> bool:
        self.fed.append(len(chunk))
        return True

    def flush(self, tail=None, blocking: bool = False) -> None:
        pass

    def stats(self) -> AsrStats:
        return self._stats


async def wait_paused(q: asyncio.Queue, timeout: float = 2.0) -> dict:
    end = time.time() + timeout
    while time.time() < end:
        try:
            raw = await asyncio.wait_for(q.get(), 0.1)
        except asyncio.TimeoutError:
            continue
        m = json.loads(raw)
        if m.get("t") == "paused":
            return m
    raise AssertionError("没有收到 paused 消息")


async def main() -> None:
    cfg = load_config(os.path.join(ROOT, "config.json"))
    cfg["session"] = {"idle_stop_s": 0.5, "max_session_s": 5, "no_audio_s": 5}
    sess = Session(cfg, allow_asr=True)
    fake = FakeAsr()
    sess.asr = fake
    loop = asyncio.get_running_loop()
    sess.bind_loop(loop)
    sess.start()
    q = sess.subscribe()
    sess.set_script("第一句话在这里。第二句话也在这里。")

    # 未 resume：不连云，音频直接丢
    assert not sess.active and not fake.started
    assert sess.feed_pcm(bytes(3200)) == 0
    assert not fake.fed

    # resume 后才启动云端
    sess.resume_reading()
    assert sess.active and fake.started
    silence = bytes(3200)  # 100ms 静音
    # 纯标点不能刷新 30 秒计时（云端句末常会单独补一个「。」）
    before = sess.last_voice_at
    sess._on_text("。", {})
    assert sess.last_voice_at == before, "纯标点不能重置无声计时"
    # 环境噪声让电平门控判成「有声」也不能续命（手机麦克风的底噪/AGC 尖峰）
    loud = np.full(3200, 8000, dtype="<i2").tobytes()
    saw_speaking = False
    for _ in range(16):                      # 0.8s，超过 idle_stop_s=0.5s
        sess.feed_pcm(loud)
        saw_speaking = saw_speaking or sess.snap.speaking
        await asyncio.sleep(0.05)
    assert saw_speaking, "测试音频应能让电平门控判成有声"
    m = await wait_paused(q)
    assert m["reason"] == "idle", m
    assert not sess.active and fake.stop_count >= 1
    assert sess.feed_pcm(silence) == 0, "pause 后的音频必须被忽略"

    # 继续朗读：重新建立会话
    sess.resume_reading()
    assert sess.active and fake.started
    before = sess.last_voice_at
    sess._on_text("第一", {})
    assert sess.last_voice_at > before, "识别到新口播文字才应刷新计时"
    sess.max_session_s = 0.5
    sess.active_since = time.monotonic() - 1.0
    m = await wait_paused(q)
    assert m["reason"] == "max", m
    assert not sess.active

    # 再次 resume + 重来（reset）仍会保持 active
    sess.idle_stop_s = 30
    sess.max_session_s = 900
    sess.resume_reading()
    r = sess.reset_position(1)
    assert r and sess.active and fake.started
    assert r.get("manual") is True, "重来游标要带 manual，前端才能立即响应"
    # 手动滑动后从新位置读：对齐指针跳到指定字，并带上 manual 游标
    pos = sess.index.norm.index("第2句话")
    before_reset = fake.reset_count
    s = sess.seek_position(pos)
    assert s and s["p"] == pos and s.get("manual") is True
    assert sess.snap.p == pos and sess.aligner.p == pos
    assert sess.active and fake.started and fake.reset_count == before_reset + 1
    # 重来同样重建云端识别（reset 计数已在 seek 后加一）
    before_reset = fake.reset_count
    assert sess.reset_position(0)["p"] == 0
    assert fake.reset_count == before_reset + 1
    sess.stop()
    print("test_session_lifecycle: OK")


if __name__ == "__main__":
    asyncio.run(main())
