/* DeepRead Cookie 导入 — popup controller.
 *
 * Flow: read the platform's cookies with chrome.cookies (HttpOnly included),
 * convert to Netscape text, then inject a same-origin PUT into an already
 * logged-in DeepRead tab so the server's admin session cookie is used.
 * Cookie text lives only in this popup's memory for the duration of the upload.
 */
(function () {
  "use strict";

  const { PLATFORMS, filterCookies, cookiesToNetscape, hasLogin, normalizeServer,
    permissionPattern } = globalThis.DR_COOKIE;

  const input = document.getElementById("server-url");
  const statusEl = document.getElementById("status");
  const buttons = [...document.querySelectorAll("[data-upload]")];
  let busy = false;

  function setStatus(message, kind) {
    statusEl.textContent = message || "";
    statusEl.className = "status" + (kind ? " " + kind : "");
  }

  function setButtons(disabled) {
    for (const button of buttons) button.disabled = disabled;
  }

  function statusCell(platform) {
    return document.querySelector(
      '[data-platform="' + platform + '"] .p-status');
  }

  async function readCookies(platform) {
    const all = [];
    let failures = 0;
    for (const domain of PLATFORMS[platform].domains) {
      try {
        all.push(...await chrome.cookies.getAll({ domain }));
      } catch (_) {
        failures += 1;
      }
    }
    if (failures === PLATFORMS[platform].domains.length) {
      throw new Error("无法读取浏览器 Cookie（检查扩展权限）");
    }
    return filterCookies(platform, all);
  }

  async function refreshCounts() {
    for (const platform of Object.keys(PLATFORMS)) {
      const cell = statusCell(platform);
      try {
        const cookies = await readCookies(platform);
        if (!cookies.length) {
          cell.textContent = "未读取到 Cookie";
          cell.className = "p-status warn";
          continue;
        }
        const login = hasLogin(platform, cookies);
        cell.textContent = cookies.length + " 条 · "
          + (login ? "含登录态" : "未登录");
        cell.className = "p-status" + (login ? " ok" : " warn");
      } catch (error) {
        cell.textContent = "无法读取（检查扩展权限）";
        cell.className = "p-status warn";
      }
    }
  }

  function waitForTabComplete(tabId, timeoutMs) {
    return new Promise((resolve, reject) => {
      let finished = false;
      const timer = setTimeout(() => finish(new Error("打开 DeepRead 超时")),
        timeoutMs || 15000);
      function finish(error) {
        if (finished) return;
        finished = true;
        clearTimeout(timer);
        chrome.tabs.onUpdated.removeListener(listener);
        if (error) reject(error); else resolve();
      }
      function listener(id, info) {
        if (id === tabId && info.status === "complete") finish();
      }
      chrome.tabs.onUpdated.addListener(listener);
      chrome.tabs.get(tabId).then((tab) => {
        if (tab && tab.status === "complete") finish();
      }).catch(() => {});
    });
  }

  async function getDeepReadTab(origin, activate) {
    const tabs = await chrome.tabs.query({});
    const matches = tabs.filter((tab) => {
      try { return new URL(tab.url).origin === origin; } catch (_) { return false; }
    });
    const existing = matches.find((tab) =>
      String(tab.url || "").includes("#/import")) || matches[0];
    if (existing) {
      if (existing.status === "loading") await waitForTabComplete(existing.id);
      if (activate) await chrome.tabs.update(existing.id, { active: true });
      return existing;
    }

    setStatus("正在打开 DeepRead…");
    // Keep a newly opened tab in the background during upload: activating it
    // would close the popup and abort the in-flight upload.
    const created = await chrome.tabs.create({
      url: origin + "/#/import",
      active: !!activate,
    });
    if (!activate) await waitForTabComplete(created.id);
    return created;
  }

  async function injectUpload(tabId, platform, text) {
    const [entry] = await chrome.scripting.executeScript({
      target: { tabId },
      func: async (platform, text) => {
        try {
          const response = await fetch(
            location.origin + "/api/cookies/" + encodeURIComponent(platform), {
              method: "PUT",
              headers: { "Content-Type": "application/json" },
              credentials: "same-origin",
              body: JSON.stringify({ text }),
            });
          let data = {};
          try { data = await response.json(); } catch (_) {}
          return {
            ok: response.ok,
            status: response.status,
            detail: data && data.detail ? String(data.detail) : "",
            count: data && data.status && data.status.count
              ? Number(data.status.count) : 0,
            warnings: data && data.status && Array.isArray(data.status.warnings)
              ? data.status.warnings : [],
          };
        } catch (error) {
          return { ok: false, status: 0, detail: String(error) };
        }
      },
      args: [platform, text],
    });
    return entry && entry.result;
  }

  async function upload(platform) {
    if (busy) return;
    const label = PLATFORMS[platform].label;
    const origin = normalizeServer(input.value);
    if (!origin) {
      setStatus("请先填写 DeepRead 地址，例如 http://192.168.10.2:8000", "err");
      input.focus();
      return;
    }
    input.value = origin;

    busy = true;
    setButtons(true);
    setStatus("正在读取 " + label + " Cookie…");

    try {
      // Keep this as the first await after the click so Chrome still sees the
      // user gesture when showing the optional host-permission prompt.
      const pattern = permissionPattern(origin);
      if (!pattern) throw new Error("DeepRead 地址格式不正确");
      const granted = await chrome.permissions.request({ origins: [pattern] });
      if (!granted) throw new Error("未授权访问该 DeepRead 地址");

      await chrome.storage.local.set({ serverUrl: origin });

      const cookies = await readCookies(platform);
      if (!cookies.length) {
        throw new Error("浏览器里没有 " + label + " 的 Cookie，请先登录 "
          + PLATFORMS[platform].domains[0]);
      }
      const text = cookiesToNetscape(cookies);

      const tab = await getDeepReadTab(origin);
      setStatus("正在写入 " + label + "（" + cookies.length + " 条）…");
      const result = await injectUpload(tab.id, platform, text);
      if (!result) throw new Error("上传脚本没有返回结果");
      if (!result.ok) {
        if (result.status === 401) throw new Error("请先在 DeepRead 登录管理员账号");
        if (result.status === 403) throw new Error("当前账号不是管理员");
        throw new Error(result.detail || ("HTTP " + result.status));
      }
      if (!result.count) {
        throw new Error("服务器未返回有效结果，请检查地址是否指向 DeepRead");
      }

      const warnings = result.warnings || [];
      setStatus("✓ " + label + " → " + origin + " 已写入：" + result.count + " 条"
        + (warnings.length ? "；" + warnings[0] : ""),
        warnings.length ? "warn" : "ok");

      // Only refresh the import page; don't yank the user out of a course.
      if (String(tab.url || "").includes("#/import")) {
        setTimeout(() => chrome.tabs.reload(tab.id), 500);
      }
      await refreshCounts();
    } catch (error) {
      setStatus("✗ " + label + "：" + (error && error.message
        ? error.message : String(error)), "err");
    } finally {
      busy = false;
      setButtons(false);
    }
  }

  input.addEventListener("change", async () => {
    const origin = normalizeServer(input.value);
    input.value = origin;
    if (origin) await chrome.storage.local.set({ serverUrl: origin });
  });

  document.getElementById("open-app").addEventListener("click", async () => {
    const origin = normalizeServer(input.value);
    if (!origin) {
      setStatus("请先填写 DeepRead 地址", "err");
      input.focus();
      return;
    }
    input.value = origin;
    try {
      await chrome.storage.local.set({ serverUrl: origin });
      await getDeepReadTab(origin, true);
    } catch (error) {
      setStatus("打开失败：" + (error && error.message
        ? error.message : String(error)), "err");
    }
  });

  for (const button of buttons) {
    button.addEventListener("click", () => upload(button.dataset.upload));
  }

  (async function init() {
    try {
      const stored = await chrome.storage.local.get("serverUrl");
      const origin = normalizeServer(stored.serverUrl);
      if (origin) input.value = origin;
    } catch (_) {
      // Storage is a convenience; manual entry still works.
    }
    await refreshCounts();
  })();
})();
