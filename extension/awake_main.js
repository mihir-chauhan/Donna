// AJAP "stay awake", page half. Runs in the page's MAIN world.
//
// AJAP works in a window behind yours, and on a Mac whose lid is shut: the
// job's tab is HIDDEN. Chrome gives a hidden page no animation frames and
// delivers no IntersectionObserver / ResizeObserver callbacks, and a great
// many careers sites draw themselves with exactly those. The posting then
// never finishes: Climatek's (Phenom) page showed its header and no Apply
// button, TicketNest's showed a spinner where the Greenhouse form loads, and
// ClipCast's showed nothing at all — while a person looking at the same tab
// saw the Apply button plainly.
//
// So in the job's tab — and only there — the page is told it is visible, and
// the three things a hidden page never gets are given to it by other means.
// content.js decides which tab that is and says so with an "ajap:awake"
// event; nothing is touched on any other page. The decision is remembered
// per tab and site (sessionStorage), so the next page of the same site is
// awake from its first script. While the tab really is visible everything
// here stands aside and the browser's own machinery runs.
//
// One more thing a person gets and AJAP's click does not: a new tab. An Apply
// that opens the employer's site with window.open is refused by the pop-up
// blocker when the click is not a person's; here the address is followed in
// the job's own tab instead (see "a new tab, blocked" below).
//
// State for content.js, on <html>:
//   data-ajap-awake  "early"  on from before the page's first script
//                    "late"   switched on after the page had begun (what it
//                             started while hidden may be stuck: content.js
//                             reloads such a page once if it drew nothing)
(() => {
  "use strict";
  if (window.__ajapAwakeMain) return;
  window.__ajapAwakeMain = true;

  const KEY = "__ajap_awake";
  const KEEP_MS = 6 * 3600 * 1000;       // a job's tab does not live longer
  let installed = false;
  let asleep = false;                    // the tab is no longer the job's

  function remembered() {
    try {
      const at = Number(sessionStorage.getItem(KEY)) || 0;
      return at > 0 && Date.now() - at < KEEP_MS;
    } catch (e) { return false; }       // a sandboxed frame has no storage
  }

  function remember() {
    try { sessionStorage.setItem(KEY, String(Date.now())); } catch (e) { /* ok */ }
  }

  function forget() {
    try { sessionStorage.removeItem(KEY); } catch (e) { /* ok */ }
  }

  function announce(mode) {
    const el = document.documentElement;
    if (el) return el.setAttribute("data-ajap-awake", mode);
    // Before <html> exists (the very start of a document): say so once it does.
    document.addEventListener("readystatechange", () => announce(mode), { once: true });
  }

  function install(early) {
    if (installed) return;
    installed = true;

    // ------------------------------------------------------- visibility
    const D = Document.prototype;
    const hiddenDesc = Object.getOwnPropertyDescriptor(D, "hidden");
    const stateDesc = Object.getOwnPropertyDescriptor(D, "visibilityState");
    const reallyHidden = () => {
      try { return !!hiddenDesc.get.call(document); } catch (e) { return false; }
    };
    const wasHidden = reallyHidden();
    try {
      Object.defineProperty(D, "hidden", {
        configurable: true, enumerable: hiddenDesc.enumerable,
        get() { return asleep ? hiddenDesc.get.call(this) : false; } });
      Object.defineProperty(D, "visibilityState", {
        configurable: true, enumerable: stateDesc.enumerable,
        get() { return asleep ? stateDesc.get.call(this) : "visible"; } });
      const focus = D.hasFocus;
      D.hasFocus = function () {
        return !asleep && reallyHidden() ? true : focus.call(this);
      };
    } catch (e) { /* a page that froze the prototype: the rest still helps */ }

    const safely = (fn, ...args) => {
      try { fn(...args); } catch (e) { setTimeout(() => { throw e; }, 0); }
    };

    // -------------------------------------------------- animation frames
    const nativeRaf = window.requestAnimationFrame;
    const nativeCaf = window.cancelAnimationFrame;
    const frames = new Map();            // our id -> {cb, native}
    let nextId = 1e9;                    // clear of the browser's own ids
    window.requestAnimationFrame = function (cb) {
      const id = nextId++;
      const entry = { cb, native: 0 };
      entry.native = nativeRaf.call(window, (t) => {
        if (frames.delete(id)) cb(t);
      });
      frames.set(id, entry);
      if (reallyHidden()) soon();
      return id;
    };
    window.cancelAnimationFrame = function (id) {
      const entry = frames.get(id);
      if (!entry) return nativeCaf.call(window, id);
      frames.delete(id);
      nativeCaf.call(window, entry.native);
    };
    function runFrames() {
      if (!frames.size) return;
      const batch = Array.from(frames.values());
      frames.clear();
      const now = performance.now();
      for (const entry of batch) {
        nativeCaf.call(window, entry.native);
        safely(entry.cb, now);
      }
    }

    // ---------------------------------------------------- idle callbacks
    const nativeRic = window.requestIdleCallback;
    const nativeCic = window.cancelIdleCallback;
    const idles = new Map();
    if (nativeRic) {
      window.requestIdleCallback = function (cb, opts) {
        const id = nextId++;
        const entry = { cb, native: 0 };
        entry.native = nativeRic.call(window, (deadline) => {
          if (idles.delete(id)) cb(deadline);
        }, opts);
        idles.set(id, entry);
        if (reallyHidden()) soon();
        return id;
      };
      window.cancelIdleCallback = function (id) {
        const entry = idles.get(id);
        if (!entry) return nativeCic.call(window, id);
        idles.delete(id);
        nativeCic.call(window, entry.native);
      };
    }
    function runIdles() {
      if (!idles.size) return;
      const batch = Array.from(idles.values());
      idles.clear();
      for (const entry of batch) {
        nativeCic.call(window, entry.native);
        // A real deadline, one per callback: a page that works "while time
        // remains" must be able to run out of it.
        const end = performance.now() + 10;
        safely(entry.cb, { didTimeout: false,
                           timeRemaining: () => Math.max(0, end - performance.now()) });
      }
    }

    // --------------------------------------------- intersection observers
    // By geometry: where the element is against the viewport (or the root),
    // which is all a lazy-loader asks. Layout still works in a hidden tab.
    const NativeIO = window.IntersectionObserver;
    const watchers = new Set();
    function marginOf(text, box) {
      const parts = String(text || "0px").trim().split(/\s+/).map((p) => {
        const n = parseFloat(p) || 0;
        return /%$/.test(p) ? [n, true] : [n, false];
      });
      const at = (i) => parts[i] || parts[i - 2] || parts[0] || [0, false];
      const px = (v, size) => (v[1] ? (v[0] / 100) * size : v[0]);
      return { top: px(at(0), box.height), right: px(at(1), box.width),
               bottom: px(at(2), box.height), left: px(at(3), box.width) };
    }
    function rectOf(left, top, right, bottom) {
      const width = Math.max(0, right - left), height = Math.max(0, bottom - top);
      return { x: left, y: top, left, top, right: left + width, bottom: top + height,
               width, height };
    }
    function look(io) {
      const root = io._native.root;
      const base = root && root.getBoundingClientRect
        ? root.getBoundingClientRect()
        : rectOf(0, 0, window.innerWidth, window.innerHeight);
      const m = marginOf(io._native.rootMargin, base);
      const bounds = rectOf(base.left - m.left, base.top - m.top,
                            base.right + m.right, base.bottom + m.bottom);
      const steps = io._native.thresholds || [0];
      const entries = [];
      io._targets.forEach((was, target) => {
        if (!target.isConnected) return;
        const box = target.getBoundingClientRect();
        const drawn = target.getClientRects().length > 0;
        const left = Math.max(box.left, bounds.left), top = Math.max(box.top, bounds.top);
        const right = Math.min(box.right, bounds.right);
        const bottom = Math.min(box.bottom, bounds.bottom);
        const on = drawn && right >= left && bottom >= top;
        const cut = on ? rectOf(left, top, right, bottom) : rectOf(0, 0, 0, 0);
        const area = box.width * box.height;
        const ratio = !on ? 0 : (area ? Math.min(1, (cut.width * cut.height) / area) : 1);
        const step = on ? steps.filter((s) => s <= ratio).length : -1;
        if (was.seen && was.on === on && was.step === step) return;
        was.seen = true; was.on = on; was.step = step;
        entries.push({ time: performance.now(), target, rootBounds: bounds,
                       boundingClientRect: box, intersectionRect: cut,
                       isIntersecting: on, intersectionRatio: ratio, isVisible: false });
      });
      if (entries.length) safely(io._cb, entries, io);
    }
    if (NativeIO) {
      class IntersectionObserver {
        constructor(cb, opts) {
          this._cb = cb;
          this._targets = new Map();
          this._native = new NativeIO((entries) => cb(entries, this), opts);
        }
        get root() { return this._native.root; }
        get rootMargin() { return this._native.rootMargin; }
        get thresholds() { return this._native.thresholds; }
        observe(target) {
          this._native.observe(target);
          if (!this._targets.has(target))
            this._targets.set(target, { seen: false, on: false, step: -1 });
          watchers.add(this);
          if (reallyHidden()) soon();
        }
        unobserve(target) {
          this._native.unobserve(target);
          this._targets.delete(target);
          if (!this._targets.size) watchers.delete(this);
        }
        disconnect() {
          this._native.disconnect();
          this._targets.clear();
          watchers.delete(this);
        }
        takeRecords() { return this._native.takeRecords(); }
      }
      window.IntersectionObserver = IntersectionObserver;
    }

    // --------------------------------------------------- resize observers
    const NativeRO = window.ResizeObserver;
    const sizers = new Set();
    function measure(ro) {
      const entries = [];
      ro._targets.forEach((was, target) => {
        if (!target.isConnected) return;
        const box = target.getBoundingClientRect();
        const width = Math.round(box.width * 100) / 100;
        const height = Math.round(box.height * 100) / 100;
        if (was.seen && was.width === width && was.height === height) return;
        was.seen = true; was.width = width; was.height = height;
        let inner = { width, height, left: 0, top: 0 };
        try {
          const cs = getComputedStyle(target);
          const n = (v) => parseFloat(v) || 0;
          inner = {
            left: n(cs.paddingLeft), top: n(cs.paddingTop),
            width: Math.max(0, width - n(cs.paddingLeft) - n(cs.paddingRight) -
                               n(cs.borderLeftWidth) - n(cs.borderRightWidth)),
            height: Math.max(0, height - n(cs.paddingTop) - n(cs.paddingBottom) -
                                n(cs.borderTopWidth) - n(cs.borderBottomWidth)),
          };
        } catch (e) { /* not an element with a box */ }
        const content = [{ inlineSize: inner.width, blockSize: inner.height }];
        entries.push({
          target,
          contentRect: new DOMRectReadOnly(inner.left, inner.top, inner.width, inner.height),
          borderBoxSize: [{ inlineSize: width, blockSize: height }],
          contentBoxSize: content, devicePixelContentBoxSize: content,
        });
      });
      if (entries.length) safely(ro._cb, entries, ro);
    }
    if (NativeRO) {
      class ResizeObserver {
        constructor(cb) {
          this._cb = cb;
          this._targets = new Map();
          this._native = new NativeRO((entries) => cb(entries, this));
        }
        observe(target, opts) {
          this._native.observe(target, opts);
          if (!this._targets.has(target))
            this._targets.set(target, { seen: false, width: -1, height: -1 });
          sizers.add(this);
          if (reallyHidden()) soon();
        }
        unobserve(target) {
          this._native.unobserve(target);
          this._targets.delete(target);
          if (!this._targets.size) sizers.delete(this);
        }
        disconnect() {
          this._native.disconnect();
          this._targets.clear();
          sizers.delete(this);
        }
      }
      window.ResizeObserver = ResizeObserver;
    }

    // ------------------------------------------------- a new tab, blocked
    // An Apply that opens the employer's site in a NEW TAB by script
    // (window.open). A click AJAP makes is not a person's, so Chrome's
    // pop-up blocker refuses the tab and the press does nothing — while a
    // person pressing the same blue button gets the tab. For a moment after
    // AJAP presses something (content.js marks it: data-ajap-press on <html>,
    // a time until which it holds), a window.open the browser refused is
    // followed in the job's own tab instead: the same thing AJAP does for a
    // link that would open a new tab. Loading an address submits nothing.
    // A tab the browser does open is left alone (the bridge follows it).
    const nativeOpen = window.open;
    const pressed = () => {
      const el = document.documentElement;
      return !asleep && Number(el && el.getAttribute("data-ajap-press")) > Date.now();
    };
    const follow = (target) => {
      let href = "";
      try { href = new URL(String(target), location.href).href; } catch (e) { return; }
      if (/^https?:/i.test(href)) setTimeout(() => location.assign(href), 0);
    };
    window.open = function (url, name, ...rest) {
      const opened = nativeOpen.call(this, url, name, ...rest);
      if (opened || !pressed() || /^_(self|top|parent)$/i.test(String(name || "")))
        return opened;
      if (url && !/^about:blank$/i.test(String(url))) follow(url);
      // What a page that opens a blank tab first and sends it somewhere
      // afterwards gets to hold: sending it somewhere sends this tab.
      const place = { assign: follow, replace: follow, reload() {},
                      toString() { return "about:blank"; } };
      Object.defineProperty(place, "href", {
        get() { return "about:blank"; }, set(value) { follow(value); } });
      const stand = { closed: false, opener: window, name: String(name || ""),
                      focus() {}, blur() {}, close() {}, postMessage() {},
                      document: { open() {}, write() {}, close() {} } };
      Object.defineProperty(stand, "location", {
        get() { return place; }, set(value) { follow(value); } });
      return stand;
    };

    // ------------------------------------------------------- the clock
    // One beat: run what a rendered frame would have run. Beats come from
    // content.js ("ajap:frame", paced by the service worker, which Chrome
    // does not throttle) and from a timer here in case those stop.
    let lastLook = 0;
    let timer = 0;
    function beat() {
      if (asleep || !reallyHidden()) return;
      runFrames();
      runIdles();
      const now = Date.now();
      if (now - lastLook < 150) return;
      lastLook = now;
      Array.from(sizers).forEach(measure);
      Array.from(watchers).forEach(look);
    }
    function soon() {
      if (timer) return;
      timer = setTimeout(() => { timer = 0; beat(); }, 16);
    }
    document.addEventListener("ajap:frame", beat, true);
    setInterval(beat, 500);

    announce(early ? "early" : "late");
    if (!early && wasHidden) {
      // The page began hidden and may be waiting to be looked at.
      try {
        document.dispatchEvent(new Event("visibilitychange"));
        window.dispatchEvent(new Event("focus"));
        window.dispatchEvent(new Event("resize"));
      } catch (e) { /* ok */ }
      soon();
    }
  }

  if (remembered()) install(true);
  document.addEventListener("ajap:awake", () => {
    const again = installed && asleep;
    asleep = false;
    remember();
    install(false);
    // "again", not "late": this page was already worked in — content.js
    // never reloads it.
    if (again) announce("again");
  }, true);
  // The tab stopped being the job's (content.js): the page reads its real
  // visibility again, the beat stops, and the next page here starts untouched.
  document.addEventListener("ajap:asleep", () => {
    asleep = true;
    forget();
    const el = document.documentElement;
    if (el) el.removeAttribute("data-ajap-awake");
  }, true);
})();
