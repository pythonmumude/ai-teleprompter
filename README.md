# AI 实时跟读提词器（云端 ASR · 单页版）

手机横屏用的网页提词器：**粘贴口播稿 → 自动开始提词**，说话时云端实时识别，
当前正在读的**整句标黄**，停顿就停、读到哪亮到哪。

- 识别引擎：**阿里云百炼 Fun-ASR-Realtime**（流式 WebSocket）
- 屏幕只显示**稿件原文**；识别文本只用来定位，同音错字不会被显示出来
- 只申请**麦克风**；不录像、不请求摄像头
- 不用本地模型，2 核 2G 的轻量服务器就能跑

## 页面功能（就这些）

- 粘贴稿件 → 自动开始提词（换稿：刷新页面后重新粘贴）
- **字号**滑杆
- **行间距**滑杆
- **字号与行距互相独立**：行距是字号之外固定多少 px 空白（默认 22px），
  调字号不会改行距，调行距也不会改字号
- **上下镜像**、**左右镜像**（两个独立开关）
- **对齐**：左对齐 / 居中
- **重来**：回到第一句，重建云端识别任务
- 开始朗读后顶部设置栏自动收起，**点屏幕**再出现，5 秒无操作后再次收起
- 已读句变暗、未读句灰白、当前句整句黄色加粗，按实际换行连续滚动，阅读位置以可视区域上方约 37% 为目标
- **自动暂停/省费用**：连续 30 秒没有读到新口播、单次到 15 分钟、页面切后台、
  或页面断开 ≥1.5 秒 → 自动关麦克风 + 关阿里云会话；页面出现「继续」按钮，
  点一下从当前位置接着读（不重置稿件与进度）

## 快速开始（本机）

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# 方式一：环境变量
export DASHSCOPE_API_KEY=sk-xxxx
export ALIYUN_ASR_WORKSPACE=你的业务空间ID   # 用百炼新域名时必须
./run.sh

# 方式二：写项目根 .env（不进 git）
cp deploy/.env.example .env    # 填 Key / Workspace
./run.sh
```

打开 <http://127.0.0.1:8899/>（本机 localhost 算安全上下文，可以用麦克风）。

- `./run.sh --dry`：只起网页，不连云端 ASR（调界面用）
- `./run.sh --script 稿子.txt`：预置并锁定稿件

**环境变量**

| 变量 | 作用 |
|---|---|
| `DASHSCOPE_API_KEY` | 阿里云百炼 API Key（必填） |
| `ALIYUN_ASR_WORKSPACE` | 业务空间 ID。设置后自动用 `wss://<id>.cn-beijing.maas.aliyuncs.com/api-ws/v1/inference` |
| `ALIYUN_ASR_URL` | 直接覆盖 WebSocket endpoint（优先级最高） |

> 阿里云文档的新接口地址是 `wss://{WorkspaceId}.cn-beijing.maas.aliyuncs.com/api-ws/v1/inference`
> （`dashscope.aliyuncs.com` 是旧地址，仍兼容但不推荐）。控制台「业务空间」里能看到 Workspace ID；
> 也可以把控制台给你的 Base URL 填进 `ALIYUN_ASR_URL`（会按 `wss://域名/api-ws/v1/inference` 处理，需要自己写全）。

## 本地联调（不需要真实 Key）

仓库自带一个 mock 云端 ASR（`tools/mock_asr.py`）：收到音频就按稿子顺序模拟返回识别结果。

```bash
# 终端 1
python3 tools/mock_asr.py --port 8765 --text "第一句话在这里，第二句话也在这里，第三句话测试一下。"

# 终端 2
DASHSCOPE_API_KEY=dummy ALIYUN_ASR_URL=ws://127.0.0.1:8765 python3 server/main.py
```

浏览器打开 <http://127.0.0.1:8899/>，粘贴一段稿子，应看到三句依次变黄。
（mock 不识别真实语音，只按收到的音频节奏推进。）

## 服务器部署（华为云 · 无域名自签 HTTPS）

