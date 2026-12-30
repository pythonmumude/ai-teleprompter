/**
 * 采集端（云端版）：只拿麦克风、降采样成 16k PCM、走 WebSocket 推给服务端。
 *
 * 不再请求摄像头，也不录像 —— 提词器只做「听你说到哪」。
 *
 * 三条硬约束仍然成立：
 * 1) 必须 HTTPS（或 localhost）：非安全上下文下 navigator.mediaDevices 直接不存在。
 * 2) getUserMedia 必须由用户手势同步触发（不要在 await 之后调）。
 * 3) iOS 必须保留 AGC：iPhone 麦克风原始电平极低，关掉后几乎采不到声音。
 */
(function () {
  const IS_IOS = /iPad|iPhone|iPod/.test(navigator.userAgent)
    || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);

  class Capture {
    constructor(cfg, hooks) {
      this.cfg = cfg;
      this.hooks = hooks || {};
      this.stream = null;
      this.audioCtx = null;
      this.worklet = null;
      this.ws = null;
      this.running = false;
      this.wakeLock = null;
      this.settings = {};
      this._reconnect = 0;
      this._wsUrl = "";
      this._script = "";
      this._shouldRun = false;
    }

    // ---------------- 启动（必须在用户手势里同步调用） ----------------

    async start(_videoEl, scriptText) {
      if (this.running) return this.settings;
      this._script = scriptText || "";

      const constraints = {
        audio: {
          echoCancellation: false,
          noiseSuppression: false,
          // iPhone 麦克风原始输出很弱，必须让系统 AGC 放大；桌面可关。
          autoGainControl: IS_IOS,
          channelCount: 1,
        },
      };

      this.stream = await navigator.mediaDevices.getUserMedia(constraints);
      this._shouldRun = true;
      this.running = true;

      const at = this.stream.getAudioTracks()[0];
      this.settings = {
        audio: at ? at.getSettings() : {},
        label: at ? at.label : "",
        mime: "",
      };

      await this._startAudio();
      this._openWs();
      this._keepAwake();
      return this.settings;
    }

    async _startAudio() {
      const AC = window.AudioContext || window.webkitAudioContext;
      this.audioCtx = new AC();
      // iOS 上 AudioContext 常常是 suspended，必须显式 resume
      if (this.audioCtx.state === "suspended") await this.audioCtx.resume();

      const url = new URL("pcm-worklet.js", location.href).href;
      await this.audioCtx.audioWorklet.addModule(url);

      const src = this.audioCtx.createMediaStreamSource(this.stream);
      this.worklet = new AudioWorkletNode(this.audioCtx, "pcm-16k", {
        numberOfInputs: 1, numberOfOutputs: 1, outputChannelCount: [1],
        processorOptions: { targetRate: 16000, frameMs: (this.cfg.audio || {}).frameMs || 100 },
      });
      this.worklet.port.onmessage = (e) => {
        const d = e.data || {};
        if (d.type === "ready") {
          this.settings.worklet = d;
          if (this.hooks.onStatus) {
            this.hooks.onStatus({ kind: "audio-ready",
              text: `采集 ${d.inputRate}Hz → ${d.outputRate}Hz（步长 ${d.step}）` });
          }
          return;
        }
        if (d.type === "pcm") {
          if (this.hooks.onLevel) this.hooks.onLevel(d.dbfs, d.seq);
          this._sendPcm(d.pcm);
        }
      };

      // 必须连到 destination 才会被驱动，但 gain 设 0 ——
      // 不连就没声音处理，连大声就会啸叫，所以中间垫一个静音增益
      const mute = this.audioCtx.createGain();
      mute.gain.value = 0;
      src.connect(this.worklet);
      this.worklet.connect(mute);
      mute.connect(this.audioCtx.destination);
    }

    // ---------------- WebSocket ----------------

    wsUrl() {
      const https = location.protocol === "https:";
      // 经 nginx 反代（HTTPS 默认端口 443，location.port 为空）时，
      // 页面与 WebSocket 同源：https://<host>/ → wss://<host>/ws
      if (https && !location.port) {
        return "wss://" + location.host + "/ws";
      }
      const port = https
        ? ((this.cfg.wsPortPublic) || 8444)
        : ((this.cfg.wsPort) || 8900);
      return (https ? "wss://" : "ws://") + location.hostname + ":" + port + "/";
    }

    _openWs() {
      const url = this.wsUrl();
      this._wsUrl = url;
      try {
        this.ws = new WebSocket(url);
      } catch (exc) {
        this._status("ws-error", "WebSocket 建不起来：" + exc.message);
        return;
      }
      this.ws.binaryType = "arraybuffer";
      this.ws.onopen = () => {
        this._reconnect = 0;
        this._status("ws-open", "已连接 " + url);
        this.send({ t: "hello", sid: "", mime: "", video: {},
                    audio: this.settings.audio });
        // 告诉后端「开始/继续朗读」：后端这时才建立阿里云会话；暂停后重连也走这里
        this.send({ t: "resume" });
        // 只在首次开始时带稿件；继续朗读时 _script 为空，不会重置后端对齐位置
        if (this._script) this.send({ t: "script", text: this._script });
      };
      this.ws.onmessage = (e) => {
        if (typeof e.data !== "string") return;
        let msg;
        try { msg = JSON.parse(e.data); } catch (_) { return; }
        if (msg.t === "cursor" && this.hooks.onCursor) this.hooks.onCursor(msg);
        else if (msg.t === "chunk" && this.hooks.onChunk) this.hooks.onChunk(msg);
        else if (msg.t === "state" && this.hooks.onState) this.hooks.onState(msg);
        else if (msg.t === "script" && this.hooks.onScriptAck) this.hooks.onScriptAck(msg);
        else if (msg.t === "ready") this._status("asr-ready",
          `识别就绪：${msg.model} @ ${msg.device}，chunk ${msg.chunkMs}ms`);
        else if (msg.t === "error") this._status("error", msg.msg);
        else if (msg.t === "paused") {
          // 后端已自动关闭云端会话（30 秒无声 / 15 分钟上限 / 无音频）
          this._shouldRun = false;
          if (this.hooks.onPaused) this.hooks.onPaused(msg);
        }
      };
      this.ws.onclose = () => {
        if (!this._shouldRun) return;       // 主动停止/自动暂停：不重连、不报“断开”
        this._status("ws-closed", "连接断开");
        // 退避重连。断开期间音频帧直接丢 —— 宁可丢几秒音频，
        // 也不要在内存里堆一堆积压帧、重连之后一次性灌进去
        const wait = Math.min(5000, 300 * Math.pow(2, this._reconnect++));
        setTimeout(() => { if (this._shouldRun) this._openWs(); }, wait);
      };
      this.ws.onerror = () => this._status("ws-error", "连接出错 " + url);
    }

    _sendPcm(buf) {
      const ws = this.ws;
      if (!ws || ws.readyState !== WebSocket.OPEN) return;
      try {
        ws.send(buf);
      } catch (_) {
        this._status("ws-error", "发送音频失败");
      }
    }

    send(obj) {
      const ws = this.ws;
      if (!ws || ws.readyState !== WebSocket.OPEN) return false;
      ws.send(JSON.stringify(obj));
      return true;
    }

    setScript(text) {
      this._script = text || "";
      return this.send({ t: "script", text: this._script });
    }

    resetTo(clause) {
      return this.send({ t: "reset", clause: clause || 0 });
    }

    seek(p) {
      return this.send({ t: "seek", p: p || 0 });
    }

    endUtterance() {
      return this.send({ t: "end" });
    }

    // ---------------- 常亮 / 生命周期 ----------------

    async _keepAwake() {
      try {
        if ("wakeLock" in navigator) {
          this.wakeLock = await navigator.wakeLock.request("screen");
          this._status("wake", "屏幕常亮已开启");
        } else {
          this._status("wake", "不支持屏幕常亮，请用「设置-显示与亮度-自动锁定-永不」");
        }
      } catch (exc) {
        this._status("wake", "屏幕常亮申请失败：" + exc.message);
      }
    }

    async stop() {
      this._shouldRun = false;
      this.running = false;
      try { if (this.worklet) { this.worklet.port.postMessage({ cmd: "stop" }); this.worklet.disconnect(); } } catch (_) {}
      try { if (this.audioCtx) await this.audioCtx.close(); } catch (_) {}
      try { if (this.ws) this.ws.close(); } catch (_) {}
      try { if (this.wakeLock) await this.wakeLock.release(); } catch (_) {}
      try {
        if (this.stream) this.stream.getTracks().forEach((t) => t.stop());
      } catch (_) {}
      this.worklet = this.audioCtx = this.ws = this.stream = null;
    }

    _status(kind, text) {
      if (this.hooks.onStatus) this.hooks.onStatus({ kind, text });
    }
  }

  window.Capture = Capture;
})();
