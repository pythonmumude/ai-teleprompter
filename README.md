# AI 实时跟读提词器（纯云端流式 ASR · 单页版）

一款为**手机横屏 / 桌面口播拍摄**打造的 AI 实时跟读提词器：**粘贴口播稿 → 开口即跟读**。  
说话时通过**云端实时流式语音识别（阿里云百炼 Fun-ASR-Realtime）**听你说到哪，当前正在读的**整句标黄**，停口就停、快读快跟、跳读回读立刻切位。

- **纯云端实时转录**：直接调用阿里云百炼 `Fun-ASR-Realtime` 流式 WebSocket，**无需本地模型、无需 GPU**，任何普通电脑或 2 核 2G 轻量云服务器都能流畅运行
- **原文隔离显示**：云端识别文本只用来做位置定位，**屏幕上永远只显示你的稿件原文**，同音错字绝不上屏
- **极简专注录制**：只申请麦克风权限（不录像、不占摄像头），开始朗读后自动隐藏顶栏
- **灵活部署**：支持直接部署在**本地电脑**，也支持部署在**云服务器**随时随地手机打开即拍

---

## 1. 解决了哪些问题？

在真实手机口播与提词器拍摄中，传统提词器和早期跟读方案有 6 个高频痛点，本项目逐一进行了针对性解决：

| 痛点 | 传统方案 / 常见坑 | 本项目的解决效果 |
|---|---|---|
| **匀速滚动脱节** | 传统提词器按固定速度滚动，语速一快一慢、临场停顿或喝水就会跑偏，只能频繁手动暂停调速 | **语音驱动进度**：停口自动冻结，开口立即跟随，按实际语速平滑推进 |
| **识别错字干扰视线** | 直接把 ASR 识别文字渲染到屏幕上，专业名词/同音错字会让主播越看越乱 | **识别与显示解耦**：识别流只用于锚定稿件坐标，屏幕 100% 保持原稿文字 |
| **手机远距弱声导致「画面冻结」** | 手机架在三脚架或提词器分光镜后，正常说话电平仅约 `-56 dBFS`（环境底噪约 `-81 dBFS`），常规 `-50 dBFS` 静音门限会把 80% 以上的口播误判为静音，画面死锁不动 | **自适应弱声门控 + 连续证据兜底**：门限下探至 `-65 dBFS` 并动态贴合底噪，远距轻声口播稳定检出，绝不死锁 |
| **弱声闪烁引发 2~3 秒定位滞后** | 门限边缘偶发抖动会反复误触发停顿切分、清空对齐缓冲，导致云端已识别出整句但画面滞后两三秒才跳 | **云端活跃清零静音计时 + 前向唯一短语追赶**：只要云端持续产出递增时间戳的有效识别文本就不误切停顿，长句一出口立刻追上 |
| **读错回读 / 跨句跳读不立刻跳** | 念错重来或往回跳几句时，单调推进指针或云端同音错字会挡住回退，画面停在原处 | **全稿拼音唯一匹配 + 模糊回读投票**：支持带同音错字的跨全文立即回读，并保留冻结期回读方向不被吞掉 |
| **挂机空跑持续扣费** | 云端 ASR 按音频时长计费，拍完忘关网页或长时间停顿会一直推静音流扣费 | **多维度自动停流省费**：30 秒无新口播 / 单次 15 分钟 / 切后台 / 断连 1.5 秒自动关麦并结束云端任务，点「继续」无缝续读 |

---

## 2. 核心解决方案与架构图

整体采用**「浏览器轻量采音 + 服务端双轨对齐 + 云端流式识别」**三段式架构。  
无论你把服务端部署在**本地电脑**还是**云服务器**，语音识别都直接走阿里云百炼云端接口，本地零算力负担。

