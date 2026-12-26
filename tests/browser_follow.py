"""Chrome 横屏回归。只启动本地静态页，不访问语音服务。"""
import sys
from pathlib import Path
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from server.session import Session, load_config
from server.web import WebServer


def check(page, url, script):
    errors = []
    page.on("pageerror", lambda err: errors.append(str(err)))
    page.goto(url, wait_until="networkidle")
    page.evaluate("""script => {
        document.querySelector('#edit').style.display='none';
        document.body.classList.add('bar-hidden');
        document.documentElement.style.setProperty('--fs','52px');
        const p = window.track = new Prompter({}, {lines: document.querySelector('#lines')});
        p.loadScript(script.text, script.clauses);
        p.onLevel(-90); p.onLevel(-15); p.onLevel(-15);
        window.seek = n => {
            p.onCursor({p:n, frozen:false});
            p.resetSpeed();
            for(let i=0;i<45;i++) p.render(false);
        };
        seek(1);
    }""", script)
    page.wait_for_timeout(320)
    def current():
        return page.locator(".cur").bounding_box()
    a = current()
    page.evaluate("seek(17)")
    page.wait_for_timeout(320)
    b = current()
    print("within clause", a, b)
    assert a["height"] >= 140 and a["y"] - b["y"] > 68, (a, b)
    assert page.locator(".cur").count() == 1
    assert 65 <= b["y"] + 111 <= 208
    for mirror in ["vmirror", "hmirror"]:
        page.evaluate("""name => {
            document.body.classList.toggle(name);
            track.measure(); track.scrollTo(track.curIdx, false);
        }""", mirror)
        assert abs(current()["y"] + b["y"] + b["height"] - 390) < 2
    page.evaluate("""() => {
        document.body.classList.remove("vmirror", "hmirror");
        document.documentElement.style.setProperty('--fs','30px');
        track.measure(); track.scrollTo(track.curIdx, false);
        track.onCursor({p:36, reacquired:true, frozen:false});
    }""")
    c = current()
    print("after seek", c)
    assert 0.29 < (c["y"]+c["height"]/2)/390 < 0.46
    assert page.locator('.cur ~ .cl').nth(1).bounding_box()['y'] + 52 <= 390
    page.evaluate("track.onCursor({p:3,rewound:true,frozen:false})")
    assert page.locator('.done').count() == 0
    assert not errors, errors


if __name__ == '__main__':
    sess = Session(load_config(ROOT / "config.json"), allow_asr=False)
    script = sess.set_script("只要把你的想法说清楚就可以让它帮你做事。把这些资料导入。现在就来看看效果。换一个例子。打开你电脑上的终端。接着输入命令。最后回到页面。")
    web = WebServer(sess, port=0, verbose=False)
    assert web.start()
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", headless=True)
            check(browser.new_page(viewport=dict(width=844,height=390)),
                  f"http://127.0.0.1:{web._httpd.server_port}", script)
            browser.close()
    finally:
        web.stop()
    print("browser_follow: OK")