`deploy/` 下有现成文件：

- `gen-certs.sh <服务器IP> <证书目录>`：生成自签 CA + 带 IP SAN 的服务器证书
- `nginx-ai-teleprompter.conf`：443 端口 HTTPS + `/ws` 反代（放到 `/www/server/panel/vhost/nginx/ai-teleprompter.conf`）
- `ai-teleprompter.service`：systemd 服务（`/opt/ai-teleprompter`）
- `.env.example`：Key 模板

> 证书说明：CA 证书必须带 `basicConstraints=critical,CA:TRUE` 和
> `keyUsage=critical,keyCertSign,cRLSign`，否则手机不信任、WSS 校验也会失败。
> 脚本检测到旧证书缺扩展会自动备份到 `certs/old-<时间戳>/` 再重签。
> **重签后手机需要删除旧的描述文件，重新安装并信任新的 `ca.crt`。**

部署步骤：

```bash
# 服务器上（root）
useradd --system --home-dir /opt/ai-teleprompter --shell /usr/sbin/nologin teleprompter || true
# 把项目同步到 /opt/ai-teleprompter
python3 -m venv /opt/ai-teleprompter/.venv
/opt/ai-teleprompter/.venv/bin/pip install -r /opt/ai-teleprompter/requirements.txt
bash /opt/ai-teleprompter/deploy/gen-certs.sh <公网IP> /opt/ai-teleprompter/certs
# 写 .env（DASHSCOPE_API_KEY / ALIYUN_ASR_WORKSPACE）
cp /opt/ai-teleprompter/deploy/ai-teleprompter.service /etc/systemd/system/
cp /opt/ai-teleprompter/deploy/nginx-ai-teleprompter.conf /www/server/panel/vhost/nginx/ai-teleprompter.conf
nginx -t && nginx -s reload
systemctl daemon-reload && systemctl enable --now ai-teleprompter
```

**手机使用（无域名）**：

1. 手机浏览器打开 `http://<公网IP>/ca.crt` 之前的引导页：实际直接打开 `https://<公网IP>/ca.crt`
   （第一次会提示证书不受信任，选择继续访问）→ 下载描述文件
2. 设置 → 已下载描述文件 → 安装
3. 设置 → 通用 → 关于本机 → 证书信任设置 → 打开对「AI Teleprompter Local CA」的完全信任
4. 打开 `https://<公网IP>/` → 粘贴稿件 → 允许麦克风

## 计费 / 自动停规则

阿里云 Fun-ASR-Realtime 按**音频时长**计费（约 1.188 元/小时）。以前页面一开就一直推流，
静音也算音频，所以会一直扣费。现在的规则在 `config.json` 的 `session` 里：

| 配置 | 默认 | 含义 |
|---|---|---|
| `idle_stop_s` | 30 | 连续多久没有识别到新的口播文字就自动暂停（纯标点、环境噪声不算） |
| `max_session_s` | 900 | 单次连续朗读最长 15 分钟；到点自动暂停（点「继续」重新计时） |
| `no_audio_s` | 10 | 多久没收到音频帧（麦克风停了/页面死了）就自动暂停 |

- 暂停时：前端停麦克风、关 WS；后端给阿里云发 `finish-task` 并关闭连接；
  **暂停后收到的音频会被直接忽略，必须用户点「继续」（发 `resume`）才会重新建立云端会话**。
- 切后台/锁屏也会立即暂停；页面断开连接后 1.5 秒后端也会关云端会话。
- 没点开始、或暂停之后：不会建立阿里云连接，也不会产生音频费用。
- 本地可把 `idle_stop_s` 调小做测试（如 2 秒）。

## 架构

```
手机浏览器（https）              华为云服务器（2C2G）                阿里云百炼
 麦克风 → AudioWorklet 16k ──wss──▶ server/main.py :8900 ──wss──▶ Fun-ASR-Realtime
 整句黄色高亮 ◀──cursor JSON──── server/align.py 拼音模糊对齐 ◀──partial 文本──┘
 单页 UI（字号/行距/镜像/对齐）  ◀── HTTP 8899（nginx 443 反代）
```

