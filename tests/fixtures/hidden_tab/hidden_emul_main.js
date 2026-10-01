// TEST ONLY — never shipped (tests copy it into a temp extension, ahead of
// awake_main.js). Makes a page behave as Chrome's hidden tabs do: it reads as
// hidden, gets no animation frames, no idle callbacks and no
// IntersectionObserver / ResizeObserver callbacks, and its timers are held
// to one a second. Headless Chromium keeps
// every tab "visible", so the real thing cannot be had in a test.
(() => {
  "use strict";
  if (window.__ajapHiddenEmul) return;
  window.__ajapHiddenEmul = true;
  const D = Document.prototype;
  Object.defineProperty(D, "hidden", { configurable: true, enumerable: true, get() { return true; } });
  Object.defineProperty(D, "visibilityState", {
    configurable: true, enumerable: true, get() { return "hidden"; } });
  // A hidden page's timers are held to one a second (and, once it has been
  // hidden five minutes, one a minute): anything that has to keep a brisker
  // beat than that cannot be left to them.
  const timeout = window.setTimeout, interval = window.setInterval;
  window.setTimeout = (fn, ms, ...rest) => timeout(fn, Math.max(1000, ms || 0), ...rest);
  window.setInterval = (fn, ms, ...rest) => interval(fn, Math.max(1000, ms || 0), ...rest);
  let n = 0;
  window.requestAnimationFrame = function () { return ++n; };
  window.cancelAnimationFrame = function () {};
  window.requestIdleCallback = function () { return ++n; };
  window.cancelIdleCallback = function () {};
  window.IntersectionObserver = class {
    constructor(cb, o) {
      this.root = (o && o.root) || null;
      this.rootMargin = (o && o.rootMargin) || "0px 0px 0px 0px";
      this.thresholds = [].concat((o && o.threshold) != null ? o.threshold : [0]);
    }
    observe() {} unobserve() {} disconnect() {} takeRecords() { return []; }
  };
  window.ResizeObserver = class {
    constructor() {} observe() {} unobserve() {} disconnect() {}
  };
})();