```mermaid
flowchart LR
    subgraph Client["📱 手机 / 电脑浏览器（单页 Web UI）"]
        Mic["🎙️ 麦克风采集<br/>AudioWorklet 16kHz PCM<br/>100ms 分帧 + 电平检测"]
        Motion["✨ 平滑跟读引擎 (prompt.js)<br/>语速估算 · 受控预读 · 弱声冻结兜底<br/>整句黄色高亮 · 37% 视口锚点"]
    end

    subgraph Server["🖥️ 提词器服务端（本地电脑 或 云服务器均可）"]
        Gateway["🔒 HTTPS / WSS 接入层<br/>本机 localhost / Tailscale / Nginx 443"]
        Session["⚙️ 会话与自适应门控 (session.py / audio.py)<br/>动态底噪门限 -65dB · 自动停流省费"]
        Align["🧭 双轨对齐引擎 (align.py)<br/>字面 + 拼音模糊对齐<br/>前向唯一追赶 · 全稿同音回读"]
        Adapter["🔌 云端 ASR 适配器 (cloud_asr.py)<br/>流式推流 · 增量/修订边界切分"]
    end

    subgraph Cloud["☁️ 阿里云百炼云端 ASR"]
        ASR["Fun-ASR-Realtime<br/>流式 WebSocket 实时识别"]
    end

    Mic -- "WSS 二进制 16k PCM (100ms/帧)" --> Gateway
    Gateway --> Session
    Session -- "有效语音帧" --> Adapter
    Adapter -- "WSS 音频流" --> ASR
    ASR -- "实时 partial / final 识别文本" --> Adapter
    Adapter -- "增量与修订快照 + 音频时间戳" --> Align
    Align -- "cursor JSON (位置/置信度/回读状态)" --> Gateway
    Gateway -- "WSS 下行游标" --> Motion
    Mic -. "本地 100ms 电平 (快速停顿检测)" .-> Motion
```

---

## 3. 如何保证每一次口播都能顺滑？

提词器“顺不顺滑”取决于五个环节的协同配合，本项目在每个环节都做了工程兜底和自动化回归验证：

### ① 自适应弱声门控（适配近讲与三脚架远距）
- 实时统计过去 30 帧（3 秒）的环境底噪，以「底噪 + 9 dB 裕度」动态计算语音门限，地板下探至 **`-65 dBFS`**（上限 `-32 dBFS`）。
- 实测在手机架设拍摄距离下：静默底噪约 `-81 dBFS`（稳稳冻结不乱滚），正常说话约 `-56 dBFS`（检出率稳定保持在 76%+）。
- iOS 端显式开启系统 AGC（自动增益），桌面端关闭，避免 iPhone 原始麦电平过低收不到声。

### ② 防误停顿与冻结态双保险
- **后端防误切**：当人声刚好在门限边缘闪烁时，只要云端仍在持续返回带递增 `audio_ms` 的非最终有效识别文本，后端会自动清零静音计时（`_quiet_ms`），不会误触发 800ms 停顿切分而清空上下文。
- **前端可信证据解冻**：即使前端电平门限短暂判停进入冻结，只要连续收到 **≥2 条**非最终、非低置信、滞后 ≤1000ms 且音频时间戳向前推进的有效游标，前端会关闭预读（`lead = 0`）并直接同步到已确认位置；迟到的 `final` 句尾、低置信碎片或真实停顿绝不会误解冻。

### ③ 三层对齐策略：正常跟读 · 跳读追赶 · 同音快速回读
- **正常跟读（窗口模糊对齐）**：将稿件与识别流同时归一化并转拼音，在当前位置附近窗口内综合字面与拼音相似度打分，天然免疫同音错字、漏字、多字、口癖和阿拉伯数字/汉字数字混读。
- **跳读快速追赶**：句尾出现 **≥6 字**且在全稿唯一的片段并位于当前位置前方时，直接一步追上，告别 2~3 秒的慢慢爬行；连续失配时自动放宽搜索窗口。
- **跨全文快速回读**：
  - 优先尝试 **≥6 字全稿唯一拼音后缀**匹配，即使云端把回读的句子识别出同音错字，也能跨任意距离**立刻跳回**；
  - 其余场景通过最新 10 字尾巴模糊打分 + 跨相邻分句累积投票确认回读，既防误跳又保证念错重来时迅速响应；
  - 冻结期间收到的有效回读方向会被保留，恢复后直接回调位置，不会被单调递增逻辑吞掉。

