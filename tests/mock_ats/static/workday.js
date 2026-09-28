// Workday-style widgets for the mock ATS (see tests/mock_ats/workday.py).
// Loaded before mock.js (defer), which supplies the autosave; everything the
// employer receives is written to hidden inputs and announced with a bubbling
// "change" so the autosave sees it at once.
(() => {
  "use strict";
  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));
  const form = $("#application");
  if (!form || form.dataset.custom !== "workday") return;
  const MOCK = window.MOCK || {};
  const schema = MOCK.schema || [];
  const templates = JSON.parse(form.dataset.wdTemplates || "{}");

  const announce = (el) => el.dispatchEvent(new Event("change", { bubbles: true }));
  const hiddenFor = (box, name) => $(`input[type=hidden][name="${name}"]`, box);

  // ------------------------------------------------------ start dialog

  const posting = $("#wd-posting"), modal = $("#wd-start"), apply = $("#wd-apply");
  $("#wd-apply-btn").addEventListener("click", () => { modal.hidden = false; });
  $("#wd-autofill").addEventListener("click", () => { $("#wd-autofill-msg").hidden = false; });
  $("#wd-manual").addEventListener("click", () => {
    modal.hidden = true;
    posting.hidden = true;
    apply.hidden = false;
    show(1);
  });

  // ---------------------------------------------------------- popups

  let openPopup = null;          // {el, close}
  function closePopup() {
    if (openPopup) { const p = openPopup; openPopup = null; p.close(); }
  }
  document.addEventListener("mousedown", (e) => {
    if (!openPopup) return;
    if (openPopup.el.contains(e.target) || (openPopup.owner && openPopup.owner.contains(e.target))) return;
    closePopup();
  }, true);

  function placePopup(pop, anchor) {
    const r = anchor.getBoundingClientRect();
    pop.style.left = (r.left + window.scrollX) + "px";
    pop.style.top = (r.bottom + window.scrollY + 2) + "px";
    pop.style.width = Math.max(r.width, 260) + "px";
  }

  // ------------------------------------------------------ Select One

  function initSelect(btn) {
    const name = btn.dataset.wdSelect;
    const box = btn.closest(".wd-field");
    const hidden = hiddenFor(box, name);
    const text = $(".wd-select-text", btn);
    const options = JSON.parse(btn.dataset.options || "[]");
    let active = -1;

    function setValue(v) {
      hidden.value = v;
      text.textContent = v || "Select One";
      btn.classList.toggle("wd-has-value", !!v);
      clearError(name);
      announce(hidden);
    }
    function open() {
      closePopup();
      const pop = document.createElement("ul");
      pop.className = "wd-popup";
      pop.setAttribute("role", "listbox");
      pop.setAttribute("data-automation-id", "selectWidget-popup");
      pop.id = btn.id + "_listbox";
      const all = ["Select One", ...options];
      all.forEach((opt, i) => {
        const li = document.createElement("li");
        li.setAttribute("role", "option");
        li.setAttribute("data-automation-id", "promptOption");
        li.textContent = opt;
        li.id = `${btn.id}_opt${i}`;
        if ((i === 0 && !hidden.value) || opt === hidden.value) {
          li.setAttribute("aria-selected", "true");
          active = i;
        }
        li.addEventListener("mousedown", (e) => e.preventDefault());
        li.addEventListener("click", () => {
          setValue(i === 0 ? "" : opt);
          closePopup();
          btn.focus();
        });
        pop.appendChild(li);
      });
      document.body.appendChild(pop);
      placePopup(pop, btn);
      btn.setAttribute("aria-expanded", "true");
      btn.setAttribute("aria-controls", pop.id);
      highlight(pop, active);
      openPopup = { el: pop, owner: btn, close() {
        pop.remove();
        btn.setAttribute("aria-expanded", "false");
        btn.removeAttribute("aria-activedescendant");
      } };
    }
    function highlight(pop, i) {
      const items = $$("li", pop);
      items.forEach((li, k) => li.classList.toggle("wd-active", k === i));
      if (items[i]) {
        items[i].scrollIntoView({ block: "nearest" });
        btn.setAttribute("aria-activedescendant", items[i].id);
      }
    }
    btn.addEventListener("click", () => {
      if (openPopup && openPopup.owner === btn) closePopup(); else open();
    });
    // Keyboard, as Workday: arrows move, Enter picks, letters jump.
    btn.addEventListener("keydown", (e) => {
      const isOpen = openPopup && openPopup.owner === btn;
      if (!isOpen && (e.key === "ArrowDown" || e.key === "Enter" || e.key === " ")) {
        e.preventDefault(); open(); return;
      }
      if (!isOpen) return;
      const pop = openPopup.el;
      const count = options.length + 1;
      if (e.key === "ArrowDown") { e.preventDefault(); active = Math.min(count - 1, active + 1); highlight(pop, active); }
      else if (e.key === "ArrowUp") { e.preventDefault(); active = Math.max(0, active - 1); highlight(pop, active); }
      else if (e.key === "Enter") {
        e.preventDefault();
        setValue(active <= 0 ? "" : options[active - 1]);
        closePopup();
      } else if (e.key === "Escape" || e.key === "Tab") closePopup();
      else if (e.key.length === 1) {
        const k = e.key.toLowerCase();
        const start = active;
        for (let step = 1; step <= options.length; step++) {
          const idx = ((Math.max(start, 0) - 1 + step) % options.length);
          if (options[idx].toLowerCase().startsWith(k)) { active = idx + 1; break; }
        }
        highlight(pop, active);
      }
    });
  }

  // ---------------------------------------------------------- prompts

  function initPrompt(wrap) {
    const name = wrap.dataset.wdPrompt;
    const box = wrap.closest(".wd-field") || wrap.parentElement;
    const hidden = hiddenFor(box, name);
    const search = $(".wd-search", wrap);
    const pills = $(".wd-pills", wrap);
    const data = JSON.parse(wrap.dataset.prompt || "{}");
    let path = null;          // the tree category being browsed

    function setValue(v) {
      hidden.value = v;
      pills.innerHTML = "";
      if (v) {
        const pill = document.createElement("div");
        pill.className = "wd-pill";
        pill.setAttribute("data-automation-id", "selectedItem");
        const span = document.createElement("span");
        span.textContent = v;
        const x = document.createElement("button");
        x.type = "button";
        x.className = "wd-pill-x";
        x.setAttribute("aria-label", "Delete " + v);
        x.textContent = "×";
        x.addEventListener("click", () => setValue(""));
        pill.append(span, x);
        pills.appendChild(pill);
      }
      search.value = "";
      clearError(name);
      announce(hidden);
    }
    $$(".wd-pill-x", pills).forEach((x) => x.addEventListener("click", () => setValue("")));

    function render(pop, items, note) {
      pop.innerHTML = "";
      if (path) {
        const back = document.createElement("div");
        back.className = "wd-back";
        back.setAttribute("role", "button");
        back.setAttribute("data-automation-id", "promptBackButton");
        back.textContent = "‹ " + path;
        back.addEventListener("mousedown", (e) => e.preventDefault());
        back.addEventListener("click", () => { path = null; render(pop, rootItems()); });
        pop.appendChild(back);
      }
      if (note) {
        const p = document.createElement("div");
        p.className = "wd-empty";
        p.textContent = note;
        pop.appendChild(p);
      }
      items.forEach(({ text, children }) => {
        const row = document.createElement("div");
        row.setAttribute("role", "option");
        row.className = "wd-opt";
        row.setAttribute("data-automation-id", "promptOption");
        row.setAttribute("data-automation-label", text);
        if (children) {
          row.innerHTML = `<span></span><span class="wd-chev" aria-hidden="true">›</span>`;
          row.firstChild.textContent = text;
        } else {
          row.innerHTML = `<input type="radio" tabindex="-1" aria-hidden="true"><span></span>`;
          row.lastChild.textContent = text;
          if (hidden.value === text) row.firstChild.checked = true;
        }
        row.addEventListener("mousedown", (e) => e.preventDefault());
        row.addEventListener("click", () => {
          if (children) { path = text; render(pop, children.map((c) => ({ text: c }))); return; }
          setValue(text);
          closePopup();
        });
        pop.appendChild(row);
      });
    }
    function rootItems() {
      if (data.tree) {
        return Object.entries(data.tree).map(([k, kids]) =>
          ({ text: k, children: kids.length ? kids : null }));
      }
      return (data.choices || []).map((c) => ({ text: c }));
    }
    function allLeaves() {
      if (!data.tree) return data.choices || [];
      const out = [];
      Object.entries(data.tree).forEach(([k, kids]) => {
        if (kids.length) out.push(...kids); else out.push(k);
      });
      return out;
    }
    function open(query) {
      if (!(openPopup && openPopup.owner === wrap)) {
        closePopup();
        const pop = document.createElement("div");
        pop.className = "wd-popup wd-prompt-pop";
        pop.setAttribute("role", "listbox");
        pop.setAttribute("data-automation-id", "activeListContainer");
        document.body.appendChild(pop);
        placePopup(pop, wrap);
        search.setAttribute("aria-expanded", "true");
        openPopup = { el: pop, owner: wrap, close() {
          pop.remove(); search.setAttribute("aria-expanded", "false"); path = null;
        } };
      }
      const pop = openPopup.el;
      if (query) {
        // A search runs on Enter and lists every matching leaf.
        const words = query.toLowerCase().split(/\s+/).filter(Boolean);
        const hits = allLeaves().filter((t) => words.every((w) => t.toLowerCase().includes(w)));
        path = null;
        render(pop, hits.map((t) => ({ text: t })), hits.length ? "" : "No Items.");
      } else if (data.search_only) {
        render(pop, [], "Type to search and press Enter.");
      } else {
        render(pop, rootItems());
      }
    }
    search.addEventListener("click", () => open(search.value.trim()));
    search.addEventListener("focus", () => open(search.value.trim()));
    search.addEventListener("keydown", (e) => {
      if (e.key === "Enter") { e.preventDefault(); open(search.value.trim()); }
      else if (e.key === "Escape") closePopup();
      else if (e.key === "Tab") closePopup();
    });
    $(".wd-prompt-icon", wrap).addEventListener("click", () => { search.focus(); open(""); });
    // Text typed and never searched is thrown away on blur, as on Workday.
    search.addEventListener("blur", () => setTimeout(() => {
      if (!(openPopup && openPopup.owner === wrap)) search.value = "";
    }, 200));
  }

  // ---------------------------------------------------- segmented dates

  function initDate(wrap) {
    const name = wrap.dataset.wdDate;
    const box = wrap.closest(".wd-field") || wrap.parentElement;
    const hidden = hiddenFor(box, name);
    const segs = $$(".wd-seg", wrap);
    const limits = { MM: [1, 12], DD: [1, 31], YYYY: [1900, 2100] };

    function sync() {
      const parts = segs.map((s) => s.value);
      const done = segs.every((s) => s.value.length === Number(s.maxLength));
      const valid = done && segs.every((s) => {
        const [lo, hi] = limits[s.dataset.part];
        const n = Number(s.value);
        return n >= lo && n <= hi;
      });
      const value = valid ? parts.join("/") : "";
      if (hidden.value !== value) {
        hidden.value = value;
        if (value) clearError(name);
        announce(hidden);
      }
    }
    wrap.addEventListener("mousedown", (e) => {
      if (e.target === wrap || e.target.classList.contains("wd-slash") ||
          e.target.classList.contains("wd-cal")) {
        e.preventDefault();
        const empty = segs.find((s) => !s.value) || segs[0];
        empty.focus();
      }
    });
    segs.forEach((seg, i) => {
      seg.addEventListener("input", () => {
        seg.value = seg.value.replace(/\D/g, "").slice(0, seg.maxLength);
        if (seg.value.length === Number(seg.maxLength) && segs[i + 1]) {
          segs[i + 1].focus();
          segs[i + 1].select();
        }
        sync();
      });
      seg.addEventListener("keydown", (e) => {
        if (e.key === "/" && seg.value && segs[i + 1]) { e.preventDefault(); segs[i + 1].focus(); }
        else if (e.key === "Backspace" && !seg.value && segs[i - 1]) { segs[i - 1].focus(); }
        else if (e.key === "ArrowUp" || e.key === "ArrowDown") {
          e.preventDefault();
          const [lo, hi] = limits[seg.dataset.part];
          let n = Number(seg.value) || (seg.dataset.part === "YYYY" ? new Date().getFullYear() : lo - 1);
          n += e.key === "ArrowUp" ? 1 : -1;
          n = Math.min(hi, Math.max(lo, n));
          seg.value = String(n).padStart(Number(seg.maxLength), "0");
          sync();
        }
      });
      seg.addEventListener("blur", () => {
        if (seg.value.length === 1 && seg.maxLength === 2) seg.value = "0" + seg.value;
        sync();
      });
    });
  }

  // ------------------------------------------------------ file upload

  function initFile(btn) {
    const name = btn.dataset.wdFile;
    const input = $(`input[type=file][name="${name}"]`, form);
    const shown = $(".wd-file-name", btn.closest(".wd-drop"));
    btn.addEventListener("click", () => input.click());
    input.addEventListener("change", () => {
      const f = input.files && input.files[0];
      shown.textContent = f ? `${f.name} (${Math.ceil(f.size / 1024)} KB) — Successfully Uploaded!` : "";
      if (f) clearError(name);
    });
  }

  // ------------------------------------------------ Add: work / education

  const counters = { work: 0, edu: 0 };
  function initRepeat(section) {
    const kind = section.dataset.wdRepeat;
    const list = $(".wd-entries", section);
    const add = $("[data-wd-add]", section);
    add.addEventListener("click", () => {
      const n = ++counters[kind];
      const entry = document.createElement("div");
      entry.className = "wd-entry";
      entry.dataset.entry = `${kind}_${n}`;
      entry.setAttribute("data-automation-id", kind === "work" ? `workExperience-${n}` : `education-${n}`);
      entry.innerHTML = kind === "work" ? workHtml(n) : eduHtml(n);
      list.appendChild(entry);
      $$("[data-wd-select]", entry).forEach(initSelect);
      $$("[data-wd-prompt]", entry).forEach(initPrompt);
      $$("[data-wd-date]", entry).forEach(initDate);
      const current = $(`input[name="work_${n}_current"]`, entry);
      if (current) current.addEventListener("change", () => {
        $(`[data-field="work_${n}_to"]`, entry).hidden = current.checked;
      });
      $(".wd-delete", entry).addEventListener("click", () => { entry.remove(); announce(form); });
      add.textContent = "Add Another";
      const first = $("input:not([type=hidden]), button.wd-select", entry);
      if (first) first.focus();
      announce(form);
    });
  }

  const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  function textField(name, label, req, aid, textarea) {
    const star = req ? '<abbr class="wd-req" title="required">*</abbr>' : "";
    const control = textarea
      ? `<textarea class="wd-input" id="f_${name}" name="${name}" rows="3" data-automation-id="${aid}"${req ? ' aria-required="true"' : ""}></textarea>`
      : `<input class="wd-input" type="text" id="f_${name}" name="${name}" data-automation-id="${aid}"${req ? ' aria-required="true"' : ""}>`;
    return `<div class="wd-field" data-field="${name}" data-req="${req ? 1 : 0}"><label class="wd-label" for="f_${name}">${esc(label)}${star}</label>${control}<div class="wd-error" id="err_${name}" role="alert" hidden></div></div>`;
  }
  function dateField(name, label, req, parts) {
    const star = req ? '<abbr class="wd-req" title="required">*</abbr>' : "";
    const names = { MM: "Month", DD: "Day", YYYY: "Year" };
    const segs = parts.map((p, i) => `<input class="wd-seg wd-seg-${p === "YYYY" ? 4 : 2}" type="text" inputmode="numeric" role="spinbutton" aria-label="${names[p]}" placeholder="${p}" maxlength="${p === "YYYY" ? 4 : 2}" data-part="${p}"${i === 0 ? ` id="f_${name}"` : ""} data-automation-id="dateSection${names[p]}-input">`).join('<span class="wd-slash">/</span>');
    return `<div class="wd-field" data-field="${name}" data-req="${req ? 1 : 0}" data-kind="wd_date"><label class="wd-label" for="f_${name}">${esc(label)}${star}</label><div class="wd-date" data-wd-date="${name}" data-automation-id="dateInputWrapper">${segs}<span class="wd-cal" aria-hidden="true">\u{1F4C5}</span></div><input type="hidden" name="${name}" value=""><div class="wd-error" id="err_${name}" role="alert" hidden></div></div>`;
  }
  function selectField(name, label, req, options, aid) {
    const star = req ? '<abbr class="wd-req" title="required">*</abbr>' : "";
    return `<div class="wd-field" data-field="${name}" data-req="${req ? 1 : 0}" data-kind="wd_select"><label class="wd-label" id="f_${name}_lbl" for="f_${name}">${esc(label)}${star}</label><button type="button" class="wd-select" id="f_${name}" aria-haspopup="listbox" aria-expanded="false" aria-labelledby="f_${name}_lbl f_${name}" data-automation-id="${aid}" data-wd-select="${name}" data-options='${esc(JSON.stringify(options))}'><span class="wd-select-text">Select One</span><span class="wd-caret" aria-hidden="true">▾</span></button><input type="hidden" name="${name}" value=""><div class="wd-error" id="err_${name}" role="alert" hidden></div></div>`;
  }
  function promptField(name, label, req, choices, aid) {
    const star = req ? '<abbr class="wd-req" title="required">*</abbr>' : "";
    const data = esc(JSON.stringify({ choices, search_only: true }));
    return `<div class="wd-field" data-field="${name}" data-req="${req ? 1 : 0}" data-kind="wd_prompt"><label class="wd-label" for="f_${name}">${esc(label)}${star}</label><div class="wd-prompt" data-automation-id="multiSelectContainer" data-wd-prompt="${name}" data-prompt='${data}'><div class="wd-pills"></div><input class="wd-input wd-search" id="f_${name}" type="text" placeholder="Search" autocomplete="off" role="combobox" aria-expanded="false" data-automation-id="${aid}"><span class="wd-prompt-icon" aria-hidden="true">☰</span></div><input type="hidden" name="${name}" value=""><div class="wd-error" id="err_${name}" role="alert" hidden></div></div>`;
  }
  function workHtml(n) {
    return `<h4 class="wd-entry-title">Work Experience ${n}<button type="button" class="wd-btn wd-delete" aria-label="Delete Work Experience ${n}">Delete</button></h4>` +
      textField(`work_${n}_title`, "Job Title", true, "jobTitle") +
      textField(`work_${n}_company`, "Company", true, "company") +
      textField(`work_${n}_location`, "Location", false, "location") +
      `<div class="wd-field" data-field="work_${n}_current"><label class="wd-check"><input type="checkbox" name="work_${n}_current" value="yes" data-automation-id="currentlyWorkHere"> I currently work here</label></div>` +
      dateField(`work_${n}_from`, "From", true, ["MM", "YYYY"]) +
      dateField(`work_${n}_to`, "To", true, ["MM", "YYYY"]) +
      textField(`work_${n}_desc`, "Role Description", false, "description", true);
  }
  function eduHtml(n) {
    return `<h4 class="wd-entry-title">Education ${n}<button type="button" class="wd-btn wd-delete" aria-label="Delete Education ${n}">Delete</button></h4>` +
      promptField(`edu_${n}_school`, "School or University", true, templates.schools || [], "school") +
      selectField(`edu_${n}_degree`, "Degree", true, templates.degrees || [], "degree") +
      promptField(`edu_${n}_field`, "Field of Study", true, templates.fields || [], "fieldOfStudy") +
      textField(`edu_${n}_gpa`, "Overall Result (GPA)", false, "gradeAverage") +
      dateField(`edu_${n}_from`, "From", false, ["YYYY"]) +
      dateField(`edu_${n}_to`, "To (Actual or Expected)", true, ["YYYY"]);
  }

  // --------------------------------------------------------- validation

  function clearError(name) {
    const slot = document.getElementById("err_" + name);
    if (slot) { slot.hidden = true; slot.textContent = ""; }
    const box = $(`[data-field="${name}"]`);
    if (box) box.classList.remove("wd-invalid");
  }
  function setError(name, message) {
    const slot = document.getElementById("err_" + name);
    if (slot) { slot.hidden = false; slot.textContent = message; }
    const box = $(`[data-field="${name}"]`);
    if (box) box.classList.add("wd-invalid");
  }
  function filled(name, kind) {
    if (kind === "file") {
      const el = form.elements[name];
      return el && el.files && el.files.length > 0;
    }
    if (kind === "radio" || kind === "checkbox" || kind === "checkboxes") {
      return $$(`[name="${name}"]`, form).some((n) => n.checked);
    }
    const el = form.elements[name];
    return !!(el && String(el.value || "").trim());
  }
  function validate(step) {
    const section = $(`.wd-step[data-step="${step}"]`, form);
    const errors = [];
    schema.filter((s) => s.page === step && s.required).forEach((s) => {
      if (filled(s.name, s.kind)) clearError(s.name);
      else { setError(s.name, "The field " + s.label + " is required and must have a value."); errors.push(s.label); }
    });
    $$('[data-req="1"]', section).forEach((box) => {
      if (box.hidden || box.closest("[hidden]")) return;
      const name = box.dataset.field;
      const label = ($(".wd-label", box) || box).textContent.replace("*", "").trim();
      if (filled(name, box.dataset.kind)) clearError(name);
      else { setError(name, "The field " + label + " is required and must have a value."); errors.push(label); }
    });
    const banner = $("#wd-errors");
    if (errors.length) {
      banner.hidden = false;
      banner.innerHTML = `<b>Errors Found</b> <span>${errors.length}</span><ul>${errors.map((e) => `<li>${esc(e)}</li>`).join("")}</ul>`;
      window.scrollTo(0, 0);
    } else {
      banner.hidden = true;
      banner.innerHTML = "";
    }
    return errors.length === 0;
  }

  // ---------------------------------------------------------- steps

  let current = 1;
  const steps = $$(".wd-step", form);
  function show(n) {
    current = n;
    closePopup();
    steps.forEach((s) => { s.hidden = Number(s.dataset.step) !== n; });
    $$(".wd-progress li").forEach((li) => {
      const k = Number(li.dataset.for);
      li.classList.toggle("active", k === n);
      li.classList.toggle("done", k < n);
    });
    if (n === steps.length) renderReview();
    window.scrollTo(0, 0);
  }
  function describe(el) {
    if (el.type === "file") return el.files && el.files[0] ? el.files[0].name : "";
    return el.value;
  }
  function renderReview() {
    const rows = [];
    const seen = new Set();
    for (const el of form.elements) {
      if (!el.name || seen.has(el.name) || ["button", "submit"].includes(el.type)) continue;
      seen.add(el.name);
      let value;
      if (el.type === "radio" || el.type === "checkbox") {
        value = $$(`[name="${el.name}"]`, form).filter((n) => n.checked).map((n) => n.value).join(", ");
      } else value = describe(el);
      const box = $(`[data-field="${el.name}"]`);
      const label = box ? (($(".wd-label", box) || $("legend", box) || box).textContent || el.name).replace("*", "").trim() : el.name;
      rows.push(`<dt>${esc(label)}</dt><dd>${esc(value || "—")}</dd>`);
    }
    $("#wd-review").innerHTML = `<h3 class="wd-sub">Review your application</h3><dl class="review">${rows.join("")}</dl>`;
  }
  $$("[data-wd-next]", form).forEach((b) => b.addEventListener("click", () => {
    if (validate(current)) show(current + 1);
  }));
  $$("[data-wd-back]", form).forEach((b) => b.addEventListener("click", () => {
    $("#wd-errors").hidden = true;
    show(Math.max(1, current - 1));
  }));
  $$("[data-wd-submit]", form).forEach((b) => b.addEventListener("click", async () => {
    for (let s = 1; s < steps.length; s++) if (!validate(s)) return show(s);
    const res = await fetch(form.action, { method: "POST", body: new FormData(form) });
    const data = await res.json();
    if (!data.ok) return;
    apply.querySelector(".wd-progress").hidden = true;
    form.hidden = true;
    $("#done").innerHTML = data.html;
  }));
  form.addEventListener("submit", (e) => e.preventDefault());
  // Enter in a text box must not submit anything.
  form.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && e.target.tagName === "INPUT" && !e.target.classList.contains("wd-search")) e.preventDefault();
  });

  $$("[data-wd-select]", form).forEach(initSelect);
  $$("[data-wd-prompt]", form).forEach(initPrompt);
  $$("[data-wd-date]", form).forEach(initDate);
  $$("[data-wd-file]", form).forEach(initFile);
  $$("[data-wd-repeat]", form).forEach(initRepeat);
})();
