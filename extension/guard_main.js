// AJAP submit interlock, page half. Runs in the page's MAIN world.
//
// content.js runs in an isolated world with its own copy of every DOM
// prototype, so patching HTMLFormElement.prototype.submit there only covers
// AJAP's own code. A site's script calling form.submit() or requestSubmit()
// after AJAP filled a field goes through the PAGE's prototype — this file.
//
// The two halves share state through attributes on <html>, which both worlds
// see synchronously:
//   data-ajap-guard  "1" while AJAP holds this job (set by content.js)
//   data-ajap-pass   epoch ms until which one authorized submission may pass
//                    (set by content.js's `submit` command; the first
//                    submission to use it shortens it to a brief window so the
//                    events of that one submission clear both halves, then it
//                    lapses and the guard is fully armed again)
// A blocked submission is announced with an "ajap:blocked" event so content.js
// can report it; this world cannot reach the extension itself.
(() => {
  "use strict";
  if (window.__ajapGuardMain) return;
  window.__ajapGuardMain = true;

  const HUMAN_WINDOW_MS = 2000;
  const PASS_TAIL_MS = 400;
  let lastTrusted = 0;

  ["click", "keydown", "pointerdown", "touchstart"].forEach((type) => {
    document.addEventListener(type, (e) => {
      if (e.isTrusted) lastTrusted = Date.now();
    }, true);
  });

  const root = () => document.documentElement;

  function usePass() {
    const el = root();
    const until = Number(el && el.getAttribute("data-ajap-pass")) || 0;
    const now = Date.now();
    if (until <= now) return false;
    el.setAttribute("data-ajap-pass", String(Math.min(until, now + PASS_TAIL_MS)));
    return true;
  }

  function allowed() {
    const el = root();
    if (!el || el.getAttribute("data-ajap-guard") !== "1") return true;
    if (Date.now() - lastTrusted < HUMAN_WINDOW_MS) return true;
    return usePass();
  }

  function blocked(how) {
    document.dispatchEvent(new CustomEvent("ajap:blocked", { detail: how }));
  }

  const proto = HTMLFormElement.prototype;
  const _submit = proto.submit;
  const _requestSubmit = proto.requestSubmit;
  proto.submit = function (...args) {
    if (!allowed()) return blocked("page form.submit()");
    return _submit.apply(this, args);
  };
  if (_requestSubmit) {
    proto.requestSubmit = function (...args) {
      if (!allowed()) return blocked("page form.requestSubmit()");
      return _requestSubmit.apply(this, args);
    };
  }
})();