### ④ 语速自适应预读与视觉锚定
- 按 1500ms 滑动窗口实时估算当前语速（`1.0 ~ 12.0 字/秒`），结合受控预读量（同时受 `max_lead_ms = 620ms` 与 `max_lead_chars = 6 字` 双重封顶），抵消网络与流式识别的天然延迟，让高亮刚好领跑视线半步、绝不乱飙。
- 视口按实际换行连续滚动，阅读基线稳定锚定在屏幕上方 **37%**（贴近手机横屏前置镜头位置，减少眼神偏移）。

### ⑤ 严格省费的自动暂停机制
- 阿里云 `Fun-ASR-Realtime` 按音频时长计费（约 **1.188 元/小时**，以官方最新定价为准）。
- 以下任意条件触发时，**前端立即关麦 + 后端向阿里云发送 `finish-task` 并断开连接**，绝不空跑扣费：
  - 连续 **30 秒**未识别到新口播文字（纯标点/环境噪声不计）
  - 单次连续朗读达到 **15 分钟**（点「继续」重新计时）
  - 超过 **10 秒**未收到音频帧、页面切后台/锁屏、或断连超过 **1.5 秒**
- 暂停后画面保留稿件与当前进度，点击「**继续**」即可从当前句接着读。

---

## 4. 安装与使用

### 第零步：准备阿里云百炼凭证（两种部署方式共用）

