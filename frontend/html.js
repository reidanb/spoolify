/*
 * HTML escaping for values interpolated into markup strings.
 *
 * Track, artist, album and platform names come from imported archives and must be
 * treated as untrusted. Escape every such value before it is placed in innerHTML or
 * insertAdjacentHTML, in text and in quoted attribute values alike.
 *
 * Loaded as a plain script in the browser (window.SpoolifyHtml) and as a CommonJS
 * module by the Node test runner.
 */
(function (root) {
  "use strict";

  const ENTITIES = {
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    '"': "&quot;",
    "'": "&#39;",
    "`": "&#96;",
  };

  function escapeHtml(value) {
    return String(value ?? "").replace(/[&<>"'`]/g, (ch) => ENTITIES[ch]);
  }

  // Numbers interpolated into markup (widths, counts) are coerced so a non-numeric
  // value can never smuggle markup in.
  function toNumber(value, fallback = 0) {
    const number = Number(value);
    return Number.isFinite(number) ? number : fallback;
  }

  const api = { escapeHtml, toNumber };
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  } else {
    root.SpoolifyHtml = api;
  }
})(typeof window !== "undefined" ? window : globalThis);
