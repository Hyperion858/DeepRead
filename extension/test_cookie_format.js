#!/usr/bin/env node
/* Node smoke test for the pure cookie helpers. Run:
 *   node extension/test_cookie_format.js
 */
"use strict";

const assert = require("node:assert/strict");
require("./cookie-format.js");

const {
  normalizeServer, permissionPattern, filterCookies, cookiesToNetscape, hasLogin,
} = globalThis.DR_COOKIE;

// ---- server URL ---------------------------------------------------------
assert.equal(normalizeServer("192.168.10.2:8000/"), "http://192.168.10.2:8000");
assert.equal(normalizeServer(" https://deep.example.com/app?x=1 "),
  "https://deep.example.com");
assert.equal(normalizeServer("http://localhost:8000/"), "http://localhost:8000");
assert.equal(normalizeServer(""), "");
assert.equal(normalizeServer("ftp://example.com"), "");
assert.equal(normalizeServer("http://"), "");

// Chrome match patterns carry no port; the host pattern must still cover 8000.
assert.equal(permissionPattern("http://192.168.10.2:8000"), "http://192.168.10.2/*");
assert.equal(permissionPattern("https://deep.example.com:8443"), "https://deep.example.com/*");
assert.equal(permissionPattern("not a url"), "");

// ---- platform filtering -------------------------------------------------
const cookies = [
  { domain: ".bilibili.com", path: "/", name: "SESSDATA", value: "sess" },
  { domain: "api.bilibili.com", path: "/", name: "bili_jct", value: "jct" },
  { domain: ".youtube.com", path: "/", name: "LOGIN_INFO", value: "login" },
  { domain: ".youtube.com", path: "/", name: "PREF", value: "pref" },
  { domain: ".google.com", path: "/", name: "SID", value: "sid" },
  { domain: ".google.com", path: "/", name: "SAPISID", value: "sapisid" },
  { domain: ".google.com", path: "/", name: "SEARCH_SAMESITE", value: "noise" },
  { domain: ".google.com", path: "/", name: "NID", value: "ad" },
  { domain: ".douyin.com", path: "/", name: "sessionid", value: "dy" },
  { domain: ".example.com", path: "/", name: "SESSDATA", value: "wrong" },
];

const bili = filterCookies("bilibili", cookies);
assert.deepEqual(bili.map((c) => c.name), ["SESSDATA", "bili_jct"]);
assert.equal(hasLogin("bilibili", bili), true);
assert.equal(hasLogin("bilibili", filterCookies("bilibili",
  [{ domain: ".bilibili.com", name: "buvid3", value: "x" }])), false);

const yt = filterCookies("youtube", cookies);
assert.deepEqual(yt.map((c) => c.name), ["LOGIN_INFO", "PREF", "SID", "SAPISID"]);
assert.equal(hasLogin("youtube", yt), true);
assert.equal(filterCookies("youtube", cookies)
  .some((c) => c.name === "SEARCH_SAMESITE"), false);
assert.equal(filterCookies("youtube", cookies)
  .some((c) => c.name === "NID"), false);

const dy = filterCookies("douyin",
  [{ domain: ".douyin.com", name: "sessionid", value: "x" }]);
assert.equal(hasLogin("douyin", dy), true);
assert.equal(filterCookies("youtube",
  [{ domain: ".douyin.com", name: "sessionid", value: "x" }]).length, 0);
assert.equal(filterCookies("bilibili",
  [{ domain: ".bilibili.com", name: "empty", value: "" }]).length, 0);
assert.equal(filterCookies("bilibili",
  [{ domain: ".bilibili.com", name: "SESSDATA", value: "scoped",
     partitionKey: { topLevelSite: "https://example.com" } }]).length, 0);

// ---- Netscape output ----------------------------------------------------
const text = cookiesToNetscape([
  { domain: ".bilibili.com", hostOnly: false, path: "/", secure: true,
    expirationDate: 1893456000.9, name: "SESSDATA", value: "sess" },
  { domain: "api.bilibili.com", hostOnly: true, path: "/x", secure: false,
    name: "bili_jct", value: "jct" },
  { domain: ".bilibili.com", hostOnly: false, path: "/", secure: true,
    expirationDate: 1893456000.9, name: "SESSDATA", value: "newer" },
]);
assert.match(text, /^# Netscape HTTP Cookie File\n/);
assert.match(text,
  /\.bilibili\.com\tTRUE\t\/\tTRUE\t1893456000\tSESSDATA\tnewer/);
assert.match(text,
  /api\.bilibili\.com\tFALSE\t\/x\tFALSE\t0\tbili_jct\tjct/);
assert.equal((text.match(/SESSDATA/g) || []).length, 1, "duplicate deduped");
assert.equal(text.includes("\tsess\n"), false, "last value wins");

const dirty = cookiesToNetscape([
  { domain: ".bilibili.com", path: "/", name: "bad", value: "a\nb" },
  { domain: ".bilibili.com", path: "/", name: "bad\tname", value: "v" },
]);
assert.equal(dirty.trim().split("\n").length, 2, "only header comments remain");

console.log("cookie-format ok");
