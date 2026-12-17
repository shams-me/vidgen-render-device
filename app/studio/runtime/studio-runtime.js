// Claude Video Studio runtime — injected before any page script (Playwright add_init_script).
//
// Scene contract:
//   window.STUDIO = { duration: number, setup?: () => void|Promise<void>, seek: (t: number) => void|Promise<void> }
//   seek(t) draws the exact picture for time t (seconds) — a pure function of t, no accumulated state.
//
// Time is virtual: Date.now, new Date(), performance.now, requestAnimationFrame and setTimeout/setInterval only move
// when the renderer seeks. window.__studioSeek(t) sets the clock to t, fires due timers, runs pending rAF callbacks,
// awaits STUDIO.seek(t), then waits for two real frames so the picture is painted before the screenshot.
(() => {
  "use strict";
  const realRAF = window.requestAnimationFrame.bind(window);
  const realSetTimeout = window.setTimeout.bind(window);
  const realClearTimeout = window.clearTimeout.bind(window);
  const RealDate = window.Date;
  const EPOCH = RealDate.UTC(2025, 0, 1);   // fixed wall clock at t = 0

  let nowMs = 0;                            // virtual clock (ms since t = 0)
  let rafId = 0;
  let rafQueue = new Map();                 // id -> callback (run on the next seek)
  let timerId = 0;
  const timers = new Map();                 // id -> {due, fn, args, interval}
  let flushScheduled = false;

  // ── clocks ──
  function VDate(...args) {
    if (!new.target) return new RealDate(EPOCH + nowMs).toString();
    return args.length ? new RealDate(...args) : new RealDate(EPOCH + nowMs);
  }
  VDate.prototype = RealDate.prototype;
  VDate.now = () => EPOCH + nowMs;
  VDate.UTC = RealDate.UTC;
  VDate.parse = RealDate.parse;
  window.Date = VDate;

  const perf = window.performance;
  Object.defineProperty(perf, "now", { value: () => nowMs, configurable: true });

  // ── seeded Math.random (mulberry32) ──
  // Setup code gets one fixed stream (seed = window.STUDIO_SEED if the scene sets it, else 1); every seek re-seeds
  // from (seed, t) so random numbers drawn inside seek(t) are a pure function of t — preview stills, review frames
  // and the final render show the same picture.
  let rngState = null;
  const seedOf = () => {
    const s = Number(window.STUDIO_SEED);
    return Number.isFinite(s) ? (s >>> 0) : 1;
  };
  function reseed(extra) {
    let h = (seedOf() ^ Math.imul(extra >>> 0, 0x9e3779b1)) >>> 0;
    h = Math.imul(h ^ (h >>> 16), 0x85ebca6b) >>> 0;
    rngState = (h ^ (h >>> 13)) >>> 0;
  }
  Math.random = function random() {
    if (rngState === null) rngState = seedOf();
    rngState = (rngState + 0x6d2b79f5) >>> 0;
    let x = rngState;
    x = Math.imul(x ^ (x >>> 15), x | 1);
    x ^= x + Math.imul(x ^ (x >>> 7), x | 61);
    return ((x ^ (x >>> 14)) >>> 0) / 4294967296;
  };

  // ── animation frames ──
  window.requestAnimationFrame = (cb) => {
    rafQueue.set(++rafId, cb);
    return rafId;
  };
  window.cancelAnimationFrame = (id) => { rafQueue.delete(id); };

  // ── timers (virtual time) ──
  function addTimer(fn, delay, args, interval) {
    const id = ++timerId;
    const d = Math.max(0, Number(delay) || 0);
    timers.set(id, { due: nowMs + d, fn, args, interval: interval ? Math.max(1, d) : 0 });
    if (d === 0) scheduleFlush();
    return id;
  }
  // a timer already due "now" (delay 0) fires on a real macrotask without moving the clock, so setup code that
  // awaits setTimeout(0) does not hang
  function scheduleFlush() {
    if (flushScheduled) return;
    flushScheduled = true;
    realSetTimeout(() => { flushScheduled = false; fireTimers(nowMs); }, 0);
  }
  function fireTimers(until) {
    for (let guard = 0; guard < 100000; guard++) {
      let next = null;
      for (const [id, tm] of timers) {
        if (tm.due <= until && (next === null || tm.due < next[1].due || (tm.due === next[1].due && id < next[0]))) {
          next = [id, tm];
        }
      }
      if (next === null) return;
      const [id, tm] = next;
      if (tm.due > nowMs) nowMs = tm.due;
      if (tm.interval) tm.due += tm.interval; else timers.delete(id);
      try {
        if (typeof tm.fn === "function") tm.fn(...(tm.args || []));
      } catch (e) {
        realSetTimeout(() => { throw e; }, 0);   // surface as a page error
      }
    }
  }
  window.setTimeout = (fn, delay, ...args) => addTimer(fn, delay, args, false);
  window.setInterval = (fn, delay, ...args) => addTimer(fn, delay, args, true);
  window.clearTimeout = (id) => { timers.delete(id); };
  window.clearInterval = (id) => { timers.delete(id); };

  // ── layout check: where text lands on screen (only when the renderer sets window.__studioLayoutOn) ──
  // Every fillText / strokeText on a canvas shaped like the window (full size or a uniform down-scale of it) is
  // recorded as an axis-aligned box in window pixels; texture / scratch canvases of other shapes are ignored.
  // DOM text is measured when the boxes are read. Boxes are reset at the start of every seek.
  let textBoxes = [];
  const layoutOn = () => window.__studioLayoutOn === true;
  function recordText(ctx, text, x, y, maxWidth) {
    const s = String(text ?? "");
    if (!s.trim()) return;
    const c = ctx.canvas;
    if (!c || !c.width || !c.height) return;
    const sx = window.innerWidth / c.width, sy = window.innerHeight / c.height;
    if (Math.abs(sx - sy) > 0.02 * sx || sx < 0.2 || sx > 8) return;
    const alpha = Number(ctx.globalAlpha);
    const m = ctx.measureText(s);
    let left = x - (m.actualBoundingBoxLeft || 0), right = x + (m.actualBoundingBoxRight || m.width || 0);
    if (maxWidth !== undefined && m.width > maxWidth && m.width > 0) {   // canvas squeezes the text to maxWidth
      const k = maxWidth / m.width;
      left = x + (left - x) * k; right = x + (right - x) * k;
    }
    const top = y - (m.actualBoundingBoxAscent || 0), bottom = y + (m.actualBoundingBoxDescent || 0);
    const tm = ctx.getTransform();
    const xs = [], ys = [];
    for (const [px, py] of [[left, top], [right, top], [left, bottom], [right, bottom]]) {
      xs.push((tm.a * px + tm.c * py + tm.e) * sx);
      ys.push((tm.b * px + tm.d * py + tm.f) * sy);
    }
    textBoxes.push({ text: s.slice(0, 120), x0: Math.min(...xs), y0: Math.min(...ys), x1: Math.max(...xs),
                     y1: Math.max(...ys), alpha: Number.isFinite(alpha) ? alpha : 1, src: "canvas" });
  }
  for (const Ctx of [window.CanvasRenderingContext2D, window.OffscreenCanvasRenderingContext2D]) {
    if (!Ctx) continue;
    for (const name of ["fillText", "strokeText"]) {
      const real = Ctx.prototype[name];
      Ctx.prototype[name] = function (text, x, y, maxWidth) {
        if (layoutOn()) {
          try { recordText(this, text, x, y, maxWidth); } catch (e) { /* never break drawing */ }
        }
        return maxWidth === undefined ? real.call(this, text, x, y) : real.call(this, text, x, y, maxWidth);
      };
    }
  }
  function domTextBoxes() {
    const out = [];
    if (!document.body) return out;
    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    for (let n = walker.nextNode(); n; n = walker.nextNode()) {
      const s = n.nodeValue || "";
      const el = n.parentElement;
      if (!s.trim() || !el || el.closest("script,style,noscript,template")) continue;
      let alpha = 1, hidden = false;
      for (let e = el; e && e.nodeType === 1; e = e.parentElement) {
        const cs = getComputedStyle(e);
        if (cs.display === "none" || cs.visibility === "hidden") { hidden = true; break; }
        alpha *= Number(cs.opacity);
      }
      if (hidden) continue;
      const range = document.createRange();
      range.selectNodeContents(n);
      const r = range.getBoundingClientRect();
      if (r.width < 1 || r.height < 1) continue;
      out.push({ text: s.trim().slice(0, 120), x0: r.left, y0: r.top, x1: r.right, y1: r.bottom, alpha, src: "dom" });
    }
    return out;
  }
  window.__studioTextBoxes = () => (layoutOn() ? textBoxes.concat(domTextBoxes()) : []);

  // ── renderer hooks ──
  const paint = () => new Promise((r) => realRAF(() => realRAF(() => r())));
  function withBudget(promise, budgetMs) {
    if (!budgetMs) return promise;
    let handle;
    const limit = new Promise((_, reject) => {
      handle = realSetTimeout(() => reject(new Error("STUDIO_TIMEOUT")), budgetMs);
    });
    return Promise.race([promise, limit]).finally(() => realClearTimeout(handle));
  }

  window.__studioSetup = (budgetMs) => withBudget((async () => {
    if (!window.STUDIO || typeof window.STUDIO.seek !== "function") {
      throw new Error("STUDIO_MISSING");
    }
    if (document.fonts && document.fonts.ready) await document.fonts.ready;
    if (typeof window.STUDIO.setup === "function") await window.STUDIO.setup();
    return Number(window.STUDIO.duration) || 0;
  })(), budgetMs);

  window.__studioSeek = (t, budgetMs) => withBudget((async () => {
    const target = Math.max(0, Number(t) || 0) * 1000;
    textBoxes = [];
    reseed(Math.round(target) + 1);   // before timers: their Math.random is a function of t too
    if (target >= nowMs) fireTimers(target);
    nowMs = target;
    const pending = rafQueue;
    rafQueue = new Map();
    for (const cb of pending.values()) cb(nowMs);
    // CSS / Web Animations run on real time — pin them to the virtual clock (as if they started at t = 0)
    if (document.getAnimations) {
      for (const a of document.getAnimations()) {
        try { a.pause(); a.currentTime = target; } catch (e) { /* ignore */ }
      }
    }
    await window.STUDIO.seek(target / 1000);
    await paint();
  })(), budgetMs);
})();
