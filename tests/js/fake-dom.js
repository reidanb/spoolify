// A deliberately small DOM stand-in for running page scripts under Node.
//
// It implements only what the Spoolify page scripts use, and records every string
// written through an HTML sink (innerHTML, insertAdjacentHTML) so tests can assert
// that untrusted data never reaches markup unescaped.
"use strict";

class FakeClassList {
  constructor() { this.names = new Set(); }
  add(...names) { names.forEach((n) => this.names.add(n)); }
  remove(...names) { names.forEach((n) => this.names.delete(n)); }
  contains(name) { return this.names.has(name); }
  toggle(name, force) {
    const on = force === undefined ? !this.names.has(name) : force;
    if (on) this.names.add(name); else this.names.delete(name);
    return on;
  }
}

class FakeElement {
  constructor(document, tagName, id = null) {
    this.ownerDocument = document;
    this.tagName = tagName.toUpperCase();
    this.id = id;
    this.children = [];
    this.style = {};
    this.dataset = {};
    this.attributes = {};
    this.listeners = {};
    this.classList = new FakeClassList();
    this.className = "";
    this.title = "";
    this.textContent = "";
    this.disabled = false;
    this.value = "";
    this._html = "";
  }

  get innerHTML() { return this._html; }

  set innerHTML(value) {
    this._html = String(value);
    this.children = this._html ? [{ fromHtml: this._html }] : [];
    this.ownerDocument.htmlWrites.push(this._html);
  }

  insertAdjacentHTML(_position, html) {
    this._html += String(html);
    this.children.push({ fromHtml: String(html) });
    this.ownerDocument.htmlWrites.push(String(html));
  }

  appendChild(child) { this.children.push(child); return child; }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  getAttribute(name) { return this.attributes[name] ?? null; }
  addEventListener(type, handler) { (this.listeners[type] ||= []).push(handler); }
  getContext() { return {}; }
}

class FakeDocument {
  constructor() {
    this.htmlWrites = [];
    this.elements = new Map();
    this.listeners = {};
    this.body = new FakeElement(this, "body");
  }

  getElementById(id) {
    if (!this.elements.has(id)) this.elements.set(id, new FakeElement(this, "div", id));
    return this.elements.get(id);
  }

  createElement(tagName) { return new FakeElement(this, tagName); }
  querySelectorAll() { return []; }
  addEventListener(type, handler) { (this.listeners[type] ||= []).push(handler); }
}

module.exports = { FakeDocument, FakeElement };