1. 登录 [阿里云百炼控制台](https://bailian.console.aliyun.com/)，开通 **Fun-ASR 实时语音识别（`fun-asr-realtime`）**。
2. 获取 **API Key**（`DASHSCOPE_API_KEY`）和控制台「业务空间」里的 **Workspace ID**（`ALIYUN_ASR_WORKSPACE`）。
3. 克隆本项目：

```bash
git clone https://github.com/pythonmumude/ai-teleprompter.git
cd ai-teleprompter
```

4. 创建 Python 虚拟环境并安装依赖（仅 3 个轻量包，几秒装完）：

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

5. 配置 `.env`（该文件已被 `.gitignore` 忽略，**切勿提交到仓库**）：

```bash
cp deploy/.env.example .env
chmod 600 .env
```

编辑 `.env`，填入你的凭证：

```ini
DASHSCOPE_API_KEY=sk-你的百炼APIKey
ALIYUN_ASR_WORKSPACE=你的业务空间ID
# 如需手动指定完整 WebSocket 地址，可取消下行注释（优先级最高）：
# ALIYUN_ASR_URL=wss://{WorkspaceId}.cn-beijing.maas.aliyuncs.com/api-ws/v1/inference
```

---

### 方案一：部署在本地电脑（适合桌面口播 / 居家 Wi-Fi 拍摄）

无需购买服务器，直接在你自己的 macOS / Linux / Windows 电脑上启动服务即可。

#### 1. 启动服务

```bash
./run.sh
# Windows 或不用 bash 可直接运行：
# .venv/bin/python server/main.py
```

常用启动参数：
- `./run.sh`：正常启动（HTTP `:8899` + WebSocket `:8900`，连阿里云实时识别）
- `./run.sh --dry`：只起网页不连云端 ASR（纯调界面用）
- `./run.sh --script 稿子.txt`：预置稿件并锁定（网页端不可覆盖）

#### 2. 打开使用

- **在电脑浏览器直接使用（最简单，零配置）**：  
  直接访问 <http://127.0.0.1:8899/>（`127.0.0.1` / `localhost` 属于浏览器安全上下文，可直接调用麦克风）。

- **用手机连接本地电脑使用（必须走 HTTPS）**：  
  > iOS Safari 和 Android Chrome 强制要求安全上下文：直接访问 `http://192.168.x.x:8899` 时浏览器会直接禁用麦克风权限，必须通过 HTTPS 访问。

  提供两种把本地电脑变成 HTTPS 的方法（任选其一）：

  - **方法 A：Tailscale Serve（最省心，免装自签证书，支持异地访问）**  
    电脑和手机都安装并登录同一个 [Tailscale](https://tailscale.com/) 账号，在电脑终端执行两条映射命令：
    ```bash
    tailscale serve --bg --set-path / http://127.0.0.1:8899
    tailscale serve --bg --set-path /ws http://127.0.0.1:8900
    ```
    查看映射地址（`tailscale serve status`），手机浏览器直接打开 `https://<你的电脑名>.<tailnet>.ts.net/` 即可使用，全程有效 HTTPS 证书，无需手动装描述文件。

  - **方法 B：局域网自签 HTTPS（Nginx / Caddy 反代）**  
    用自带脚本为电脑局域网 IP 签发自签 CA 与证书：
    ```bash
    bash deploy/gen-certs.sh <电脑局域网IP> ./certs
    ```
    参考 `deploy/nginx-ai-teleprompter.conf` 用本地 Nginx 反代 443 端口到 `127.0.0.1:8899`（`/`）与 `127.0.0.1:8900`（`/ws`），然后手机安装并信任 `ca.crt` 即可访问 `https://<电脑局域网IP>/`。

---

### 方案二：部署在云服务器（适合随时随地手机打开即拍）

2 核 2G 轻量云服务器即可轻松运行（实测常驻内存约 ~100 MiB，空闲 CPU 负载接近 0）。  
仓库 `deploy/` 目录下已准备好全套生产配置（systemd 服务、Nginx 反代模板、自签证书脚本）。

#### 1. 安装运行环境

```bash
# 服务器上以 root 执行
useradd --system --home-dir /opt/ai-teleprompter --shell /usr/sbin/nologin teleprompter || true

# 将项目上传/克隆到 /opt/ai-teleprompter
cd /opt/ai-teleprompter
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# 配置密钥（仅本机可读）
cp deploy/.env.example .env
# 编辑 .env 填入 DASHSCOPE_API_KEY 与 ALIYUN_ASR_WORKSPACE
chown teleprompter:teleprompter .env && chmod 600 .env
```

#### 2. 配置 HTTPS（无域名自签证书 / 有域名二选一）

- **无域名（直接用公网 IP + 自签 CA）**：
  ```bash
  bash /opt/ai-teleprompter/deploy/gen-certs.sh <服务器公网IP> /opt/ai-teleprompter/certs
  ```
  > 证书脚本会自动写入 `CA:TRUE` 与 `keyCertSign` 扩展，确保 iOS / Android 能够信任证书并正常建立 WSS 连接。

- **有域名**：将 Nginx 配置里的 `server_name` 和证书路径替换为你自己的域名及 Let's Encrypt / 云厂商 SSL 证书即可，手机端无需安装 `ca.crt`。

#### 3. 配置 Nginx 反代与 systemd 开机自启

```bash
# Nginx 反代配置（路径按你的系统调整，如 /etc/nginx/conf.d/ 或宝塔 /www/server/panel/vhost/nginx/）
cp /opt/ai-teleprompter/deploy/nginx-ai-teleprompter.conf /etc/nginx/conf.d/ai-teleprompter.conf
nginx -t && nginx -s reload

# 启动并设置开机自启
cp /opt/ai-teleprompter/deploy/ai-teleprompter.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now ai-teleprompter
systemctl status ai-teleprompter
```

> 确保云安全组和防火墙已放行 **443/TCP**（不需要对外暴露 8899 和 8900）。

#### 4. 手机首次使用（无域名自签证书时）

1. 手机浏览器打开 `https://<服务器公网IP>/ca.crt`（首次提示不安全点「继续访问」），下载 CA 描述文件。
2. **iOS**：`设置 → 已下载描述文件 → 安装`，再进入 `设置 → 通用 → 关于本机 → 证书信任设置`，开启对 `AI Teleprompter Local CA` 的完全信任。
3. 打开 `https://<服务器公网IP>/`（可「添加到主屏幕」像 App 一样全屏打开），粘贴稿件并允许麦克风权限即可开始。

---

## 5. 页面功能与操作

- **粘贴即开读**：在输入框粘贴口播稿自动进入提词并开启识别（换稿直接刷新页面重新粘贴）
- **字号 / 行间距独立滑杆**：行间距是字号之外的固定 px 空白（默认 22px），调字号不会影响行距，调行距也不会影响字号
- **上下镜像 / 左右镜像**：两个独立开关，适配各类提词器分光玻璃
- **对齐方式**：左对齐 / 居中一键切换
- **阅读位置**：原居中阅读 / 顶部阅读一键切换（顶部模式让文案从屏幕上方开始排，当前句贴着顶部往下换行）
- **手动上下滑动**：朗读时也能用手指上下拖动查看文案；松手后以阅读位置那一行为新起点，从那里接着读（自动滚动暂停后重新从新位置跟随）
- **重来**：回到第一句开头，并重建云端识别任务
- **近义句防误跳**：稿中多处出现相似词句时，流式中间结果不会再把画面突然拉到后文的相似句
- **沉浸无打扰**：开始朗读后顶部工具栏自动收起；**轻点屏幕**重新唤出，5 秒无操作再次收起
- **视觉层次**：已读句变暗、未读句灰白、**当前句整句黄色加粗**

---

## 6. 项目目录结构

```text
ai-teleprompter/
├── config.json                  # 门控、对齐、预读、自动停流等核心参数
├── run.sh                       # 一键启动脚本
├── requirements.txt             # 轻量依赖（websockets / numpy / pypinyin）
├── server/
│   ├── main.py                  # 服务入口（HTTP :8899 + WebSocket :8900）
│   ├── session.py               # 会话状态机、音频门控、自动省费停流、游标广播
│   ├── cloud_asr.py             # 阿里云 Fun-ASR-Realtime 流式 WebSocket 适配器
│   ├── align.py                 # 字面+拼音双轨模糊对齐（前向追赶 / 同音回读）
│   ├── audio.py                 # 16k PCM 缓冲与自适应弱声电平门控
│   ├── web.py                   # 静态资源与 /api/* 接口
│   └── protocol.py              # 前后端 WebSocket 消息协议
├── web/
│   ├── index.html               # 单页提词器 UI 与设置面板
│   ├── prompt.js                # 连续平滑跟随、动态预读、弱声冻结兜底、整句高亮
│   ├── capture.js               # 浏览器麦克风采集、AudioWorklet 驱动、WSS 自动重连
│   └── pcm-worklet.js           # 实时重采样至 16kHz 并按 100ms 打包 PCM
├── deploy/
│   ├── .env.example             # 环境变量模板
│   ├── gen-certs.sh             # 自签 CA + IP SAN 证书生成脚本
│   ├── nginx-ai-teleprompter.conf # Nginx 443 HTTPS + /ws 反代配置
│   └── ai-teleprompter.service  # systemd 后台守护配置
├── tools/
│   └── mock_asr.py              # 开发联调用 Mock 云端 ASR（无需真实 Key）
└── tests/                       # 全套离线自动化回归测试（对齐/跟读/前端运动/协议/浏览器）
```

---

## 7. 开发联调与自动化测试（不耗费云端额度）

### 离线 Mock 联调（无需真实 API Key）

```bash
# 终端 1：启动模拟云端 ASR（按音频节奏顺序吐字）
python3 tools/mock_asr.py --port 8765 --text "第一句话在这里，第二句话也在这里，第三句话测试一下。"

# 终端 2：指向本地 mock 端口启动提词器
DASHSCOPE_API_KEY=dummy ALIYUN_ASR_URL=ws://127.0.0.1:8765 python3 server/main.py
```

打开 <http://127.0.0.1:8899/> 粘贴对应文本即可观察整句高亮与滚动。

### 运行全套回归测试

```bash
python3 -B server/audio.py
python3 -B tests/test_align.py
python3 -B tests/test_cloud_asr.py
python3 -B tests/test_session_lifecycle.py
python3 -B -m unittest discover -s tests -p test_follow.py
node --test tests/test_motion.cjs
python3 -B tests/browser_follow.py  # 需本机安装 Chrome 与 Python Playwright
python3 -B tests/browser_manual.py # 横屏手动滑动 / 阅读位置 / 重来（同样只需本机 Chrome）
```

全部测试均在离线环境运行，不调用付费接口。
