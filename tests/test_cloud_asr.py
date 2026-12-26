#!/usr/bin/env python3
"""云端 ASR 适配器单测：增量转换 + 用本地 mock WebSocket 跑通阿里协议。"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
import time

import numpy as np

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, ROOT)

from server.cloud_asr import CloudAsr, CloudAsrConfig, sentence_delta  # noqa: E402


def test_sentence_delta() -> None:
    st: dict = {"sid": None, "prev": "", "replace": False, "tainted": False}
    assert sentence_delta(st, 1, "你好", False) == "你好"
    assert st["replace"] is True
    assert st["tainted"] is False       # 新的一句：干净尾巴
    assert sentence_delta(st, 1, "你好世界", False) == "世界"
    assert st["replace"] is False
    assert st["tainted"] is False
    assert sentence_delta(st, 1, "你好世界", False) == ""
    assert st["replace"] is False
    # 中间结果改字且长度不变：必须把新版尾巴作为替换事件送去
    assert sentence_delta(st, 1, "你好事界", False) == "你好事界"
    assert st["replace"] is True
    assert st["tainted"] is True        # 同句修订：可能带已读前缀
    # 改字后再变长：只补新增后缀
    assert sentence_delta(st, 1, "你好事界啊", False) == "啊"
    assert st["replace"] is False
    assert st["tainted"] is False
    assert sentence_delta(st, 1, "你好事界啊", True) == ""
    assert st["replace"] is False
    # 新句：整句是替换事件
    assert sentence_delta(st, 2, "下一句", False) == "下一句"
    assert st["replace"] is True
    assert st["tainted"] is False
    # 变短（前面的字被修订掉）：新版整句替换
    assert sentence_delta(st, 2, "下句", False) == "下句"
    assert st["replace"] is True
    assert st["tainted"] is True
    assert sentence_delta(st, 2, "下句啊", True) == "啊"
    assert st["replace"] is False
    # 新句先来一个空 partial，再来正文：不能把旧句状态残留过去
    st3: dict = {"sid": 7, "prev": "", "replace": False, "tainted": False}
    assert sentence_delta(st3, 7, "", False) == ""
    assert st3["replace"] is False
    assert sentence_delta(st3, 7, "你好", False) == "你好"
    assert st3["replace"] is True
    assert st3["tainted"] is False


def test_missing_key() -> None:
    os.environ.pop("DASHSCOPE_API_KEY", None)
    asr = CloudAsr(CloudAsrConfig(api_key=""), on_text=lambda *a: None)
    asr.start()
    time.sleep(0.4)
    assert asr.stats().error and "API Key" in asr.stats().error, asr.stats().error
    asr.stop()


def test_mock_aliyun() -> None:
    from websockets.asyncio.server import serve

    got: list[tuple[str, dict]] = []
    done = threading.Event()
    seen_headers: dict = {}
    connections = {"n": 0}

    async def handler(ws) -> None:
        connections["n"] += 1
        seen_headers.update({k.lower(): v for k, v in ws.request.headers.items()})
        raw = await ws.recv()
        task = json.loads(raw)
        assert task["header"]["action"] == "run-task", task
        assert task["payload"]["model"] == "fun-asr-realtime", task
        await ws.send(json.dumps({"header": {"event": "task-started",
                                             "task_id": task["header"]["task_id"]},
                                  "payload": {}}))
        n = 0
        async for m in ws:
            if isinstance(m, (bytes, bytearray)):
                n += 1
                if n == 2:
                    await ws.send(json.dumps({"header": {"event": "result-generated"},
                        "payload": {"output": {"sentence": {
                            "sentence_id": 1, "text": "你好世",
                            "sentence_end": False, "heartbeat": False}}}},
                        ensure_ascii=False))
            else:
                j = json.loads(m)
                if j["header"]["action"] == "finish-task":
                    await ws.send(json.dumps({"header": {"event": "result-generated"},
                        "payload": {"output": {"sentence": {
                            "sentence_id": 1, "text": "你好世界",
                            "sentence_end": True, "heartbeat": False}}}},
                        ensure_ascii=False))
                    await ws.send(json.dumps({"header": {"event": "task-finished"},
                                              "payload": {}}))
                    return

    async def main() -> None:
        async with serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]

            def on_text(t: str, meta: dict) -> None:
                got.append((t, meta))
                if len(got) >= 2:
                    done.set()

            asr = CloudAsr(CloudAsrConfig(api_key="test-key",
                                          endpoint=f"ws://127.0.0.1:{port}"),
                           on_text=on_text)
            asr.start()
            chunk = np.zeros(1600, dtype=np.int16)  # 100ms
            deadline = time.time() + 3
            while not asr.stats().loaded and time.time() < deadline:
                await asyncio.sleep(0.02)
            assert asr.stats().loaded, asr.stats().error
            asr.feed(chunk)
            asr.feed(chunk)
            asr.feed(chunk)
            asr.flush(chunk)
            while not done.is_set() and time.time() < deadline:
                await asyncio.sleep(0.02)
            asr.stop()
            assert done.is_set(), "mock 云端没有回结果"
            assert seen_headers.get("authorization") == "Bearer test-key", seen_headers
            text = "".join(t for t, _ in got)
            assert text == "你好世界", (text, got)
            assert got[0][0] == "你好世" and got[0][1]["replace"] is True
            assert got[0][1]["tainted"] is False
            assert got[-1][1]["final"] is True
            assert got[-1][1]["replace"] is False
            assert got[-1][1]["tainted"] is False
            assert asr.stats().loaded

    asyncio.run(main())


if __name__ == "__main__":
    test_sentence_delta()
    test_missing_key()
    test_mock_aliyun()
    print("test_cloud_asr: OK")
