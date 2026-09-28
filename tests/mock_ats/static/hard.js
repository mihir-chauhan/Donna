// The hard flavor's widgets (tests/mock_ats/workday.py): nothing here can be
// set by writing to the DOM the way a form filler does. Each widget reacts
// only to pointer input on pixels, and writes its value to a hidden input.
(() => {
  "use strict";
  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));
  const form = $("#application");
  if (!form || form.dataset.custom !== "hard") return;
  const set = (name, value) => {
    const el = form.elements[name];
    el.value = value;
    el.dispatchEvent(new Event("change", { bubbles: true }));
  };

  // A map of offices, drawn. The city names exist only as pixels.
  const map = $("[data-hd-map]");
  const OFFICES = [["Seattle", 10], ["San Francisco", 170], ["Austin", 330], ["New York", 490]];
  let office = "";
  function drawMap() {
    const g = map.getContext("2d");
    g.clearRect(0, 0, map.width, map.height);
    g.fillStyle = "#eef3f8"; g.fillRect(0, 0, map.width, map.height);
    OFFICES.forEach(([name, x]) => {
      const on = name === office;
      g.fillStyle = on ? "#1f6feb" : "#ffffff";
      g.strokeStyle = "#7d8796"; g.lineWidth = 1.5;
      g.fillRect(x, 50, 140, 100); g.strokeRect(x, 50, 140, 100);
      g.fillStyle = on ? "#ffffff" : "#1d2330";
      g.font = "600 16px -apple-system, system-ui, sans-serif";
      g.textAlign = "center"; g.fillText(name, x + 70, 106);
    });
    g.fillStyle = "#5b6475"; g.font = "12px system-ui"; g.textAlign = "left";
    g.fillText("Office locations", 10, 24);
  }
  map.addEventListener("click", (e) => {
    const r = map.getBoundingClientRect();
    const x = (e.clientX - r.left) * map.width / r.width, y = (e.clientY - r.top) * map.height / r.height;
    const hit = OFFICES.find(([, ox]) => x >= ox && x <= ox + 140 && y >= 50 && y <= 150);
    if (!hit) return;
    office = hit[0]; set("office", office); drawMap();
  });
  drawMap();

  // Icon-only buttons.
  $$(".hd-icon").forEach((b) => b.addEventListener("click", () => {
    $$(".hd-icon").forEach((o) => o.classList.toggle("on", o === b));
    set("contact", b.dataset.contact);
  }));

  // A slider that moves only when its handle is dragged.
  const slider = $("[data-hd-slider]");
  const thumb = $(".hd-thumb", slider), fill = $(".hd-fill", slider);
  const readout = $("[data-hd-readout]");
  const min = +slider.dataset.min, max = +slider.dataset.max, step = +slider.dataset.step;
  let dragging = false;
  function place(v) {
    const pct = (v - min) / (max - min) * 100;
    thumb.style.left = pct + "%"; fill.style.width = pct + "%";
    readout.textContent = v;
  }
  thumb.addEventListener("pointerdown", (e) => {
    dragging = true; e.preventDefault();
    try { thumb.setPointerCapture(e.pointerId); } catch (err) { /* synthetic */ }
  });
  window.addEventListener("pointermove", (e) => {
    if (!dragging) return;
    const r = slider.getBoundingClientRect();
    const frac = Math.min(1, Math.max(0, (e.clientX - r.left) / r.width));
    const v = Math.round((min + frac * (max - min)) / step) * step;
    place(v); set("hours", String(v));
  });
  window.addEventListener("pointerup", () => { dragging = false; });
  place(0);

  // Labels that are pictures of text.
  $$("canvas[data-hd-text]").forEach((c) => {
    const g = c.getContext("2d");
    g.font = "600 15px -apple-system, system-ui, sans-serif";
    g.fillStyle = "#1d2330"; g.textBaseline = "middle";
    const text = c.dataset.hdText;
    c.removeAttribute("data-hd-text");
    g.fillText(text, 2, c.height / 2);
  });

  // A signature pad: a stroke of some length counts as signed.
  const sig = $("[data-hd-sig]");
  const sg = sig.getContext("2d");
  let drawing = false, last = null, ink = 0;
  const at = (e) => {
    const r = sig.getBoundingClientRect();
    return [(e.clientX - r.left) * sig.width / r.width, (e.clientY - r.top) * sig.height / r.height];
  };
  sig.addEventListener("pointerdown", (e) => { drawing = true; last = at(e); e.preventDefault(); });
  window.addEventListener("pointermove", (e) => {
    if (!drawing) return;
    const p = at(e);
    sg.strokeStyle = "#1d2330"; sg.lineWidth = 2; sg.lineCap = "round";
    sg.beginPath(); sg.moveTo(last[0], last[1]); sg.lineTo(p[0], p[1]); sg.stroke();
    ink += Math.hypot(p[0] - last[0], p[1] - last[1]); last = p;
    if (ink > 60 && !form.elements.signed.value) set("signed", "1");
  });
  window.addEventListener("pointerup", () => { drawing = false; });

  // A toggle that is only a <div>.
  const toggle = $("[data-hd-toggle]");
  toggle.addEventListener("click", () => {
    toggle.classList.toggle("on");
    set("certify", toggle.classList.contains("on") ? "yes" : "");
  });
})();
