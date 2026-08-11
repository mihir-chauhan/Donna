// AJAP autofill content script (isolated world).
//
// Extracts every form control on the page, asks the AJAP bridge what to put in
// them, applies the answer, and reports what it could not fill. All judgment
// lives in Python (ajap/fieldmap.py, ajap/bridge.py); this file is
// deliberately just a pair of hands. Its page-world twin, guard_main.js,
// carries the half of the submit interlock that must run in the page itself.
(() => {
  "use strict";
  // After an extension reload the service worker re-injects this file into
  // open tabs and sets __ajapReinject first, because the orphaned copy may
  // still be sitting in the same isolated world holding the loaded flag.
  if (window.__ajapAutofillLoaded && !window.__ajapReinject) return;
  window.__ajapAutofillLoaded = true;
  window.__ajapReinject = false;

  // Bumped whenever this file changes, in step with manifest.json. Chrome
  // serves an unpacked extension's old script until BOTH the extension is
  // reloaded and the page is re-navigated, so without this a stale script is
  // indistinguishable from a broken one.
  const EXT_VERSION = "0.30.0";

  // Identifies this script instance to the bridge so exactly one tab drives a
  // given job — and, on <html>, tells an orphaned predecessor it was replaced.
  const TAB_TOKEN = Math.random().toString(36).slice(2) + Date.now().toString(36);
  const ROOT = document.documentElement;
  ROOT.setAttribute("data-ajap-instance", TAB_TOKEN);

  // A newer copy of this script took over the tab: stand down completely.
  const superseded = () => ROOT.getAttribute("data-ajap-instance") !== TAB_TOKEN;

  // ------------------------------------------------------- bridge messaging

  // An extension reload orphans this script: chrome.runtime calls then throw
  // "Extension context invalidated". Every loop checks `orphaned` and stops,
  // instead of spinning against a dead channel.
  let orphaned = false;
  let everServed = false;

  // Every message gets an answer, if only "no answer". A reply that never
  // comes (the service worker stalled or was restarted mid-request) must not
  // leave the command loop waiting on it forever: a tab stuck like that took
  // its job's command, never answered, and never took another.
  const SEND_TIMEOUT_MS = 8000;
  const SLOW_SENDS = { command: 40000,   // the bridge holds /command for 25 s
                       file: 30000 };    // a document, base64-encoded
  const send = (type, payload) =>
    new Promise((resolve) => {
      if (orphaned) return resolve({ ok: false, error: "orphaned" });
      let settled = false;
      const finish = (r) => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        resolve(r);
      };
      const timer = setTimeout(
        () => finish({ ok: false, error: "no answer from the extension" }),
        SLOW_SENDS[type] || SEND_TIMEOUT_MS);
      try {
        chrome.runtime.sendMessage({ type, payload }, (r) => {
          void chrome.runtime.lastError;      // AJAP not running: not an error
          finish(r || { ok: false });
        });
      } catch (e) {
        orphaned = true;
        onOrphaned();
        finish({ ok: false, error: String(e) });
      }
    });
  // Chrome holds back a hidden tab's timers (to once a minute, after a while),
  // and AJAP fills in a window behind yours: a page of dropdowns with a few
  // short waits each took longer than the controller would wait, and the
  // whole fill was thrown away. A hidden page sleeps on the service worker's
  // timer instead, which nothing throttles.
  const sleep = (ms) => (document.hidden
    ? send("sleep", { ms }).then(() => undefined)
    : new Promise((r) => setTimeout(r, ms)));

  // The new service worker re-injects a fresh copy of this script into open
  // tabs. Only if that did not happen — and this tab was actually doing
  // AJAP's work — is it worth interrupting you.
  function onOrphaned() {
    setTimeout(() => {
      if (!everServed || superseded()) return;
      const bar = document.createElement("div");
      bar.textContent = "AJAP was updated and lost contact with this tab. " +
                        "Reload the tab to reconnect (the form may need refilling).";
      bar.style.cssText = "position:fixed;top:0;left:0;right:0;z-index:2147483647;" +
        "padding:10px 16px;background:#8a1c1c;color:#fff;font:14px system-ui;" +
        "text-align:center";
      document.body && document.body.appendChild(bar);
    }, 2500);
  }

  // ------------------------------------------------------- submit interlock
  //
  // The click gate in ajap/flow.py decides not to press Submit. This is the
  // layer that makes it so even when something else tries: a stray Enter in a
  // text field (fillCombobox sends one to commit dropdowns), a site's own
  // script reacting to a filled field, or a bug in code that has not been
  // written yet.
  //
  // The split it relies on is exact rather than heuristic. Every action AJAP
  // takes in this mode is synthetic — .click(), dispatchEvent — and synthetic
  // events carry isTrusted === false. Only the operating system sets
  // isTrusted === true, and only in response to a real person. So: remember
  // when a genuine interaction last happened, and block any submission that
  // is not downstream of one.
  //
  // The single exception is AJAP's own `submit` command, which the bridge only
  // forwards for an application you approved (or that auto mode judged fully
  // confident). It opens a one-submission pass, shared with guard_main.js
  // through data-ajap-pass on <html>; the first submission to use it closes it.
  //
  // NOTE this protects the DOM-driven engine only. The screen-driving engines
  // move the real cursor, and a real cursor produces real trusted events which
  // are indistinguishable from yours — by design, since that is what they are.
  let guardArmed = false;          // on only while AJAP holds this job
  let lastTrusted = 0;
  const HUMAN_WINDOW_MS = 2000;    // a submit this soon after a real click is yours
  const PASS_MS = 8000;            // time an authorized click has to submit
  const PASS_TAIL_MS = 400;        // lets one submission's events all clear

  ["click", "keydown", "pointerdown", "touchstart"].forEach((type) => {
    document.addEventListener(type, (e) => {
      if (e.isTrusted) lastTrusted = Date.now();
    }, true);
  });

  function syncGuard() {
    ROOT.setAttribute("data-ajap-guard", guardArmed ? "1" : "0");
  }

  function grantPass() {
    ROOT.setAttribute("data-ajap-pass", String(Date.now() + PASS_MS));
  }

  function usePass() {
    const until = Number(ROOT.getAttribute("data-ajap-pass")) || 0;
    const now = Date.now();
    if (until <= now) return false;
    ROOT.setAttribute("data-ajap-pass", String(Math.min(until, now + PASS_TAIL_MS)));
    return true;
  }

  // A superseded copy defers to its replacement, which guards the same page.
  function submitAllowed() {
    return superseded() || !guardArmed || Date.now() - lastTrusted < HUMAN_WINDOW_MS || usePass();
  }

  function blockedSubmit(how) {
    try {
      send("report", { diagnostic: { why: "submit-blocked", how,
                                     href: location.href,
                                     version: EXT_VERSION } });
    } catch (e) { /* reporting must never be the thing that fails */ }
    console.warn("[AJAP] blocked a non-human form submission via " + how);
  }

  document.addEventListener("submit", (e) => {
    if (submitAllowed()) return;
    e.preventDefault();
    e.stopImmediatePropagation();
    blockedSubmit("submit event");
  }, true);

  // The page-world half reports what it blocked through the DOM.
  document.addEventListener("ajap:blocked", (e) => blockedSubmit(String(e.detail)));

  // form.submit() fires no submit event at all, so the listener above cannot
  // see it. Patch the programmatic entry points here for AJAP's own code;
  // guard_main.js patches the page's copies.
  const _submit = HTMLFormElement.prototype.submit;
  const _requestSubmit = HTMLFormElement.prototype.requestSubmit;
  HTMLFormElement.prototype.submit = function (...args) {
    if (!submitAllowed()) return blockedSubmit("form.submit()");
    return _submit.apply(this, args);
  };
  if (_requestSubmit) {
    HTMLFormElement.prototype.requestSubmit = function (...args) {
      if (!submitAllowed()) return blockedSubmit("form.requestSubmit()");
      return _requestSubmit.apply(this, args);
    };
  }

  // Text that is a placeholder, not a label. Greenhouse renders a closed
  // dropdown as a control whose only text is "Select..." — reading that as the
  // label makes every dropdown on the page look identical. Workday's closed
  // dropdown reads "Select One".
  const PLACEHOLDER = /^(select(\s+one)?\s*[.…]*|choose(\s+one)?\s*[.…]*|--+|—|please select.*)$/i;

  // -------------------------------------------------------------- shadow DOM
  //
  // Web-component forms (SmartRecruiters' one-click apply, Salesforce and
  // many careers SPAs) keep their inputs and buttons inside open shadow
  // roots, where document.querySelectorAll never looks: Medivo's form read as
  // "no fields at all". Every page query goes through deepAll, which also
  // searches each open shadow root. The list of roots is cached for a moment
  // because one page read runs a dozen queries.
  let shadowCache = { at: 0, roots: [] };
  const closedRoots = (typeof chrome !== "undefined" && chrome.dom &&
                       chrome.dom.openOrClosedShadowRoot)
    ? (el) => { try { return chrome.dom.openOrClosedShadowRoot(el); } catch (e) { return null; } }
    : null;
  function shadowRoots() {
    const now = Date.now();
    if (now - shadowCache.at < 800) return shadowCache.roots;
    const roots = [];
    const walk = (root, depth) => {
      if (depth > 12) return;
      const all = root.querySelectorAll("*");
      for (let i = 0; i < all.length; i++) {
        const el = all[i];
        // A closed root is invisible to the page, but an extension may open
        // it (chrome.dom): custom elements are where they live.
        const sr = el.shadowRoot || (closedRoots && el.tagName.includes("-")
          ? closedRoots(el) : null);
        if (sr) { roots.push(sr); walk(sr, depth + 1); }
      }
    };
    try { walk(document, 0); } catch (e) { /* the page changed mid-walk */ }
    shadowCache = { at: now, roots };
    return roots;
  }

  function deepAll(sel) {
    const out = Array.from(document.querySelectorAll(sel));
    for (const root of shadowRoots()) {
      try { out.push(...root.querySelectorAll(sel)); } catch (e) { /* gone */ }
    }
    return out;
  }

  // The shadow host an element lives under, or null in the light DOM.
  function hostOf(el) {
    const root = el && el.getRootNode && el.getRootNode();
    return root && root.host ? root.host : null;
  }

  // closest(), crossing out of shadow roots into their hosts' trees.
  function closestDeep(el, sel) {
    let node = el;
    while (node) {
      const hit = node.closest && node.closest(sel);
      if (hit) return hit;
      node = hostOf(node);
    }
    return null;
  }

  // An id lookup in the element's own tree first (ids are per shadow root).
  function byId(el, id) {
    const root = el && el.getRootNode && el.getRootNode();
    return (root && root.getElementById && root.getElementById(id)) ||
           document.getElementById(id);
  }

  function labelElementFor(el) {
    if (!el.id) return null;
    const sel = `label[for="${CSS.escape(el.id)}"]`;
    const root = el.getRootNode && el.getRootNode();
    return (root && root.querySelector && root.querySelector(sel)) ||
           document.querySelector(sel);
  }

  // The focused element, through shadow roots.
  function activeDeep() {
    let a = document.activeElement;
    while (a && a.shadowRoot && a.shadowRoot.activeElement) a = a.shadowRoot.activeElement;
    return a;
  }

  // Visible text including what shadow roots render (innerText stops at a
  // shadow host).
  function shadowText(limit) {
    let text = "";
    for (const root of shadowRoots()) {
      if (text.length >= limit) break;
      Array.from(root.children || []).forEach((c) => {
        if (c.tagName !== "STYLE" && c.tagName !== "SCRIPT" && c.innerText)
          text += "\n" + c.innerText;
      });
    }
    return text.slice(0, limit);
  }

  function deepText(limit) {
    const text = (document.body && document.body.innerText) || "";
    return (text.length >= limit ? text : text + shadowText(limit - text.length))
      .slice(0, limit);
  }

  // ------------------------------------------------------------------ labels

  function cleanLabel(text) {
    const t = (text || "").replace(/\s+/g, " ").trim();
    return PLACEHOLDER.test(t) ? "" : t;
  }

  function labelFor(el) {
    const lab = labelElementFor(el);
    if (lab) {
      const t = cleanLabel(lab.innerText);
      if (t) return t;
    }
    const wrapping = closestDeep(el, "label");
    if (wrapping) {
      const t = cleanLabel(wrapping.innerText);
      if (t) return t;
    }
    const ref = el.getAttribute("aria-labelledby");
    if (ref) {
      const text = ref.split(/\s+/).map((id) => byId(el, id))
        .filter(Boolean).map((n) => n.innerText || "").join(" ");
      const t = cleanLabel(text);
      if (t) return t;
    }
    const aria = cleanLabel(el.getAttribute("aria-label"));
    if (aria) return aria;

    // A <label> that merely *precedes* the control (no `for`, no wrapping) is
    // extremely common in ATS markup. Check siblings before walking up, or an
    // ancestor's text hands back a section heading ("Education") instead of the
    // field's own label ("Discipline").
    let sib = el.previousElementSibling, steps = 0;
    while (sib && steps++ < 4) {
      if (sib.tagName === "LABEL") {
        const t = cleanLabel(sib.innerText);
        if (t) return t;
      }
      const t = cleanLabel(sib.innerText);
      // Consent and eligibility questions are frequently a paragraph, not a
      // phrase ("Are you authorized to work... We are an in-office company,
      // Monday to Friday... please confirm"). An 80-character cap dropped
      // those entirely, leaving the field with no label and nothing to
      // match on. The guard that matters is "contains no controls of its
      // own", not length.
      if (t && t.length < 600 && !sib.querySelector("input,select,textarea")) return t;
      sib = sib.previousElementSibling;
    }

    // Walk up, and at each level look for a label element before falling back
    // to raw text (raw text of a wrapper includes the control's own "Select...").
    let node = el.parentElement, hops = 0;
    while (node && hops++ < 4) {
      const lab = node.querySelector(":scope > label, :scope > legend");
      if (lab) {
        const t = cleanLabel(lab.innerText);
        if (t) return t;
      }
      node = node.parentElement;
    }
    // Some forms label a box with nothing but its placeholder ("LinkedIn
    // Profile"); without it the recap listed the answer under "?".
    const own = cleanLabel(el.getAttribute("placeholder"));
    if (own) return own;
    // A web component's input: the component itself carries the label
    // (<spl-input label="First name">), or sits under a <label> of its own.
    const host = hostOf(el);
    if (host) {
      const t = cleanLabel(host.getAttribute("label") || host.getAttribute("aria-label") ||
                           host.getAttribute("placeholder") || "");
      return t || labelFor(host);
    }
    return "";
  }

  // A required marker is a red asterisk far more often than a `required` attr.
  function isRequired(el, label) {
    if (el.required || el.getAttribute("aria-required") === "true") return true;
    const host = hostOf(el);
    if (host && (host.hasAttribute("required") || host.getAttribute("aria-required") === "true"))
      return true;
    if (/[*★]|\(required\)|\brequired\b/i.test(label)) return true;
    const holder = el.closest("div,fieldset,section,li") || el.parentElement;
    if (holder) {
      if (holder.querySelectorAll('.required,.asterisk,[class*="required"]').length)
        return true;
    }
    return false;
  }


  // Rendered and on the page, whatever its enabled state.
  function isShown(el) {
    const style = getComputedStyle(el);
    if (style.display === "none" || style.visibility === "hidden") return false;
    const box = el.getBoundingClientRect();
    return box.width > 0 && box.height > 0;
  }

  // Something a person could type into or pick right now.
  function visible(el) {
    if (el.type === "hidden" || el.disabled || el.readOnly) return false;
    if (!isShown(el)) return false;
    // Parked off the left/top edge: a bot trap, or a stand-in nobody sees.
    const box = el.getBoundingClientRect();
    return box.right + window.scrollX > 0 && box.bottom + window.scrollY > 0;
  }

  // A field left on the page for bots to fill ("honey-pot"): filling it gets
  // the application thrown away, so it is never a field at all.
  // Workday's is a text box named "website", labelled "This input is for
  // robots only, do not enter if you're human", 1 pixel wide: filling it with
  // your website made Workday quietly refuse the new account (BirchTech).
  const HONEYPOT_RE = /honey\s*-?\s*pot|^hp[-_]|bot[-_]?(field|trap|check)|beecatcher|leave\s+(this\s+)?(field\s+)?(empty|blank)|for\s+robots\s+only|robots?\s+only|do\s+not\s+(enter|fill)[^.]{0,30}\bhuman|if\s+you('|\u2019)?re\s+(a\s+)?human/i;
  const TEXTLIKE = ["text", "email", "tel", "url", "number", "search", "password", ""];
  function isHoneypot(el) {
    const words = [el.name, el.id, el.className, el.getAttribute("aria-label"),
                   el.placeholder, el.getAttribute("data-automation-id")]
      .filter((v) => typeof v === "string").join(" ");
    if (HONEYPOT_RE.test(words)) return true;
    const lab = labelElementFor(el);
    if (lab && HONEYPOT_RE.test(lab.textContent || "")) return true;
    // A text box nobody could see to type in: a pixel or less in either
    // direction. (Checkboxes drawn by the page are 0x0 on purpose and are
    // handled by styledBoxShown.)
    // react-select's search box is a couple of pixels wide until you type,
    // so width alone only counts for boxes that are not typeaheads.
    // ...nor for Workday's date boxes, which are invisible by design: the
    // digits are drawn by a "-display" element beside each (see dateBoxShown).
    if (el.tagName === "INPUT" && TEXTLIKE.includes((el.type || "").toLowerCase()) &&
        !dateBoxShown(el)) {
      const box = el.getBoundingClientRect();
      if (box.height <= 2 || (box.width <= 2 && !isTypeahead(el))) return true;
    }
    return false;
  }

  // A box drawn by the page: the real <input type=checkbox|radio> is 0x0 or
  // transparent inside a label you click (Oracle's "I agree with the terms").
  function styledBoxShown(el) {
    if (el.disabled || !["checkbox", "radio"].includes(el.type)) return false;
    const label = closestDeep(el, "label") || labelElementFor(el);
    return !!label && isShown(label);
  }

  // A stand-in the page keeps for its own validation, not a control anyone
  // uses: react-select renders an opacity-0 `required` input beside every
  // dropdown (aria-hidden, unreachable by Tab). Collected, it becomes a second
  // copy of the question, labelled with whatever text sits next to it — the
  // dropdown's chosen value, or its open menu.
  function isShadowInput(el) {
    return el.getAttribute("aria-hidden") === "true" && el.tabIndex < 0;
  }

  // File inputs are usually visually hidden behind an "Attach" button, and
  // the ATS often swaps the input out for a filename chip once a file is in.
  // Neither is a reason to lose track of a slot.
  function fileSlotShown(el) {
    return !el.disabled && el.isConnected &&
           isShown(closestDeep(el, '[role=group],fieldset,div') || hostOf(el) || el);
  }

  // Search-as-you-type widgets have no <option> elements: typing leaves visible
  // text but selects nothing, so the form submits an empty school.
  function isTypeahead(el) {
    if (el.tagName.toLowerCase() === "select") return false;
    const role = el.getAttribute("role");
    if (role === "combobox" || isPromptSearch(el)) return true;
    const auto = el.getAttribute("aria-autocomplete");
    if (auto === "list" || auto === "both") return true;
    if (el.getAttribute("aria-haspopup") === "listbox") return true;
    if (el.hasAttribute("aria-expanded")) return true;
    if (/select__input|react-select/i.test(el.className || "")) return true;
    if (el.closest('[class*="select__control"],[class*="react-select"]')) return true;
    const host = hostOf(el);
    return !!host && /select|combo|autocomplete|typeahead/i.test(host.tagName);
  }

  // ------------------------------------------------------ Workday widgets
  //
  // Three controls that are not form elements as far as the DOM is concerned,
  // named by ARIA (so other ATSs built the same way benefit) with Workday's
  // data-automation-ids as extra hints.

  // A "Select One" dropdown: a button that opens a listbox popup appended to
  // <body>. Its options exist only while it is open, and its value is its text.
  const LISTBOX_BUTTON_SEL = 'button[aria-haspopup="listbox"], [role=button][aria-haspopup="listbox"]';
  const isListboxButton = (el) => !!el && el.matches && el.matches(LISTBOX_BUTTON_SEL);

  // Text a person sees on a control, without decoration hidden from screen
  // readers (the caret after "Select One") or the buttons inside it (a pill's
  // "×").
  function ownText(el) {
    let text = "";
    el.childNodes.forEach((n) => {
      if (n.nodeType === Node.TEXT_NODE) text += n.textContent;
      else if (n.nodeType === Node.ELEMENT_NODE && n.getAttribute("aria-hidden") !== "true" &&
               n.tagName !== "BUTTON" && n.getAttribute("role") !== "button")
        text += " " + ownText(n);
    });
    return text.replace(/\s+/g, " ").trim();
  }

  // Workday keeps a "Select One"'s chosen id in a bare <input> right after
  // the button: the page's own bookkeeping, never a second question.
  const isListboxMirror = (el) => el.tagName === "INPUT" && !el.id && !el.name &&
    isListboxButton(el.previousElementSibling);

  function listboxValue(el) {
    return cleanLabel(ownText(el));
  }

  // The question a "Select One" asks. Workday's aria-label reads "Country
  // United States of America Required": the current value and "Required"
  // are not part of the question.
  function listboxLabel(el) {
    const lab = labelElementFor(el);
    const own = lab && cleanLabel(lab.innerText);
    if (own) return own;
    const ref = (el.getAttribute("aria-labelledby") || "").split(/\s+/)
      .filter((id) => id && id !== el.id).map((id) => byId(el, id))
      .filter(Boolean).map((n) => n.innerText || "").join(" ");
    if (cleanLabel(ref)) return cleanLabel(ref);
    let aria = el.getAttribute("aria-label") || "";
    const value = ownText(el);
    if (value) aria = aria.split(value).join(" ");
    aria = cleanLabel(aria.replace(/\b(required|select one)\b/gi, " "));
    if (aria) return aria;
    // Workday's application questions: the question is the <legend> of the
    // fieldset around the button, whose own aria-label is only "Select One
    // Required".
    const box = closestDeep(el, 'fieldset, [data-automation-id^="formField-"]');
    const head = box && (box.querySelector("legend") || box.querySelector("label"));
    const asked = head && cleanLabel(head.innerText);
    if (asked) return asked;
    const plain = cleanLabel(labelFor(el).replace(/\b(required|select one)\b/gi, " "));
    return plain || groupLabel(el);
  }

  // A searchable "prompt": a search box that only searches on Enter, whose
  // choice is shown as a pill (data-automation-id=selectedItem) beside it.
  const PROMPT_SEL = '[data-automation-id="multiSelectContainer"]';
  // Workday lists a prompt's pills as role=option in a role=listbox.
  const PILLS_SEL = '[data-automation-id="selectedItemList"]';
  const isPromptSearch = (el) => !!el && el.tagName === "INPUT" && !!el.closest(PROMPT_SEL);

  function promptChoice(el) {
    const box = el.closest(PROMPT_SEL);
    if (!box) return "";
    return Array.from(box.querySelectorAll('[data-automation-id="selectedItem"]'))
      .map((p) => ownText(p)).filter(Boolean).join(", ");
  }

  // A date typed into separate Month / Day / Year boxes. The boxes are one
  // question: collected as one field, on the first box, and filled together.
  const DATE_PARTS = { Month: "MM", Day: "DD", Year: "YYYY" };
  function datePart(el) {
    if (!el || el.tagName !== "INPUT") return null;
    const aid = (el.getAttribute("data-automation-id") || "").match(/dateSection(Month|Day|Year)/);
    if (aid) return DATE_PARTS[aid[1]];
    const hint = (el.getAttribute("aria-label") || el.placeholder || "").trim();
    if (/^(month|mm)$/i.test(hint)) return "MM";
    if (/^(day|dd)$/i.test(hint)) return "DD";
    if (/^(year|yyyy)$/i.test(hint)) return "YYYY";
    return null;
  }

  // The segments of the date `el` belongs to, in order, or null.
  function dateSegments(el) {
    if (!datePart(el)) return null;
    // Workday wraps each date; elsewhere the boxes share a parent (or its
    // parent, when each box has a wrapper of its own).
    const wrapper = el.closest('[data-automation-id="dateInputWrapper"]');
    let box = wrapper || el.parentElement;
    for (let hops = 0; box && hops < (wrapper ? 1 : 2); hops++, box = box.parentElement) {
      const segs = Array.from(box.querySelectorAll("input")).filter((n) => datePart(n));
      // A Workday date may be a lone box (a year): still a date, not text.
      // One of each part at most: a start year and an end year side by
      // side are two dates, not one.
      const parts = segs.map((n) => datePart(n));
      if (segs.length >= (wrapper ? 1 : 2))
        return segs.length <= 3 && new Set(parts).size === parts.length ? segs : null;
    }
    return null;
  }

  const isDateStart = (el) => { const segs = dateSegments(el); return !!segs && segs[0] === el; };

  // The date's question: its first box's own label, else the label beside
  // the group ("Expected graduation date"), never a box's "Month".
  function dateLabel(el) {
    const lab = labelElementFor(el);
    if (lab && cleanLabel(lab.innerText)) return cleanLabel(lab.innerText);
    const segs = dateSegments(el);
    const box = el.closest('[data-automation-id="dateInputWrapper"]') ||
                (segs && segs[0].parentElement);
    const aria = box && cleanLabel(box.getAttribute("aria-label"));
    if (aria) return aria;
    let node = box && box.parentElement, hops = 0;
    while (node && hops++ < 4) {
      const head = node.querySelector(":scope > label, :scope > legend");
      if (head && cleanLabel(head.innerText)) return cleanLabel(head.innerText);
      node = node.parentElement;
    }
    return box ? groupLabel(box) : labelFor(el);
  }

  // On Workday the box itself is invisible (zero-size or transparent) and a
  // "-display" element beside it draws the digits, so the box is "shown" when
  // its date wrapper is.
  function dateBoxShown(el) {
    if (!datePart(el) || el.disabled) return false;
    const box = el.closest('[data-automation-id="dateInputWrapper"]');
    return !!box && isShown(box);
  }

  // What one box holds. A controlled spinbutton says so itself — in its
  // "-display" element, or in what it announces — and that is the only word
  // taken for it: text written into the input that the widget never took is
  // not a value. A plain box holds its own text.
  function segValue(seg) {
    const digits = (t) => (/^\d+$/.test(String(t == null ? "" : t).trim()) ? String(t).trim() : "");
    const shown = seg.parentElement &&
      seg.parentElement.querySelector('[data-automation-id$="-display"]');
    const spoken = seg.getAttribute("aria-valuetext");
    if (!shown && spoken === null) return seg.value;
    const said = digits(shown && shown.textContent) || digits(spoken) ||
                 digits(seg.getAttribute("aria-valuenow"));
    return said ? said.padStart(datePart(seg) === "YYYY" ? 4 : 2, "0") : "";
  }

  function dateValue(el) {
    const values = (dateSegments(el) || [el]).map(segValue);
    return values.every(Boolean) ? values.join("/") : "";
  }

  // "2027-05-20", "05/20/2027", "05/2027", "May 2027", "May 20, 2027", "2027"
  // -> {MM, DD, YYYY}; the day is 01 when the value has none.
  const MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep",
                  "oct", "nov", "dec"];
  function parseDate(value) {
    const v = String(value || "").trim();
    let m;
    const out = (y, mo, d) => ({ YYYY: String(y), MM: mo ? String(mo).padStart(2, "0") : "",
                                 DD: String(d || 1).padStart(2, "0") });
    if ((m = v.match(/^(\d{4})-(\d{1,2})(?:-(\d{1,2}))?/))) return out(m[1], m[2], m[3]);
    if ((m = v.match(/^(\d{1,2})\/(\d{1,2})\/(\d{4})$/))) return out(m[3], m[1], m[2]);
    if ((m = v.match(/^(\d{1,2})\/(\d{4})$/))) return out(m[2], m[1]);
    if ((m = v.match(/^([A-Za-z]{3,})\.?\s+(?:(\d{1,2}),?\s+)?(\d{4})$/))) {
      const mo = MONTHS.indexOf(m[1].slice(0, 3).toLowerCase()) + 1;
      return mo ? out(m[3], mo, m[2]) : null;
    }
    if ((m = v.match(/^(\d{4})$/))) return out(m[1], "");
    return null;
  }

  // ---------------------------------------------------------------- extract

  // Radios and checkboxes are one *question* with several options. Extracted
  // individually they arrive as N mystery fields labelled "Statistics",
  // "Putnam", "USACO" with no way to tell what question they answer.
  function groupKey(el) {
    const box = closestDeep(el, "fieldset,[role=group],[role=radiogroup]");
    const boxKey = () => {
      if (!box.__ajapGroupId) box.__ajapGroupId = "grp:" + Math.random().toString(36).slice(2);
      return box.__ajapGroupId;
    };
    // Ashby names each checkbox after its option, so the name alone splits
    // one "select all that apply" into lone boxes that each look like an
    // agreement. Boxes sharing a fieldset are one question.
    if (el.type === "checkbox" && box &&
        box.querySelectorAll("input[type=checkbox]").length > 1) return boxKey();
    if (el.name) return "name:" + el.name;
    return box ? boxKey() : null;
  }

  // A fieldset around a whole section ("Education") rather than one question
  // holds other questions' controls too. Its legend is the section heading,
  // which is what an Ashby radio group ("current level of education") was
  // being labelled with.
  function isSectionBox(box, el) {
    return Array.from(box.querySelectorAll("input,select,textarea")).some((c) =>
      c.type !== el.type || (el.name ? c.name !== el.name : false));
  }

  function groupLabel(el) {
    let box = closestDeep(el, "fieldset,[role=group],[role=radiogroup]");
    if (box && isSectionBox(box, el)) box = null;
    if (box) {
      // Ashby heads its fieldsets with a <label> rather than a <legend>: a
      // direct child, where each option's own label is nested deeper.
      const legend = box.querySelector(":scope > legend") ||
                     box.querySelector(":scope > label");
      if (legend) {
        const t = cleanLabel(legend.innerText);
        if (t) return t;
      }
      const aria = cleanLabel(box.getAttribute("aria-label"));
      if (aria) return aria;
      const ref = box.getAttribute("aria-labelledby");
      if (ref) {
        const node = byId(box, ref);
        if (node) {
          const t = cleanLabel(node.innerText);
          if (t) return t;
        }
      }
    }
    // Fall back to the nearest text above the group — beside it, or beside
    // one of its wrappers: Lever nests each option in label > li > ul inside
    // a field div, with the question in the div before that. The climb stops
    // at a wrapper that also holds another question's controls.
    let node = box || el, hops = 0;
    while (node && hops++ < 6) {
      let sib = node.previousElementSibling, steps = 0;
      while (sib && steps++ < 4) {
        const t = cleanLabel(sib.innerText);
        // Long questions are still questions.
        if (t && t.length < 600 && !sib.querySelector("input,select,textarea")) return t;
        sib = sib.previousElementSibling;
      }
      node = node.parentElement;
      if (node && holdsOtherControls(node, el, box)) break;
    }
    return "";
  }

  function holdsOtherControls(node, el, box) {
    return Array.from(node.querySelectorAll("input,select,textarea")).some((c) =>
      box ? !box.contains(c) : !(el.name && c.name === el.name));
  }

  // An upload's own <label> is the button text ("Attach", "Upload"); the
  // question it answers ("Resume/CV*") labels the group around it.
  function fileLabel(el) {
    const box = el.closest("fieldset,[role=group],label");
    if (box && box.tagName !== "LABEL") return groupLabel(el) || labelFor(el);
    // A wrapping <label> also holds the widget's changing status ("Resume.pdf",
    // "Analyzing resume..."), and a label that changes between passes is a
    // different question to everything downstream. Its first piece of text
    // outside the upload control is the question.
    const head = box && Array.from(box.children).find((c) =>
      !c.contains(el) && cleanLabel(c.innerText));
    if (head) return cleanLabel(head.innerText);
    // A bare drop zone (Ashby's "Autofill from resume") labels nothing; the
    // words around it are the only clue to what it is for.
    let node = el.parentElement, hops = 0;
    const own = labelFor(el);
    while (!own && node && hops++ < 3) {
      const t = cleanLabel(node.innerText);
      if (t && t.length < 300 && node.querySelectorAll("input").length === 1) return t;
      node = node.parentElement;
    }
    return own;
  }

  // More site furniture, each found by a job it stopped (2026-09-30).
  // LinkedIn's footer "Select language" picker made every posting look like a
  // one-field form, so its Apply read as a submit and was never pressed.
  // Climatek's careers search page (Phenom) offered its filters — "Sales (530)
  // Jobs", "Sort by" — as questions, and they were texted to you to answer.
  // TicketNest's footer "text me the app" phone box hid the Greenhouse form
  // in the frame beside it. None of these is a question an employer asks.
  const PAGE_CHROME_SEL = "header, footer, [role=banner], [role=contentinfo], [role=navigation]";
  const IN_PAGE_SEL = "form, fieldset, article, [role=dialog], dialog";
  // A word in a class or id marks a widget only on something the size of
  // one. Climatek's careers site (Phenom) puts class "cookie-popup-top" on
  // <body>: every field of its application form was thrown away as cookie
  // banner furniture, and the form read as "no fields at all".
  const SMALL_BOX = ':not(html):not(body):not(main):not(form)' +
                    ':not(:has(main, [role=main], [role=banner], footer, ' +
                    'input[type=file], input[type=password]))';
  const boxed = (...sels) => sels.map((sel) => sel + SMALL_BOX).join(", ");
  // "facet" as a word of the name ("phs-facet-results"), not a run of
  // letters inside another ("surfaceTint").
  const WIDGET_SEL = boxed('[class*="chatbot" i]', '[id*="chatbot" i]',
                           '[class*="chat-widget" i]', '[class~="facet" i]',
                           '[class*="facet-" i]', '[class*="-facet" i]',
                           '[class*="facet_" i]', '[class*="_facet" i]',
                           '[id^="facet" i]', '[id*="-facet" i]', '[id*="_facet" i]',
                           '[data-ph-at-id*="facet" i]');
  const LANGUAGE_RE = /^\s*(select|choose|change|site|display)\s+(a\s+|your\s+)?(language|locale|region|country\s*\/\s*region)\s*$/i;
  const LANGUAGE_ID_RE = /lang(uage)?[-_]?(select|switch|pick|menu|dropdown|listbox)|locale[-_]?(select|switch|pick)/i;
  const LIST_TOOL_RE = /^\s*(sort(ed)?(\s+by)?|order\s+by|filter(\s+by)?|(results?|items?|jobs?)\s+per\s+page|show\s+\d+|view\s+as)\b/i;
  // "Sales (530) Jobs", "Engineering (171)", and the screen-reader form
  // "Sales 530 jobs": a filter with its count, never an answer.
  const FACET_RE = /\(\s*\d[\d,]*\s*\)\s*(jobs?|results?|openings?|positions?|roles?)?\s*$/i;
  const FACET_ARIA_RE = /^\D.*\s\d[\d,]*\s+(jobs?|results?|openings?|positions?)\s*$/i;
  const SAVE_JOB_RE = /^\s*(save|saved|unsave)(\s+(this\s+)?(job|role|position|posting|search))?\s*$|^\s*(bookmark|favou?rite|add\s+to\s+(favou?rites|job\s*cart))\b/i;
  const CHAT_RE = /^\s*(ask\s+(me\s+)?(anything|a\s+question)|type\s+(a|your)\s+(message|question)|message\s+us)/i;
  // A box that signs you up for something else.
  const SIGNUP_BOX_RE = /job\s*alerts?|notif(y|ied|ications?)|subscribe|newsletter|talent\s+(community|network)|stay\s+(in\s+touch|connected|updated)|sign\s+up\s+for\s+(updates|alerts|e-?mails)|get\s+the\s+app|text\s+me\s+(the|a)\s+link|download\s+(the\s+|our\s+)?app|message\s+and\s+data\s+rates/i;

  // A page of many jobs — search results, a careers home — rather than one
  // job's page. Everything to fill there is a search tool, its "Apply"
  // buttons belong to other jobs, and its Next pages through results.
  const LISTING_URL_RE = /\/(search-results|search-jobs|job-search|jobsearch|searchjobs|search)(\/|\?|$)/i;
  const LISTING_TITLE_RE = /^\s*(search\s+results|job\s+search|search\s+(for\s+)?jobs|all\s+jobs|open\s+positions|current\s+openings|job\s+openings)\b/i;
  const JOB_LINK_RE = /\/(jobs?|positions?|openings?|requisitions?|vacanc(y|ies)|postings?)\/[^?#]*\d/i;
  let listingCache = { at: 0, href: "", value: false };
  function isListing() {
    const now = Date.now();
    if (now - listingCache.at < 800 && listingCache.href === location.href)
      return listingCache.value;
    let value = false;
    try {
      // Filters with counts are a results page whatever else is on it.
      const facets = deepAll("input[type=checkbox]").filter((el) =>
        FACET_RE.test(labelFor(el) || "") ||
        FACET_ARIA_RE.test(el.getAttribute("aria-label") || "")).length;
      if (facets >= 3) value = true;
      else if (!deepAll("input[type=file], input[type=password]").length &&
               (LISTING_URL_RE.test(location.pathname) ||
                LISTING_TITLE_RE.test(document.title || ""))) {
        const jobs = new Set(deepAll("a[href]")
          .map((a) => (a.href || "").split(/[?#]/)[0])
          .filter((href) => JOB_LINK_RE.test(href)));
        value = jobs.size >= 4;
      }
    } catch (e) { value = false; }
    listingCache = { at: now, href: location.href, value };
    return value;
  }

  function siteFurniture(el, type) {
    if (el.type === "file" || el.type === "password") return false;
    // A form that says it is the application is taken at its word — "apply"
    // or "application", not any "appl": TicketNest's "text me the app" form
    // has the class TextAppLink.
    const form = el.closest("form");
    if (form && /appl(y|ication|icant)/i.test((form.id || "") + " " + (form.className || "")))
      return false;
    return namedFurniture(el, type) || isListing();
  }

  // Whether this piece of the page holds a way on that a rule could press:
  // an Apply, a Next, an "I accept". Every furniture rule that goes by where
  // a box sits fails closed on it — a box that shares a form (or a header)
  // with such a button may be what that button sends, and stays a field.
  // (JS_CONSENT_RE: kept in step with flow.CONSENT_RE.)
  const JS_CONSENT_RE = /^\s*(i\s+(accept|agree|consent|acknowledge)|(accept|agree|acknowledge|consent)\s+(and|&)\s+(continue|proceed)|i\s+have\s+read\s+and\s+(accept|agree))\s*$/i;
  const WAY_ON_RE = /^\s*(next|continue|proceed|review|save\s+(and|&)\s+(continue|next))\b/i;
  // Everything under `box` matching `sel`, through shadow roots.
  function within(box, sel) {
    return deepAll(sel).filter((n) => {
      for (let at = n; at; at = at.parentNode || at.host)
        if (at === box) return true;
      return false;
    });
  }
  function holdsWayOn(box) {
    const own = box.tagName === "FORM" ? Array.from(box.elements) : [];
    return own.concat(within(box,
      'button, a, [role=button], [role=link], input[type=submit], input[type=button], ' +
      'input[type=image]')).some((n) => {
      if (["INPUT", "SELECT", "TEXTAREA"].includes(n.tagName) &&
          !["submit", "button", "image"].includes(n.type)) return false;
      const text = controlLabel(n);
      return APPLY_LINK_RE.test(text) || WAY_ON_RE.test(text) || JS_CONSENT_RE.test(text);
    });
  }

  // Furniture by what it is called and where it sits.
  function namedFurniture(el, type) {
    if (closestDeep(el, WIDGET_SEL)) return true;
    // A slider nobody labelled is a video's scrubber or a carousel's handle
    // (Lyft's posting has one), not a question.
    if (type === "range" && !labelFor(el)) return true;
    // The page's own header and footer, not the header of a form, a
    // dialog or an article.
    // A header or footer holds a search box, a language picker, a newsletter
    // sign-up: a zone with more boxes than that is where the form lives.
    const zone = closestDeep(el, PAGE_CHROME_SEL);
    if (zone && !(zone.parentElement && closestDeep(zone.parentElement, IN_PAGE_SEL)) &&
        within(zone, "input:not([type=hidden]), select, textarea").length <= 3 &&
        !holdsWayOn(zone))
      return true;
    // The rules below go by a label alone, so they stop at the door of a
    // real form: "Language" can be a question an employer asks.
    const around = el.closest("form, [role=form]");
    if (around && around.querySelectorAll(
          "input:not([type=hidden]), select, textarea").length > 4) return false;
    const label = labelFor(el) || "";
    const aria = el.getAttribute("aria-label") || "";
    if (LANGUAGE_RE.test(label) || LANGUAGE_RE.test(aria) ||
        LANGUAGE_ID_RE.test((el.name || "") + " " + (el.id || ""))) return true;
    if (LIST_TOOL_RE.test(label) || LIST_TOOL_RE.test(aria)) return true;
    if (type === "checkbox" || type === "radio") {
      if (FACET_RE.test(label) || FACET_RE.test(aria)) return true;
      if (type === "checkbox" && (FACET_ARIA_RE.test(aria) || SAVE_JOB_RE.test(label) ||
                                  SAVE_JOB_RE.test(aria) || /^save[-_]/i.test(el.id || "")))
        return true;
    }
    if (CHAT_RE.test(el.placeholder || "")) return true;
    // A small form that signs you up for something else, by its own words
    // (its name, headings, labels and buttons — not its small print) — and
    // never one that holds an Apply or a Next of its own.
    const form = el.closest("form");
    if (form && !form.querySelector("input[type=file]") && !holdsWayOn(form)) {
      const inputs = Array.from(form.elements).filter((n) =>
        ["INPUT", "SELECT", "TEXTAREA"].includes(n.tagName) &&
        !["hidden", "submit", "button", "reset", "image"].includes(n.type));
      const words = Array.from(form.querySelectorAll(
        "h1, h2, h3, h4, h5, h6, legend, label, button, input[type=submit]"))
        .map((n) => n.innerText || n.value || n.getAttribute("title") || "")
        .join(" ").slice(0, 400);
      if (inputs.length <= 3 && SIGNUP_BOX_RE.test(
            [words, form.id, form.className, aria, el.name, el.id]
              .filter((v) => typeof v === "string").join(" ")))
        return true;
    }
    return false;
  }

  // Site furniture that is not part of any application: a job-search box in
  // the header (LinkedIn, every careers site) and cookie-banner toggles. On a
  // posting they made the page look like a form, and on a form-looking page
  // an Apply button is treated as the submit — so the walk never went in.
  const SEARCH_RE = /^\s*search\b|\bsearch\s+(jobs|by|for|keywords?)\b|^\s*keywords?\s*$/i;
  // A posting's "email me jobs like this" box (SuccessFactors' "Select how
  // often (in days) to receive an alert") is not the application either.
  const ALERT_RE = /\b(job\s+alerts?|receive\s+(an?\s+)?alerts?|create\s+(an?\s+)?alert|alert\s+frequency|notify\s+me\s+(of|about|when)|similar\s+jobs)\b/i;
  // ("cookie" as a word in a class or id only on something banner-sized:
  // see SMALL_BOX.)
  const COOKIE_SEL = '#onetrust-consent-sdk, #CybotCookiebotDialog, ' +
                     boxed('[id*="cookie" i]', '[class*="cookie" i]');
  const FURNITURE_SEL = '[role=search], nav, ' + COOKIE_SEL;
  // A box named for job alerts, outside a form that says it is the application.
  function alertBox(el) {
    if (el.closest("form[id*=appl i], form[class*=appl i]")) return false;
    const text = [el.getAttribute("aria-label"), el.placeholder, el.name, el.id]
      .filter(Boolean).join(" ");
    return ALERT_RE.test(text + " " + labelFor(el));
  }
  function notApplication(el, type) {
    if (type === "search" || closestDeep(el, FURNITURE_SEL)) return true;
    // A Workday prompt's box says "Search" too, and is a question.
    if (isPromptSearch(el)) return false;
    const text = [el.getAttribute("aria-label"), el.placeholder, el.name, el.id]
      .filter(Boolean).join(" ");
    const inApplication = !!el.closest("form[id*=appl i], form[class*=appl i]");
    if (!inApplication && ALERT_RE.test(text + " " + labelFor(el))) return true;
    if (SEARCH_RE.test(text) && !inApplication) return true;
    return siteFurniture(el, type);
  }

  function collect() {
    const nodes = deepAll("input, select, textarea, [role=combobox], " + LISTBOX_BUTTON_SEL)
      // A combobox component wrapping its own input is one field, not two.
      .filter((el, _, all) => !(el.shadowRoot && el.getAttribute("role") === "combobox" &&
                                all.some((o) => o !== el && hostOf(o) === el)));
    const fields = [];
    const targets = [];          // parallel: element, or {group:[{node,text}]}
    const groups = new Map();    // groupKey -> field index

    nodes.forEach((el) => {
      if (isShadowInput(el) || isHoneypot(el)) return;
      if (isListboxMirror(el)) return;
      if (el.type === "file" ? !fileSlotShown(el)
                             : !(visible(el) || styledBoxShown(el) || dateBoxShown(el))) return;
      const tag = el.tagName.toLowerCase();
      // A "Select One" button is a choice list, whatever its tag says.
      const type = isListboxButton(el) ? "select"
        : (el.type || el.getAttribute("role") || tag).toLowerCase();
      if (["submit", "button", "reset", "image"].includes(type)) return;
      if (notApplication(el, type)) return;

      if (isListboxButton(el)) {
        // Only one that is a question on the form: a language picker or a
        // "Sort by" in the site's header is a listbox button too.
        if (!(labelElementFor(el) ||
              el.closest('form, fieldset, [data-automation-id^="formField"]'))) return;
        // Its options are read by opening it (see probeListbox); until then
        // it is filled like a typeahead.
        const label = listboxLabel(el);
        const idx = fields.length;
        const field = {
          idx, tag, type, label,
          name: el.getAttribute("name") || "", id: el.id || "", placeholder: "",
          // Its aria-label carries the current value too ("Country United
          // States of America Required"): the label alone is the question.
          aria_label: "", autocomplete: "",
          required: isRequired(el, label + " " + (el.getAttribute("aria-label") || "")),
          role: el.getAttribute("role") || "button",
          is_typeahead: !el.__ajapOptions,
        };
        if (el.__ajapOptions) field.options = el.__ajapOptions.map((t) => ({ value: t, text: t }));
        fields.push(field);
        targets.push(el);
        return;
      }

      if (datePart(el) && dateSegments(el)) {
        // Month / Day / Year boxes: one field, on the first box.
        if (!isDateStart(el)) return;
        const label = dateLabel(el);
        fields.push({
          idx: fields.length, tag, type: "date", label,
          name: el.name || "", id: el.id || "", placeholder: "",
          aria_label: "", autocomplete: "",
          required: dateSegments(el).some((s) => isRequired(s, label)),
          role: "", is_typeahead: false,
        });
        targets.push(el);
        return;
      }

      if (type === "radio" || type === "checkbox") {
        const key = groupKey(el);
        const optionText = cleanLabel(labelFor(el)) || (el.value || "").trim();
        if (key && groups.has(key)) {
          const idx = groups.get(key);
          fields[idx].options.push({ value: el.value || optionText, text: optionText });
          targets[idx].group.push({ node: el, text: optionText });
          return;
        }
        const label = groupLabel(el) || optionText;
        const idx = fields.length;
        if (key) groups.set(key, idx);
        fields.push({
          idx, tag, type, label,
          // Workday's SMS opt-in box has no label and no name: its
          // data-automation-id ("phone-sms-opt-in") is all that says what it is.
          name: el.name || el.getAttribute("data-automation-id") || "",
          id: el.id || "", placeholder: "",
          aria_label: el.getAttribute("aria-label") || "", autocomplete: "",
          required: isRequired(el, label), role: el.getAttribute("role") || "",
          is_typeahead: false, multi: type === "checkbox",
          options: [{ value: el.value || optionText, text: optionText }],
        });
        targets.push({ group: [{ node: el, text: optionText }] });
        return;
      }

      const label = type === "file" ? fileLabel(el) : labelFor(el);
      const idx = fields.length;
      const field = {
        idx, tag, type, label,
        name: el.name || "", id: el.id || "",
        placeholder: el.placeholder || "",
        aria_label: el.getAttribute("aria-label") || "",
        autocomplete: el.getAttribute("autocomplete") || "",
        required: isRequired(el, label),
        role: el.getAttribute("role") || "",
        is_typeahead: isTypeahead(el),
      };
      if (tag === "select") {
        field.options = Array.from(el.options).map((o) => ({
          value: o.value, text: (o.text || "").trim(),
        }));
      }
      fields.push(field);
      targets.push(el);
    });
    return { fields, targets };
  }

  // Buttons are deliberately NOT fillable targets — collectControls only
  // describes them, and nothing in this file clicks one. A page scan that also
  // pressed things would be one mislabelled button away from submitting.
  const PRIMARY_RE = /^(submit|apply|continue|next|finish|send|save and continue)\b/i;

  // Independent of ajap/flow.py's RESEND_RE, and kept in step with it
  // (tests/test_never_submit.py checks). "Resend code" is very often a plain
  // link, which is otherwise not a control: a page's links go everywhere.
  const JS_RESEND_RE =
    /^\s*(resend(\s+(the\s+)?(code|email|sms|text))?|send\s+(it\s+)?again|send\s+(a\s+)?new\s+code|request\s+(a\s+)?new\s+code|get\s+(a\s+)?new\s+code|didn.?t\s+(get|receive)\s+(a|the|your)\s+code\??(\s+resend)?)\s*$/i;

  function resendLinks() {
    return deepAll("a")
      .filter((a) => isShown(a) && JS_RESEND_RE.test(controlLabel(a)));
  }

  // Tabs ("Overview | Application" on Ashby) are reported too, marked type
  // "tab" with whether they are the selected one. ajap/flow.py only ever uses
  // one to open the application from a page with no fields; it is never a
  // Next or a submit. Listed after every real control, so a button and a tab
  // with the same label are reported as the button.
  const TAB_SEL = "[role=tab]";
  const isTab = (el) => (el.getAttribute("role") || "").toLowerCase() === "tab";

  // A step of a progress bar ("Privacy Agreement · My Information · … ·
  // Review" across the top of Phenom's application). It says where you are;
  // it is not a button that moves the form, though it is often marked up as
  // one. Reported as type "step", which ajap/flow.py sets aside like a tab:
  // Climatek's "Review" step was pressed over and over as the form's Next.
  const STEPS_SEL = '[class*="progress" i], [class*="breadcrumb" i], [class*="stepper" i], ' +
                    '[class*="wizard" i], [class*="steps" i], [aria-label*="progress" i]';
  function isStep(el) {
    // A form's own submit button that says so is never a step, wherever it
    // sits: the last page must be recognised as the last page.
    if (el.type === "submit" && el.form && JS_STOP_RE.test(controlLabel(el))) return false;
    if (el.getAttribute("aria-current") === "step") return true;
    const item = el.closest("li, [role=listitem]");
    if (!item) return false;
    const bar = closestDeep(item, STEPS_SEL);
    // A bar of steps, not a form that merely has "steps" in a class name.
    return !!bar && !bar.querySelector("input:not([type=hidden]), select, textarea");
  }

  // A modal that is open over the page (Workday's "Start Your Application":
  // Autofill with Resume | Apply Manually). Its buttons are the ones that
  // matter; the Apply behind it was already pressed.
  const DIALOG_SEL = '[role=dialog], [role=alertdialog], dialog[open], [aria-modal=true]';
  const inDialog = (el) => !!closestDeep(el, DIALOG_SEL);

  // Ways into an application. A careers site's Apply is as often a link as a
  // button — and as often neither: a link with no href, a <div> or <span>
  // the page listens on (ClipCast's Apply is a <span>), a role=link, a picture.
  // ajap/flow.py decides whether to press one, exactly as for a button. Kept
  // in step with flow.OPEN_RE (tests/test_navigation.py checks): the same
  // wordings, with whatever is drawn around them ("Apply now »", "Apply
  // (opens in a new tab)").
  const APPLY_LINK_RE = /^[\s\W]{0,4}(apply|apply\s+(now|here|online|today|directly|externally)|apply\s+(for|to)\s+(this\s+|the\s+)?(job|position|role|opening|vacancy|internship|opportunity|posting|program)(\s+(online|now|here|today))?|apply\s+(on|at|via|through)\s+(the\s+)?(company|employer|external|careers?)('s)?\s+(web\s?site|site|page|portal)|easy\s+apply|register\s+(your\s+)?interest|express\s+(your\s+)?interest|(start|begin)\s+(your\s+|an?\s+|my\s+|the\s+)?application|start\s+applying|continue\s+to\s+(the\s+)?(application|apply)|i['’]?m\s+interested|i\s+am\s+interested|apply\s+manually)[\s\W]{0,4}(\(?\s*(opens?\s+(in\s+)?(a\s+)?new\s+(tab|window)|external\s+link|new\s+(tab|window))\s*\)?)?[\s\W]{0,2}$/i;
  const APPLY_HINT_RE = /appl|interest/i;

  // The thing a person would press for this piece of text: the link or
  // button around it, or — when nothing in the markup says "button" — the
  // element showing the hand cursor.
  function pressableFor(start) {
    let el = start, hops = 0;
    while (el && el.nodeType === 1 && hops++ < 5) {
      const role = (el.getAttribute("role") || "").toLowerCase();
      if (/^(A|BUTTON|SUMMARY)$/.test(el.tagName) ||
          ["button", "link", "menuitem"].includes(role) || el.hasAttribute("onclick") ||
          (el.hasAttribute("tabindex") && el.tabIndex >= 0)) return el;
      el = el.parentElement || hostOf(el);
    }
    el = start; hops = 0;
    let hand = null;
    while (el && el.nodeType === 1 && hops++ < 3) {
      // The outermost element that still reads as just this label.
      if (getComputedStyle(el).cursor === "pointer" &&
          cleanLabel(el.innerText).length <= 80) hand = el;
      el = el.parentElement;
    }
    return hand;
  }

  function applyLinks() {
    const out = [];
    const take = (el) => {
      if (el && !out.includes(el) && APPLY_LINK_RE.test(controlLabel(el)) && isShown(el))
        out.push(el);
    };
    const roots = [document.body].concat(shadowRoots()).filter(Boolean);
    for (const root of roots) {
      let walker;
      try { walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT); }
      catch (e) { continue; }
      for (let node = walker.nextNode(); node; node = walker.nextNode()) {
        const text = node.nodeValue;
        if (!text || text.length > 120 || !APPLY_HINT_RE.test(text)) continue;
        const parent = node.parentElement;
        if (!parent || /^(SCRIPT|STYLE|NOSCRIPT|TEXTAREA|OPTION|TITLE)$/.test(parent.tagName))
          continue;
        take(pressableFor(parent));
      }
    }
    // Named only for a screen reader, or by a picture.
    deepAll('a[aria-label], a[title], [role=link][aria-label], input[type=image], ' +
            'a img[alt], [role=link] img[alt]').forEach((el) => {
      const words = [el.getAttribute("aria-label"), el.getAttribute("title"),
                     el.getAttribute("alt")].filter(Boolean).join(" ");
      if (APPLY_HINT_RE.test(words)) take(el.tagName === "IMG" ? pressableFor(el) : el);
    });
    return out;
  }

  // A help chatbot's buttons ("I'm interested", "Ask a question") start a
  // chat, not this application: on Climatek's posting the chatbot's was pressed
  // before the page had drawn its own Apply Now.
  const CHAT_SEL = boxed('[class*="chatbot" i]', '[id*="chatbot" i]',
                         '[class*="chat-widget" i]');

  function collectControls() {
    const nodes = Array.from(new Set(deepAll(
      'button, input[type=submit], input[type=button], input[type=reset], ' +
      '[role=button], a[class*="btn"], a[class*="button"]')
      .filter((el) => !isTab(el))
      .concat(applyLinks(), resendLinks(), deepAll(TAB_SEL))))
      .filter((el) => !closestDeep(el, CHAT_SEL));
    const seen = new Map();          // label -> the elements showing it
    const controls = [];
    nodes.forEach((el) => {
      if (!visible(el)) return;
      const label = controlLabel(el);
      if (!label || label.length > 80) return;
      const key = label.toLowerCase();
      if (seen.has(key)) {            // toolbars repeat the same button
        // ...but one copy inside an open dialog is the one that counts.
        const dup = controls.find((c) => c.label.toLowerCase() === key);
        if (dup && !dup.dialog && inDialog(el)) dup.dialog = true;
        // How many separate controls carry the label: one "Apply" per job
        // card is a list of jobs, not this job's way in.
        const same = seen.get(key);
        if (dup && !same.some((o) => o.contains(el) || el.contains(o))) {
          same.push(el);
          dup.count = same.length;
        }
        // One copy that may be pressed (a plain link) is the one to report.
        if (dup && dup.blocked && pressGuard(el, label).ok) {
          dup.blocked = false;
          if (el.tagName === "A" && /^https?:/i.test(el.href || "")) dup.href = el.href;
        }
        // A real button with the same word as a progress-bar step ("Review")
        // is the one to report.
        if (dup && dup.type === "step" && !isTab(el) && !isStep(el)) {
          dup.type = (el.type || el.getAttribute("role") || "").toLowerCase();
          dup.tag = el.tagName.toLowerCase();
          dup.disabled = !!el.disabled;
          dup.primary = PRIMARY_RE.test(label);
        }
        return;
      }
      seen.set(key, [el]);
      const tab = isTab(el);
      const step = !tab && isStep(el);
      controls.push({
        label,
        count: 1,
        dialog: inDialog(el),
        href: el.tagName === "A" && /^https?:/i.test(el.href || "") ? el.href : "",
        tag: el.tagName.toLowerCase(),
        type: tab ? "tab" : step ? "step"
          : (el.type || el.getAttribute("role") || "").toLowerCase(),
        selected: tab && el.getAttribute("aria-selected") === "true",
        disabled: !!el.disabled || (tab && el.getAttribute("aria-disabled") === "true"),
        primary: !tab && !step && PRIMARY_RE.test(label),
        // An Apply / "I accept" the page itself will refuse to press: it may
        // send a form (see pressGuard). flow.decide never chooses it.
        blocked: !step && !pressGuard(el, label).ok,
      });
    });
    return controls;
  }

  // ------------------------------------------------------------------ apply

  // React and friends install their own value setter and ignore plain
  // assignment, so write through the *native* prototype setter and then fire
  // the events the framework listens for.
  function setNativeValue(el, value) {
    const proto = Object.getPrototypeOf(el);
    const desc = Object.getOwnPropertyDescriptor(proto, "value");
    if (desc && desc.set) desc.set.call(el, value);
    else el.value = value;
    el.dispatchEvent(new Event("input", { bubbles: true }));
    el.dispatchEvent(new Event("change", { bubbles: true }));
  }

  // Click where a person would: the middle of the control. Workday lays a
  // transparent overlay (click_filter) over its buttons and listens there, so
  // a plain button.click() did nothing on "Create Account". The element under
  // the control's centre gets the click when it is the control, part of it,
  // or such an overlay; anything unrelated on top (a sticky banner) does not.
  function pointClick(el) {
    try { el.scrollIntoView({ block: "center", inline: "center" }); } catch (e) { /* ok */ }
    const box = el.getBoundingClientRect();
    const x = box.left + box.width / 2, y = box.top + box.height / 2;
    let hit = null;
    try {
      const root = el.getRootNode && el.getRootNode();
      hit = (root && root.elementFromPoint ? root.elementFromPoint(x, y) : null) ||
            document.elementFromPoint(x, y);
    } catch (e) { hit = null; }
    // An overlay the size of the control itself — not a page-wide backdrop.
    const hb = hit ? hit.getBoundingClientRect() : null;
    const overlay = hit && hit !== el && !el.contains(hit) && !hit.contains(el) &&
      hit.parentElement && hit.parentElement.contains(el) &&
      !cleanLabel(hit.innerText) && box.width > 0 &&
      Math.abs(hb.width - box.width) < 12 && Math.abs(hb.height - box.height) < 12;
    const target = hit && (hit === el || el.contains(hit)) ? hit : (overlay ? hit : el);
    const opts = { bubbles: true, cancelable: true, composed: true, clientX: x, clientY: y,
                   view: window, button: 0 };
    for (const type of ["pointerover", "pointerenter", "mouseover", "pointerdown",
                        "mousedown", "pointerup", "mouseup"]) {
      try {
        target.dispatchEvent(type.startsWith("pointer")
          ? new PointerEvent(type, Object.assign({ pointerType: "mouse", isPrimary: true }, opts))
          : new MouseEvent(type, opts));
      } catch (e) { /* old engines */ }
    }
    target.click();
    return target === el ? "control" : (overlay ? "overlay" : "inner");
  }

  function realClick(node) {
    for (const type of ["pointerdown", "mousedown", "pointerup", "mouseup"]) {
      node.dispatchEvent(new MouseEvent(type, { bubbles: true, cancelable: true }));
    }
    node.click();
  }

  // Greenhouse-style widgets only run their filter in response to real key
  // events, so set the value then announce one keystroke per character.
  async function typeLikeAHuman(el, value) {
    el.focus();
    setNativeValue(el, "");
    for (const ch of value) {
      el.dispatchEvent(new KeyboardEvent("keydown", { key: ch, bubbles: true }));
      setNativeValue(el, el.value + ch);
      el.dispatchEvent(new KeyboardEvent("keyup", { key: ch, bubbles: true }));
      await sleep(15);
    }
  }

  // Enter, as a keystroke the widget's own handlers see. Synthetic, so it
  // never submits a form by itself (and the interlock stands behind that).
  function pressEnter(el) {
    for (const type of ["keydown", "keyup"]) {
      el.dispatchEvent(new KeyboardEvent(type,
        { key: "Enter", code: "Enter", keyCode: 13, bubbles: true }));
    }
  }

  const LISTBOX_SEL = '[role="listbox"],[class*="select__menu"],' +
                      '[class*="menu-list"],ul[id*="listbox"],[class*="dropdown"]';

  // Read the option list belonging to THIS field. Scoping matters: a menu left
  // open by the previous field is still in the DOM, and reading it silently
  // matches one field's value against another field's options.
  function popupOptions(el) {
    if (isPromptSearch(el)) {
      // A Workday prompt's results: rows in the one open list, named by
      // data-automation-label (the row's text also holds a "›" or a radio).
      const list = '[data-automation-id="activeListContainer"] ';
      let rows = deepAll(list + '[data-automation-id="promptOption"]');
      if (!rows.length) rows = deepAll(list + '[role="option"]');
      // Nothing else: the prompt's own pill is a role=option in a
      // role=listbox too, and is an answer already given, not a choice.
      return rows.filter((n) => n.offsetParent !== null)
        .map((n) => ({ node: n, text: (n.getAttribute("data-automation-label") ||
                                       n.innerText || "").trim() }))
        .filter((o) => o.text && o.text.length < 200);
    }
    let box = null;
    const owned = el && (el.getAttribute("aria-controls") || el.getAttribute("aria-owns"));
    if (owned) box = byId(el, owned);
    if (!box && isListboxButton(el)) {
      // A "Select One"'s list opens in a popup elsewhere in the page: the
      // last listbox showing (never a prompt's pills) is the one just opened.
      box = deepAll('[role="listbox"]')
        .filter((n) => n.offsetParent !== null && !n.matches(PILLS_SEL)).pop() || null;
      if (!box) return [];
    }
    if (!box && el) {
      let scope = el.parentElement, hops = 0;
      while (scope && hops++ < 5 && !box) {
        box = Array.from(scope.querySelectorAll(LISTBOX_SEL))
          .find((n) => n.offsetParent !== null && !n.matches(PILLS_SEL));
        scope = scope.parentElement;
      }
    }
    let nodes = [];
    if (box && box.offsetParent !== null) {
      nodes = Array.from(box.querySelectorAll('[role="option"],li,div[id],[class*="option"]'))
        .filter((n) => n.offsetParent !== null && (n.innerText || "").trim());
    }
    if (!nodes.length) {
      // Some widgets render the popup in a portal at <body>.
      nodes = deepAll('[role="option"]')
        .filter((n) => n.offsetParent !== null && !n.closest(PILLS_SEL));
    }
    return nodes.map((n) => ({ node: n, text: (n.innerText || "").trim() }))
                .filter((o) => o.text && o.text.length < 200);
  }

  // The searchable input is often NOT the control you clicked — these widgets
  // render a fresh input inside the opened menu and focus it.
  function searchInput(el) {
    const active = activeDeep();
    if (active && active !== el && active.tagName === "INPUT" && visible(active))
      return active;
    const holder = el.closest('[class*="select"],[role="combobox"]') || el.parentElement;
    if (holder) {
      const inner = Array.from(holder.querySelectorAll("input"))
        .find((n) => n.offsetParent !== null && !n.disabled);
      if (inner) return inner;
    }
    return el.tagName === "INPUT" ? el : null;
  }

  async function fillCombobox(el, action, agentMode) {
    // Dismiss anything the previous field left open before reading options.
    if (document.activeElement) document.activeElement.blur();
    document.body.dispatchEvent(new KeyboardEvent("keydown",
      { key: "Escape", bubbles: true }));
    await sleep(120);

    // Open it with a real click — these widgets don't populate until opened.
    el.scrollIntoView({ block: "center" });
    realClick(el);
    await sleep(350);

    // A "Select One" button has no search box: its list is the whole answer.
    const input = isListboxButton(el) ? null : searchInput(el);
    const prompt = isPromptSearch(input);
    if (input) await typeLikeAHuman(input, action.value);
    // A Workday prompt searches only when you press Enter.
    if (prompt) pressEnter(input);

    const waitForOptions = async () => {
      let found = [];
      for (let wait = 0; wait < 14; wait++) {   // up to ~3.5s for the query
        await sleep(250);
        found = popupOptions(input || el);
        if (found.length) break;
      }
      return found;
    };
    // Nothing among a prompt's search results: browse its own list from the
    // top instead, where a fallback ("Job Board") may be.
    let browsed = false;
    const browse = async () => {
      browsed = true;
      setNativeValue(input, "");
      pressEnter(input);
      return waitForOptions();
    };
    let options = await waitForOptions();
    if (!options.length && prompt) options = await browse();
    let chosen = null;
    // A prompt can be a tree ("Job Board ›" then "LinkedIn"): a pick that
    // opens another level is followed, a few levels at most.
    for (let level = 0; level < 4 && options.length; level++) {
      const res = await send("match", {
        value: action.value,
        priority: action.priority || [],
        // The agent supplies a search term and can see and correct the result,
        // so a single unambiguous partial match is allowed there; the unattended
        // pass stays strict.
        mode: agentMode ? "agent" : "autofill",
        options: options.map((o) => ({ text: o.text, value: o.text })),
      });
      chosen = res.ok && res.data && res.data.option;
      if (!chosen && prompt && !browsed && level === 0) {
        options = await browse();
        level--;
        continue;
      }
      if (!chosen) break;
      // Re-read at the last moment: suggestions that arrive late replace the
      // list, and a click on a node that was swapped out may commit nothing.
      const fresh = popupOptions(input || el).find((o) => o.text === chosen.text);
      const hit = fresh || options.find((o) => o.text === chosen.text);
      if (!hit) return { ok: false, why: "chosen option vanished" };
      hit.node.scrollIntoView({ block: "nearest" });
      realClick(hit.node);
      await sleep(250);
      if (!prompt || promptChoice(input)) break;
      const next = popupOptions(input);
      if (!next.length || next.map((o) => o.text).join("\n") ===
                           options.map((o) => o.text).join("\n")) break;
      options = next;
      chosen = null;
    }
    if (!chosen) {
      return options.length
        ? { ok: false, why: "no exact match", observed: options.slice(0, 15).map((o) => o.text) }
        : { ok: false, why: "no options appeared" };
    }

    if (prompt) {
      // A prompt commits on the click; Enter there would search again.
      input.dispatchEvent(new KeyboardEvent("keydown",
        { key: "Escape", code: "Escape", keyCode: 27, bubbles: true }));
      await sleep(150);
    } else if (!isListboxButton(el) &&
               (popupOptions(input || el).length || selectionPending(el))) {
      // Some widgets only commit on Enter, and a few ignore synthetic clicks.
      // (Not a listbox: Enter there picks whichever row is highlighted.)
      (input || el).focus();
      for (const type of ["keydown", "keyup"]) {
        (input || el).dispatchEvent(new KeyboardEvent(type,
          { key: "Enter", code: "Enter", keyCode: 13, bubbles: true }));
      }
      await sleep(250);
    }
    // Leave the field the way a person does. Blur is where many widgets
    // throw away text that was typed but never picked, so the check that
    // the pick holds comes after it.
    (input || el).blur();
    await sleep(300);
    if (selectionPending(el) || !currentValue(el).trim()) {
      return { ok: false, why: "the choice did not commit (the field holds no " +
                               "selection after picking " + JSON.stringify(chosen.text) + ")" };
    }
    return { ok: true, chosen: chosen.text,
             committed: popupOptions(input || el).length === 0 };
  }

  // A "Select One"'s options, read by opening it once and closing it again,
  // so Python chooses from the real list (and review can show it). Kept on
  // the element: the popup is gone the moment it closes.
  async function probeListbox(el) {
    if (el.__ajapOptions) return el.__ajapOptions;
    if (document.activeElement) document.activeElement.blur();
    el.scrollIntoView({ block: "center" });
    realClick(el);
    let found = [];
    for (let wait = 0; wait < 8 && !found.length; wait++) {
      await sleep(150);
      found = popupOptions(el);
    }
    // Close it the way a person does: Escape where the focus went (the list
    // itself on Workday), else a click on the page beside it.
    for (const node of new Set([activeDeep(), el])) {
      if (node) node.dispatchEvent(new KeyboardEvent("keydown",
        { key: "Escape", code: "Escape", keyCode: 27, bubbles: true }));
    }
    await sleep(100);
    if (popupOptions(el).length) { realClick(document.body); await sleep(100); }
    const texts = Array.from(new Set(found.map((o) => o.text)))
      .filter((t) => !PLACEHOLDER.test(t));
    if (texts.length) el.__ajapOptions = texts;
    return texts;
  }

  // Type a date into its Month / Day / Year boxes, each as a person would.
  async function fillDate(el, value) {
    const segs = dateSegments(el);
    const parts = parseDate(value);
    if (!segs || !parts) return false;
    if (segs.some((s) => !parts[datePart(s)])) return false;   // no month to give
    // Read back from what the widget shows, never from what was typed: a
    // date it did not take must come out as unfilled, for review.
    const holds = () => segs.every((s) => segValue(s) &&
                                          Number(segValue(s)) === Number(parts[datePart(s)]));
    if (holds()) return true;
    for (const seg of segs) await typeDigits(seg, parts[datePart(seg)]);
    await sleep(150);
    return holds();
  }

  // Digits into one date box, as keystrokes. Workday's spinbuttons are
  // controlled: some take a digit from the key event itself, others from the
  // input event that follows it. So each key is announced first, and the
  // value is written (natively, with its input event) only when the key did
  // not already move the box — writing it as well would type the digit twice.
  async function typeDigits(seg, text) {
    const proto = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(seg), "value");
    const write = (v, data) => {
      if (proto && proto.set) proto.set.call(seg, v); else seg.value = v;
      seg.dispatchEvent(new InputEvent("input", { bubbles: true, data,
        inputType: data ? "insertText" : "deleteContentBackward" }));
    };
    const state = () => [seg.value, seg.getAttribute("aria-valuetext"), segValue(seg)].join("|");
    const moved = async (type, init) => {
      const before = state();
      seg.dispatchEvent(new KeyboardEvent(type, init));
      await sleep(20);
      return state() !== before;
    };
    seg.focus();
    if (seg.value) write("", null);
    for (const ch of text) {
      const init = { key: ch, code: "Digit" + ch, keyCode: 48 + Number(ch),
                     which: 48 + Number(ch), bubbles: true, cancelable: true };
      if (!(await moved("keydown", init)) && !(await moved("keypress", init)))
        write(seg.value + ch, ch);
      seg.dispatchEvent(new KeyboardEvent("keyup", init));
      await sleep(20);
    }
    seg.dispatchEvent(new Event("change", { bubbles: true }));
    seg.blur();
  }

  function fillText(el, value) {
    el.focus();
    setNativeValue(el, value);
    el.blur();
    return true;
  }

  function fillSelect(el, optionValue) {
    const match = Array.from(el.options).find((o) => o.value === optionValue);
    if (!match) return false;
    el.focus();
    setNativeValue(el, match.value);
    el.blur();
    return true;
  }

  function fillGroup(target, action) {
    const wanted = (action.option_text || "").trim().toLowerCase();
    const hit = target.group.find((o) => (o.text || "").trim().toLowerCase() === wanted);
    if (!hit) return false;
    if (hit.node.checked) return true;
    realClick(hit.node);
    return hit.node.checked;
  }

  // Tick a lone acknowledgement box. Python decided this one is an agreement
  // and not a marketing opt-in or a claim about the applicant; this just does
  // it, and only ever ticks — a box already unticked by you stays that way on
  // the next pass because `done` keeps a page from being filled twice.
  function tickBox(target) {
    const node = target.group ? target.group[0].node : target;
    if (!node || node.checked) return true;
    realClick(node);
    return !!node.checked;
  }

  // Put a document from the bridge into a file input, under its real name and
  // type — an ATS that validates extensions rejects a .docx called resume.pdf.
  // Returns the file name, or null if the bridge had nothing to give.
  async function attachTo(el, kind, listingId) {
    const res = await send("file", { kind, listing_id: listingId || "" });
    const doc = res.ok && res.data;
    if (!doc || typeof doc.data !== "string") return null;
    const binary = atob(doc.data);
    const bytes = new Uint8Array(binary.length);
    for (let i = 0; i < binary.length; i++) bytes[i] = binary.charCodeAt(i);
    const file = new File([bytes], doc.name || kind,
                          { type: doc.type || "application/octet-stream" });
    const dt = new DataTransfer();
    dt.items.add(file);
    el.files = dt.files;
    el.dispatchEvent(new Event("input", { bubbles: true }));
    el.dispatchEvent(new Event("change", { bubbles: true }));
    remembered("sent").add(file.name);
    return file.name;
  }

  // The files a slot's own widget lists as uploaded. Workday uploads a file
  // the moment it is chosen, lists it (file-upload-item) and empties the
  // input — and the list is part of the saved draft, so every later visit
  // finds an empty input beside a file that is already there.
  function listedFiles(el) {
    const box = el.closest('[data-automation-id="attachments-FileUpload"]');
    if (!box) return [];
    return Array.from(box.querySelectorAll('[data-automation-id="file-upload-item"]'))
      .map((item) => {
        const name = item.querySelector('[data-automation-id="file-upload-item-name"]');
        return ((name || item).innerText || "").trim().split("\n")[0].trim();
      }).filter(Boolean);
  }

  // Whether the slot already holds a file of this name: listed by its widget,
  // or (elsewhere) named in the text of the slot's own container — the
  // nearest ancestors that hold this upload and no other question.
  function slotHolds(el, name) {
    if (!name) return false;
    if (listedFiles(el).includes(name)) return true;
    let box = el.parentElement;
    for (let hops = 0; box && hops < 4; hops++, box = box.parentElement) {
      if (box.querySelectorAll("input[type=file]").length > 1 ||
          box.querySelector("input:not([type=file]):not([type=hidden]), select, textarea")) break;
      if ((box.innerText || "").includes(name)) return true;
    }
    return false;
  }

  // ------------------------------------------------------------ read state

  let lastCollect = null;   // keeps field indices stable across commands

  // react-select and friends keep the chosen option as text beside an empty
  // search input, so the input's own value says nothing about the answer.
  function typeaheadDisplay(el) {
    const box = el.closest('[class*="select__control"],[class*="react-select"]') ||
                el.parentElement;
    const chosen = box && box.querySelector(
      '[class*="single-value"],[class*="singleValue"],[class*="multi-value"]');
    return chosen ? (chosen.innerText || "").trim() : "";
  }

  // The hidden inputs a search-as-you-type widget keeps its real selection
  // in (an id, a "confirmed" flag, the chosen value) — what the form actually
  // submits, where the visible box only holds what was typed. Found in the
  // widget's own container: the nearest ancestor with hidden inputs, as long
  // as it holds no other question.
  function selectionInputs(el) {
    let node = el.parentElement;
    for (let hops = 0; node && hops < 3; hops++, node = node.parentElement) {
      const hidden = Array.from(node.querySelectorAll("input[type=hidden]"));
      if (!hidden.length) continue;
      const others = Array.from(node.querySelectorAll(
        "input:not([type=hidden]),select,textarea"))
        .filter((n) => n !== el && visible(n));
      return others.length ? [] : hidden;
    }
    return [];
  }

  // Typed text with nothing picked: the widget has hidden inputs for its
  // selection and every one of them is empty. Such a field is empty — the
  // page will say "select a suggestion from the list" on submit.
  function selectionPending(el) {
    const hidden = selectionInputs(el);
    return hidden.length > 0 && hidden.every((h) => !h.value);
  }

  function currentValue(el) {
    const tag = el.tagName.toLowerCase();
    if (tag === "select") {
      const opt = el.options[el.selectedIndex];
      return opt ? (opt.text || "").trim() : "";
    }
    if (el.type === "checkbox" || el.type === "radio") return el.checked ? "checked" : "";
    if (el.type === "file")
      return el.files && el.files.length ? el.files[0].name : (listedFiles(el)[0] || "");
    if (isTypeahead(el) && selectionPending(el)) return "";
    if (isListboxButton(el)) return listboxValue(el);
    if (isDateStart(el)) return dateValue(el);
    // A prompt's answer is its pill; the box only ever holds a search.
    if (isPromptSearch(el)) return promptChoice(el);
    if (typeof el.value === "string" && el.value) return el.value;
    const shown = isTypeahead(el) ? typeaheadDisplay(el) : "";
    if (shown) return shown;
    // Custom widgets keep their chosen label as text, not as a value.
    return cleanLabel(el.innerText) || "";
  }

  function groupValue(target) {
    return target.group.filter((o) => o.node.checked)
                       .map((o) => o.text).join(", ");
  }

  // Whether a field still needs an answer. A select resting on its
  // "Select..." placeholder is empty even though it technically has a value.
  function isEmpty(target) {
    if (target.group) return !target.group.some((o) => o.node.checked);
    if (target.tagName.toLowerCase() === "select") {
      const opt = target.options[target.selectedIndex];
      return !opt || !opt.value || PLACEHOLDER.test((opt.text || "").trim());
    }
    return !currentValue(target).trim();
  }

  // Validation messages are what tell us a submit failed, and they are pure
  // text — a screenshot can only show the ones currently in the viewport.
  // An alert that is not a complaint: Workday announces "Resume.pdf
  // successfully uploaded" and Oracle "The verification code was sent to
  // this email address" in the same live regions errors use. Recorded as
  // errors, they blocked a finished application.
  const GOOD_NEWS_RE = /\bsuccess(ful|fully)?\b|\b(was|has\s+been|is)\s+(uploaded|saved|sent|added|attached|updated)\b|\bcode\s+(was|has\s+been)\s+sent\b/i;
  const BAD_NEWS_RE = /\b(error|invalid|fail(ed|ure)?|required|missing|incorrect|wrong|not\s+(valid|allowed|accepted|supported)|unable|cannot|can.?t|could\s+not|couldn.?t|not|unsuccessful|problem|expired|try\s+again|too\s+(large|long|short)|must)\b/i;
  function isGoodNews(text) {
    return GOOD_NEWS_RE.test(text) && !BAD_NEWS_RE.test(text);
  }

  function validationErrors() {
    // Workday marks its messages by data-automation-id (errorMessage,
    // errorBanner, alertMessage), not by class.
    const sel = '[role="alert"],[aria-live="assertive"],.error,.field-error,' +
                '[class*="error-message"],[class*="errorMessage"],' +
                '[data-automation-id*="error" i],[data-automation-id*="alert" i]';
    const seen = new Set();
    deepAll(sel)
      .filter((n) => n.offsetParent !== null)
      .forEach((n) => {
        const t = (n.innerText || "").replace(/\s+/g, " ").trim();
        if (t && t.length < 300 && !isGoodNews(t)) seen.add(t);
      });
    deepAll('[aria-invalid="true"]')
      .filter((n) => n.offsetParent !== null)
      .forEach((n) => {
        const label = labelFor(n);
        if (label) seen.add(label + ": invalid");
      });
    return Array.from(seen).slice(0, 25);
  }

  function readForm() {
    lastCollect = collect();
    const { fields, targets } = lastCollect;
    return {
      url: location.href,
      errors: validationErrors(),
      fields: fields.map((f) => {
        const target = targets[f.idx];
        const value = target.group ? groupValue(target) : currentValue(target);
        const out = { idx: f.idx, label: f.label, type: f.type,
                      required: f.required, value };
        if (f.options) out.options = f.options.map((o) => o.text);
        else if (f.is_typeahead) out.options = ["(searchable — type to filter)"];
        return out;
      }),
    };
  }

  // Independent of ajap/flow.py, on purpose, and kept word-for-word in step
  // with its STOP_RE (tests/test_never_submit.py checks). Python decides which
  // button to press; this refuses to press a submit no matter what it is told,
  // so a bug in the decision logic cannot turn into a sent application.
  const JS_STOP_RE =
    /\b(submit|send\s+application|send\s+my\s+application|finish|complete\s+application|confirm\s+and\s+send|apply\s+now\s+and\s+submit)\b/i;

  const CONTROL_SEL = 'button, input[type=submit], input[type=button], [role=button], ' +
                      'a[class*="btn"], a[class*="button"], [role=tab]';

  // Arrows and chevrons around a button's words are decoration: "Apply now »"
  // (SuccessFactors) and "Next →" (Jobvite) are Apply now and Next.
  const ARROWS = "[\\s»«›‹→←▸▶►❯❮>]";
  const ARROW_ENDS_RE = new RegExp("^" + ARROWS + "+|" + ARROWS + "+$", "g");
  function plainLabel(text) {
    const t = String(text || "").trim();
    const bare = t.replace(ARROW_ENDS_RE, "");
    return bare || t;
  }

  function controlLabel(n) {
    const own = plainLabel(cleanLabel(n.innerText) ||
                           (typeof n.value === "string" ? n.value : "") ||
                           n.getAttribute("aria-label") || "");
    if (own) return own;
    // A control with no words of its own: a title, or a picture's alt, names
    // it only when it says "Apply" — nothing else is read off a tooltip.
    const img = n.querySelector && n.querySelector("img[alt]");
    const hint = [n.getAttribute("title"), n.getAttribute("alt"),
                  img && img.getAttribute("alt")]
      .map((t) => plainLabel((t || "").replace(/\s+/g, " ")))
      .find((t) => APPLY_LINK_RE.test(t));
    return hint || "";
  }

  // The first shown control whose label passes `test`, disabled or not — a
  // disabled match is reported as such rather than as "not found". Tabs come
  // last, as in collectControls: a real button with the label wins.
  function findControl(test) {
    return findControls(test)[0];
  }

  // Every shown control whose label passes `test`, best first: an open
  // dialog's button before the same label behind it; a real button before a
  // progress-bar step of the same name.
  function findControls(test) {
    const shown = deepAll(CONTROL_SEL).filter(isShown);
    const hits = Array.from(new Set(shown.filter((n) => !isTab(n))
      .concat(applyLinks(), resendLinks(), shown.filter(isTab))
      .filter((n) => test(controlLabel(n)))));
    const rank = (n) => (inDialog(n) ? 0 : (isTab(n) || !isStep(n)) ? 1 : 2);
    return hits.map((n, i) => ({ n, i })).sort((a, b) => rank(a.n) - rank(b.n) || a.i - b.i)
      .map((h) => h.n);
  }

  // Never a tab: switching the posting's view submits nothing.
  function submitLabel(controls) {
    // A feedback link on an error or bot-wall page is not an application's submit.
    const stops = controls.filter((c) => c.type !== "tab" && JS_STOP_RE.test(c.label) &&
                                         c.type !== "step" &&
                                         !/feedback|a\s+ticket|a\s+request|search/i.test(c.label));
    const hit = stops.find((c) => !c.disabled) || stops[0];
    return hit ? hit.label : null;
  }

  const SIGNUP_RE = /\b(create\s+(an\s+|your\s+)?account|sign\s*up|register|new\s+account)\b/i;
  const CODE_RE = /\b(verification|security|one[-\s]?time|confirmation|access)\s+code\b|\bpass\s?code\b|\benter\s+(the\s+)?code\b|\botp\b/i;
  // Where the code came from, in the page's own words (as ajap/remoteauth.py
  // tells them apart): an authenticator app, a text, or else an email.
  const MFA_RE = /\b(authenticator|authentication\s+app|2fa\s+app|authy|totp|two[-\s]factor\s+app)\b/i;
  const SMS_RE = /\b(text\s+message|sms|texted|phone|mobile|cell)\b/i;
  const EMAILED_RE = /\b(e-?mailed|check\s+your\s+(e-?mail|inbox)|inbox|sent\s+(an?\s+)?e-?mail)\b/i;
  const SECURITY_RE = /\b(security|secret|challenge)\s+question\b|mother.?s\s+maiden|first\s+pet|street\s+did\s+you\s+grow\s+up|city\s+were\s+you\s+born/i;
  const TEXTY = ["", "text", "tel", "number", "search"];

  // A code split over one box per character: 4 to 8 single-character boxes,
  // usually with no label at all.
  function codeBoxes(inputs) {
    const boxes = inputs.filter((i) => TEXTY.includes(i.type) && i.maxLength === 1);
    return boxes.length >= 4 && boxes.length <= 8 ? boxes : [];
  }

  function visibleText() {
    return deepText(3000);
  }

  // "login" | "signup" | "verify_code" | "sms" | "mfa" | "security_question"
  // | null — what is standing between the posting and the form, so the
  // controller can use the credential store or hand the step to you.
  function authKind(controls) {
    const inputs = deepAll("input").filter((i) => visible(i) && !isHoneypot(i));
    const passwords = inputs.filter((i) => i.type === "password");
    if (passwords.length >= 2) return "signup";
    if (passwords.length === 1) {
      const ac = passwords[0].getAttribute("autocomplete");
      if (ac === "new-password") return "signup";
      // The browser's own word for it. Workday's Sign In page also shows
      // "Don't have an account? Create Account", which read as a sign-up.
      if (ac === "current-password") return "login";
      const headings = deepAll("h1,h2,h3,legend")
        .filter(isShown).map((h) => h.innerText || "").join(" ");
      if (/\b(sign\s*in|log\s*in)\b/i.test(headings) && !SIGNUP_RE.test(headings))
        return "login";
      // The button that belongs to the password box says which form this is:
      // Taleo's "Returning user" box ends in Login, with "Create a New
      // Account" further down the page.
      const own = deepAll(CONTROL_SEL).filter(isShown).filter((n) => !isTab(n))
        .map((n) => ({ n, label: controlLabel(n) }))
        .filter((c) => LOGIN_BTN[0].test(c.label) || SIGNUP_BTN[0].test(c.label))
        .map((c, i) => ({ ...c, d: distanceToForm(c.n, passwords[0]), i }))
        .sort((a, b) => a.d - b.d || a.i - b.i)[0];
      if (own) return LOGIN_BTN[0].test(own.label) ? "login" : "signup";
      // Not tabs: a "Sign in | Create account" tab strip sits on both pages.
      const primary = controls.filter((c) => c.type !== "tab" &&
                                             (c.primary || SIGNUP_RE.test(c.label)))
        .map((c) => c.label).join(" ");
      return SIGNUP_RE.test(headings + " " + primary) &&
             !/\b(sign\s*in|log\s*in)\b/i.test(primary) ? "signup" : "login";
    }
    // Eightfold puts autocomplete="one-time-code" on every box of its
    // application form (to keep the browser's autofill out): a code step is
    // a page with a box or two, not a form.
    const typed = inputs.filter((i) => TEXTY.includes(i.type) || i.type === "email");
    const code = inputs.find((i) =>
      (typed.length <= 3 && i.getAttribute("autocomplete") === "one-time-code") ||
      CODE_RE.test([labelFor(i), i.name, i.id, i.placeholder].join(" ")));
    if (code || codeBoxes(inputs).length) {
      const text = visibleText();
      if (MFA_RE.test(text)) return "mfa";
      if (SMS_RE.test(text) && !EMAILED_RE.test(text)) return "sms";
      return "verify_code";
    }
    // A lone question box (or two) asking for a security answer.
    const texty = inputs.filter((i) => TEXTY.includes(i.type));
    if (texty.length && texty.length <= 2 &&
        texty.some((i) => SECURITY_RE.test(labelFor(i))))
      return "security_question";
    return null;
  }

  // An interactive challenge you have to solve. Invisible reCAPTCHA puts a
  // visible badge iframe on half the forms on the web; that is not a blocker,
  // so only the checkbox/challenge frames count.
  const CAPTCHA_SRC = /recaptcha|hcaptcha|turnstile|challenges\.cloudflare\.com|arkoselabs|funcaptcha|captcha-delivery\.com|datadome|px-captcha|perimeterx|geetest/i;

  // A whole page that stands between you and the site: a bot wall (DataDome,
  // PerimeterX's "press & hold", Cloudflare's "checking your browser", Akamai's
  // "access denied"). Its only button is often a feedback link ("Submit
  // feedback."), which must never read as the application's final Submit.
  const BOT_WALL_RE = /access\s+(is\s+)?(temporarily\s+)?(restricted|denied|blocked)|unusual\s+(activity|traffic)|verify\s+(that\s+)?you('|\u2019|\s+a)re\s+(a\s+)?human|are\s+you\s+a\s+robot|press\s+(&|and)\s+hold|checking\s+(if\s+the\s+site\s+connection\s+is\s+secure|your\s+browser)|just\s+a\s+moment\.\.\.|please\s+complete\s+the\s+security\s+check|request\s+(was\s+)?blocked|you\s+have\s+been\s+blocked/i;
  const BOT_WALL_HOST = /captcha-delivery\.com|perimeterx|px-cdn|challenges\.cloudflare\.com/i;

  function botWall() {
    if (BOT_WALL_HOST.test(location.hostname)) return true;
    const text = deepText(3000);
    // Short pages only: a real form's small print can mention "unusual activity".
    return text.length < 2500 && BOT_WALL_RE.test(text) &&
           deepAll("input:not([type=hidden]), select, textarea").length <= 2;
  }

  function hasCaptcha() {
    return deepAll("iframe").some((f) => {
      const src = f.src || "";
      if (!CAPTCHA_SRC.test(src) || /size=invisible/i.test(src)) return false;
      if (/recaptcha/i.test(src) && !/anchor|bframe/i.test(src)) return false;
      const box = f.getBoundingClientRect();
      return isShown(f) && box.width > 20 && box.height > 20;
    });
  }

  const CONFIRM_RE = /thank(s|\s+you)\s+for\s+(applying|your\s+application|submitting)|application\s+(has\s+been\s+|was\s+)?(received|submitted)|we('ve|\s+have)\s+received\s+your\s+application|successfully\s+(submitted|applied)/i;

  // A thank-you page has thanks on it and no submit button left to press.
  function isConfirmation(submit) {
    if (submit) return false;
    const text = deepText(20000);
    return CONFIRM_RE.test(text);
  }

  // A queued posting that has since closed. Checked only where there is no
  // submit control, so an open form's small print cannot trip it.
  const CLOSED_RE = /\b(job|posting|position|role|opening|requisition|vacancy)\s+(you('|\s+a)re\s+looking\s+for\s+)?(is\s+no\s+longer\s+(open|available|active|accepting)|has\s+(been\s+)?(closed|removed|expired|filled|archived))|no\s+longer\s+accepting\s+(applications|applicants)|this\s+(job|posting|position)\s+(has\s+)?expired|applications?\s+(for\s+this\s+(job|position|role)\s+)?(are|is)\s+(now\s+)?closed|the\s+page\s+you\s+are\s+looking\s+for\s+(doesn.t|does\s+not)\s+exist|couldn.t\s+find\s+anything\s+here|\b(page|job|posting)\s+not\s+found\b|requested\s+job\s+could\s+not\s+be\s+found|either\s+does\s+not\s+exist\s+or\s+is\s+no\s+longer\s+open|(job|position|posting)\s+(is\s+)?(no\s+longer\s+available|has\s+been\s+filled)/i;

  function isClosedPosting(submit) {
    if (submit) return false;
    // iCIMS and others redirect a dead posting to their search page.
    if (/[?&](notFound|jobNotFound|job_not_found)=(1|true)\b/i.test(location.search)) return true;
    const text = deepText(5000);
    return CLOSED_RE.test(text);
  }

  function pageState() {
    // A fresh read, deliberately not stored: the field indices the controller
    // is using belong to the last read_form / autofill_now.
    const { fields, targets } = collect();
    const controls = collectControls();
    const submit = submitLabel(controls);
    return {
      url: location.href,
      title: document.title,
      controls,
      field_count: fields.length,
      unfilled_required: fields.filter((f) => f.required && isEmpty(targets[f.idx])).length,
      errors: validationErrors(),
      auth: authKind(controls),
      captcha: hasCaptcha(),
      bot_wall: botWall(),
      confirmation: isConfirmation(submit),
      closed: isClosedPosting(submit),
      submit_label: submit,
      filling: !!filling,
      dialog: controls.some((c) => c.dialog),
      frames: atsFrames(),
      // A page of many jobs (search results), not this job's page.
      listing: isListing(),
      // Boxes the furniture rules set aside (see pressGuard).
      stray_count: strayCount(),
      // A tab nobody is looking at, and whether AJAP keeps it drawing
      // (awake_main.js): "" | "early" | "late".
      hidden: !!document.hidden,
      awake: ROOT.getAttribute("data-ajap-awake") || "",
    };
  }

  // An application form that lives in an iframe from an ATS (a careers page
  // embedding Greenhouse, iCIMS, Workday...). The content script in that frame
  // is not the job's tab, so the walk opens the frame's own URL instead.
  const ATS_HOST_RE = /(greenhouse\.io|lever\.co|ashbyhq\.com|myworkdayjobs\.com|myworkdaysite\.com|icims\.com|smartrecruiters\.com|jobvite\.com|workable\.com|taleo\.net|successfactors\.(com|eu)|bamboohr\.com|paylocity\.com|ultipro\.com|ukg\.net|adp\.com|oraclecloud\.com|eightfold\.ai|breezy\.hr|recruitee\.com|teamtailor\.com|pinpointhq\.com|rippling\.com|dayforcehcm\.com|applytojob\.com|jazzhr\.com|zohorecruit\.com|comeet\.(com|co)|personio\.(de|com)|freshteam\.com|avature\.net|phenompeople\.com)/i;
  function atsFrames() {
    return deepAll("iframe")
      .filter((f) => /^https?:/i.test(f.src || "") && ATS_HOST_RE.test(f.src) &&
                     !CAPTCHA_SRC.test(f.src) && isShown(f) &&
                     f.getBoundingClientRect().height > 150)
      .map((f) => f.src).slice(0, 3);
  }

  // The posting itself, as text, for the local model to answer questions
  // against. `innerText` rather than `textContent` on purpose: it respects
  // visibility, so it already leaves out script/style bodies and anything
  // hidden, which is most of what makes a scraped page unreadable. Preferring
  // <main>/<article> drops the site chrome; the body is the fallback for the
  // many ATS pages that mark up nothing.
  function pageText() {
    const root = document.querySelector("main, [role=main], article") ||
                 document.body;
    if (!root) return { url: location.href, title: document.title, text: "" };
    const text = ((root.innerText || "") + shadowText(6000))
      .replace(/[ \t]{2,}/g, " ")
      .replace(/\n{3,}/g, "\n\n")
      .trim();
    // Where the page could lead, for the navigator (ajap/navigator.py) when
    // no rule finds the way to the form: links about applying or jobs.
    const LINK_RE = /apply|application|interest|career|job|position|opening|candidate|register|sign\s*in|log\s*in|account/i;
    const links = [];
    const seenHref = new Set();
    deepAll("a[href]").forEach((a) => {
      if (links.length >= 40 || !isShown(a)) return;
      const t = controlLabel(a).slice(0, 80);
      const href = a.href || "";
      if (!/^https?:/i.test(href) || seenHref.has(href)) return;
      if (!LINK_RE.test(t + " " + href)) return;
      seenHref.add(href);
      links.push({ text: t, href });
    });
    return {
      url: location.href,
      title: document.title,
      links,
      // Capped here rather than in the app: this crosses the bridge on every
      // application, and a model with an 8k context cannot use more anyway.
      text: text.slice(0, 6000),
      truncated: text.length > 6000,
    };
  }

  // ------------------------------------------------------------------- run

  // What earlier passes over this page did that the page no longer shows in
  // full, per URL: "uploads" (kind|label -> file slot), "chosen" (label ->
  // the option picked, which a dropdown may display as just "+1") and "sent"
  // (names of the files AJAP itself put in, as against ones already there).
  const memory = new Map();

  function remembered(kind) {
    let page = memory.get(location.href);
    if (!page) memory.set(location.href, page = { uploads: new Map(), chosen: new Map(),
                                                  sent: new Set() });
    return page[kind];
  }

  // The autofill pass. Returns the autofill_now result:
  //   {filled: [{label, value, source, flagged, required, index}],
  //    unfilled: [{label, required, kind, options, index, why}],
  //    file_slots: [{label, index, kind, required, filled}]}
  // and posts the older-format report the agents wait on.
  async function run() {
    lastCollect = collect();
    const { fields, targets } = lastCollect;
    const out = { filled: [], unfilled: [], file_slots: [] };
    if (!fields.length) return out;
    const controls = collectControls();

    // Empty "Select One"s are opened once so their options go to Python with
    // the field; one that cannot be read is left a typeahead.
    for (const f of fields) {
      const el = targets[f.idx];
      if (el.group || !isListboxButton(el) || !isEmpty(el)) continue;
      const texts = await probeListbox(el);
      if (texts.length) {
        f.options = texts.map((t) => ({ value: t, text: t }));
        f.is_typeahead = false;
      }
    }

    const planned = await send("plan", { url: location.href, fields, controls,
                                         version: EXT_VERSION });
    if (!planned.ok) return Object.assign(out, { error: "the bridge did not plan" });
    const { actions = [], unfilled = [], file_slots = [] } = planned.data || {};

    const filled = [], failed = [];
    for (let action of actions) {
      const target = targets[action.idx];
      if (!target) { failed.push({ ...action, why: "element vanished" }); continue; }
      const el = target.group ? target.group[0].node : target;
      const label = fields[action.idx].label || labelFor(el);
      // An option picked from a "Select One"'s list is chosen the way a
      // typeahead's is: open it, click the row with exactly that text.
      if (action.kind === "option" && isListboxButton(el)) {
        action = { ...action, kind: "combobox", value: action.option_text,
                   priority: [action.option_text] };
      }
      try {
        if (action.kind === "text" && isDateStart(el)) {
          const ok = await fillDate(el, action.value);
          if (ok) filled.push({ ...action, label, chosen: currentValue(el) });
          else failed.push({ ...action, label, why: "the date would not go in" });
          continue;
        }
        if (action.kind === "combobox") {
          // Already chosen — by an earlier pass over this page, or by you.
          // Typing into it again clears the selection first, and a search
          // that comes back slower the second time leaves it empty.
          const chosen = remembered("chosen");
          if (!isEmpty(target)) {
            filled.push({ ...action, label, committed: true,
                          chosen: chosen.get(label) || currentValue(el) });
            continue;
          }
          const res = await fillCombobox(el, action);
          if (res.ok) {
            chosen.set(label, res.chosen);
            filled.push({ ...action, label, chosen: res.chosen,
                          committed: res.committed });
          } else {
            failed.push({ ...action, label, why: res.why, observed: res.observed });
          }
          continue;
        }
        if (action.kind === "file" && !(el.files && el.files.length)) {
          // A slot already listing this very file (an earlier run's upload,
          // kept in Workday's draft) is not given a second copy; one listing
          // only other documents still gets this one.
          const name = String(action.value || "").split(/[\\/]/).pop();
          const there = slotHolds(el, name) || !!(await attachTo(el, "resume"));
          (there ? filled : failed).push({ ...action, label });
          continue;
        }
        let ok = false;
        if (action.kind === "text") ok = fillText(el, action.value);
        else if (action.kind === "check") ok = tickBox(target);
        else if (action.kind === "option")
          ok = target.group ? fillGroup(target, action)
                            : fillSelect(el, action.option_value);
        // A file already in (an earlier pass, or you) is not uploaded again:
        // Lever re-parses every upload, and a second one is a second copy.
        else if (action.kind === "file")
          ok = !isEmpty(target) || !!(await attachTo(el, "resume"));
        (ok ? filled : failed).push({ ...action, label });
      } catch (e) {
        failed.push({ ...action, label, why: String(e) });
      }
    }

    const fieldOf = (idx) => fields[idx] || {};
    const isFile = (idx) => fieldOf(idx).type === "file";
    const kindOf = (f) => (f.is_typeahead ? "combobox" : f.type || f.tag || "");
    // A pick the page already made (Workday's Country Phone Code arrives
    // holding a pill) is an answer, not a question: the recap reads it off
    // the page.
    const picked = (idx) => {
      const el = targets[idx];
      return !!el && !el.group && (isListboxButton(el) || isPromptSearch(el)) && !isEmpty(el);
    };
    const leftovers = unfilled.filter((u) => u.idx === undefined || !picked(u.idx))
      .concat(failed.map((f) => ({
        idx: f.idx, label: f.label || f.key, type: f.kind,
        required: !!fieldOf(f.idx).required,
        why: "autofill could not apply it: " + (f.why || "unknown"),
        options: f.observed,
      })));

    await send("report", {
      url: location.href, version: EXT_VERSION, controls, filled,
      unfilled: leftovers,
    });

    out.filled = filled.filter((a) => a.kind !== "file").map((a) => ({
      label: a.label || "",
      value: a.chosen || a.option_text || (a.kind === "check" ? "checked" : a.value) || "",
      source: a.source || "profile",
      flagged: !!a.flagged,
      note: a.note || "",
      required: !!fieldOf(a.idx).required,
      index: a.idx,
    }));
    out.unfilled = leftovers.filter((u) => u.idx === undefined || !isFile(u.idx))
      .map((u) => {
        const f = fieldOf(u.idx);
        return {
          label: u.label || f.label || "",
          required: !!(u.required || f.required),
          kind: f.type ? kindOf(f) : (u.type || ""),
          options: u.options || (f.options || []).map((o) => o.text),
          index: u.idx === undefined ? null : u.idx,
          why: u.why || "",
          // Left empty on purpose (a social handle you do not have): never
          // handed to the model.
          leave_blank: !!u.leave_blank,
        };
      });
    out.file_slots = file_slots.map((s) => {
      const target = targets[s.idx];
      const filled = !!target && !isEmpty(target);
      return {
        label: s.label || "",
        index: s.idx,
        kind: s.kind || "other",
        required: !!s.required,
        filled,
        name: filled ? currentValue(target) : "",
        // "page": the file was there before AJAP put anything in.
        source: filled && !remembered("sent").has(currentValue(target))
          ? "page" : "profile",
      };
    });
    out.file_slots = rememberUploads(out.file_slots);
    out.empty_sections = emptySections();
    return out;
  }

  // Workday's Work Experience and Education exist only after "Add", and each
  // entry brings required questions of its own. AJAP adds none; the sections
  // left empty are named for review instead ("Add Education" -> "Education").
  function emptySections() {
    return deepAll('[data-automation-id="Add"], [data-automation-id="add-button"]')
      .filter((b) => isShown(b) && /^add$/i.test(controlLabel(b)))
      .map((b) => {
        const named = cleanLabel((b.getAttribute("aria-label") || "").replace(/^add\s+/i, ""));
        if (named) return named;
        // A real tenant's Add says nothing more: its section's heading does.
        const group = closestDeep(b, "[role=group][aria-labelledby]");
        const head = group && byId(group, group.getAttribute("aria-labelledby"));
        return head ? cleanLabel(head.innerText) : "";
      })
      .filter(Boolean);
  }

  // Greenhouse (and others) replace a file input with a filename chip the
  // moment a file lands in it, so a second pass over the same page finds no
  // slot at all and the recap would lose the resume. Uploads are remembered
  // per page and reported again, without an index, once their input is gone.
  function rememberUploads(slots) {
    const key = (s) => s.kind + "|" + s.label;
    const seen = remembered("uploads");
    slots.filter((s) => s.filled).forEach((s) => seen.set(key(s), s));
    const present = new Set(slots.map(key));
    const gone = Array.from(seen.values())
      .filter((s) => !present.has(key(s)))
      .map((s) => Object.assign({}, s, { index: null }));
    return slots.concat(gone);
  }

  // ------------------------------------------------------------- commands

  // A code step's own button can read like a submit ("Submit code"). Kept in
  // step with the submit-like labels of flow.AUTH_STEP_RE, and pressed only
  // for a remote sign-in step (payload.auth_step) on a page that is a
  // sign-in step and holds nothing of an application.
  const JS_AUTH_SUBMIT_RE = /^\s*(submit\s+code|submit\s+verification\s+code)\s*$/i;
  // Mirrors remoteauth._ACCOUNT_FIELD_RE: the furniture of a sign-in page.
  const ACCOUNT_FIELD_RE = /\b(e-?mail|username|user\s*name|user\s*id|password|remember|trust\s+this|keep\s+me|stay\s+signed|don.?t\s+ask\s+again|code|digit|otp|country)\b/i;

  function applicationFieldCount() {
    const { fields, targets } = collect();
    const boxes = new Set(codeBoxes(targets.filter((t) => !t.group)));
    return fields.filter((f) =>
      !["password", "email", "hidden"].includes(f.type) &&
      !ACCOUNT_FIELD_RE.test(f.label || "") && !boxes.has(targets[f.idx])).length;
  }

  function authSubmitAllowed(label, payload) {
    return !!payload && payload.auth_step === true && JS_AUTH_SUBMIT_RE.test(label) &&
           !!authKind(collectControls()) && applicationFieldCount() === 0;
  }

  // The button that completes a sign-in or code step ("Verify", "Confirm",
  // "Continue", "Sign in": flow.AUTH_STEP_RE, kept in step), pressed by
  // remote sign-in with auth_step on a page that holds a sign-in step and
  // nothing of an application. It shares a form with the code box by
  // design, so the way-in guard (pressGuard) does not apply to it.
  const JS_AUTH_STEP_RE = /^\s*(verify|verify\s+code|verify\s+email|verify\s+(&|and)\s+continue|submit\s+code|submit\s+verification\s+code|confirm|confirm\s+code|continue|next|sign\s*in|log\s*in)\s*$/i;
  function authStepAllowed(label, payload) {
    return !!payload && payload.auth_step === true && JS_AUTH_STEP_RE.test(label) &&
           !!authKind(collectControls()) && applicationFieldCount() === 0;
  }

  // ---- an Apply that may send something is never pressed ----
  //
  // Independent of what the page read counted as fields: collect() sets
  // furniture aside, and a rule that sets aside too much must not turn into
  // a sent application. So before any control that reads as a way in (an
  // Apply, an "I accept") is pressed — by a rule, the navigator or the pilot
  // alike — two plain questions are asked of the page itself:
  //
  //   1. Does it belong to a <form> (inside it, or by a form= attribute)
  //      that holds ANY box a person could fill? Counted with no furniture
  //      rule at all. Then it is that form's submit.
  //   2. Did the furniture rules set any box on this page aside (a footer's
  //      box, a sign-up box, a chatbot's, a filter)? Then this button, with
  //      no form to say otherwise, may be what sends them.
  //
  // In either case it is not pressed. The one thing still done is to LOAD
  // the address of a plain link (<a href="https://…">): loading a page
  // submits nothing, whatever the page's scripts would have done on a click.
  // A box, by the plainest test: a native control, or anything drawn as one
  // (a role=combobox / role=textbox / contenteditable element).
  const BOX_SEL = 'input, select, textarea, [role=combobox], [role=textbox], ' +
                  '[contenteditable]:not([contenteditable="false" i]), ' +
                  LISTBOX_BUTTON_SEL;
  const DRAWN_BOX_SEL = '[role=combobox], [role=textbox], ' +
                        '[contenteditable]:not([contenteditable="false" i]), ' +
                        LISTBOX_BUTTON_SEL;
  function plainBox(n) {
    // (form.elements also lists a form's buttons and fieldsets: not boxes.)
    if (!["INPUT", "SELECT", "TEXTAREA"].includes(n.tagName))
      return !!(n.matches && n.matches(DRAWN_BOX_SEL)) && isShown(n);
    if (["hidden", "submit", "button", "reset", "image"].includes(n.type)) return false;
    return !n.disabled && (isShown(n) || styledBoxShown(n) || n.type === "file");
  }
  function formHasBoxes(form) {
    return Array.from(form.elements).some(plainBox) ||
           within(form, BOX_SEL).some(plainBox);
  }

  // Everything matching `sel` inside a document of this very site that is
  // shown in a frame — through its shadow roots and its own frames.
  function deepIn(root, sel, depth) {
    let out = Array.from(root.querySelectorAll(sel));
    if (depth > 6) return out;
    root.querySelectorAll("*").forEach((el) => {
      if (el.shadowRoot) out = out.concat(deepIn(el.shadowRoot, sel, depth + 1));
      if (el.tagName === "IFRAME") {
        let doc = null;
        try { doc = el.contentDocument; } catch (e) { doc = null; }
        if (doc) out = out.concat(deepIn(doc, sel, depth + 1));
      }
    });
    return out;
  }

  // Boxes on the page that the furniture rules set aside — other than the
  // search boxes every site has in its header, which never were fields.
  // (`fresh`: counted now. A press always counts afresh — a chat or cookie
  // widget can arrive between the page being read and the button being
  // pressed; only the page read itself may reuse a count half a second old.)
  let strayCache = { at: 0, href: "", value: 0 };
  function strayCount(fresh) {
    const now = Date.now();
    if (!fresh && now - strayCache.at < 500 && strayCache.href === location.href)
      return strayCache.value;
    let value = 0;
    try {
      value = deepAll(BOX_SEL).filter((n) => {
        if (!plainBox(n) || isShadowInput(n) || isHoneypot(n)) return false;
        // A drawn dropdown button is a box only where collect() reads it as
        // a question (labelled, or in a form): a header's menu button never
        // was one.
        if (isListboxButton(n) && !(labelElementFor(n) || n.closest(
              'form, fieldset, [data-automation-id^="formField"]'))) return false;
        const type = (n.type || n.getAttribute("role") || n.tagName).toLowerCase();
        if (type === "search" || closestDeep(n, "[role=search], nav")) return false;
        const text = [n.getAttribute("aria-label"), n.placeholder, n.name, n.id]
          .filter(Boolean).join(" ");
        if (SEARCH_RE.test(text)) return false;
        return !!closestDeep(n, COOKIE_SEL) || alertBox(n) || siteFurniture(n, type);
      }).length;
      // ...and boxes in a frame of this very site (a form drawn in an
      // <iframe srcdoc>): what a button out here sends may be in there. (A
      // frame from another site — an ATS — cannot be read, or sent, from
      // here: the walk opens it instead.)
      deepAll("iframe").filter(isShown).forEach((frame) => {
        let doc = null;
        try { doc = frame.contentDocument; } catch (e) { doc = null; }
        if (doc) value += deepIn(doc, BOX_SEL, 0).filter(plainBox).length;
      });
    } catch (e) { value = 1; }              // not knowing counts as "some"
    strayCache = { at: now, href: location.href, value };
    return value;
  }

  const OWN_FORM = "refused: this is the submit button of a form with fields";
  const BESIDE_BOXES = "refused: this may send the boxes beside it (not a plain link)";
  // {ok: true} to press as usual; {ok: true, href} to load that address
  // instead of pressing; {ok: false, why} to leave it alone.
  // Labels the guard is about: the ways in (as flow.py reads them — and a
  // little wider, with odd characters read as spaces, so nothing the rules
  // would press can slip past it), and anything that reads as sending,
  // paying or agreeing (kept in step with flow.RISKY_RE): a "Send" or a
  // "1-Click Apply" the navigator or the pilot might choose.
  const JS_RISKY_RE = /\b(submit|send|apply|finish|complete|confirm|done|post|publish|pay|purchase|buy|order|checkout|delete|remove|withdraw|unsubscribe|decline|reject|sign\s+and|agree\s+and)\b/i;
  const JS_NEXT_RE = /^\s*(next|continue|save\s+and\s+continue|next\s+step|proceed|save\s+&\s+continue|continue\s+application|save\s+and\s+next|next\s+page|continue\s+to\s+next\s+step|review|review\s+(your\s+|my\s+)?application)\s*$/i;
  function guarded(label) {
    // Read three ways, and guarded if any reads as one: exactly as flow.py
    // reads it (the same regexes on the same string — "Apply²" is a way in
    // to both), with control characters as spaces, and NFKC-normalised.
    const raw = String(label || "");
    const spaced = raw.replace(/[\u0000-\u001f\u007f-\u009f\s]+/g, " ").trim();
    let folded = spaced;
    try { folded = spaced.normalize("NFKC"); } catch (e) { /* as it is */ }
    return [raw, spaced, folded].some((text) => {
      // A Next is a Next; "Resend code" asks for a code, it sends nothing.
      if (JS_NEXT_RE.test(text) || JS_RESEND_RE.test(text)) return false;
      return APPLY_LINK_RE.test(text) || JS_CONSENT_RE.test(text) || JS_RISKY_RE.test(text);
    });
  }
  function pressGuard(el, label, fresh) {
    if (!guarded(label)) return { ok: true };
    const form = el.form || closestDeep(el, "form");
    const owned = !!form && formHasBoxes(form);
    if (!owned && !strayCount(fresh)) return { ok: true };
    const here = location.href.split("#")[0];
    if (el.tagName === "A" && /^https?:/i.test(el.href || "") &&
        el.href.split("#")[0] !== here)
      return { ok: true, href: el.href };
    return { ok: false, why: owned ? OWN_FORM : BESIDE_BOXES };
  }

  // AJAP is pressing something, now: for the next moments a new tab the
  // page tries to open, and Chrome refuses because the click is not a
  // person's, is followed in this tab instead (awake_main.js).
  const PRESS_MS = 3000;
  function markPress() {
    ROOT.setAttribute("data-ajap-press", String(Date.now() + PRESS_MS));
  }

  function clickControl(label, payload) {
    if (!label) return { clicked: false, why: "no label given" };
    if (JS_STOP_RE.test(label) && !authSubmitAllowed(label, payload))
      return { clicked: false, why: "refused: submit-like label" };
    const wanted = label.trim().toLowerCase();
    const hits = findControls((text) => text.toLowerCase() === wanted);
    // A sign-in step's "Verify" / "Submit code" has its own, narrower gate.
    const signIn = authStepAllowed(label, payload);
    const check = (n) => (signIn ? { ok: true } : pressGuard(n, label, true));
    // Of several with the label, one that may be pressed (or followed).
    const el = hits.find((n) => !n.disabled && check(n).ok) || hits[0];
    if (!el) return { clicked: false, why: "no visible control with that label" };
    if (el.disabled) return { clicked: false, why: "control is disabled" };
    const before = location.href;
    const guard = check(el);
    if (!guard.ok) return { clicked: false, why: guard.why };
    if (guard.href) {
      setTimeout(() => location.assign(guard.href), 50);
      return { clicked: true, url_before: before, href: guard.href, how: "link" };
    }
    // A link that would open a new tab is followed in this one: the job's
    // tab is where the walk (and its guard) already are.
    if (el.tagName === "A" && /^https?:/i.test(el.href || "") &&
        (el.target || "").toLowerCase() === "_blank") {
      const href = el.href;
      setTimeout(() => location.assign(href), 50);
      return { clicked: true, url_before: before, href };
    }
    // A "Next" on a step form is often a real submit button that posts the
    // step. The label has passed both stop checks (here and flow.decide), so
    // this one navigation is not the application's final submission.
    // ...unless the walk says this click must be navigation and nothing
    // more (an Apply pressed to open a form from a posting): then no pass is
    // granted, and a click that turns out to post a form is stopped by the
    // interlock like any other.
    if (!(payload && payload.navigation_only)) grantPass();
    markPress();
    const how = pointClick(el);
    return { clicked: true, url_before: before, how };
  }

  // Open a URL in this tab: an ATS iframe's own page, or a link the navigator
  // picked from pageText's list. Loading a page submits nothing.
  function navigateTo(payload) {
    const url = (payload && payload.url) || "";
    if (!/^https?:\/\//i.test(url)) return { clicked: false, why: "not a web address" };
    const before = location.href;
    setTimeout(() => location.assign(url), 50);
    return { clicked: true, url_before: before, href: url };
  }

  // Independent of ajap/flow.py's BACK_RE, like JS_STOP_RE above: exact
  // "Back"/"Previous" labels only, and never one that reads as a submit.
  const JS_BACK_RE =
    /^\s*(?:<\s*|←\s*|‹\s*)?(back|previous|prev|go\s+back|previous\s+step|back\s+to\s+previous\s+step|previous\s+page)\s*$/i;

  // Step back one page of the form, for the approval's re-edit walk. A Back
  // control first; the browser's history only when asked (a form whose pages
  // are separate URLs — on a one-URL form, history leaves the form). A Back
  // that is itself a submit button would post this page, which on the last
  // page is the application, so it is never pressed.
  function goBack(payload) {
    const { label, history: useHistory } = payload || {};
    const wanted = (label || "").trim().toLowerCase();
    const before = location.href;
    const backs = deepAll(CONTROL_SEL)
      .filter(isShown)
      .filter((n) => !isTab(n))
      .filter((n) => {
        const text = controlLabel(n);
        return JS_BACK_RE.test(text) && !JS_STOP_RE.test(text) &&
               (!wanted || text.toLowerCase() === wanted);
      });
    const el = backs[0];
    if (el && !useHistory) {
      if (el.disabled) return { clicked: null, error: "the back control is disabled" };
      if (el.type === "submit" && el.form)
        return { clicked: null, error: "the back control would submit the form" };
      // Deferred so this answer leaves before a navigation unloads the page.
      setTimeout(() => el.click(), 50);
      return { clicked: controlLabel(el), how: "control", url_before: before };
    }
    if (useHistory && window.history.length > 1) {
      setTimeout(() => window.history.back(), 50);
      return { clicked: "history.back()", how: "history", url_before: before };
    }
    return { clicked: null, error: "no back control on this page" };
  }

  async function fillOne(index, value) {
    if (!lastCollect) readForm();
    const target = lastCollect.targets[index];
    const field = lastCollect.fields[index];
    if (!target || !field) return { applied: false, detail: "no such field index" };
    const el = target.group ? target.group[0].node : target;
    try {
      if (target.group) {
        const ok = fillGroup(target, { option_text: value });
        return { applied: ok,
                 detail: ok ? "" : "no option with that exact text" };
      }
      if (isDateStart(el)) {
        const ok = await fillDate(el, value);
        return { applied: ok, detail: ok ? "" : "not a date these boxes can take" };
      }
      if (field.is_typeahead || isListboxButton(el)) {
        const out = await fillCombobox(el, { value, priority: [] }, true);
        return { applied: out.ok, detail: out.ok
          ? `selected "${out.chosen}"${out.committed ? "" : " (popup stayed open)"}`
          : `${out.why}${out.observed ? " — saw: " + out.observed.join(" | ") : ""}` };
      }
      if (el.tagName.toLowerCase() === "select") {
        const match = Array.from(el.options).find(
          (o) => (o.text || "").trim().toLowerCase() === value.trim().toLowerCase());
        if (!match) return { applied: false,
          detail: "options are: " + Array.from(el.options)
            .map((o) => o.text.trim()).filter(Boolean).slice(0, 20).join(" | ") };
        return { applied: fillSelect(el, match.value) };
      }
      return { applied: fillText(el, value) };
    } catch (e) {
      return { applied: false, detail: String(e) };
    }
  }

  async function attachFile(payload) {
    const { index, kind, listing_id: listingId } = payload || {};
    if (!lastCollect) readForm();
    const el = lastCollect.targets[index];
    if (!el || el.group || el.type !== "file" || !el.isConnected)
      return { attached: false, name: null, error: "no file input at that index" };
    const name = await attachTo(el, kind || "resume", listingId);
    return name ? { attached: true, name }
                : { attached: false, name: null, error: `no ${kind} document available` };
  }

  const USER_HINT = /e-?mail|user\s*name|username|login|user\s*id/i;
  const TERMS_RE = /terms|privacy|agree|accept|consent/i;
  const NOT_TERMS_RE = /marketing|newsletter|offers|promot|sms|text\s+message|subscribe|remember\s+me|keep\s+me/i;
  const LOGIN_BTN = [/^(sign\s*in|log\s*in|login|sign\s*on)$/i, /^(continue|next)$/i];
  const SIGNUP_BTN = [/^(create\s+(an\s+|my\s+)?account|sign\s*up|register)$/i,
                      /^(continue|next)$/i];
  // "Already have an account? Sign in" — from a sign-up form to its sign-in.
  const TO_LOGIN_RE = /^(already\s+(have\s+an\s+account|registered)\??\s*)?(sign\s*in|log\s*in)(\s+(here|instead))?$/i;
  // "Don't have an account? Sign up", "New user? Register", "Create Account"
  // — from a sign-in form to its sign-up.
  const TO_SIGNUP_RE = /^((don.?t|do\s+not)\s+have\s+an\s+account\??\s*|new\s+(user|candidate|here)\??\s*|first\s+time\s+(user|here|applying)\??\s*|not\s+registered(\s+yet)?\??\s*)?(create\s+(an\s+|your\s+|new\s+|a\s+new\s+)?(account|profile)|sign\s*up(\s+(now|here))?|register(\s+(now|here))?|new\s+account)$/i;
  // Sign-up fields besides email and password (Taleo, SuccessFactors, Oracle).
  const CONFIRM_EMAIL_RE = /(confirm|re-?\s*enter|re-?type|repeat|verify|retype)\s+(your\s+)?e-?mail|e-?mail\s+(address\s+)?(again|confirm(ation)?)/i;
  const FIRST_NAME_RE = /\b(first|given)\s*name\b/i;
  const LAST_NAME_RE = /\b(last|family|sur)\s*name\b|\bsurname\b/i;
  const CHROME_SEL = "header, nav, footer, [role=banner], [role=navigation], [role=contentinfo]";

  // The sign-in / sign-up form on the page: its password box (or email box).
  function authAnchor() {
    const inputs = deepAll("input").filter((i) => visible(i) && !isHoneypot(i));
    return inputs.find((i) => i.type === "password") ||
           inputs.find((i) => i.type === "email" ||
                              /email|username/.test(i.getAttribute("autocomplete") || ""));
  }

  // How far `node` is from the form: the number of steps up from the form's
  // anchor to an ancestor that holds `node` too. Site chrome (a header's "Sign
  // In" on Workday, which opens a menu rather than the form's own sign-in)
  // counts as far away.
  function distanceToForm(node, anchor) {
    if (closestDeep(node, CHROME_SEL)) return 1000;
    let up = anchor, steps = 0;
    while (up && steps < 40) {
      if (up.contains(node)) return steps;
      up = up.parentElement || hostOf(up);
      steps++;
    }
    return 500;
  }

  // The shown link or button whose label passes `re`, closest to the form.
  function formLink(re) {
    const anchor = authAnchor();
    // Taleo's "Create a New Account" is an <input type=button>.
    const hits = deepAll("a, button, input[type=button], [role=button], [role=link]")
      .filter(isShown)
      .filter((n) => re.test(controlLabel(n)) && !JS_STOP_RE.test(controlLabel(n)));
    if (!hits.length) return null;
    if (!anchor) return hits[0];
    // A footer's "Sign up" is for the newsletter. A header's is a last
    // resort (some sites keep the only "Create account" there).
    const ranked = hits.filter((n) => !closestDeep(n, "footer, [role=contentinfo]"))
      .map((n, i) => ({ n, d: distanceToForm(n, anchor), i }))
      .sort((a, b) => a.d - b.d || a.i - b.i);
    return ranked.length ? ranked[0].n : null;
  }

  // Follow a link that changes which form this is: "Sign in" on a sign-up
  // form, "Create account" on a sign-in form. Answered
  // before the click lands, since a link unloads this page; the controller
  // reads the page again.
  function followFormLink(re, what) {
    const link = formLink(re);
    if (!link)
      return { filled: [], clicked: null, error: `this form has no ${what} link` };
    if (link.type === "submit" && link.form)
      return { filled: [], clicked: null,
               error: `the ${what} control would submit the form` };
    setTimeout(() => pointClick(link), 50);
    return { filled: [], clicked: null, switched: controlLabel(link), to: what };
  }

  function toLoginForm() {
    const out = followFormLink(TO_LOGIN_RE, "sign-in");
    if (out.error && /no sign-in link/.test(out.error))
      out.error = "this is a sign-up form and it has no Sign in link";
    return out;
  }

  // Everything a sign-up form wants besides the password: the email (twice
  // when it asks to confirm it), a username (Taleo: the email), and a name.
  function fillAccountFields(inputs, payload, filled) {
    const { email, first_name: first, last_name: last } = payload || {};
    inputs.filter((i) => ["text", "email", ""].includes(i.type) && !i.value).forEach((i) => {
      const words = [labelFor(i), i.name, i.id, i.placeholder,
                     i.getAttribute("aria-label")].join(" ");
      if (email && CONFIRM_EMAIL_RE.test(words)) {
        fillText(i, email); filled.push("confirm_email");
      } else if (email && /user\s*name|username|user\s*id|login\s*(name|id)/i.test(words)) {
        fillText(i, email); filled.push("username");
      } else if (email && /\be-?mail\b/i.test(words)) {
        // Taleo asks for a user name (taken above) and the email as well.
        fillText(i, email); filled.push("email_again");
      } else if (first && FIRST_NAME_RE.test(words)) {
        fillText(i, first); filled.push("first_name");
      } else if (last && LAST_NAME_RE.test(words)) {
        fillText(i, last); filled.push("last_name");
      }
    });
  }

  // Sign in or create an account with credentials from AJAP's store. The
  // password is typed and never echoed back, logged or reported.
  //
  // mode: "login" | "signup" — fill and press the form's own button.
  // prefer_signup (login): the password was made up here and never used, so
  //       no account can have it — a "Create account" link wins over signing in.
  function fillLogin(payload) {
    const { email, password, mode } = payload || {};
    const signup = mode === "signup";
    const kind = authKind(collectControls());
    if (mode === "login" && kind === "signup") return toLoginForm();
    if ((signup || (mode === "login" && payload.prefer_signup)) && kind === "login") {
      const out = followFormLink(TO_SIGNUP_RE, "sign-up");
      if (!out.error || signup) return out;
    }
    const inputs = deepAll("input").filter((i) => visible(i) && !isHoneypot(i));
    const passwords = inputs.filter((i) => i.type === "password");
    const filled = [];
    const user = inputs.find((i) => i.type === "email" ||
                   /username|email/.test(i.getAttribute("autocomplete") || "")) ||
                 inputs.find((i) => ["text", ""].includes(i.type) &&
                   USER_HINT.test([labelFor(i), i.name, i.id, i.placeholder].join(" ")));
    if (user && email) { fillText(user, email); filled.push("email"); }
    if (passwords[0] && password) { fillText(passwords[0], password); filled.push("password"); }
    if (signup && passwords[1] && password) {
      fillText(passwords[1], password);
      filled.push("confirm_password");
    }
    if (signup) {
      fillAccountFields(inputs.filter((i) => i !== user), payload, filled);
      inputs.filter((i) => i.type === "checkbox" && !i.checked).forEach((box) => {
        const text = labelFor(box);
        if (TERMS_RE.test(text) && !NOT_TERMS_RE.test(text)) {
          realClick(box);
          if (box.checked) filled.push("terms");
        }
      });
    }
    if (!filled.length) return { filled, clicked: null, error: "no login fields found" };
    return pressAuthButton(signup ? SIGNUP_BTN : LOGIN_BTN, filled);
  }

  // Press the account form's own button (closest to the form wins, so a
  // header's "Sign In" is never mistaken for the form's). Signing in and
  // signing up are form submissions too; neither is an application.
  function pressAuthButton(patterns, filled) {
    const anchor = authAnchor();
    let button = null;
    for (const re of patterns) {
      const hits = deepAll(CONTROL_SEL).filter(isShown).filter((n) => !isTab(n))
        .filter((n) => re.test(controlLabel(n)) && !JS_STOP_RE.test(controlLabel(n)));
      if (hits.length) {
        button = anchor
          ? hits.map((n, i) => ({ n, d: distanceToForm(n, anchor), i }))
              .sort((a, b) => (inDialog(b.n) - inDialog(a.n)) || a.d - b.d || a.i - b.i)[0].n
          : (hits.find(inDialog) || hits[0]);
        break;
      }
    }
    if (!button || button.disabled)
      return { filled, clicked: null,
               error: button ? "the button is disabled" : "no sign-in button found" };
    grantPass();
    pointClick(button);
    return { filled, clicked: controlLabel(button) };
  }

  // ------------------------------------------------------------- the pilot
  //
  // ajap/pilot.py drives pages no rule understands the way a person would:
  // it looks at a screenshot with every clickable thing numbered, and picks
  // one. These commands number the page ("marks"), draw the numbers for the
  // screenshot, and act on a number. Clicking goes through the same refusal
  // as click_control: nothing submit-like, ever.
  const MARK_SEL = 'a[href], button, input, select, textarea, summary, [role=button], ' +
    '[role=link], [role=tab], [role=menuitem], [role=option], [role=checkbox], ' +
    '[role=radio], [role=combobox], [role=switch], [onclick], [tabindex]:not([tabindex="-1"])';
  const MARK_MAX = 150;
  let lastMarks = [];

  function markLabel(el) {
    const tag = el.tagName.toLowerCase();
    const own = ["input", "select", "textarea"].includes(tag) && el.type !== "submit" &&
                el.type !== "button" ? labelFor(el) : controlLabel(el);
    return (own || el.getAttribute("title") || el.getAttribute("aria-label") ||
            el.getAttribute("name") || "").replace(/\s+/g, " ").trim().slice(0, 80);
  }

  function marks(payload) {
    clearOverlay();
    const seen = new Set();
    lastMarks = [];
    const out = [];
    for (const el of deepAll(MARK_SEL)) {
      if (out.length >= MARK_MAX) break;
      if (seen.has(el) || !isShown(el) || isHoneypot(el)) continue;
      // The inner parts of a control already listed (a span in a button).
      if (lastMarks.some((m) => m.contains(el))) continue;
      seen.add(el);
      const box = el.getBoundingClientRect();
      if (box.width < 4 || box.height < 4) continue;
      const tag = el.tagName.toLowerCase();
      const label = markLabel(el);
      if (!label && !["input", "select", "textarea"].includes(tag)) continue;
      out.push({
        i: out.length, tag, label,
        role: el.getAttribute("role") || "",
        type: (el.type || "").toLowerCase(),
        href: tag === "a" && /^https?:/i.test(el.href || "") ? el.href : "",
        box: [Math.round(box.left), Math.round(box.top), Math.round(box.width),
              Math.round(box.height)],
        in_view: box.bottom > 0 && box.top < window.innerHeight &&
                 box.right > 0 && box.left < window.innerWidth,
        dialog: inDialog(el),
        disabled: !!el.disabled || el.getAttribute("aria-disabled") === "true",
        value: ["input", "select", "textarea"].includes(tag) && el.type !== "password"
          ? String(currentValue(el) || "").slice(0, 40) : "",
      });
      lastMarks.push(el);
    }
    if (payload && payload.overlay) drawOverlay(out);
    return { url: location.href, title: document.title, marks: out,
             viewport: [window.innerWidth, window.innerHeight],
             scroll: [Math.round(window.scrollX), Math.round(window.scrollY)],
             page_height: Math.round(document.documentElement.scrollHeight) };
  }

  const OVERLAY_ID = "__ajap_marks";
  function drawOverlay(list) {
    const layer = document.createElement("div");
    layer.id = OVERLAY_ID;
    layer.style.cssText = "position:fixed;inset:0;pointer-events:none;z-index:2147483647";
    list.filter((m) => m.in_view).forEach((m) => {
      const [x, y, w, h] = m.box;
      const b = document.createElement("div");
      b.style.cssText = `position:fixed;left:${x}px;top:${y}px;width:${w}px;height:${h}px;` +
        "outline:2px solid #e8590c;box-sizing:border-box";
      const t = document.createElement("div");
      t.textContent = String(m.i);
      t.style.cssText = `position:fixed;left:${Math.max(0, x - 2)}px;top:${Math.max(0, y - 14)}px;` +
        "background:#e8590c;color:#fff;font:bold 11px/13px monospace;padding:0 3px";
      layer.appendChild(b);
      layer.appendChild(t);
    });
    (document.body || ROOT).appendChild(layer);
  }

  function clearOverlay() {
    const old = document.getElementById(OVERLAY_ID);
    if (old) old.remove();
    return { cleared: true };
  }

  function markFor(payload) {
    const { i, label } = payload || {};
    const el = lastMarks[Number(i)];
    if (!el || !el.isConnected) return { el: null, why: "that element is gone — read the page again" };
    if (label && markLabel(el) !== label) return { el: null, why: "the page changed under that number" };
    return { el };
  }

  function clickMark(payload) {
    const { el, why } = markFor(payload);
    if (!el) return { clicked: false, why };
    const label = markLabel(el);
    // Same refusals as clickControl: never a submit, whatever the model said.
    if (JS_STOP_RE.test(label) || JS_STOP_RE.test(el.value || "") ||
        JS_STOP_RE.test(el.getAttribute("aria-label") || ""))
      return { clicked: false, why: "refused: submit-like label" };
    if (el.disabled) return { clicked: false, why: "control is disabled" };
    const before = location.href;
    // (Ticking a box sends nothing: an "I agree" checkbox is a field.)
    const guard = ["checkbox", "radio"].includes((el.type || "").toLowerCase())
      ? { ok: true } : pressGuard(el, label, true);
    if (!guard.ok) return { clicked: false, why: guard.why };
    if (guard.href) {
      setTimeout(() => location.assign(guard.href), 50);
      return { clicked: true, url_before: before, href: guard.href, how: "link" };
    }
    if (el.tagName === "A" && /^https?:/i.test(el.href || "") &&
        (el.target || "").toLowerCase() === "_blank") {
      const href = el.href;
      setTimeout(() => location.assign(href), 50);
      return { clicked: true, url_before: before, href };
    }
    const tag = el.tagName.toLowerCase();
    if (["input", "textarea"].includes(tag) && !["checkbox", "radio", "button"].includes(el.type)) {
      el.focus();
      return { clicked: true, url_before: before, how: "focus" };
    }
    grantPass();
    markPress();
    const how = pointClick(el);
    return { clicked: true, url_before: before, how };
  }

  // Typing is only for finding the job (a careers site's search box), never
  // an application answer: those go through the fill with its checks.
  const PILOT_TYPE_RE = /search|keyword|job\s*title|find\s+jobs|location|city|zip|what|where/i;
  function typeMark(payload) {
    const { el, why } = markFor(payload);
    if (!el) return { typed: false, why };
    const text = String((payload && payload.text) || "").slice(0, 120);
    const kind = (el.type || "").toLowerCase();
    const searchy = kind === "search" || el.getAttribute("role") === "searchbox" ||
      el.getAttribute("role") === "combobox" || PILOT_TYPE_RE.test(markLabel(el) + " " +
      (el.placeholder || "") + " " + (el.name || ""));
    if (!["input", "textarea"].includes(el.tagName.toLowerCase()) || kind === "password" || !searchy)
      return { typed: false, why: "only a search box can be typed into here" };
    fillText(el, text);
    el.focus();
    if (payload && payload.enter) {
      for (const type of ["keydown", "keypress", "keyup"])
        el.dispatchEvent(new KeyboardEvent(type, { key: "Enter", code: "Enter",
                                                   keyCode: 13, bubbles: true }));
      const form = el.form;
      // A search form holds the box and its buttons, nothing else.
      if (form && Array.from(form.elements).filter((n) =>
          ["INPUT", "SELECT", "TEXTAREA"].includes(n.tagName) &&
          !["hidden", "submit", "button"].includes(n.type)).length <= 2) {
        grantPass();
        try { form.requestSubmit ? form.requestSubmit() : form.submit(); } catch (e) { /* ok */ }
      }
    }
    return { typed: true };
  }

  function scrollPage(payload) {
    const dy = Number(payload && payload.dy) || Math.round(window.innerHeight * 0.8);
    window.scrollBy(0, dy);
    return { scroll: [Math.round(window.scrollX), Math.round(window.scrollY)],
             page_height: Math.round(document.documentElement.scrollHeight) };
  }

  async function screenshot() {
    const res = await send("screenshot", {});
    return res.ok && res.data ? res.data : { error: (res && res.error) || "no image" };
  }

  // The one path that presses the final submit. The bridge adds
  // `authorized: true` only when the controller authorized this job, and
  // consumes that authorization in the same step, so a second `submit`
  // without a fresh authorization never reaches here with it set.
  function submitApplication(payload) {
    if (!payload || payload.authorized !== true)
      return { clicked: null, error: "submit is not authorized" };
    const wanted = (payload.label || "").trim().toLowerCase();
    const el = (wanted && findControl((t) => t.toLowerCase() === wanted &&
                                             JS_STOP_RE.test(t))) ||
               findControl((t) => JS_STOP_RE.test(t));
    if (!el) return { clicked: null, error: "no submit control is visible" };
    if (el.disabled) return { clicked: null, error: "the submit control is disabled" };
    grantPass();
    el.scrollIntoView({ block: "center" });
    el.click();
    return { clicked: controlLabel(el), error: null };
  }

  // Commands that only look, and so need not wait for the page-load fill.
  const OBSERVING = new Set(["page_state", "page_text", "read_form", "marks",
                             "screenshot", "unmark"]);

  // Serves the controller's commands for as long as this tab owns the job.
  // Every result echoes its command's id, so the bridge can drop an answer
  // that arrives after the controller gave up on it.
  async function commandLoop() {
    for (;;) {
      if (orphaned || superseded() || !document.body) return;
      // Ownership is re-checked every pass: a tab that entered this loop for
      // an earlier job must stand down once another tab owns the new one.
      // verify, never acquire — this loop polls far more often than a fresh
      // tab takes to load, so acquiring here would let the previous
      // application's tab win every race. The bridge also refuses to hand a
      // command to any tab but the owner, so this is not the only check.
      const still = await send("claim", { token: TAB_TOKEN, verify: true });
      if (!mayFill(still)) return;
      const asked = Date.now();
      const res = await send("command", { token: TAB_TOKEN });
      const cmd = res.ok ? res.data : null;
      if (!cmd || !cmd.name) {
        // An empty long-poll has already waited at the bridge, so go straight
        // back. A timer here is what a background tab cannot afford: Chrome
        // throttles a hidden page's timers to one a minute, longer than the
        // controller waits for an answer (a letter attached after a slow
        // Gemma draft never arrived).
        if (!res.ok) await sleep(2000);                // AJAP is away
        else if (Date.now() - asked < 1000) await sleep(300);
        continue;
      }
      const payload = cmd.payload || {};
      lastBusy = Date.now();
      // Questions about the page are answered at once, fill or no fill;
      // anything that touches the form waits for the fill to finish, so two
      // hands never work one dropdown.
      if (filling && !OBSERVING.has(cmd.name)) await filling;
      let result;
      try {
        if (cmd.name === "read_form") result = readForm();
        else if (cmd.name === "fill_field")
          result = await fillOne(payload.index, payload.value);
        else if (cmd.name === "page_state") result = pageState();
        else if (cmd.name === "page_text") result = pageText();
        else if (cmd.name === "click_control") result = clickControl(payload.label, payload);
        else if (cmd.name === "navigate") result = navigateTo(payload);
        else if (cmd.name === "go_back") result = goBack(payload);
        else if (cmd.name === "autofill_now") result = await run();
        else if (cmd.name === "fill_login") result = fillLogin(payload);
        else if (cmd.name === "attach_file") result = await attachFile(payload);
        else if (cmd.name === "submit") result = submitApplication(payload);
        else if (cmd.name === "marks") result = marks(payload);
        else if (cmd.name === "unmark") result = clearOverlay();
        else if (cmd.name === "click_mark") result = clickMark(payload);
        else if (cmd.name === "type_mark") result = typeMark(payload);
        else if (cmd.name === "scroll") result = scrollPage(payload);
        else if (cmd.name === "screenshot") result = await screenshot();
        else result = { error: "unknown command " + cmd.name };
      } catch (e) {
        result = { error: String(e) };
      }
      // Retried: a result lost on the way leaves the controller waiting out
      // its whole timeout. A copy that arrives twice is dropped as stale.
      for (let tries = 0; tries < 3 && !orphaned; tries++) {
        const sent = await send("command_result", { id: cmd.id, token: TAB_TOKEN, result });
        if (sent.ok) break;
      }
    }
  }

  // --------------------------------------------------------------- arming

  // Page load is the wrong trigger on its own: AJAP may arm the job *after* the
  // tab is already open (macOS focuses an existing tab instead of reloading),
  // and ATS forms frequently render well after document_idle. A parked tab
  // must also still answer when you resume it an hour later, so polling never
  // stops — it only slows down.
  const POLL_MS = 2000;
  const SLOW_POLL_MS = 10000;
  const FAST_POLLS = 90;           // ~3 minutes at full speed
  let polls = 0;
  let serving = false;
  const autofilled = new Set();    // a page is filled once; re-arming reuses it

  // The page-load fill, while it runs. It runs beside the command loop rather
  // than before it: on a cold browser a page of dropdowns takes longer to
  // fill than the controller waits for a first answer, and a tab that says
  // nothing until it is done looks like a tab that is not there.
  let filling = null;
  function startFill() {
    filling = run().catch(() => {}).finally(() => { filling = null; });
  }

  // Same job, not same string. The URL we queued is rarely the URL the tab
  // settles on: Greenhouse sends boards.greenhouse.io -> job-boards.greenhouse.io,
  // and pressing Apply extends the path (/jobs/123 -> /jobs/123/application).
  function siteKey(host) {
    const parts = host.replace(/^www\./, "").split(".");
    return parts.slice(-2).join(".");        // job-boards.greenhouse.io -> greenhouse.io
  }

  function jobId(path) {
    const segs = path.replace(/\/+$/, "").split("/").filter(Boolean);
    // The longest digit-ish or slug-ish segment is the job's identity.
    const ids = segs.filter(s => /\d{4,}/.test(s) || /^[0-9a-f-]{20,}$/i.test(s));
    return ids.length ? ids[ids.length - 1] : "";
  }

  // Whether this tab may drive the armed job, given the bridge's answer.
  //
  // A service worker older than this file does not know the "claim" message and
  // answers {ok:false}; so does a bridge that is not running. Standing down on
  // either would mean NO tab ever fills, turning a fix into a total outage. So
  // only a definite owner:false stands down.
  function mayFill(claim) {
    const answered = claim && claim.ok && claim.data
                     && typeof claim.data.owner === "boolean";
    return !answered || claim.data.owner;
  }

  function sameTarget(a, b) {
    try {
      const x = new URL(a), y = new URL(b);
      if (siteKey(x.hostname) !== siteKey(y.hostname)) return false;
      const px = x.pathname.replace(/\/+$/, ""), py = y.pathname.replace(/\/+$/, "");
      if (px === py) return true;
      const ix = jobId(px), iy = jobId(py);
      if (ix && iy) return ix === iy;         // /jobs/123 vs /jobs/123/application
      return py.startsWith(px + "/") || px.startsWith(py + "/");
    } catch (e) { return a === b; }
  }

  // -------------------------------------------------------- staying awake
  //
  // The job's tab is hidden — a window behind yours, a Mac with its lid shut —
  // and a hidden page gets no animation frames and no intersection or resize
  // callbacks, so a careers site that draws itself with them never finishes
  // (see awake_main.js, which gives the page those things back). This half
  // decides which tab is the job's, says so, and keeps the beat: paced by the
  // service worker's timer, because a hidden page's own timers are held to
  // one a second, then one a minute.
  const FRAME_MS = 120;
  const FRAME_IDLE_MS = 1000;      // nothing asked of this tab for a while
  const AWAKE_RELOADS = "__ajap_awake_reloads";
  let awakeOn = false;
  let awakeSince = 0;              // when this page was first told to stay awake
  let lastMine = 0;                // when a poll last said this tab is the job's
  let lastBusy = 0;                // when the controller last asked something

  function stayAwake() {
    lastMine = Date.now();
    if (awakeOn) return;
    awakeOn = true;
    if (!awakeSince) awakeSince = Date.now();
    document.dispatchEvent(new Event("ajap:awake"));
    frameClock();
  }

  async function frameClock() {
    let beats = 0;
    while (!orphaned && !superseded() &&
           (serving || Date.now() - lastMine < 30000)) {
      if (!document.hidden) {
        await new Promise((r) => setTimeout(r, 1000));
        continue;
      }
      // "Load when scrolled to" never comes true in a tab nobody sees.
      if (beats++ % 8 === 0) {
        deepAll('iframe[loading="lazy"], img[loading="lazy"]')
          .forEach((n) => { n.loading = "eager"; });
      }
      document.dispatchEvent(new Event("ajap:frame"));
      const pace = Date.now() - Math.max(lastBusy, lastMine) < 180000
        ? FRAME_MS : FRAME_IDLE_MS;
      const began = Date.now();
      await send("sleep", { ms: pace });
      // No service worker to keep time: fall back to the page's own timer.
      if (Date.now() - began < pace / 2) await new Promise((r) => setTimeout(r, pace));
    }
    awakeOn = false;
    // No longer the job's tab: the page gets its own view of itself back.
    if (!orphaned && !superseded()) document.dispatchEvent(new Event("ajap:asleep"));
  }

  // A hidden page that was switched on late (the first page of a site in
  // this tab) and drew nothing to work with: what it started while hidden
  // may be stuck for good. Loaded once more it is awake from its first
  // script. Once per address, a few per tab, and only a page with nothing
  // on it — a form, an Apply, a sign-in or a message is left alone.
  // Returns "wait" (just told to stay awake: let it try to draw first),
  // "reloading", or "" (nothing to do).
  function redrawIfStuck(job) {
    if (window.top !== window || !document.hidden) return "";
    // Never once this job's submit has been pressed: loading a page again
    // can send again what produced it. And never a page AJAP has already
    // worked in (a held tab armed again for your approval): only one it is
    // meeting for the first time.
    if ((job && job.sent) || everServed) return "";
    if (ROOT.getAttribute("data-ajap-awake") !== "late") return "";
    let done;
    try {
      done = JSON.parse(sessionStorage.getItem(AWAKE_RELOADS) || "[]");
    } catch (e) { return ""; }
    const here = location.href.split("#")[0];
    if (!Array.isArray(done) || done.includes(here) || done.length >= 4) return "";
    const controls = collectControls();
    // More than a stray box or two is a form: it drew, leave it be.
    if (collect().fields.length > 2 || deepAll("input[type=file]").length ||
        atsFrames().length ||
        controls.some((c) => APPLY_LINK_RE.test(c.label) || JS_STOP_RE.test(c.label) ||
                             JS_NEXT_RE.test(c.label) || JS_CONSENT_RE.test(c.label)) ||
        authKind(controls) ||
        hasCaptcha() || botWall() || isClosedPosting(null) || isConfirmation(null))
      return "";
    if (Date.now() - awakeSince < 1500) return "wait";
    try {
      sessionStorage.setItem(AWAKE_RELOADS, JSON.stringify(done.concat(here)));
      if (!(sessionStorage.getItem(AWAKE_RELOADS) || "").includes(here)) return "";
    } catch (e) { return ""; }
    // Always a GET where it can be (a reload would re-send a page that came
    // from a POST); an address with a #fragment can only be reloaded.
    if (location.hash) location.reload();
    else location.replace(location.href);
    return "reloading";
  }

  // Said once per tab, so a tab that never fills can explain itself instead of
  // being indistinguishable from an extension that is not installed at all.
  let explained = false;
  function explain(why, armedUrl, count) {
    if (explained) return;
    explained = true;
    send("report", { diagnostic: {
      why, href: location.href, armed: armedUrl || "", inputs: count,
      top: window.top === window, version: EXT_VERSION } });
  }

  async function tick() {
    if (serving || orphaned || superseded()) return;
    polls++;
    try {
      const job = await send("job");
      const armed = job.ok && job.data && job.data.url;
      // The bridge vouches for this tab: it is where the job's walk went (an
      // Apply that redirected to another site), or a tab the job's tab opened
      // (an Apply that opens the ATS in a new tab). Top frame only.
      const mine = armed && (job.data.follow || sameTarget(job.data.url, location.href) ||
        (window.top === window && !!job.data.origin &&
         sameTarget(job.data.url, job.data.origin)));
      if (armed && polls > 5) {
        const count = deepAll("input, select, textarea").length;
        if (!mine) explain("url-mismatch", job.data.url, count);
        else if (count === 0) explain("no-form-controls", job.data.url, count);
      }
      // The job's tab keeps drawing while hidden — its frames too (a form
      // embedded from the employer's ATS).
      if (armed && (mine || job.data.in_tab)) stayAwake();
      else if (!awakeOn && ROOT.getAttribute("data-ajap-awake")) {
        // Awake from a job that has moved on (remembered for this tab and
        // site): the page gets its own view of itself back.
        document.dispatchEvent(new Event("ajap:asleep"));
      }
      if (mine) {
        // Armed as soon as this tab is recognised as the job's, and before any
        // fill runs — the interlock is worthless if it switches on after the
        // action that would have submitted.
        guardArmed = job.data.never_submit !== false;
        syncGuard();
        const redraw = redrawIfStuck(job.data);
        if (redraw) {
          // "reloading" too: a reload that does not happen must not be the
          // end of this tab's polling.
          setTimeout(tick, redraw === "wait" ? 1600 : 4000);
          return;
        }
        const hasForm = deepAll("input, select, textarea").length > 0;
        // iCIMS shows the posting (and its whole application) in an iframe of
        // its own, for the same job: that frame is the one to drive. The
        // page around it has nothing of the application, so it steps aside.
        if (window.top === window && !collect().fields.length &&
            atsFrames().some((src) => sameTarget(job.data.url, src)) &&
            !collectControls().some((c) => APPLY_LINK_RE.test(c.label))) {
          setTimeout(tick, polls < FAST_POLLS ? POLL_MS : SLOW_POLL_MS);
          return;
        }
        // A posting page has no form at all — just an Apply button — and still
        // has to answer, or the walk could never press its way in; so does a
        // posting that has closed, so the job is skipped rather than parked,
        // and a bare thank-you page, the only proof a submit went through.
        // Only the tab that wins the claim serves: otherwise the controller
        // reads one tab while another is filled.
        // ...and so does a careers page whose form is an ATS iframe (the
        // walk opens the frame's own page), which may have no buttons at all.
        // ...and so does a CAPTCHA or bot-wall page, so the walk can say
        // so instead of waiting on a tab that never answers.
        // ...and so does a page of words alone once it has had time to draw
        // (Workday's "your account is verified" after its email link), or
        // the walk that opened it could never leave it again.
        if (hasForm || collectControls().length || atsFrames().length ||
            isClosedPosting(null) || isConfirmation(null) || hasCaptcha() ||
            botWall() || (polls > 2 && deepText(400).trim().length > 20)) {
          const claim = await send("claim", { token: TAB_TOKEN,
                                              visible: !document.hidden,
                                              url: location.href });
          if (mayFill(claim)) {
            serving = everServed = true;
            if (hasForm && !autofilled.has(location.href)) {
              autofilled.add(location.href);
              startFill();
            }
            serve();
            return;
          }                       // else another tab has it; keep polling
        }
      }
    } catch (e) { /* AJAP not running is the normal case */ }
    setTimeout(tick, polls < FAST_POLLS ? POLL_MS : SLOW_POLL_MS);
  }

  // Runs the command loop, and when this tab loses the job — the next
  // application was armed, or this one was cleared — goes back to polling, so
  // the same tab can be claimed again (a resumed parked job, a retry).
  async function serve() {
    try {
      await commandLoop();
    } catch (e) { /* fall through to polling */ }
    serving = false;
    lastMine = Date.now();          // just now it was: no flap to sleep
    polls = 0;
    if (!orphaned && !superseded()) setTimeout(tick, POLL_MS);
  }

  setTimeout(tick, 800);
})();
