/** 连续跟读。p 为原稿已对齐的位置，disp 是有限预读的显示位置。 */
(function () {
  class Prompter {
    constructor(cfg, els) {
      this.cfg = Object.assign({
        maxLeadChars: 6,
        maxLeadMs: 620,
        anchorFraction: 0.37,
        extrapolateAlpha: 0.45,
        velocityWindowMs: 1500,
        minCharsPerSec: 1.0,
        maxCharsPerSec: 12.0,
        gateMarginDb: 9,
        gateFloorMinDb: -65,
        gateFloorMaxDb: -32,
        stopFrames: 3,
        resumeFrames: 2,
      }, cfg || {});
      this.els = els;
      this.clauses = [];
      this.lineHeight = 38;
      this.scrollY = null;
      this.layout = null;
      this.disp = 0;                  // 外推出来的连续位置（归一化字序号）
      this.p = 0;                     // 后端确认的位置
      this.lead = 0;
      this.lag = 0.28;
      this.predict = false;
      this.awaitSpeech = false;
      this.velocity = 0;              // 字/秒
      this.hist = [];                 // [{t, p}] 估速用
      this.lastCursorAt = 0;
      this.curIdx = -1;
      this.curEl = null;
      this.clEls = [];                // 缓存的句子元素，批量打「已读」标记用

      // 本地停顿检测（和后端同一套公式，见 server/audio.py 的 LevelMeter）
      this.dbfsHist = [];
      this.silentRun = 0;
      this.speechRun = 0;
      this.speaking = false;
      this.frozenLocal = true;
      this.frozenRemote = true;
      this.lastDbfs = -96;
      this.gateDb = -45;
      // 弱声连续口播兜底：连续收到多条非最终、音频时间推进的可信匹配时，
      // 允许更新已确认位置（不启预读），避免弱声被音量门控整段冻结。
      this._liveCount = 0;
      this._liveAudioMs = 0;
      this._liveAt = 0;
      this._liveFrozenUntil = 0;
      this.pendingJump = false;

      this.running = false;
      this._raf = 0;
      this._lastT = 0;
      this.stats = { frames: 0, jumps: 0, maxV: 0 };
    }

    // ---------------- 稿件 ----------------

    loadScript(scriptText, clauses) {
      this.clauses = clauses || [];
      this.disp = this.p = 0;
      this.resetSpeed();
      this.awaitSpeech = false;
      this._liveCount = 0;
      this._liveAudioMs = 0;
      this._liveAt = 0;
      this._liveFrozenUntil = 0;
      this.pendingJump = false;
      this.curIdx = -1;
      this.curEl = null;

      const wrap = this.els.lines;
      wrap.innerHTML = "";
      const frag = document.createDocumentFragment();
      for (const c of this.clauses) {
        const d = document.createElement("div");
        d.className = "cl";
        d.dataset.i = String(c.i);
        const sp = document.createElement("span");
        sp.className = "wipe";
        sp.textContent = c.text;
        d.appendChild(sp);
        frag.appendChild(d);
      }
      wrap.appendChild(frag);
      // 缓存句子元素：换句时要批量打「已读」标记，每次 querySelectorAll 太浪费
      this.clEls = Array.prototype.slice.call(wrap.querySelectorAll(".cl"));
      this.measure();
      this.render(true);
      return this.clauses.length;
    }

    measure() {
      this.layout = null;
      const first = this.clEls[0];
      if (!first) return;
      this.lineHeight = parseFloat(getComputedStyle(first).lineHeight) || first.offsetHeight;
      this.viewHeight = this.els.lines.parentElement.clientHeight || window.innerHeight;
    }

    // ---------------- 输入 ----------------

    /** 判断冻结期间的消息是否属于「实时、可信、推进中」的新语音证据。 */
    _isLiveEvidence(msg, p, prevP) {
      if (msg.final || msg.low || msg.waiting) return false;
      if (Number.isFinite(msg.conf) && msg.conf < 0.75) return false;
      if (Number.isFinite(msg.lagMs) && (msg.lagMs < 0 || msg.lagMs > 1000)) return false;
      if (p === prevP && !msg.rewound && !msg.reacquired) return false;
      if (Number.isFinite(msg.audioEndMs) && msg.audioEndMs > 0
          && this._liveAudioMs > 0 && msg.audioEndMs <= this._liveAudioMs) {
        return false;
      }
      return true;
    }

    /** 后端推来的权威位置。 */
    onCursor(msg) {
      const now = performance.now();
      const prevP = this.p;
      const wasFrozen = this.frozen;
      const p = Math.max(0, Math.min(this.normTotal(), Number(msg.p) || 0));
      const jump = !!(msg.rewound || msg.reacquired || p < prevP || p - prevP > 14);
      this.frozenRemote = !!msg.frozen;
      if (!wasFrozen && this.frozen) {
        this._liveCount = 0;
        this._liveFrozenUntil = 0;
      }
      if (jump || this.frozenRemote) this.resetSpeed();
      if (msg.final) {
        this._liveCount = 0;
        this._liveFrozenUntil = 0;
      }
      if (msg.manual) {
        this._liveCount = 0;
        this._liveFrozenUntil = 0;
        this.pendingJump = false;
      }
      // 静音期间可以收下迟到的句尾，但不能仅因电平恢复就跨到下一句。
      // 弱声连续口播时，连续取得可信且音频时间向前的非最终匹配后，允许更新已确认位置（不预读）。
      if (this.frozen && !msg.manual) {
        const live = this._isLiveEvidence(msg, p, prevP);
        if (live) {
          this._liveCount = (this._liveAt > 0 && now - this._liveAt <= 3000)
            ? this._liveCount + 1 : 1;
          this._liveAt = now;
          if (Number.isFinite(msg.audioEndMs) && msg.audioEndMs > 0) {
            this._liveAudioMs = msg.audioEndMs;
          }
          if (msg.rewound || p < this.disp) this.pendingJump = true;
        } else if (msg.low) {
          this._liveCount = 0;
          this._liveFrozenUntil = 0;
        }
        this.p = p;
        if (live && this._liveCount >= 2) {
          const snap = jump || this.pendingJump;
          this.disp = p;
          this.lead = 0;
          this.awaitSpeech = false;
          this.pendingJump = false;
          this._liveFrozenUntil = now + 1200;
          if (snap) this.render(true);
          return;
        }
        this.awaitSpeech = true;
        return;
      }
      this._liveCount = 0;
      this._liveFrozenUntil = 0;
      if (Number.isFinite(msg.audioEndMs) && msg.audioEndMs > 0) {
        this._liveAudioMs = Math.max(this._liveAudioMs, msg.audioEndMs);
      }
      const effectiveJump = jump || (this.pendingJump && !msg.final && p < this.disp);
      if (effectiveJump || p > prevP) this.awaitSpeech = false;
      if (effectiveJump) {
        this.pendingJump = false;
        this.p = this.disp = p;
        this.render(true);
        return;
      }
      // 静音、同一位置的修订、等待匹配都不刷新预测时钟。
      if (msg.low) this.predict = false;
      if (p <= prevP) return;
      this.p = p;
      if (this.frozen || msg.low) return;
      if (now - this.lastCursorAt > this.cfg.velocityWindowMs) this.resetSpeed();
      this.lastCursorAt = now;
      this.hist.push({t: now, p, audio: msg.audioEndMs || 0});
      while (this.hist.length > 1 && now - this.hist[0].t > this.cfg.velocityWindowMs)
        this.hist.shift();
      const first = this.hist[0];
      const span = first.audio && msg.audioEndMs > first.audio
        ? msg.audioEndMs - first.audio : now - first.t;
      if (span >= 220) {
        const sample = Math.min(this.cfg.maxCharsPerSec,
          Math.max(this.cfg.minCharsPerSec, (p - first.p) * 1000 / span));
        const a = this.velocity ? this.cfg.extrapolateAlpha : 0;
        this.velocity = a * this.velocity + (1 - a) * sample;
        this.stats.maxV = Math.max(this.stats.maxV, this.velocity);
      }
      if (Number.isFinite(msg.lagMs) && msg.lagMs >= 0 && msg.lagMs <= 1200 && !msg.final) {
        this.lag = this.lag * 0.7 + Math.min(0.48, msg.lagMs / 1000) * 0.3;
      }
      this.predict = true;
    }

    resetSpeed() {
      this.hist = [];
      this.velocity = this.lead = this.lastCursorAt = 0;
      this.predict = false;
    }

    /** 本地电平（worklet 每 100ms 一次）——停顿检测走这条路最快。 */
    onLevel(dbfs) {
      this.lastDbfs = dbfs;
      this.dbfsHist.push(dbfs);
      if (this.dbfsHist.length > 30) this.dbfsHist.shift();
      const floor = Math.min.apply(null, this.dbfsHist);
      this.gateDb = Math.max(this.cfg.gateFloorMinDb,
                    Math.min(floor + this.cfg.gateMarginDb, this.cfg.gateFloorMaxDb));

      if (dbfs > this.gateDb) {
        this.speechRun++;
        this.silentRun = 0;
        if (!this.speaking && this.speechRun >= this.cfg.resumeFrames) this.speaking = true;
      } else {
        this.silentRun++;
        this.speechRun = 0;
        if (this.speaking && this.silentRun >= this.cfg.stopFrames) this.speaking = false;
      }
      if (!this.speaking && !this.frozenLocal) {
        this.resetSpeed();
        this.awaitSpeech = true;
        this._liveCount = 0;
        this._liveFrozenUntil = 0;
      }
      this.frozenLocal = !this.speaking;
    }

    get frozen() { return this.frozenLocal || this.frozenRemote; }

    // ---------------- 渲染循环 ----------------

    start() {
      if (this.running) return;
      this.running = true;
      this._lastT = performance.now();
      const tick = () => {
        if (!this.running) return;
        this.render(false);
        this._raf = requestAnimationFrame(tick);
      };
      this._raf = requestAnimationFrame(tick);
    }

    stop() {
      this.running = false;
      if (this._raf) cancelAnimationFrame(this._raf);
      this._raf = 0;
    }

    render(force) {
      const now = performance.now();
      let dt = (now - this._lastT) / 1000;
      this._lastT = now;
      if (!(dt > 0) || dt > 0.5) dt = 0.016;      // 掉帧/切后台后不要冲动

      const liveFrozen = this.frozen && now <= this._liveFrozenUntil;
      if (!force && ((this.frozen && !liveFrozen) || this.awaitSpeech) && this.curIdx >= 0) return;
      const age = (now - this.lastCursorAt) / 1000;
      this.lead = this.predict && !this.frozen
        ? Math.min(this.cfg.maxLeadChars, this.velocity * Math.min(
            this.cfg.maxLeadMs / 1000, this.lag + age)) : 0;
      // 预读只影响显示，识别暂时落后时等它追上，避免画面反复回弹。
      this.disp = Math.min(this.normTotal(),
        liveFrozen ? this.p : Math.max(this.disp, this.p + this.lead));

      // disp 是已读字数。刚好读完句末时仍标黄本句，下一字才换色。
      const idx = this.locate(Math.max(0, this.disp - 1));
      if (idx < 0) return;
      if (idx !== this.curIdx || force) {
        this.stats.jumps += this.curIdx >= 0 ? 1 : 0;
        this.setCurrent(idx);
      }
      this.scrollTo(idx, !force, dt);
      this.stats.frames++;
    }

    normTotal() {
      const n = this.clauses.length;
      return n ? this.clauses[n - 1].normEnd : 0;
    }

    locate(pos) {
      const cs = this.clauses;
      if (!cs.length) return -1;
      let lo = 0, hi = cs.length - 1;
      while (lo < hi) {
        const mid = (lo + hi) >> 1;
        if (pos < cs[mid].normEnd) hi = mid;
        else lo = mid + 1;
      }
      return lo;
    }

    setCurrent(idx) {
      const prev = this.curIdx;
      if (this.curEl) this.curEl.classList.remove("cur");
      this.curIdx = idx;
      this.curEl = this.clEls[idx];
      this.curEl.classList.add("cur");
      for (let i = Math.max(0, Math.min(prev, idx)); i <= Math.max(prev, idx); i++)
        this.clEls[i].classList.toggle("done", i < idx);
      this.layout = null;
    }

    // 仅换句或字体、窗口变化时读取布局。Range 使用 UTF-16 偏移，
    // 归一化位置忽略空白/符号。镜像时相邻两行的间距绝对值仍然相同。
    measureClause(idx) {
      const el = this.clEls[idx], c = this.clauses[idx];
      const top = el.offsetTop;
      const rows = [0];
      const length = Math.max(1, c.normEnd - c.normStart);
      if (el.offsetHeight > this.lineHeight * 1.5) {
        const node = el.firstElementChild.firstChild;
        const range = document.createRange();
        let offset = 0, normalized = 0, lastY = null;
        for (const ch of c.text) {
          const count = (ch.normalize("NFKC").match(/[a-z0-9〇一-鿿]/gi) || []).length;
          if (count) {
            range.setStart(node, offset);
            range.setEnd(node, offset + ch.length);
            const y = range.getBoundingClientRect().top;
            if (lastY !== null && Math.abs(y - lastY) > this.lineHeight / 2)
              rows.push(normalized);
            lastY = y;
            normalized += count;
          }
          offset += ch.length;
        }
      }
      rows.push(length);
      return {idx, top, rows};
    }

    scrollTo(idx, animate, dt = 0.016) {
      if (!this.clEls[idx]) return;
      if (!this.layout || this.layout.idx !== idx) this.layout = this.measureClause(idx);
      const {top, rows} = this.layout;
      const offset = this.disp - this.clauses[idx].normStart;
      let line = 0;
      while (line + 2 < rows.length && offset >= rows[line + 1]) line++;
      const fraction = Math.min(1, Math.max(0,
        (offset - rows[line]) / Math.max(1, rows[line + 1] - rows[line])));
      const h = this.viewHeight, lh = this.lineHeight;
      // 视窗允许时，在当前行下面留两整行。极大字号时优先让当前行可读。
      const anchor = Math.min(h * this.cfg.anchorFraction, Math.max(lh, h - 3 * lh));
      const travel = Math.min(lh, Math.max(0, h - lh));
      const target = top + (line + 0.5) * lh + (fraction - 0.5) * travel - anchor;
      if (animate && this.scrollY !== null) {
        const gap = target - this.scrollY;
        if (Math.abs(gap) < 0.05) return;
        const rate = Math.abs(gap) > lh ? 24 : 13;
        this.scrollY += Math.abs(gap) > h * 0.65 ? gap : gap * (1 - Math.exp(-rate * dt));
      } else {
        this.scrollY = target;
      }
      this.els.lines.style.transform = "translate3d(0," + (-this.scrollY).toFixed(2) + "px,0)";
    }

    // ---------------- 调试 ----------------

    info() {
      return {
        p: this.p, disp: Math.round(this.disp * 10) / 10,
        clause: this.curIdx, velocity: Math.round(this.velocity * 10) / 10,
        lead: this.lead, frozen: this.frozen, speaking: this.speaking,
        dbfs: this.lastDbfs, gateDb: Math.round(this.gateDb * 10) / 10,
        jumps: this.stats.jumps, frames: this.stats.frames,
      };
    }
  }

  window.Prompter = Prompter;
})();
