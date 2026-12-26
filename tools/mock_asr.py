#!/usr/bin/env python3
"""本地 mock 的阿里云 Fun-ASR-Realtime WebSocket 服务（只用于开发自测）。

它不识别真实语音：只要收到音频帧，就按 --text 稿件的句子顺序，
模拟云端返回 partial/final 结果（格式与阿里云一致）。
用来在没有 API Key 时验证「音频上行 → 云端协议 → 增量文本 → 对齐 → 高亮」整条链路。

用法：
    python3 tools/mock_asr.py --port 8765 --text "第一句。第二句。第三句。"
然后启动主服务：
    DASHSCOPE_API_KEY=dummy ALIYUN_ASR_URL=ws://127.0.0.1:8765 \
        python3 server/main.py
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys

from websockets.asyncio.server import serve


def split_sentences(text: str) -> list[str]:
    parts = re.split(r"[，。！？；、,.!?;\n]+", text)
    return [p.strip() for p in parts if p.strip()]


class MockState:
    def __init__(self, sentences: list[str], interval_frames: int) -> None:
        self.sentences = sentences
        self.interval_frames = interval_frames


async def handler(ws, state: MockState) -> None:
    task_id = ""
    try:
        raw = await ws.recv()
        msg = json.loads(raw)
        task_id = (msg.get("header") or {}).get("task_id", "")
        print(f"[mock] run-task {task_id[:8]} model={(msg.get('payload') or {}).get('model')}")
        await ws.send(json.dumps({"header": {"event": "task-started", "task_id": task_id},
                                  "payload": {}}))
    except Exception as exc:  # noqa: BLE001
        print("[mock] handshake failed:", exc)
        return

    frames = 0
    idx = 0
    shown = 0
    finished_sent = False
    try:
        async for m in ws:
            if isinstance(m, (bytes, bytearray)):
                frames += 1
                # 每 interval_frames 帧（默认 8 → 800ms）往前吐一点
                if frames % state.interval_frames != 0:
                    continue
                if idx >= len(state.sentences):
                    continue
                sent = state.sentences[idx]
                if not finished_sent:
                    # 先发 1~3 次中间结果，逐步加长
                    if shown < len(sent):
                        shown = min(len(sent), shown + max(1, len(sent) // 3))
                    partial = sent[:shown]
                    await ws.send(json.dumps({
                        "header": {"event": "result-generated", "task_id": task_id},
                        "payload": {"output": {"sentence": {
                            "sentence_id": idx + 1, "text": partial,
                            "sentence_begin": shown == 0,
                            "sentence_end": False, "heartbeat": False,
                        }}},
                    }, ensure_ascii=False))
                    if shown >= len(sent):
                        finished_sent = True
                else:
                    await ws.send(json.dumps({
                        "header": {"event": "result-generated", "task_id": task_id},
                        "payload": {"output": {"sentence": {
                            "sentence_id": idx + 1, "text": sent,
                            "sentence_end": True, "heartbeat": False,
                        }}},
                    }, ensure_ascii=False))
                    print(f"[mock] final: {sent}")
                    idx += 1
                    shown = 0
                    finished_sent = False
            else:
                j = json.loads(m)
                action = (j.get("header") or {}).get("action")
                if action == "finish-task":
                    await ws.send(json.dumps({"header": {"event": "task-finished",
                                                         "task_id": task_id},
                                              "payload": {}}))
                    return
    except Exception as exc:  # noqa: BLE001
        print("[mock] connection closed:", type(exc).__name__)


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--text", default="第一句话在这里，第二句话也在这里，第三句话测试一下。")
    ap.add_argument("--interval-frames", type=int, default=8)
    args = ap.parse_args()
    state = MockState(split_sentences(args.text), max(1, args.interval_frames))
    print(f"[mock] listening ws://{args.host}:{args.port} sentences={state.sentences}")
    async with serve(lambda ws: handler(ws, state), args.host, args.port,
                     max_size=8 * 1024 * 1024):
        await asyncio.Future()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        sys.exit(0)
