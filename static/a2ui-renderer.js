// Minimal A2UI v1.0 renderer (basic catalog subset) for the Virtual RM application form.
// Supports: Text, Column, Row, Card, Divider, TextField, DateTimeInput, ChoicePicker, CheckBox, Button,
// @path bindings, @checks with required/regex/email/numeric/length/and/or/not, and action events.
// Spec: https://github.com/a2ui-project/a2ui (specification/v1_0, catalogs/basic/v1)

export class A2UIRenderer {
  constructor(container, { onAction }) {
    this.container = container;
    this.onAction = onAction;          // async (actionMessage) => agent-to-renderer messages
    this.surfaces = new Map();         // surfaceId -> { components: Map, data: {} }
    this.touched = new Set();          // component ids whose checks should show errors
  }

  // ---- agent -> renderer -------------------------------------------------------------------
  process(messages) {
    for (const msg of messages) {
      if (msg.version !== "1.0") { console.warn("Unsupported A2UI version", msg); continue; }
      if (msg.createSurface) {
        const m = msg.createSurface;
        this.surfaces.set(m.surfaceId, { components: new Map(), data: structuredClone(m.dataModel || {}) });
        this.touched.clear();
        for (const c of m.components || []) this.surfaces.get(m.surfaceId).components.set(c.id, c);
      } else if (msg.updateComponents) {
        const s = this.surfaces.get(msg.updateComponents.surfaceId);
        for (const c of msg.updateComponents.components) s?.components.set(c.id, c);
      } else if (msg.updateDataModel) {
        const m = msg.updateDataModel;
        const s = this.surfaces.get(m.surfaceId);
        if (s) s.data = setPointer(s.data, m.path || "/", m.value);
      } else if (msg.deleteSurface) {
        this.surfaces.delete(msg.deleteSurface.surfaceId);
      }
    }
    this.render();
  }

  // ---- rendering ---------------------------------------------------------------------------
  render() {
    this.container.replaceChildren();
    for (const [surfaceId, s] of this.surfaces) {
      if (!s.components.has("root")) continue;
      const el = document.createElement("section");
      el.className = "a2ui-surface";
      el.append(this.node(surfaceId, s, "root"));
      this.container.append(el);
    }
  }

