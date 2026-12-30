#!/usr/bin/env python3
"""入口：把 HTTP、WebSocket、云端 ASR、对齐拼起来。

端口布局：
    8899  HTTP  —— 网页、稿件、状态
    8900  WS    —— 上行音频、下行游标
本机调试直接开 http://127.0.0.1:8899/（localhost 算安全上下文）。
线上由 nginx 在 443 做 HTTPS 反代：页面 / 与 WebSocket /ws 都走同一个域名。

跑法：
    python3 server/main.py
    python3 server/main.py --script 稿子.txt   # 预置稿件并锁定
    python3 server/main.py --dry               # 不连接云端 ASR，只调界面/接口
"""
from __future__ import annotations

import argparse
import asyncio
import os
import signal
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import websockets  # noqa: E402
from websockets.asyncio.server import serve  # noqa: E402

from server import protocol as P  # noqa: E402
from server.session import Session, load_config  # noqa: E402
from server.web import WebServer  # noqa: E402

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))


def load_dotenv(path: str) -> None:
    """最小 .env 读取：KEY=VALUE，只补齐环境里没有的项。"""
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if k and k not in os.environ:
                    os.environ[k] = v
    except OSError:
        pass


def banner(sess: Session, http: WebServer, ws_port: int) -> None:
    h = sess.cfg["http"]
    prov = sess.cfg.get("asr", {}).get("provider", "aliyun")
    print()
    print("=" * 68)
    print(f"  AI 实时跟读提词器（ASR: {prov}）")
    print("=" * 68)
    print(f"  本机提词页  http://127.0.0.1:{h['port']}/")
    print(f"  WebSocket   ws://127.0.0.1:{ws_port}/")
    print("  线上访问    https://<服务器公网IP>/  （nginx 443 → 8899 / /ws → 8900）")
    print(f"  ASR         {prov} / {sess.cfg['asr'].get('model', '')}"
          f"（chunk {sess.cfg['audio']['chunk_ms']}ms）")
    print(f"  稿件        {'已锁定 ' + str(len(sess.script_text)) + ' 字' if sess.script_text else '等网页端粘贴'}")
    print("=" * 68)
    print("  Ctrl+C 停止")
    print()


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=os.path.join(ROOT, "config.json"))
    ap.add_argument("--script", default="", help="预置稿件文件（会锁定，不被网页覆盖）")
    ap.add_argument("--dry", action="store_true", help="不连接云端 ASR，只调界面")
    args = ap.parse_args()

    load_dotenv(os.path.join(ROOT, ".env"))
    cfg = load_config(args.config)

    sess = Session(cfg, allow_asr=not args.dry)
    if args.script:
        with open(args.script, encoding="utf-8") as fh:
            info = sess.set_script(fh.read(), locked=True)
        print(f"已预置稿件：{info['chars']} 字 / {len(info['clauses'])} 句")

    loop = asyncio.get_running_loop()
    sess.bind_loop(loop)

    http = WebServer(sess, cfg["http"]["host"], cfg["http"]["port"])
    if not http.start():
        return 1

    if not args.dry:
        sess.start()
    else:
        print("（--dry：不连接云端 ASR，收音频也不会有识别结果）")

    async def handler(ws) -> None:
        q = sess.subscribe()
        peer = getattr(ws, "remote_address", None)

        async def pump() -> None:
            try:
                while True:
                    await ws.send(await q.get())
            except (websockets.ConnectionClosed, asyncio.CancelledError):
                pass

        task = asyncio.create_task(pump())
        try:
            await ws.send(P.dumps(P.hello_ack(
                cfg["asr"]["model"],
                sess.asr.stats().device or cfg["asr"].get("provider", "aliyun"),
                cfg["audio"]["chunk_ms"])))
            if sess.script_text and sess.index:
                await ws.send(P.dumps(P.script_ack(
                    sess.script_text, len(sess.script_text),
                    [{"i": i, "start": c.start, "end": c.end, "text": c.text,
                      "normStart": sess.index.clause_start_norm(i),
                      "normEnd": (sess.index.clause_start_norm(i + 1)
                                  if i + 1 < len(sess.index.clauses)
                                  else len(sess.index.norm))}
                     for i, c in enumerate(sess.index.clauses)])))
            await ws.send(P.dumps(sess.state_msg()))

            async for msg in ws:
                if isinstance(msg, (bytes, bytearray, memoryview)):
                    sess.feed_pcm(bytes(msg))
                    continue
                kind, payload = P.parse_up(msg)
                if kind == P.UP_HELLO:
                    print(f"手机接入 {peer}")
                elif kind == P.UP_SCRIPT:
                    if sess.script_locked:
                        await ws.send(P.dumps(P.error_msg("稿件已锁定，忽略网页推送")))
                        continue
                    info = sess.set_script(str(payload.get("text", "")))
                    sess.broadcast(P.script_ack(info["text"], info["chars"],
                                                info["clauses"]))
                    print(f"收到稿件 {info['chars']} 字 / {len(info['clauses'])} 句")
                elif kind == P.UP_RESET:
                    m = sess.reset_position(int(payload.get("clause", 0) or 0))
                    if m:
                        sess.broadcast(m)
                elif kind == P.UP_SEEK:
                    m = sess.seek_position(int(payload.get("p", 0) or 0))
                    if m:
                        sess.broadcast(m)
                elif kind == P.UP_RESUME:
                    sess.resume_reading()
                elif kind == P.UP_END:
                    sess.end_utterance()
                elif kind == P.UP_PING:
                    await ws.send(P.dumps({"t": P.DOWN_PONG,
                                           "ts": payload.get("ts", 0)}))
        except websockets.ConnectionClosed:
            pass
        finally:
            task.cancel()
            sess.unsubscribe(q)

    sock = cfg["ws"]
    async with serve(handler, sock["host"], sock["port"],
                     ping_interval=20, ping_timeout=20,
                     max_size=4 * 1024 * 1024):
        banner(sess, http, sock["port"])
        stop = loop.create_future()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, lambda: stop.done() or stop.set_result(None))
            except NotImplementedError:
                pass
        try:
            await stop
        except asyncio.CancelledError:
            pass

    print("\n正在收尾……")
    http.stop()
    sess.stop()
    print("已停止")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except KeyboardInterrupt:
        sys.exit(0)
