"""Chrome 横屏回归：手动滑动查看、阅读位置切换、重来。

用 --dry 启动本地页面（不连云端 ASR、不产生费用），用 Chrome 假麦克风完成
「开始朗读」流程，再真正用鼠标拖动页面验证手势与协议。需要本机 Chrome 和
Python Playwright。
"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = (
    "我们先来看一看这个提词器的功能。这是一段测试文本。第二句话也在这里。"
    "第三句话测试一下。第四句话。第五句话。第六句话。第七句话。"
    "第八句话。第九句话。第十句话。第十一句话。第十二句话。最后一句话结束。"
)


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def main() -> None:
    cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    cfg["http"]["port"] = free_port()
    cfg["ws"]["port"] = free_port()
    tmp = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False,
                                      encoding="utf-8")
    json.dump(cfg, tmp)
    tmp.close()
    proc = subprocess.Popen(
        [sys.executable, "-B", "server/main.py", "--dry", "--config", tmp.name],
        cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    url = f"http://127.0.0.1:{cfg['http']['port']}/"
    try:
        for _ in range(50):
            try:
                urllib.request.urlopen(url, timeout=0.3).read()
                break
            except Exception:
                time.sleep(0.1)
        else:
            raise AssertionError("本地提词器服务未启动")

        def state():
            return json.loads(urllib.request.urlopen(url + "api/state").read())

        def api_reset(clause):
            req = urllib.request.Request(
                url + f"api/session/reset?clause={clause}", method="POST", data=b"")
            urllib.request.urlopen(req).read()

        with sync_playwright() as pw:
            browser = pw.chromium.launch(
                channel="chrome", headless=True,
                args=["--use-fake-ui-for-media-stream",
                      "--use-fake-device-for-media-stream",
                      "--autoplay-policy=no-user-gesture-required"])
            ctx = browser.new_context(
                viewport=dict(width=844, height=390),
                permissions=["microphone"], has_touch=True)
            page = ctx.new_page()
            errors = []
            page.on("pageerror", lambda err: errors.append(str(err)))
            page.goto(url, wait_until="networkidle")
            page.fill("#script", SCRIPT)
            page.wait_for_timeout(150)
            page.click("#startBtn")
            page.wait_for_timeout(800)
            assert page.evaluate("document.body.classList.contains('bar-hidden')")
            assert state()["clauses"] > 10

            # 1) 轻点唤出顶栏；再点隐藏
            page.touchscreen.tap(420, 200)
            page.wait_for_timeout(200)
            assert not page.evaluate(
                "document.body.classList.contains('bar-hidden')")
            page.touchscreen.tap(420, 200)
            page.wait_for_timeout(200)
            assert page.evaluate(
                "document.body.classList.contains('bar-hidden')")

            # 2) 读到中段后，手指上滑查看后文
            api_reset(5)
            page.wait_for_timeout(300)
            before_text = page.locator(".cl.cur").text_content()
            before_p = state()["p"]
            page.mouse.move(420, 280)
            page.mouse.down()
            page.mouse.move(420, 60, steps=10)
            page.mouse.up()
            page.wait_for_timeout(500)
            after_p = state()["p"]
            after_text = page.locator(".cl.cur").text_content()
            assert after_p > before_p, (before_p, after_p)
            assert after_text != before_text, (before_text, after_text)
            # 选中行就是当前标黄句：它应停在阅读区附近，而不是上一句
            box = page.locator(".cl.cur").bounding_box()
            assert box, "应能定位当前句"
            center_anchor = page.evaluate(
                "document.querySelector('#stage').clientHeight * 0.37")
            assert 0 < box["y"] < 390, box
            assert box["y"] < 390, center_anchor

            # 3) 阅读位置：切到顶部阅读，当前句贴着屏幕上方；切回居中
            page.touchscreen.tap(420, 200)
            page.wait_for_timeout(200)
            assert page.locator("#btnAnchor").inner_text() == "阅读:居中"
            page.click("#btnAnchor")
            page.wait_for_timeout(300)
            assert page.locator("#btnAnchor").inner_text() == "阅读:顶部"
            top_box = page.locator(".cl.cur").bounding_box()
            assert top_box and top_box["y"] < 80, top_box
            assert page.evaluate(
                "localStorage.getItem('tp.anchorTop')") == "1"
            page.click("#btnAnchor")
            page.wait_for_timeout(300)
            assert page.locator("#btnAnchor").inner_text() == "阅读:居中"
            center_box = page.locator(".cl.cur").bounding_box()
            assert center_box and center_box["y"] > top_box["y"] + 40, (
                top_box, center_box)

            # 4) 横屏点「重来」：回到第一句，后端指针也归零
            assert state()["p"] > 0
            assert page.locator("#btnRestart").is_visible()
            page.click("#btnRestart")
            page.wait_for_timeout(500)
            assert state()["p"] == 0, state()
            assert "我们先来看一看" in page.locator(".cl.cur").text_content()
            assert not errors, errors
            browser.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
        os.unlink(tmp.name)
    print("browser_manual: OK")


if __name__ == "__main__":
    main()