  node(surfaceId, s, id) {
    const c = s.components.get(id);
    if (!c) return document.createComment(`missing ${id}`);
    const val = (v) => resolve(v, s.data);
    const children = (list) => (Array.isArray(list) ? list : []).map((cid) => this.node(surfaceId, s, cid));
    const bind = (binding, value) => {           // write user input into the data model
      if (binding && binding["@path"]) s.data = setPointer(s.data, binding["@path"], value);
    };
    const wrapField = (input, labelText) => {
      const wrap = el("label", "a2ui-field");
      if (labelText) wrap.append(el("span", "a2ui-label", val(labelText)));
      wrap.append(input);
      const err = el("span", "a2ui-check");
      err.dataset.for = id;
      wrap.append(err);
      const touch = () => { this.touched.add(id); this.showChecks(s); };
      input.addEventListener("blur", touch);
      input.addEventListener("change", touch);
      return wrap;
    };

    switch (c.component) {
      case "Text": {
        const t = String(val(c.text) ?? "");
        const p = el(t.startsWith("#") ? "h2" : "p", c.variant === "caption" ? "a2ui-caption" : "a2ui-text");
        p.textContent = t.replace(/^#+\s*/, "");
        p.dataset.id = c.id;
        if (!t) p.hidden = true;
        return p;
      }
      case "Column":
      case "Row": {
        const box = el("div", c.component === "Row" ? "a2ui-row" : "a2ui-column");
        box.append(...children(c.children));
        return box;
      }
      case "Card": {
        const card = el("div", "a2ui-card");
        card.append(this.node(surfaceId, s, c.child));
        return card;
      }
      case "Divider":
        return el("hr", "a2ui-divider");
      case "TextField": {
        const input = c.variant === "longText" ? el("textarea") : el("input");
        if (c.variant === "number") { input.type = "text"; input.inputMode = "decimal"; }
        if (c.variant === "obscured") input.type = "password";
        if (c.placeholder) input.placeholder = val(c.placeholder);
        input.value = val(c.value) ?? "";
        input.addEventListener("input", () => { bind(c.value, input.value); this.showChecks(s); });
        return wrapField(input, c.label);
      }
      case "DateTimeInput": {
        const input = el("input");
        input.type = c.enableTime && c.enableDate ? "datetime-local" : c.enableTime ? "time" : "date";
        input.value = val(c.value) ?? "";
        input.addEventListener("input", () => { bind(c.value, input.value); this.showChecks(s); });
        return wrapField(input, c.label);
      }
      case "CheckBox": {
        const wrap = el("label", "a2ui-checkbox");
        const input = el("input");
        input.type = "checkbox";
        input.checked = !!val(c.value);
        input.addEventListener("change", () => {
          bind(c.value, input.checked); this.touched.add(id); this.showChecks(s);
        });
        const err = el("span", "a2ui-check");
        err.dataset.for = id;
        wrap.append(input, el("span", "a2ui-text", val(c.label)), err);
        return wrap;
      }
      case "ChoicePicker": {
        const group = el("div", "a2ui-choices");
        group.setAttribute("role", c.variant === "multipleSelection" ? "group" : "radiogroup");
        const selected = () => new Set(val(c.value) || []);
        for (const opt of c.options || []) {
          const b = el("button", "a2ui-chip", val(opt.label));
          b.type = "button";
          b.setAttribute("aria-pressed", selected().has(opt.value));
          b.addEventListener("click", () => {
            let next;
            if (c.variant === "multipleSelection") {
              next = selected();
              next.has(opt.value) ? next.delete(opt.value) : next.add(opt.value);
              next = [...next];
            } else next = [opt.value];
            bind(c.value, next);
            for (const other of group.children) other.setAttribute("aria-pressed", next.includes(other.dataset.value));
            this.touched.add(id); this.showChecks(s);
          });
          b.dataset.value = opt.value;
          group.append(b);
        }
        return wrapField(group, c.label);
      }
      case "Button": {
        const b = el("button", `a2ui-button ${c.variant === "primary" ? "primary" : ""}`);
        b.type = "button";
        b.append(this.node(surfaceId, s, c.child));
        b.addEventListener("click", () => this.fire(surfaceId, s, c, b));
        return b;
      }
      default:
        console.warn("Component not in this renderer:", c.component);
        return document.createComment(`unsupported ${c.component}`);
    }
  }

  // ---- checks ------------------------------------------------------------------------------
  failures(s) {
    const out = new Map();
    for (const c of s.components.values()) {
      const failed = (c["@checks"] || []).find((rule) => !truthy(resolve(rule.condition, s.data)));
      if (failed) out.set(c.id, failed.message || "Invalid value");
    }
    return out;
  }

  showChecks(s) {
    const failed = this.failures(s);
    for (const span of this.container.querySelectorAll(".a2ui-check")) {
      const id = span.dataset.for;
      span.textContent = this.touched.has(id) ? failed.get(id) || "" : "";
    }
  }

  // ---- renderer -> agent -------------------------------------------------------------------
  async fire(surfaceId, s, button, buttonEl) {
    const failed = this.failures(s);
    if (failed.size) {
      failed.forEach((_, id) => this.touched.add(id));
      this.showChecks(s);
      this.container.querySelector(".a2ui-check:not(:empty)")?.closest("label")?.scrollIntoView({ behavior: "smooth" });
      return;
    }
    const event = button.action?.event;
    if (!event) return;
    const context = {};
    for (const [k, v] of Object.entries(event.context || {})) context[k] = resolve(v, s.data);
    const message = {
      version: "1.0",
      action: { name: event.name, surfaceId, sourceComponentId: button.id,
                timestamp: new Date().toISOString(), context },
    };
    buttonEl.disabled = true;
    try {
      this.process(await this.onAction(message));
    } finally {
      buttonEl.disabled = false;
    }
  }
}

// ---- data model helpers (JSON Pointer, RFC 6901) -------------------------------------------
function tokens(pointer) {
  return pointer === "/" || pointer === "" ? [] :
    pointer.replace(/^\//, "").split("/").map((t) => t.replace(/~1/g, "/").replace(/~0/g, "~"));
}

function getPointer(data, pointer) {
  return tokens(pointer).reduce((o, k) => (o == null ? undefined : o[k]), data);
}

function setPointer(data, pointer, value) {
  const keys = tokens(pointer);
  if (!keys.length) return value ?? {};
  const root = structuredClone(data ?? {});
  let o = root;
  for (const k of keys.slice(0, -1)) o = o[k] ??= {};
  const last = keys.at(-1);
  if (value === null) delete o[last]; else o[last] = value;
  return root;
}

// ---- dynamic values and basic-catalog functions -------------------------------------------
function resolve(v, data) {
  if (v && typeof v === "object" && !Array.isArray(v)) {
    if ("@path" in v) return getPointer(data, v["@path"]);
    if ("@call" in v) {
      const args = Object.fromEntries(Object.entries(v.args || {}).map(([k, a]) => [k, resolve(a, data)]));
      return (FUNCTIONS[v["@call"]] || (() => { console.warn("Unknown function", v["@call"]); return true; }))(args);
    }
  }
  return v;
}

const empty = (x) => x == null || x === "" || (Array.isArray(x) && x.length === 0);
const FUNCTIONS = {
  required: ({ value }) => !empty(value) && value !== false,
  regex: ({ value, pattern }) => empty(value) || new RegExp(pattern).test(String(value)),
  email: ({ value }) => empty(value) || /^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(String(value)),
  numeric: ({ value, min, max }) => {
    if (empty(value)) return true;
    const n = Number(String(value).replace(/,/g, ""));
    return !Number.isNaN(n) && (min == null || n >= min) && (max == null || n <= max);
  },
  length: ({ value, min, max }) => {
    const n = String(value ?? "").length;
    return (min == null || n >= min) && (max == null || n <= max);
  },
  and: ({ values }) => (values || []).every(truthy),
  or: ({ values }) => (values || []).some(truthy),
  not: ({ value }) => !truthy(value),
};

function truthy(x) {
  return x && typeof x === "object" && "valid" in x ? !!x.valid : !!x;
}

function el(tag, className, text) {
  const e = document.createElement(tag);
  if (className) e.className = className;
  if (text != null) e.textContent = text;
  return e;
}