```
server/
  main.py       入口：HTTP + WebSocket + 会话
  session.py    稿件/对齐/音频门控/广播
  align.py      拼音模糊对齐（单调指针、跳读重定位、回读确认）
  cloud_asr.py  阿里云 Fun-ASR-Realtime WebSocket 适配器（增量 / 修订替换）
  audio.py      16k 缓冲 + 电平/静音门控
  web.py        静态页 + /api/*
  protocol.py   WS 消息格式
web/
  index.html    单页提词器
  prompt.js     渲染/外推/整句高亮/滚动
  capture.js    麦克风采集 + WS + 重连
  pcm-worklet.js 重采样 16k + 100ms 打包
deploy/         systemd / nginx / 自签证书脚本
tools/mock_asr.py 本地 mock 云端 ASR（无 Key 联调用）
tests/          test_align.py（对齐单测）、test_cloud_asr.py（适配器 mock 单测）
```

## 2026-12-26 更新记录（连续跟随 + 弱声与回读修复）

- **连续平滑跟随**：仍用阿里云 Fun-ASR-Realtime，保持 100ms 音频帧、整句黄色高亮、原有控件和自动暂停计费规则。正常朗读时按实际换行和行内进度平滑上移，显著跳读或回读立即切到匹配末端。
- **自适应弱声门控与冻结兜底**：
  - 将自适应静音门限下限 `gate_floor_min_db` 从 `-50 dBFS` 调整为 `-65 dBFS`，适配手机在拍摄距离下约 `-56 dBFS` 的弱声口播，同时在 `-80 dBFS` 静默底噪下保持稳定冻结。
  - 前端冻结态增加连续可信非最终匹配兜底（需连续 ≥2 条非低置信、音频时间戳向前的非最终结果，且关闭预测预读），同时保留冻结期间收到的有效回读方向，避免恢复后被单调 `Math.max` 吞掉。
  - 后端在云端持续吐出带递增时间戳的非最终有效文本时清零 `_quiet_ms`，防止弱声闪烁误触发 800ms 停顿切分导致 2–3 秒定位迟到；并在修订后补充 ≥6 字全文唯一前向匹配兜底。
- **快速回读（含同音容错与跨全文回退）**：
  - `_anchor` 新增 6 字以上拼音唯一后缀匹配，容忍云端同音错字，支持跨全文距离立即回读，且不再被短精确后缀提前截断。
  - 模糊回读支持最新 10 字尾巴评分、跨相邻分句累积投票，以及连续低置信时放开全稿前向搜索；同句修订若已精确切出新尾巴则不再锁死回读，同时保留缩短/旧句不误回退保护。
- **节奏与预读**：`config.json` 中 `prompt.velocity_window_ms` 默认 `1500`，预读随语速变化，受 `max_lead_ms`（620ms）和 `max_lead_chars`（6 字）双重限制；阅读位置由 `anchor_fraction`（0.37）控制。

## 本地验证

```bash
python3 -B server/audio.py
python3 -B tests/test_align.py
python3 -B tests/test_cloud_asr.py
python3 -B tests/test_session_lifecycle.py
python3 -B -m unittest discover -s tests -p test_follow.py
node --test tests/test_motion.cjs
python3 -B tests/browser_follow.py  # 需本地 Chrome 和 Python Playwright
```

以上测试均不调用付费识别（当前已覆盖 51 项对齐断言、18 项跟读/修订/回读回归、9 项前端运动与弱声冻结测试、模拟云端协议、会话生命周期与无头 Chrome 横屏实测）。

## 说明

- 阿里云 Fun-ASR-Realtime 计费：官方页面价约 **1.188 元/小时**（北京，2026-12 查询）。
- 旧版本的本地 FunASR 模式、录像、摄像头、电脑麦克风、提词带拖拽已全部移除。
