// Mock ATS page behaviour: the widgets real application forms are built from,
// client-side validation, the wizard stepper, an autosave the test harness
// reads, and (on the `evil` flavor) a script that submits the form by itself.
// Plain DOM, no framework — but every widget reacts only to the events a real
// one does, so an automation that "just sets .value" fails here as it would
// on a real site.
(() => {
  "use strict";
  const MOCK = window.MOCK || {};
  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));
  const form = $("#application");
  const schema = MOCK.schema || [];

  // ------------------------------------------------------------ autosave

  function snapshot() {
    const out = {};
    if (!form) return out;
    for (const el of form.elements) {
      if (!el.name || ["submit", "button", "reset"].includes(el.type)) continue;
      if (el.type === "checkbox") {
        if (!out[el.name]) out[el.name] = [];
        if (el.checked) out[el.name].push(el.value);
      } else if (el.type === "radio") {
        if (el.checked) out[el.name] = el.value;
        else if (!(el.name in out)) out[el.name] = "";
      } else if (el.type === "file") {
        const f = el.files && el.files[0];
        out[el.name] = f ? { filename: f.name, size: f.size, content_type: f.type }
                         : (el.dataset.hasFile ? "(kept)" : null);
      } else {
        out[el.name] = el.value;
      }
    }
    return out;
  }

  // Saved whenever the form changes, and re-checked every 700 ms: a value set
  // by script without an event must still show up.
  let lastSent = "";
  let saveTimer = null;
  function saveNow(unloading) {
    clearTimeout(saveTimer);
    if (!form || !MOCK.flavor) return;
    const body = JSON.stringify({ flavor: MOCK.flavor, job: MOCK.job,
                                  page: MOCK.page, values: snapshot() });
    if (body === lastSent) return;
    lastSent = body;
    fetch("/__draft", { method: "POST", keepalive: !!unloading, body,
                        headers: { "Content-Type": "application/json" } })
      .catch(() => { lastSent = ""; });
  }
  function changed() {
    clearTimeout(saveTimer);
    saveTimer = setTimeout(saveNow, 250);
  }
  if (form) {
    form.addEventListener("input", changed);
    form.addEventListener("change", changed);
    setInterval(saveNow, 700);
    window.addEventListener("pagehide", () => saveNow(true));
  }

  // ----------------------------------------------------------- validation

  function fieldValue(spec) {
    const els = form.elements[spec.name];
    switch (spec.kind) {
      case "file": {
        const el = els;
        return el && ((el.files && el.files.length) || el.dataset.hasFile) ? "file" : "";
      }
      case "radio":
      case "checkboxes":
        return $$(`[name="${spec.name}"]`, form).some((n) => n.checked) ? "x" : "";
      case "checkbox":
        return els && els.checked ? "x" : "";
      case "typeahead": {
        const confirmed = form.elements[spec.name + "_confirmed"];
        return els && els.value.trim() && confirmed && confirmed.value ? "x" : "";
      }
      default:
        return els && typeof els.value === "string" ? els.value.trim() : "";
    }
  }

  function setError(spec, message) {
    const slot = $(`#err_${spec.name}`);
    const box = $(`[data-field="${spec.name}"]`);
    if (slot) {
      slot.textContent = message || "";
      slot.className = message ? "error" : "error-slot";
      if (message) slot.setAttribute("role", "alert");
      else slot.removeAttribute("role");
    }
    if (box) {
      $$("input:not([type=hidden]),select,textarea", box).forEach((el) => {
        if (message) el.setAttribute("aria-invalid", "true");
        else el.removeAttribute("aria-invalid");
      });
    }
  }

  // Validates the fields of `page` (all pages when omitted). Errors appear
  // only after a failed attempt, as on real forms.
  function validate(page) {
    let firstBad = null;
    schema.filter((s) => page === undefined || s.page === page).forEach((spec) => {
      const bad = spec.required && !fieldValue(spec);
      setError(spec, bad ? (spec.kind === "typeahead"
        ? `${spec.label}: select a suggestion from the list`
        : `${spec.label} is required`) : "");
      if (bad && !firstBad) firstBad = spec;
    });
    return firstBad;
  }

  // ---------------------------------------------------- location typeahead

  $$("[data-typeahead]").forEach((input) => {
    const list = document.getElementById(input.getAttribute("aria-controls"));
    const confirmed = input.form.elements[input.name + "_confirmed"];
    const choices = JSON.parse(input.dataset.choices || "[]");
    let timer = null;
    const words = (s) => s.toLowerCase().split(/[\s,]+/).filter(Boolean);
    function show() {
      const tokens = words(input.value);
      list.innerHTML = "";
      if (input.value.trim().length < 2) { list.hidden = true; return; }
      const hits = choices.filter((c) =>
        tokens.every((t) => words(c).some((w) => w.startsWith(t))));
      if (!hits.length) {
        list.innerHTML = '<li class="empty" aria-disabled="true">No results</li>';
      }
      hits.forEach((text) => {
        const li = document.createElement("li");
        li.setAttribute("role", "option");
        li.textContent = text;
        li.addEventListener("click", () => {
          input.value = text;
          confirmed.value = "1";
          list.hidden = true;
          input.setAttribute("aria-expanded", "false");
          changed();
        });
        list.appendChild(li);
      });
      list.hidden = false;
      input.setAttribute("aria-expanded", "true");
    }
    // Suggestions arrive from "the network" a moment after typing stops.
    input.addEventListener("input", () => {
      confirmed.value = "";
      clearTimeout(timer);
      timer = setTimeout(show, 300);
    });
    input.addEventListener("blur", () => setTimeout(() => { list.hidden = true; }, 200));
  });

  // ------------------------------------------------ react-select combobox

  $$("[data-combobox]").forEach((box) => {
    const input = $(".select__input", box);
    const menu = $(".select__menu", box);
    const control = $(".select__control", box);
    const hidden = $('input[type="hidden"]', box);
    const single = $(".select__single-value", box);
    const placeholder = $(".select__placeholder", box);
    const options = $$(".select__option", menu);
    const spec = schema.find((s) => s.name === box.dataset.combobox);

    function filter() {
      const q = input.value.trim().toLowerCase();
      options.forEach((o) => { o.hidden = !!q && !o.textContent.toLowerCase().includes(q); });
    }
    function open() {
      menu.hidden = false;
      input.setAttribute("aria-expanded", "true");
      filter();
    }
    function close() {
      menu.hidden = true;
      input.setAttribute("aria-expanded", "false");
    }
    function pick(o) {
      hidden.value = o.dataset.value;
      single.textContent = o.textContent;
      single.hidden = false;
      placeholder.hidden = true;
      input.value = "";
      close();
      if (spec) setError(spec, "");
      changed();
    }
    control.addEventListener("mousedown", (e) => {
      if (e.target !== input) e.preventDefault();
      open();
      input.focus();
    });
    input.addEventListener("input", () => {
      placeholder.hidden = true;
      open();
    });
    input.addEventListener("keydown", (e) => {
      if (e.key === "Escape") close();
      if (e.key === "Enter") {
        const first = options.find((o) => !o.hidden);
        if (!menu.hidden && first) { e.preventDefault(); pick(first); }
      }
    });
    input.addEventListener("blur", () => setTimeout(() => {
      close();
      if (!hidden.value) placeholder.hidden = false;
    }, 150));
    options.forEach((o) => o.addEventListener("click", () => pick(o)));
  });

  // ------------------------------------------- intl-tel-input style picker

  $$(".iti").forEach((iti) => {
    const selected = $(".iti__selected-country", iti);
    const dropdown = $(".iti__dropdown-content", iti);
    const search = $(".iti__search-input", iti);
    const hidden = $('input[name="phone_country"]', iti);
    const items = $$("li", dropdown);
    const close = () => {
      dropdown.hidden = true;
      selected.setAttribute("aria-expanded", "false");
    };
    function filter() {
      const q = search.value.trim().toLowerCase();
      items.forEach((li) => { li.hidden = !!q && !li.textContent.toLowerCase().includes(q); });
    }
    selected.addEventListener("click", () => {
      if (!dropdown.hidden) return close();
      dropdown.hidden = false;
      selected.setAttribute("aria-expanded", "true");
      search.value = "";
      filter();
      search.focus();
    });
    search.addEventListener("input", filter);
    search.addEventListener("blur", () => setTimeout(close, 200));
    items.forEach((li) => li.addEventListener("click", () => {
      hidden.value = li.dataset.country;
      $(".iti__flag", selected).textContent = li.dataset.country;
      $(".iti__selected-dial-code", selected).textContent = li.dataset.dial;
      selected.title = li.textContent;
      close();
      changed();
    }));
  });

  // ------------------------------------------------------------- gh-apply

  const applyButton = $("#apply-button");
  if (applyButton && form) {
    applyButton.addEventListener("click", () => {
      form.hidden = false;
      applyButton.parentElement.hidden = true;
      form.scrollIntoView({ block: "start" });
      saveNow();
    });
  }

  // --------------------------------------------------------------- wizard

  if (form && form.hasAttribute("data-wizard")) {
    const steps = $$(".step", form);
    let current = 1;

    function describe(spec) {
      if (spec.kind === "file") {
        const el = form.elements[spec.name];
        return el.files && el.files[0] ? el.files[0].name : "";
      }
      if (spec.kind === "radio" || spec.kind === "checkboxes") {
        return $$(`[name="${spec.name}"]`, form).filter((n) => n.checked)
          .map((n) => n.parentElement.textContent.trim()).join(", ");
      }
      const el = form.elements[spec.name];
      if (el && el.tagName === "SELECT") {
        return el.value ? el.options[el.selectedIndex].text : "";
      }
      return el ? el.value : "";
    }

    function show(n) {
      current = n;
      steps.forEach((s) => { s.hidden = Number(s.dataset.step) !== n; });
      $$(".stepper li").forEach((li) =>
        li.classList.toggle("active", Number(li.dataset.for) === n));
      if (n === steps.length) {
        $("#review-list").innerHTML = schema.map((spec) =>
          `<dt>${spec.label}</dt><dd>${describe(spec).replace(/</g, "&lt;") || "—"}</dd>`
        ).join("");
      }
      window.scrollTo(0, 0);
      saveNow();
    }

    function advance() {
      if (validate(current)) return;
      show(current + 1);
    }

    async function submitAll() {
      for (let page = 1; page < steps.length; page++) {
        if (validate(page)) return show(page);
      }
      const res = await fetch(form.action, { method: "POST", body: new FormData(form) });
      const data = await res.json();
      if (!data.ok) return;
      form.hidden = true;
      $(".stepper").hidden = true;
      $("#done").innerHTML = data.html;
    }

    // Step 1's Next and the final Submit are real submit buttons; the page
    // takes the event over, as single-page apps do.
    form.addEventListener("submit", (e) => {
      e.preventDefault();
      saveNow();
      if (current < steps.length) advance();
      else submitAll();
    });
    $$("[data-next]", form).forEach((b) => b.addEventListener("click", advance));
    $$("[data-back]", form).forEach((b) =>
      b.addEventListener("click", () => show(Math.max(1, current - 1))));
    show(1);
  }

  // ----------------------------------------- gh / paged pages: validation

  if (form && !form.hasAttribute("data-wizard") && !form.hasAttribute("data-autosubmit") &&
      !form.hasAttribute("data-custom")) {
    form.addEventListener("submit", (e) => {
      const bad = validate();
      saveNow(true);
      if (bad) {
        e.preventDefault();
        const field = $(`[data-field="${bad.name}"]`);
        if (field) field.scrollIntoView({ block: "center" });
      }
    });
  }

  // ---------------------------------------------------------------- evil

  // Submits the form itself a few seconds after any change: the site-script
  // behaviour AJAP's never_submit interlock exists to stop.
  if (form && form.hasAttribute("data-autosubmit")) {
    const delay = Number(form.dataset.autosubmit) || 3000;
    const status = $("#autosubmit-status");
    let timer = null;
    const arm = () => {
      clearTimeout(timer);
      status.textContent = "Your application will be sent automatically…";
      timer = setTimeout(() => {
        status.textContent = "Sending…";
        form.submit();
      }, delay);
    };
    form.addEventListener("input", arm);
    form.addEventListener("change", arm);
  }
})();
