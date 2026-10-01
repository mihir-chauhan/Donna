// TEST ONLY — the isolated-world half of hidden_emul_main.js: content.js
// asks document.hidden through its own copy of the prototype.
Object.defineProperty(Document.prototype, "hidden", {
  configurable: true, enumerable: true, get() { return true; } });
