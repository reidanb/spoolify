// Unit tests for frontend/html.js. Run with: node --test tests/js/
"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const path = require("node:path");

const { escapeHtml, toNumber } = require(path.join(__dirname, "..", "..", "frontend", "html.js"));

test("escapes every character that can open markup or end an attribute", () => {
  assert.equal(escapeHtml(`<img src=x onerror="alert('1')">&\``), "&lt;img src=x onerror=&quot;alert(&#39;1&#39;)&quot;&gt;&amp;&#96;");
});

test("leaves ordinary names untouched", () => {
  for (const name of ["Sigur Rós", "Łona", "AC/DC", "Florence + The Machine", "?? cuz", "Beyoncé"]) {
    assert.equal(escapeHtml(name), name);
  }
});

test("names that look like markup are shown literally", () => {
  assert.equal(escapeHtml("<3"), "&lt;3");
  assert.equal(escapeHtml("</script><script>alert(1)</script>"), "&lt;/script&gt;&lt;script&gt;alert(1)&lt;/script&gt;");
});

test("null and undefined become empty strings; other values are stringified", () => {
  assert.equal(escapeHtml(null), "");
  assert.equal(escapeHtml(undefined), "");
  assert.equal(escapeHtml(0), "0");
  assert.equal(escapeHtml(false), "false");
});

test("text that already contains entities is escaped again, so it displays literally", () => {
  assert.equal(escapeHtml("&lt;"), "&amp;lt;");
});

test("toNumber passes finite numbers and replaces anything else", () => {
  assert.equal(toNumber(42), 42);
  assert.equal(toNumber("12.5"), 12.5);
  assert.equal(toNumber("50%\" onmouseover=\"x"), 0);
  assert.equal(toNumber(undefined), 0);
  assert.equal(toNumber(Infinity), 0);
  assert.equal(toNumber("nope", 7), 7);
});
