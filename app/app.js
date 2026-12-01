/* DeepRead SPA — menu layout.
   Pages: #/ home, #/library materials, #/courses library, #/settings models, #/backup */
"use strict";

const $app = document.getElementById("app");
const state = {
  course: null,
  progress: null,
  tab: "read",
  abLoop: null,
  pollTimer: null,
  runlogES: null,   // per-course run-log EventSource
  logES: null,      // global log-page EventSource
  user: null,  // logged-in user {id, username, role}
  materials: [],  // last material list, so the player knows whether captions exist
};

const isAdmin = () => state.user?.role === "admin";

// Pipeline stages that never advance on their own. Polling must stop here and
// the page must re-render: ready -> study view, error/cancelled -> failure card.
const TERMINAL_STAGES = ["ready", "error", "cancelled"];

/* ---------------- utils ---------------- */
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({
  "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
}[c]));

// Timeline precision: Tencent ASR returns milliseconds (StartMs/EndMs and
// word OffsetStartMs/OffsetEndMs), so tenths are real data, not padding.
function fmtTime(sec) {
  sec = Number(sec);
  if (!isFinite(sec) || sec < 0) sec = 0;
  const total = Math.floor(sec * 10 + 1e-6) / 10;   // truncate to 0.1s, no rounding up
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  const mm = String(m).padStart(2, "0");
  const ss = s.toFixed(1).padStart(4, "0");         // "04.3"
  return h ? `${h}:${mm}:${ss}` : `${m}:${ss}`;
}

function fmtDuration(sec) {
  sec = Math.floor(sec || 0);
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60);
  return h ? `${h}小时${m}分` : `${m}分${sec % 60}秒`;
}

// server stores UTC ISO timestamps; display as China Standard Time
function fmtCNTime(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  if (isNaN(d)) return "";
  const pad = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function toast(msg, ms = 2600) {
  // a live region has to exist before the text lands in it, otherwise screen
  // readers never announce the update — so the container is created once and
  // only ever emptied, never rebuilt.
  let region = document.getElementById("toast-region");
  if (!region) {
    region = document.createElement("div");
    region.id = "toast-region";
    region.className = "toast-region";
    region.setAttribute("role", "status");
    region.setAttribute("aria-live", "polite");
    region.setAttribute("aria-atomic", "true");
    document.body.appendChild(region);
  }
  region.querySelectorAll(".toast").forEach((t) => t.remove());
  const el = document.createElement("div");
  el.className = "toast";
  el.textContent = msg;
  region.appendChild(el);
  setTimeout(() => el.remove(), ms);
}

async function api(path, opts = {}) {
  const r = await fetch(path, {
    headers: opts.body instanceof FormData ? {} : { "Content-Type": "application/json" },
    ...opts,
  });
  if (r.status === 401 && path !== "/api/auth/login" && path !== "/api/auth/me") {
    state.user = null;
    renderLogin("登录已过期，请重新登录");
    throw new Error("请先登录");
  }
  if (!r.ok) {
    let detail = "";
    try { detail = (await r.json()).detail || ""; } catch {}
    throw new Error(detail || `HTTP ${r.status}`);
  }
  return r.json();
}

/* ---------------- layout shell ---------------- */
const NAV_GROUPS = [
  { title: "课程学习", items: [
    { hash: "#/",        key: "home",    icon: "🏠", label: "首页" },
    { hash: "#/library", key: "library", icon: "📥", label: "素材库" },
    { hash: "#/courses", key: "courses", icon: "📚", label: "课程库" },
  ] },
  { title: "系统设置", adminOnly: true, items: [
    { hash: "#/settings",   key: "settings",   icon: "🧠", label: "模型配置" },
    { hash: "#/transcribe", key: "transcribe", icon: "🎙", label: "转写设置" },
    { hash: "#/import",     key: "import",     icon: "🔑", label: "导入设置" },
  ] },
  { title: "用户与权限", adminOnly: true, items: [
    { hash: "#/admin",       key: "admin",       icon: "👥", label: "用户管理" },
    { hash: "#/permissions", key: "permissions", icon: "🛡", label: "权限管理" },
  ] },
  { title: "运维工具", adminOnly: true, items: [
    { hash: "#/logs",   key: "logs",   icon: "📋", label: "日志" },
    { hash: "#/backup", key: "backup", icon: "💾", label: "备份恢复" },
  ] },
];

function shell(activeKey, contentHtml) {
  const groups = NAV_GROUPS
    .filter((g) => !g.adminOnly || isAdmin())
    .map((g) => `
      <div class="nav-group">
        <div class="nav-group-title">${g.title}</div>
        ${g.items.map((n) => `
        <a href="${n.hash}" class="nav-item ${n.key === activeKey ? "active" : ""}">
          <span class="nav-icon">${n.icon}</span><span>${n.label}</span>
        </a>`).join("")}
      </div>`).join("");
  const u = state.user || {};
  return `
  <div class="frame">
    <aside class="sidebar">
      <div class="logo"><b><span>Deep</span>Read</b><div class="logo-sub">英语精读工坊</div></div>
      <nav>${groups}</nav>
      <div class="user-box">
        <div class="user-name">${esc(u.username || "")}</div>
        <div class="user-role">${u.role === "admin" ? "管理员" : "用户"}</div>
        <button id="btn-logout" class="btn-logout">退出登录</button>
      </div>
    </aside>
    <main class="main">${contentHtml}</main>
  </div>`;
}

// event delegation: logout button is recreated by every shell() render
document.addEventListener("click", async (e) => {
  if (!e.target.closest("#btn-logout")) return;
  try { await fetch("/api/auth/logout", { method: "POST" }); } catch {}
  state.user = null;
  location.hash = "#/";
  renderLogin();
});

// model-picker dropdowns close on any outside click — registered ONCE at
// module level so it applies to every open (the old per-render listener used
// `{ once: true }` and stopped working after the first click)
document.addEventListener("click", (e) => {
  if (e.target.closest(".mp-combo")) return;
  document.querySelectorAll(".mp-combo-list").forEach((list) => {
    if (!list.hidden) list.hidden = true;
  });
});

/* ---------------- login ---------------- */
function renderLogin(message = "") {
  clearInterval(state.pollTimer);
  $app.innerHTML = `
    <div class="login-wrap">
      <div class="login-shell">
        <aside class="login-brand">
          <div class="lb-logo">Deep<span>Read</span></div>
          <p class="lb-tag">把一段英文视频，变成可以逐句精读的课程。</p>
          <ul class="lb-points">
            <li>
              <span class="lb-ico" aria-hidden="true"><svg viewBox="0 0 24 24"><path d="M3 7h11M3 12h8M3 17h11"/><path d="M17 9v9M14.5 15.5 17 18l2.5-2.5"/></svg></span>
              <div><b>三通道取词</b><span>转写、内嵌字幕、画面 OCR 自动融合对齐</span></div>
            </li>
            <li>
              <span class="lb-ico" aria-hidden="true"><svg viewBox="0 0 24 24"><path d="M4 5h6.5v14H4zM13.5 5H20v14h-6.5z"/><path d="M4 19h16"/></svg></span>
              <div><b>逐句对照</b><span>原文、译文、语法点同屏，点击即跳转播放</span></div>
            </li>
            <li>
              <span class="lb-ico" aria-hidden="true"><svg viewBox="0 0 24 24"><path d="M5 4h9l5 5v11H5z"/><path d="M14 4v5h5"/><path d="M8.5 13h7M8.5 16.5h4"/></svg></span>
              <div><b>生词与跟读</b><span>生词卡、长难句拆解、原声跟读一次到位</span></div>
            </li>
          </ul>
          <div class="lb-foot">本地部署 · 课程与素材不出内网</div>
        </aside>
        <form class="login-card" id="login-form">
          <div class="lc-head">
            <h1>登录</h1>
            <p>英语精读工坊</p>
          </div>
          <div class="login-msg" id="login-msg" role="status" aria-live="polite"${message ? "" : " hidden"}>${esc(message)}</div>
          <div class="lc-field">
            <label for="login-user">用户名</label>
            <div class="lc-input">
              <svg class="lc-ico" viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="8" r="3.6"/><path d="M4.5 20.5c0-3.9 3.4-6 7.5-6s7.5 2.1 7.5 6"/></svg>
              <input type="text" id="login-user" placeholder="请输入用户名" autocomplete="username" required>
            </div>
          </div>
          <div class="lc-field">
            <label for="login-pass">密码</label>
            <div class="lc-input">
              <svg class="lc-ico" viewBox="0 0 24 24" aria-hidden="true"><rect x="4.5" y="10" width="15" height="10" rx="2.4"/><path d="M8.2 10V7.4a3.8 3.8 0 0 1 7.6 0V10"/></svg>
              <input type="password" id="login-pass" placeholder="请输入密码" autocomplete="current-password" required>
              <button type="button" class="lc-eye" id="login-eye" aria-label="显示密码" aria-pressed="false">
                <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M2.4 12S6 5.6 12 5.6 21.6 12 21.6 12 18 18.4 12 18.4 2.4 12 2.4 12z"/><circle cx="12" cy="12" r="2.8"/></svg>
              </button>
            </div>
          </div>
          <button type="submit" class="primary lc-submit">登录</button>
          <p class="lc-hint">首次登录请使用管理员分配的账号</p>
        </form>
      </div>
    </div>`;

  const msgEl = document.getElementById("login-msg");
  const passEl = document.getElementById("login-pass");

  // A failed attempt used to re-render the whole page, wiping whatever the user
  // had typed. Now the error is patched into the live region instead.
  const showError = (text) => {
    msgEl.textContent = text;
    msgEl.hidden = false;
    passEl.focus();
    passEl.select();
  };

  const eye = document.getElementById("login-eye");
  eye.onclick = () => {
    const reveal = passEl.type === "password";
    passEl.type = reveal ? "text" : "password";
    eye.setAttribute("aria-pressed", String(reveal));
    eye.setAttribute("aria-label", reveal ? "隐藏密码" : "显示密码");
    eye.classList.toggle("on", reveal);
    passEl.focus();
  };

  document.getElementById("login-form").onsubmit = async (e) => {
    e.preventDefault();
    const username = document.getElementById("login-user").value.trim();
    const password = passEl.value;
    try {
      const r = await fetch("/api/auth/login", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ username, password }),
      });
      if (!r.ok) {
        const d = await r.json().catch(() => ({}));
        showError(d.detail || "登录失败");
        return;
      }
      state.user = (await r.json()).user;
      location.hash = "#/";
      route();
    } catch (err) {
      showError("网络错误：" + err.message);
    }
  };
}

async function boot() {
  try {
    const r = await fetch("/api/auth/me");
    if (r.ok) state.user = await r.json();
  } catch {}
  if (!state.user) return renderLogin();
  route();
}

/* ---------------- router ---------------- */
window.addEventListener("hashchange", route);

function route() {
  if (!state.user) return renderLogin();
  clearInterval(state.pollTimer);
  clearInterval(state.runlogTimer);   // per-course runlog poll (generate page)
  if (state.runlogES) { state.runlogES.close(); state.runlogES = null; }
  if (state.logES) { state.logES.close(); state.logES = null; }
  const hash = location.hash || "#/";
  const m = hash.match(/^#\/course\/([\w-]+)/);
  if (m) return renderCourse(m[1]);
  if (hash.startsWith("#/library")) return renderLibrary();
  if (hash.startsWith("#/courses")) return renderCourses();
  if (hash.startsWith("#/backup")) return isAdmin() ? renderBackup() : renderHome();
  if (hash.startsWith("#/logs")) return isAdmin() ? renderLogs() : renderHome();
  if (hash.startsWith("#/settings")) return isAdmin() ? renderSettings() : renderHome();
  if (hash.startsWith("#/transcribe")) return isAdmin() ? renderTranscribeSettings() : renderHome();
  if (hash.startsWith("#/import")) return isAdmin() ? renderImportSettings() : renderHome();
  if (hash.startsWith("#/admin")) return isAdmin() ? renderAdmin() : renderHome();
  if (hash.startsWith("#/permissions")) return isAdmin() ? renderPermissions() : renderHome();
  return renderHome();
}

/* ================= Home ================= */
async function renderHome() {
  document.title = "DeepRead · 英语精读";
  let courses = [];
  let stats = { ready: 0, learning: 0, minutes: 0 };
  try {
    courses = await api("/api/courses");
    stats.ready = courses.filter((c) => c.stage === "ready").length;
    stats.learning = courses.filter((c) => c.learned_percent > 0).length;
    stats.minutes = Math.round(courses.reduce((a, c) => a + (c.duration || 0), 0) / 60);
  } catch {}
  const recent = courses.filter((c) => c.stage === "ready").slice(0, 3);
  $app.innerHTML = shell("home", `
    <div class="page">
      <h1>继续学习</h1>
      <div class="stat-row">
        <div class="stat"><div class="stat-n">${stats.ready}</div><div class="stat-l">课程</div></div>
        <div class="stat"><div class="stat-n">${stats.learning}</div><div class="stat-l">学习中</div></div>
        <div class="stat"><div class="stat-n">${stats.minutes}</div><div class="stat-l">素材分钟数</div></div>
      </div>
      ${recent.length ? `
      <div class="course-grid">
        ${recent.map((c) => `
        <div class="course-card" onclick="location.hash='#/course/${c.id}'">
          <div class="cc-title">${esc(c.title)}</div>
          <div class="cc-meta"><span class="badge ready">可学习</span><span>${fmtDuration(c.duration)}</span></div>
          <div class="progressbar"><div style="width:${c.learned_percent || 0}%"></div></div>
          <div class="cc-detail">已学 ${c.learned_percent || 0}%</div>
        </div>`).join("")}
      </div>` : `
      <div class="empty-tip">还没有课程。去 <a href="#/library">素材库</a> 上传视频或粘贴抖音链接，生成第一门精读课。</div>`}
      <div class="quick-actions">
        <a class="qa" href="#/library"><b>📥 添加素材</b><span>上传文件 / 抖音链接</span></a>
        <a class="qa" href="#/courses"><b>📚 课程库</b><span>全部课程与进度</span></a>
      </div>
    </div>`);
}

/* ================= Library (materials) ================= */
async function renderLibrary() {
  document.title = "素材库 · DeepRead";
  $app.innerHTML = shell("library", `
    <div class="page">
      <h1>素材库</h1>
      <div class="dropzone" id="dropzone">
        <div class="dz-icon"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 15.5V4"/><path d="M7.2 8.8 12 4l4.8 4.8"/><path d="M4.5 14.5v3.2a2 2 0 0 0 2 2h11a2 2 0 0 0 2-2v-3.2"/></svg></div>
        <div>拖拽视频 / 音频文件到这里，或点击选择</div>
        <div class="dz-hint">支持 mp4 / mkv / mov / mp3 / wav / m4a 等</div>
        <input type="file" id="file-input" hidden accept="video/*,audio/*">
      </div>
      <div class="section-title">或粘贴视频链接（抖音 / B站 / YouTube 等yt-dlp支持的站点）</div>
      <div style="display:flex;gap:8px;max-width:640px">
        <input id="url-input" type="text" placeholder="https://v.douyin.com/..." style="flex:1;min-width:0">
        <button class="primary" id="url-go" style="white-space:nowrap;flex-shrink:0">下载素材</button>
      </div>
      <div class="cal-hint" style="margin-top:8px">
        素材是原始视频/音频。生成课程时会自动 OCR 识别画面硬字幕并与语音转写交叉校对。
      </div>

      <div class="section-title" style="margin-top:26px">素材列表</div>
      <div id="material-list"><div class="spinner"></div></div>
    </div>`);

  const dz = document.getElementById("dropzone");
  const fi = document.getElementById("file-input");
  dz.onclick = () => fi.click();
  fi.onchange = () => fi.files[0] && uploadMaterial(fi.files[0]);
  dz.ondragover = (e) => { e.preventDefault(); dz.classList.add("dragover"); };
  dz.ondragleave = () => dz.classList.remove("dragover");
  dz.ondrop = (e) => {
    e.preventDefault(); dz.classList.remove("dragover");
    if (e.dataTransfer.files[0]) uploadMaterial(e.dataTransfer.files[0]);
  };
  document.getElementById("url-go").onclick = importUrl;
  document.getElementById("url-input").onkeydown = (e) => { if (e.key === "Enter") importUrl(); };

  await refreshMaterials();
  highlightFromHash();
  state.pollTimer = setInterval(refreshMaterials, 3000);
}

// read ?hl=<id> from the hash and flash-highlight that row/card
function highlightFromHash() {
  const m = location.hash.match(/[?&]hl=([\w-]+)/);
  if (!m) return;
  const id = m[1];
  requestAnimationFrame(() => {
    const el = document.querySelector(`[data-mid="${id}"], [data-id="${id}"]`);
    if (el) {
      el.scrollIntoView({ block: "center", behavior: "smooth" });
      el.classList.add("hl-flash");
      setTimeout(() => el.classList.remove("hl-flash"), 2500);
    }
    // clean the query from the hash so refreshes don't re-highlight
    history.replaceState(null, "", location.pathname + location.hash.split("?")[0]);
  });
}

function materialPlatform(url) {
  if (!url) return { label: "本地上传", upload: true };
  let host = "";
  try {
    host = new URL(url).hostname.toLowerCase();
  } catch (_) {
    return { label: "其他", upload: false };
  }
  const own = (domain) => host === domain || host.endsWith("." + domain);
  if (own("douyin.com") || own("iesdouyin.com")) {
    return { label: "抖音", upload: false };
  }
  if (own("bilibili.com") || own("b23.tv")) {
    return { label: "B站", upload: false };
  }
  if (own("youtube.com") || own("youtu.be")) {
    return { label: "YouTube", upload: false };
  }
  return { label: "其他", upload: false };
}

async function refreshMaterials() {
  const wrap = document.getElementById("material-list");
  if (!wrap) return;
  // the 3s poll rewrites the whole table; doing that while an inline rename
  // input is open destroys it mid-typing and onblur then commits half a title
  if (wrap.querySelector("input.mat-rename-input")) return;
  try {
    const list = await api("/api/materials");
    state.materials = list;
    if (!list.length) {
      wrap.innerHTML = `<div class="panel-empty">还没有素材，上传文件或粘贴链接添加</div>`;
      return;
    }
    // .mat-table = fixed layout + these percentage columns (see styles.css) so
    // all 9 columns fit one screen and the title keeps the largest share.
    // Keep every <th> in sync with the <td> order below.
    wrap.innerHTML = `<div class="table-scroll"><table class="bk-table mat-table">
      <colgroup>
        <col style="width:27%"><col style="width:6%"><col style="width:8%"><col style="width:11%">
        <col style="width:7%"><col style="width:6%"><col style="width:8%"><col style="width:8%"><col style="width:19%">
      </colgroup>
      <tr><th>标题</th><th>类型</th><th>大小</th><th>添加时间</th><th>平台</th><th>方式</th><th>字幕</th><th>状态</th><th></th></tr>` +
      list.map((m) => {
        const impErr = m.status === "error";
        const downloading = m.status === "downloading";
        const courseStageLabel = {
          uploaded: "等待生成", downloading: "下载视频", transcribing: "语音转写",
          subtitles: "字幕处理", ocr: "OCR 硬字幕", channels: "通道处理",
          aligning: "对齐融合", generating: "翻译与精讲",
          ready: "已完成", error: "生成失败", cancelled: "已取消",
        }[m.course_stage] || m.course_stage;
        const courseWorking = ["uploaded", "downloading", "transcribing", "subtitles",
          "ocr", "channels", "aligning", "generating"].includes(m.course_stage);
        const statusLabel = courseWorking
          ? `生成中 · ${courseStageLabel}`
          : m.course_stage === "ready" ? "已生成"
          : m.course_stage === "error" ? "生成失败"
          : m.course_stage === "cancelled" ? "已取消"
          : ({ ready: "就绪", downloading: "下载中", error: "下载失败" }[m.status || "ready"] || "就绪");
        const busy = downloading || courseWorking;
        const statusNote = m.error || m.course_detail || "";
        const flagged = impErr || m.course_stage === "error";
        const platform = materialPlatform(m.source_url);
        return `
      <tr data-mid="${esc(m.id)}">
        <td class="mat-title-cell"><div class="trow">
          ${m.course_id ? `<a class="badge ready" style="text-decoration:none;vertical-align:middle;margin-right:8px" href="#/course/${esc(m.course_id)}">已有课程 →</a>` : ""}<span class="mat-title">${esc(m.title)}</span>
          <button class="mat-rename" data-rename="${esc(m.id)}" title="重命名">✎ 改名</button>
          ${m.media_exists ? `<a class="mat-play" data-play="${esc(m.id)}" href="#" title="播放">▶ 播放</a>` : ""}
        </div></td>
        <td>${m.kind === "audio" ? "音频" : "视频"}</td>
        <td>${m.size_mb} MB</td>
        <td>${fmtCNTime(m.created_at)}</td>
        <td><span class="mat-platform${platform.upload ? " muted" : ""}">${platform.label}</span></td>
        <td>${m.source_url ? `<a href="${esc(m.source_url)}" target="_blank" rel="noopener" style="color:var(--accent)">链接</a>` : "上传"}</td>
        <td class="mat-sub-cell">${(m.subtitle_count || m.course_id)
          ? `<a href="#" class="mat-subs" data-viewsubs="${esc(m.id)}" title="查看字幕文本${m.subtitle_count ? `（${m.subtitle_count} 个平台字幕文件）` : "（来自已生成课程）"}">查看字幕${m.subtitle_count ? `（${m.subtitle_count}）` : ""}</a>`
          : `<span style="color:var(--ink-3)">无</span>`}</td>
        <td>${busy ? '<span class="spinner"></span> ' : ""}<span class="${flagged ? "flag-uncertain" : ""}" title="${esc(statusNote)}">${statusLabel}${statusNote ? " · " + esc(statusNote.slice(0, 60)) : ""}</span></td>
        <td class="mat-act-cell"><div class="arow">
          ${m.course_id && m.media_exists ? `<a class="badge ready" style="text-decoration:none" href="#/course/${esc(m.course_id)}?hl=material">查看课程 →</a>` : ""}
          ${!m.course_id && !busy && m.status !== "error" ? `<button class="primary" data-genc="${esc(m.id)}" ${m.media_exists ? "" : "disabled"}>生成课程</button>` : ""}
          ${courseWorking && m.course_id ? `<button data-cancel-course="${esc(m.course_id)}" title="停止这次生成">取消生成</button>` : ""}
          ${m.status === "error" ? `<button data-reimport="${esc(m.id)}" title="用原链接重新导入">↻ 重试导入</button>` : ""}
          ${m.source_url && !busy && m.status !== "error" ? `<button data-subs="${esc(m.id)}" title="从平台下载${m.subtitle_count ? "最新" : ""}字幕（需先在导入设置配置 cookies）">${m.subtitle_count ? "更新字幕" : "下载字幕"}</button>` : ""}
          ${m.media_exists && m.course_id && !courseWorking && m.status !== "error" ? `<button data-regen="${esc(m.course_id)}" title="用当前配置重新转写并覆盖这门课程">重新生成</button>` : ""}
          <button class="danger" data-del="${esc(m.id)}">删除</button>
        </div></td>
      </tr>`;
      }).join("") + `</table></div>`;

    wrap.querySelectorAll("[data-genc]").forEach((btn) => {
      btn.onclick = () => {
        api(`/api/materials/${btn.dataset.genc}/generate`, {
          method: "POST", body: JSON.stringify({ channels: ["embedded", "ocr", "asr"] }),
        })
          .then((res) => { toast("课程生成已开始"); location.hash = `#/course/${res.id}`; })
          .catch((err) => toast(err.message));
      };
    });
    wrap.querySelectorAll("[data-play]").forEach((a) => {
      a.onclick = (e) => { e.preventDefault(); openMaterialPlayer(a.dataset.play); };
    });
    wrap.querySelectorAll("[data-viewsubs]").forEach((a) => {
      a.onclick = (e) => { e.preventDefault(); openMaterialSubtitles(a.dataset.viewsubs); };
    });
    wrap.querySelectorAll("[data-regen]").forEach((btn) => {
      btn.onclick = () => {
        confirmDialog("重新生成课程", "将用当前配置重新转写并覆盖这门课程的精讲内容，继续？", () => {
          api(`/api/courses/${btn.dataset.regen}/generate`, {
            method: "POST", body: JSON.stringify({ channels: ["embedded", "ocr", "asr"] }),
          })
            .then(() => toast("重新生成已开始"))
            .catch((err) => toast(err.message));
        });
      };
    });
    wrap.querySelectorAll("[data-cancel-course]").forEach((btn) => {
      btn.onclick = async () => {
        btn.disabled = true;
        try {
          await api(`/api/courses/${btn.dataset.cancelCourse}/cancel`, { method: "POST" });
          toast("已发送取消，正在停止…");
          refreshMaterials();
        } catch (err) {
          btn.disabled = false;
          toast(err.message);
        }
      };
    });
    wrap.querySelectorAll("[data-subs]").forEach((btn) => {
      btn.onclick = async () => {
        const old = btn.textContent;
        btn.disabled = true;
        btn.textContent = "下载中…";
        try {
          const res = await api(`/api/materials/${btn.dataset.subs}/subtitles`, { method: "POST" });
          toast(`已下载 ${res.count} 个字幕文件，生成/重新生成课程后生效`, 4200);
          refreshMaterials();
        } catch (err) {
          toast(err.message, 5200);
          btn.disabled = false;
          btn.textContent = old;
        }
      };
    });
    wrap.querySelectorAll("[data-reimport]").forEach((btn) => {
      btn.onclick = async () => {
        btn.disabled = true;
        try {
          await api(`/api/materials/${btn.dataset.reimport}/reimport`, { method: "POST" });
          toast("已重新导入，请稍候");
          refreshMaterials();
        } catch (err) {
          btn.disabled = false;
          toast(err.message);
        }
      };
    });
    wrap.querySelectorAll("[data-del]").forEach((btn) => {
      btn.onclick = async () => {
        confirmDialog("删除素材", "删除这个素材？媒体文件会一并删除。", async () => {
          try {
            await api(`/api/materials/${btn.dataset.del}`, { method: "DELETE" });
            refreshMaterials();
          } catch (err) { toast(err.message); }
        });
      };
    });
    wrap.querySelectorAll("[data-rename]").forEach((btn) => {
      btn.onclick = () => {
        const tr = btn.closest("tr");
        const mid = btn.dataset.rename;
        const span = tr.querySelector(".mat-title");
        const cur = span.textContent;
        const input = document.createElement("input");
        input.type = "text";
        input.className = "mat-rename-input";  // refreshMaterials() skips while present
        input.value = cur;
        span.replaceWith(input);
        input.focus();
        let cancelled = false;
        const commit = async () => {
          // drop the marker FIRST: refreshMaterials() skips while a
          // .mat-rename-input exists, and this very handler ends by calling it
          input.classList.remove("mat-rename-input");
          // Esc: drop the edit silently, just restore the normal row
          if (cancelled) { refreshMaterials(); return; }
          const title = input.value.trim();
          if (!title || title === cur) { refreshMaterials(); return; }
          try {
            await api(`/api/materials/${mid}/rename`, { method: "POST", body: JSON.stringify({ title }) });
            toast("已重命名");
          } catch (err) {
            toast(err.message);
          }
          refreshMaterials();
        };
        input.onblur = commit;
        input.onkeydown = (e) => {
          if (e.key === "Enter") { e.preventDefault(); input.blur(); }
          else if (e.key === "Escape") { e.preventDefault(); cancelled = true; input.blur(); }
        };
      };
    });
  } catch (err) {
    wrap.innerHTML = `<div class="panel-empty">加载失败: ${esc(err.message)}</div>`;
  }
}

async function uploadMaterial(file) {
  const fd = new FormData();
  fd.append("file", file);
  toast(`上传中: ${file.name}…`);
  try {
    await api("/api/materials/upload", { method: "POST", body: fd });
    toast("素材已上传");
    refreshMaterials();
  } catch (err) {
    toast(`上传失败: ${err.message}`);
  }
}

async function importUrl() {
  const input = document.getElementById("url-input");
  const url = input.value.trim();
  if (!url) { toast("请先粘贴链接"); return; }
  // pre-check before hitting the server: a bad link must not even be sent
  let valid = false;
  try {
    const u = new URL(url);
    valid = u.protocol === "http:" || u.protocol === "https:";
  } catch { valid = false; }
  if (!valid) { toast("请输入合法链接（需以 http:// 或 https:// 开头）"); return; }
  toast("开始下载素材…");
  try {
    await api("/api/materials/import", { method: "POST", body: JSON.stringify({ url }) });
    toast("下载已开始，完成后可在列表中生成课程");
    refreshMaterials();
  } catch (err) {
    toast(`导入失败: ${err.message}`);
  }
}

/* ================= Courses ================= */
async function renderCourses() {
  document.title = "课程库 · DeepRead";
  $app.innerHTML = shell("courses", `
    <div class="page">
      <h1>课程库</h1>
      <div class="course-grid" id="course-grid"><div class="spinner"></div></div>
    </div>`);
  await refreshCourses();
  highlightFromHash();
  state.pollTimer = setInterval(refreshCourses, 3000);
}

async function refreshCourses() {
  try {
    const list = await api("/api/courses");
    const grid = document.getElementById("course-grid");
    if (!grid) return;
    if (!list.length) {
      grid.innerHTML = `<div class="empty-tip" style="grid-column:1/-1">还没有课程，去 <a href="#/library">素材库</a> 添加</div>`;
      return;
    }
    grid.innerHTML = list.map((c) => {
      const stageLabel = {
        downloading: "下载中", uploaded: "待生成", transcribing: "转写", subtitles: "字幕",
        ocr: "OCR 字幕", aligning: "对齐", generating: "精讲", ready: "完成",
        error: "失败", cancelled: "已取消",
      }[c.stage] || c.stage;
      const working = ["downloading", "transcribing", "subtitles", "ocr", "aligning", "generating"].includes(c.stage);
      const badgeCls = c.stage === "ready" ? "ready" : c.stage === "error" ? "error" : working ? "working" : "";
      // manageable === false -> a course shared with us read-only: study only,
      // no retry / delete. Undefined (older backend) means "assume yes".
      const canManage = c.manageable !== false;
      return `
      <div class="course-card${canManage ? " cc-manage" : ""}" data-id="${c.id}" data-mid="${esc(c.material_id || "")}">
        <div class="cc-title">${esc(c.title)}</div>
        <div class="cc-meta">
          <span class="badge ${badgeCls}">${stageLabel}</span>
          <span>${fmtDuration(c.duration)}</span>
          <span>${c.sentence_count ? c.sentence_count + " 句" : ""}</span>
          <span title="添加时间">${fmtCNTime(c.created_at)}</span>
        </div>
        ${working ? `<div class="progressbar"><div style="width:${Math.round((c.progress || 0) * 100)}%"></div></div>
                     <div class="cc-detail">${esc(c.detail || "")}</div>` : ""}
        ${c.stage === "ready" ? `<div class="progressbar"><div style="width:${c.learned_percent || 0}%"></div></div>
                                 <div class="cc-detail">已学 ${c.learned_percent || 0}%</div>` : ""}
        ${c.stage === "uploaded" && canManage ? `<button class="primary" data-gen="${c.id}">开始生成</button>` : ""}
        ${working && canManage ? `<button data-cancel="${c.id}" title="停止这次生成">取消生成</button>` : ""}
        ${c.stage === "error" ? `<div class="cc-detail" style="color:var(--red)">${esc(c.detail || "")}</div>` : ""}
        ${c.stage === "error" && canManage ? `<button class="primary" data-gen="${c.id}">重试</button>` : ""}
        ${c.material_id && canManage ? `<a class="cc-viewmat" href="#/library?hl=${esc(c.material_id)}" title="查看素材" onclick="event.stopPropagation()">📥 素材</a>` : ""}
        ${canManage
          ? `<button class="cc-rename" data-crename="${c.id}" title="重命名">✎</button>
             <button class="cc-share" data-share="${c.id}" title="共享给别人">共享</button>
             <button class="cc-del" data-del="${c.id}" title="删除">✕</button>`
          : `<span class="badge cc-readonly" style="position:absolute;top:10px;right:10px;background:var(--line);color:var(--ink-3)">只读${c.shared_by ? " · 来自 " + esc(c.shared_by) : ""}</span>`}
      </div>`;
    }).join("");

    grid.querySelectorAll(".course-card").forEach((card) => {
      card.onclick = (e) => {
        if (e.target.closest("[data-gen],[data-cancel],[data-del],[data-share],[data-crename]")) return;
        location.hash = `#/course/${card.dataset.id}`;
      };
    });
    grid.querySelectorAll("[data-crename]").forEach((btn) => {
      btn.onclick = async (e) => {
        e.stopPropagation();  // the card itself opens the course
        const cur = btn.closest(".course-card")?.querySelector(".cc-title")?.textContent || "";
        const title = await inputDialog("重命名课程", "课程名称：", { value: cur });
        if (!title || title === cur) return;
        try {
          await api(`/api/courses/${btn.dataset.crename}/rename`, {
            method: "POST", body: JSON.stringify({ title }),
          });
          toast("已重命名");
          refreshCourses();
        } catch (err) { toast(err.message); }
      };
    });
    grid.querySelectorAll("[data-share]").forEach((btn) => {
      btn.onclick = (e) => {
        e.stopPropagation();  // the card itself opens the course
        const title = btn.closest(".course-card")?.querySelector(".cc-title")?.textContent || "";
        openShareDialog(btn.dataset.share, title);
      };
    });
    grid.querySelectorAll("[data-gen]").forEach((btn) => {
      btn.onclick = async (e) => {
        e.stopPropagation();
        try {
          await api(`/api/courses/${btn.dataset.gen}/generate`, { method: "POST" });
          toast("已开始生成");
          refreshCourses();
        } catch (err) { toast(err.message); }
      };
    });
    grid.querySelectorAll("[data-cancel]").forEach((btn) => {
      btn.onclick = async (e) => {
        e.stopPropagation();
        btn.disabled = true;
        try {
          await api(`/api/courses/${btn.dataset.cancel}/cancel`, { method: "POST" });
          toast("已发送取消，正在停止…");
          refreshCourses();
        } catch (err) {
          btn.disabled = false;
          toast(err.message);
        }
      };
    });
    grid.querySelectorAll("[data-del]").forEach((btn) => {
      btn.onclick = async (e) => {
        e.stopPropagation();
        confirmDialog("删除课程", "删除这门课程？\n只删除课程的学习内容（转写/精讲/进度），原始素材仍保留在素材库。", async () => {
          try {
            await api(`/api/courses/${btn.dataset.del}`, { method: "DELETE" });
            refreshCourses();
          } catch (err) { toast(err.message); }
        });
      };
    });
  } catch (err) {
    const grid = document.getElementById("course-grid");
    if (grid) grid.innerHTML = `<div class="empty-tip" style="grid-column:1/-1">加载失败: ${esc(err.message)}</div>`;
  }
}

/* ================= Course page ================= */
async function renderCourse(cid) {
  document.title = "课程 · DeepRead";
  $app.innerHTML = shell("", `<div class="page"><div class="spinner"></div></div>`);
  try {
    const [course, progress] = await Promise.all([
      api(`/api/courses/${cid}`),
      api(`/api/courses/${cid}/progress`),
    ]);
    state.course = course;
    state.progress = progress.read ? progress : { read: [], cards: {} };
    if (!state.progress.read) state.progress.read = [];
    if (!state.progress.cards) state.progress.cards = {};
  } catch (err) {
    $app.innerHTML = shell("", `<div class="page" style="color:var(--red)">${esc(err.message)}</div>`);
    return;
  }
  // `manageable` only exists in the list payload; a failed-generation page needs
  // it to decide whether to offer 重试生成 (a shared course must not show it and
  // then eat a 403). Only fetched for non-ready courses, so study pages pay nothing.
  state.courseManageable = true;
  if (state.course?.status && state.course.status.stage !== "ready") {
    const list = await api("/api/courses").catch(() => []);
    const mine = Array.isArray(list) ? list.find((c) => c.id === cid) : null;
    state.courseManageable = !!mine && mine.manageable !== false;
  }
  drawCoursePage();
}

function saveProgress() {
  const p = state.progress || { read: [], cards: {} };
  const total = (state.course?.lesson?.sentences || []).length;
  const payload = {
    read: p.read,
    cards: p.cards,
    learned_percent: total ? Math.round((p.read.length / total) * 100) : 0,
  };
  const cid = state.course.meta.id;
  api(`/api/courses/${cid}/progress`, { method: "POST", body: JSON.stringify(payload) }).catch(() => {});
}

/* ------- calibration: global offset + per-sentence time overrides ------- */

function calibratedSentences() {
  const lesson = state.course?.lesson;
  const cal = state.course?.calibration || { global_offset: 0, overrides: {}, text_edits: {} };
  const off = parseFloat(cal.global_offset) || 0;
  const ovr = cal.overrides || {};
  const edits = cal.text_edits || {};
  // deleted_sentences is course-wide (not per-user), returned by GET /courses/{id}
  const hidden = new Set((state.course?.deleted_sentences || []).map((x) => String(x.id)));
  return (lesson?.sentences || []).map((s) => {
    const o = ovr[String(s.id)];
    return {
      ...s,
      text: edits[String(s.id)] ?? s.text,          // manual text correction
      start: o ? o.start : s.start + off,
      end: o ? o.end : s.end + off,
      edited: edits[String(s.id)] !== undefined,
      deleted: hidden.has(String(s.id)),             // hidden course-wide
    };
  });
}

async function saveCalibration() {
  const cal = state.course.calibration;
  await api(`/api/courses/${state.course.meta.id}/calibration`, {
    method: "POST",
    body: JSON.stringify({
      global_offset: cal.global_offset,
      overrides: cal.overrides,
      text_edits: cal.text_edits || {},
    }),
  });
}

function drawCoursePage() {
  const { meta, status, lesson } = state.course;
  const stageNames = {
    downloading: "下载视频", uploaded: "等待生成", transcribing: "语音转写",
    subtitles: "内嵌字幕", ocr: "OCR 硬字幕", channels: "通道处理",
    aligning: "对齐融合", generating: "翻译与精讲",
    error: "生成失败", cancelled: "已取消",
  };
  if (status.stage !== "ready") {
    // error / cancelled never advance by themselves: no spinner, no polling —
    // show the reason plus a way out (retry for owners, back to library for all)
    const failed = TERMINAL_STAGES.includes(status.stage);  // i.e. error / cancelled
    if (failed) {
      const cancelled = status.stage === "cancelled";
      const canManage = state.courseManageable !== false;
      $app.innerHTML = shell("", `
      <div class="page" style="max-width:640px;margin:0 auto;padding-top:clamp(40px,10vh,100px)">
        <div class="gen-card">
          <h2 style="margin:0 0 6px;text-align:left">${esc(meta.title)}</h2>
          <div class="gen-sub">${meta.kind === "audio" ? "音频" : "视频"}课程</div>
          <div class="gen-fail">
            <b>${cancelled ? "已取消" : "生成失败"}</b>
            ${status.detail ? `<div class="gen-fail-detail">${esc(status.detail)}</div>` : ""}
          </div>
          <div class="form-actions" style="justify-content:center">
            ${canManage ? `<button class="primary" id="btn-retry">重试生成</button>` : ""}
            <a href="#/courses" class="gen-back" style="align-self:center">← 返回课程库</a>
          </div>
        </div>
      </div>`);
      const retry = document.getElementById("btn-retry");
      if (retry) {
        retry.onclick = async () => {
          retry.disabled = true;
          try {
            // empty object body: the backend requires JSON and picks the
            // channels / align base from meta + material defaults
            await api(`/api/courses/${meta.id}/generate`, {
              method: "POST", body: JSON.stringify({}),
            });
            toast("已开始重新生成");
            renderCourse(meta.id);
          } catch (err) {
            retry.disabled = false;
            toast(err.message);
          }
        };
      }
      return;
    }
    const working = ["downloading", "transcribing", "subtitles", "ocr", "aligning", "generating", "channels"].includes(status.stage);
    const pct = Math.round((status.progress || 0) * 100);
    const stageOrder = ["downloading", "uploaded", "transcribing", "subtitles", "ocr", "channels", "aligning", "generating"];
    const cur = stageNames[status.stage] || status.stage;
    const curIdx = stageOrder.indexOf(status.stage);
    $app.innerHTML = shell("", `
      <div class="page gen-split">
        <div class="gen-left">
          <div class="gen-card">
            <h2 style="margin:0 0 6px;text-align:left">${esc(meta.title)}</h2>
            <div class="gen-sub">${meta.kind === "audio" ? "音频" : "视频"}课程 · 生成中</div>
            <div class="progressbar gen-bar"><div style="width:${pct}%"></div></div>
            <div class="gen-status">
              <span class="spinner"></span>
              <span><b>${cur}</b> — ${esc(status.detail || "")} <b class="gen-pct">${pct}%</b></span>
            </div>
            ${working ? `
            <div class="gen-steps">
              ${stageOrder.filter((s) => s !== "uploaded").map((s, i) => `
                <span class="gen-step ${i < curIdx ? "done" : s === status.stage ? "now" : ""}">${stageNames[s]}</span>`).join(" → ")}
            </div>` : `
            <div class="form-actions" style="justify-content:center">
              <button class="primary" onclick="location.reload()">刷新状态</button>
            </div>`}
            <div class="form-actions" style="justify-content:center;margin-top:14px">
              ${working ? `<button id="btn-cancel-gen">取消生成</button>` : ""}
              <a href="#/courses" class="gen-back" style="align-self:center">← 返回课程库</a>
            </div>
          </div>
        </div>
        <div class="gen-right run-log">
          <div class="run-log-head">
            <span>运行日志</span>
            <div class="gen-log-tools">
              <span class="gen-log-hint">实时推送（SSE）</span>
              <button id="gen-log-clear" title="仅清空本页显示，不影响服务端日志">清屏</button>
            </div>
          </div>
          <div class="run-log-body" id="gen-log">
            <div class="run-log-empty">生成开始后，这里会打印每个阶段的进度。</div>
          </div>
        </div>
      </div>`);
    if (working) {
      const cancelGenBtn = document.getElementById("btn-cancel-gen");
      if (cancelGenBtn) {
        cancelGenBtn.onclick = async () => {
          cancelGenBtn.disabled = true;
          try {
            await api(`/api/courses/${meta.id}/cancel`, { method: "POST" });
            toast("已发送取消，正在停止…");
          } catch (err) {
            cancelGenBtn.disabled = false;
            toast(err.message);
          }
        };
      }
      clearInterval(state.pollTimer);
      state.pollTimer = setInterval(async () => {
        const st = await api(`/api/courses/${meta.id}`).catch(() => null);
        if (!st || !st.status) return;
        if (TERMINAL_STAGES.includes(st.status.stage)) {
          // stop the timer and re-render: ready -> study view,
          // error/cancelled -> the failure card above (no endless spinner)
          clearInterval(state.pollTimer);
          clearInterval(state.runlogTimer);
          renderCourse(meta.id);
          return;
        }
        // live-update in place without re-rendering the whole shell
        const bar = document.querySelector(".gen-bar > div");
        const pctEl = document.querySelector(".gen-pct");
        const stEl = document.querySelector(".gen-status span:last-child");
        if (bar) bar.style.width = Math.round((st.status.progress || 0) * 100) + "%";
        if (pctEl) pctEl.textContent = Math.round((st.status.progress || 0) * 100) + "%";
        if (stEl) stEl.innerHTML = `<b>${stageNames[st.status.stage] || st.status.stage}</b> — ${esc(st.status.detail || "")} <b class="gen-pct">${Math.round((st.status.progress || 0) * 100)}%</b>`;
      }, 3000);
      // ---- run log: SSE live tail, auto-stick to bottom ----
      // The server streams the active run; EventSource reconnects by itself.
      // Fallback to polling only when the browser has no EventSource.
      const logEl = document.getElementById("gen-log");
      let lastSeq = 0;
      // backend levels are info / warn / error -> .run-log-row.ok|fail|warn
      const levelClass = (level) => {
        if (level === "error") return " fail";
        if (level === "warn") return " warn";
        return "";
      };
      const appendRunlogEntries = (entries) => {
        if (!entries.length) return;
        const stick = logEl.scrollHeight - logEl.scrollTop - logEl.clientHeight < 40;
        const empty = logEl.querySelector(".run-log-empty");
        if (empty) empty.remove();
        for (const e of entries) {
          const div = document.createElement("div");
          div.className = `run-log-row${levelClass(e.level)}`;
          const t = (e.ts || "").slice(11, 19);
          const pct = e.progress != null ? ` (${Math.round(e.progress * 100)}%)` : "";
          div.textContent = `[${t}] ${e.message || ""}${pct}`;
          logEl.appendChild(div);
        }
        while (logEl.children.length > 1000) logEl.removeChild(logEl.firstChild);
        if (stick) logEl.scrollTop = logEl.scrollHeight;
      };
      const pollRunlog = async () => {
        if (!logEl.isConnected) { clearInterval(state.runlogTimer); return; }
        try {
          const data = await api(`/api/courses/${meta.id}/runlog?after=${lastSeq}`);
          appendRunlogEntries(data.entries || []);
          lastSeq = data.last_seq || lastSeq;
        } catch (err) { /* transient — next tick retries */ }
      };
      const connectRunlog = () => {
        if (!window.EventSource) {
          clearInterval(state.runlogTimer);
          state.runlogTimer = setInterval(pollRunlog, 2500);
          pollRunlog();
          return;
        }
        if (state.runlogES) state.runlogES.close();
        const es = new EventSource(
          `/api/courses/${encodeURIComponent(meta.id)}/runlog/stream?after=${lastSeq}`);
        state.runlogES = es;
        es.addEventListener("log", (ev) => {
          let data;
          try { data = JSON.parse(ev.data); } catch { return; }
          appendRunlogEntries(data.entries || []);
          lastSeq = data.last_seq || lastSeq;
        });
        es.addEventListener("done", () => {
          es.close();
          if (state.runlogES === es) state.runlogES = null;
        });
      };
      // Clear only the rendered DOM — lastSeq is deliberately left untouched so
      // the next SSE frame keeps appending new lines instead of replaying history.
      const genLogClearBtn = document.getElementById("gen-log-clear");
      if (genLogClearBtn) {
        genLogClearBtn.onclick = () => {
          logEl.innerHTML = `<div class="run-log-empty">屏幕已清空（服务端日志仍在）</div>`;
        };
      }
      clearInterval(state.runlogTimer);
      connectRunlog();

    }
    return;
  }

  const isAudio = meta.kind === "audio";
  const mediaUrl = `/media/${meta.id}/file`;
  // downloaded CC tracks (material sidecars) — shown as a real subtitle track
  const nativeSubs = (state.course?.subtitles || []).length > 0;
  const subSrc = `/api/courses/${encodeURIComponent(meta.id)}/subtitles.vtt`;
  const sentences = calibratedSentences();
  const rawSentences = lesson.sentences || [];

  $app.innerHTML = `
  <div class="course-page">
    <div class="cp-top">
      <a class="back" href="#/courses">←</a>
      <div class="cp-title">${esc(meta.title)}</div>
      <button id="ctl-deleted" class="deleted-link" hidden title="查看/恢复已删除的句子">🗑 已删除 <span id="deleted-n">0</span></button>
      <a href="#/courses" class="cp-home" title="返回课程库">📚</a>
    </div>
    <div class="cp-body">
      <div class="cp-left">
        <div class="player-wrap" id="player-wrap">
          ${isAudio
            ? `<div class="audio-ph" style="align-self:center"><div class="ph-wave">〰〰〰🎶〰〰〰</div>${esc(meta.title)}<br><audio id="player" src="${mediaUrl}" controls style="margin-top:14px"></audio></div>`
            : `<video id="player" src="${mediaUrl}" controls playsinline>
                 ${nativeSubs ? `<track kind="subtitles" srclang="en" label="双语字幕" src="${subSrc}" default>` : ""}
               </video>
               <div class="player-subtitle" id="player-subtitle" hidden></div>`}
        </div>
        <div class="cp-controls">
          <button id="ctl-prev" title="上一句" aria-label="上一句">⏮</button>
          <button id="ctl-ab" title="A-B 循环" aria-label="A-B 循环">A-B</button>
          <button id="ctl-follow" title="字幕跟随开关" aria-label="字幕跟随开关">不跟随</button>
          <button id="ctl-sub" title="视频画面字幕开关" aria-label="视频画面字幕开关" class="on">字幕</button>
          <button id="ctl-goto" title="跳到当前播放的句子" aria-label="跳到当前播放的句子">⤓ 当前句</button>
          <div class="speed-group">
            ${["0.75", "1", "1.25", "1.5"].map((v) =>
              `<button data-speed="${v}" class="${v === "1" ? "on" : ""}">${v}x</button>`).join("")}
          </div>
        </div>
      </div>
      <div class="cp-splitter" id="cp-splitter" title="拖动调整左右宽度（25%~70%），双击恢复默认"></div>
      <div class="cp-right">
        <div class="tabs">
          <button data-tab="read" class="active">精读全文</button>
          <button data-tab="cards">生词卡</button>
          <button data-tab="express">表达·词汇</button>
          <button data-tab="hard">长难句</button>
          <button data-tab="shadow">跟读</button>
        </div>
        <div class="tab-panel" id="tab-panel" data-tab="read"></div>
      </div>
    </div>
  </div>`;

  const player = document.getElementById("player");
  player.preload = "metadata";

  // ---- split-pane drag (25%~70%, persisted, dblclick resets) ----
  const splitter = document.getElementById("cp-splitter");
  if (splitter) {
    const cpLeft = document.querySelector(".cp-left");
    const cpBody = document.querySelector(".cp-body");
    const SPLIT_KEY = "cp_split_ratio";
    const savedRatio = parseFloat(localStorage.getItem(SPLIT_KEY) || "0");
    if (savedRatio >= 0.25 && savedRatio <= 0.7) {
      cpLeft.style.width = (savedRatio * 100).toFixed(2) + "%";
    }
    let dragging = false;
    const applyDrag = (clientX) => {
      const rect = cpBody.getBoundingClientRect();
      if (rect.width <= 0) return;
      const ratio = Math.min(0.7, Math.max(0.25, (clientX - rect.left) / rect.width));
      cpLeft.style.width = (ratio * 100).toFixed(2) + "%";
    };
    splitter.addEventListener("pointerdown", (e) => {
      dragging = true;
      splitter.classList.add("dragging");
      splitter.setPointerCapture(e.pointerId);
      document.body.style.cursor = "col-resize";
      e.preventDefault();
    });
    splitter.addEventListener("pointermove", (e) => {
      if (dragging) applyDrag(e.clientX);
    });
    const endDrag = () => {
      if (!dragging) return;
      dragging = false;
      splitter.classList.remove("dragging");
      document.body.style.cursor = "";
      const ratio = parseFloat(cpLeft.style.width) / 100;
      if (ratio >= 0.25 && ratio <= 0.7) localStorage.setItem(SPLIT_KEY, String(ratio));
    };
    splitter.addEventListener("pointerup", endDrag);
    splitter.addEventListener("pointercancel", endDrag);
    splitter.addEventListener("dblclick", () => {
      cpLeft.style.width = "";           // back to the CSS clamp() default
      localStorage.removeItem(SPLIT_KEY);
    });
  }

  const vocabIndex = buildVocabIndex(lesson);

  // Playback state must exist before any tab body renders: the calibration
  // toolbar inside each tab reads activeId, and a TDZ ReferenceError there
  // aborts drawCoursePage (no highlight, no controls wired).
  let activeId = -1;
  let follow = true;   // 精读全文默认跟随播放自动滚动

  // ---- tabs ----
  const panels = { read: renderReadTab, cards: renderCardsTab, express: renderExpressTab, hard: renderHardTab, shadow: renderShadowTab };

  // Switching tabs must start the new tab at its top. Desktop scrolls the
  // .tab-panel itself; on phones the stacked layout scrolls .cp-body, whose
  // offset otherwise carries over and drops the new tab mid-list.
  function resetTabScroll() {
    const panel = document.getElementById("tab-panel");
    if (panel) panel.scrollTop = 0;
    const cpBody = document.querySelector(".cp-body");
    const tabs = document.querySelector(".tabs");
    if (cpBody && tabs && cpBody.scrollHeight > cpBody.clientHeight + 4) {
      const delta = tabs.getBoundingClientRect().top - cpBody.getBoundingClientRect().top;
      if (delta < 0) cpBody.scrollTop += delta;   // pull the tab strip to the top
    }
  }

  document.querySelectorAll(".tabs button").forEach((btn) => {
    btn.onclick = () => {
      document.querySelectorAll(".tabs button").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      state.tab = btn.dataset.tab;
      // tab key is kept on the panel for any per-tab CSS hooks
      document.getElementById("tab-panel").dataset.tab = state.tab;
      panels[state.tab]();
      resetTabScroll();
    };
  });
  const deletedBtn = document.getElementById("ctl-deleted");
  const deletedN = document.getElementById("deleted-n");
  function updateDeletedBtn() {
    const n = (state.course.deleted_sentences || []).length;
    if (deletedBtn) deletedBtn.hidden = n === 0;
    if (deletedN) deletedN.textContent = n;
  }
  if (deletedBtn) deletedBtn.onclick = () => openDeletedDialog();
  updateDeletedBtn();
  renderReadTab();

  // ---- playback sync ----
  let showSubs = true;
  function nativeTrack() {
    return player.textTracks && player.textTracks[0] ? player.textTracks[0] : null;
  }
  function setNativeSubs(on) {
    const track = nativeTrack();
    if (track) track.mode = on ? "showing" : "hidden";
  }
  function updatePlayerSubtitle() {
    const el = document.getElementById("player-subtitle");
    if (!el) return;
    // a downloaded CC track renders itself over the video; the lesson-text
    // overlay is only the fallback for courses without one
    if (nativeSubs || !showSubs) { el.hidden = true; return; }
    const t = player.currentTime;
    const cur = sentences.find((s) => t >= s.start && t < s.end);
    if (!cur) { el.hidden = true; return; }
    el.innerHTML = `<span class="ps-en">${esc(cur.text)}</span>`
      + (cur.translation ? `<span class="ps-tr">${esc(cur.translation)}</span>` : "");
    el.hidden = false;
  }
  const subBtn = document.getElementById("ctl-sub");
  if (subBtn) {
    subBtn.classList.toggle("on", showSubs);
    subBtn.onclick = () => {
      showSubs = !showSubs;
      subBtn.classList.toggle("on", showSubs);
      setNativeSubs(showSubs);
      updatePlayerSubtitle();
    };
  }
  if (nativeSubs) {
    setNativeSubs(showSubs);
    player.addEventListener("loadedmetadata", () => setNativeSubs(showSubs));
  }
  player.addEventListener("seeked", updatePlayerSubtitle);
  updatePlayerSubtitle();
  player.addEventListener("timeupdate", () => {
    handleAbLoop(player);
    updatePlayerSubtitle();
    const t = player.currentTime;
    const idx = findSentenceAt(t, sentences);
    if (idx !== null && idx !== activeId) {
      activeId = idx;
      highlightSentence(idx);
      if (follow && state.tab === "read") {
        const el = document.querySelector(`.sent[data-idx="${idx}"]`);
        if (el) el.scrollIntoView({ block: "center", behavior: "smooth" });
      }
    }
  });

  document.getElementById("ctl-prev").onclick = () => {
    const idx = findSentenceAt(player.currentTime, sentences);
    if (idx !== null && sentences[idx].start < player.currentTime - 0.5) {
      player.currentTime = sentences[idx].start;
    } else if (idx !== null && idx > 0) {
      player.currentTime = sentences[idx - 1].start;
    }
    player.play();
  };

  const followBtn = document.getElementById("ctl-follow");
  // reflect the default-on state (the markup ships with the off label)
  followBtn.textContent = follow ? "跟随中" : "不跟随";
  followBtn.classList.toggle("on", follow);
  followBtn.onclick = () => {
    follow = !follow;
    followBtn.textContent = follow ? "跟随中" : "不跟随";
    followBtn.classList.toggle("on", follow);
    if (follow && activeId >= 0) {
      const el = document.querySelector(`.sent[data-idx="${activeId}"]`);
      if (el) el.scrollIntoView({ block: "center", behavior: "smooth" });
    }
  };

  document.getElementById("ctl-goto").onclick = () => {
    if (activeId >= 0) {
      const el = document.querySelector(`.sent[data-idx="${activeId}"]`);
      if (el) {
        el.scrollIntoView({ block: "center", behavior: "smooth" });
        el.classList.add("flash");
        setTimeout(() => el.classList.remove("flash"), 1200);
      }
    } else {
      toast("请先播放视频");
    }
  };

  const abBtn = document.getElementById("ctl-ab");
  abBtn.onclick = () => {
    if (!state.abLoop) {
      state.abLoop = { a: player.currentTime };
      abBtn.textContent = "A✓-B";
      abBtn.classList.add("on");
      toast("已标记 A 点，再次点击标记 B 点开始循环");
    } else if (state.abLoop.b === undefined) {
      let b = player.currentTime;
      if (b <= state.abLoop.a) b = state.abLoop.a + 3;
      state.abLoop.b = b;
      abBtn.textContent = "循环中";
      player.currentTime = state.abLoop.a;
      player.play();
    } else {
      state.abLoop = null;
      abBtn.textContent = "A-B";
      abBtn.classList.remove("on");
    }
  };

  function handleAbLoop(pl) {
    if (state.abLoop && state.abLoop.b !== undefined && pl.currentTime >= state.abLoop.b) {
      pl.currentTime = state.abLoop.a;
    }
  }

  document.querySelectorAll("[data-speed]").forEach((btn) => {
    btn.onclick = () => {
      player.playbackRate = parseFloat(btn.dataset.speed);
      document.querySelectorAll("[data-speed]").forEach((b) => b.classList.remove("on"));
      btn.classList.add("on");
    };
  });

  window.__jumpTo = (sec) => {
    player.currentTime = sec;
    player.play();
    document.querySelector(".cp-left").scrollIntoView({ behavior: "smooth" });
  };
  window.__playRange = (start, end, rate) => playRange(start, end, rate);

  function playRange(start, end, rate) {
    if (player.__rangeTick) player.removeEventListener("timeupdate", player.__rangeTick);
    player.playbackRate = rate || 1;
    let armed = false;
    const tick = () => {
      if (player.__rangeTick !== tick) return;
      if (!armed || player.currentTime < end) return;
      player.pause();
      player.removeEventListener("timeupdate", tick);
      player.__rangeTick = null;
    };
    const arm = () => { armed = true; };
    player.__rangeTick = tick;
    player.currentTime = start;
    const started = player.play();
    if (started && typeof started.catch === "function") started.catch(() => {});
    player.addEventListener("timeupdate", tick);
    // Arm the stop check only once the seek has landed. Reading currentTime
    // before that can still return the pre-seek position, which made the first
    // click of a shadowing sentence pause immediately.
    if (player.seeking) player.addEventListener("seeked", arm, { once: true });
    else arm();
    setTimeout(() => { if (player.__rangeTick === tick) arm(); }, 400);
  }

  function highlightSentence(idx) {
    document.querySelectorAll(".sent.active").forEach((el) => el.classList.remove("active"));
    const el = document.querySelector(`.sent[data-idx="${idx}"]`);
    if (el) el.classList.add("active");
  }

  /* ---- per-sentence calibration / text correction (shared by every tab) ---- */
  async function calibrateSentence(sid) {
    const cur = calibratedSentences().find((s) => s.id === sid);
    const raw = rawSentences.find((s) => s.id === sid);
    if (!cur || !raw) { toast("找不到这句的原始数据"); return; }
    const picked = await calibrationDialog(
      `校准第 ${sid + 1} 句`, cur.start, cur.end,
      player.duration || 0, player.currentTime || 0);
    if (!picked) return;
    const cal = state.course.calibration;
    cal.overrides[String(sid)] = picked;
    try {
      await saveCalibration();
    } catch (e) {
      toast("保存失败: " + e.message);
      return;
    }
    const list = calibratedSentences();
    sentences.splice(0, sentences.length, ...list);
    panels[state.tab]();
    toast(`第 ${sid + 1} 句已校准为 ${fmtTime(picked.start)} → ${fmtTime(picked.end)} ✓`);
  }

  function saveSentenceText(sid, value) {
    const cal = state.course.calibration;
    if (!cal.text_edits) cal.text_edits = {};
    const val = (value || "").trim();
    if (val) cal.text_edits[String(sid)] = val;
    else delete cal.text_edits[String(sid)];   // empty -> revert
    saveCalibration().catch((e) => toast("保存失败: " + e.message));
    const list = calibratedSentences();
    sentences.splice(0, sentences.length, ...list);
    panels[state.tab]();
    toast(val ? `第 ${sid + 1} 句文本已修正 ✓` : `第 ${sid + 1} 句已还原 ✓`);
  }

  function sentenceActionsHtml(sid) {
    return `
      <div class="s-actions">
        <div class="s-tools">
          <button class="s-cal" data-cal="${sid}" title="设置这句的开始和结束时间">⏱ 校准此句</button>
          <button class="s-edit" data-edit="${sid}" title="手动修正这句的文字">✎ 修正文字</button>
          <button class="s-del" data-delsent="${sid}" title="删除这句（从精读/长难句/跟读隐藏）">🗑 删除</button>
        </div>
        <div class="s-editbox" style="display:none">
          <textarea rows="2" placeholder="修正这句话的文本（合并拆错的句子、改错别字）">${esc(sentences[sid]?.text || "")}</textarea>
          <div style="display:flex;gap:8px;margin-top:6px">
            <button class="primary edit-save" data-save="${sid}">保存</button>
            <button class="edit-cancel">取消</button>
          </div>
        </div>
      </div>`;
  }

  async function applyDeletedResult(res) {
    state.course.deleted_sentences = res.deleted_sentences || [];
    const list = calibratedSentences();
    sentences.splice(0, sentences.length, ...list);
    panels[state.tab]();
    updateDeletedBtn();
  }

  async function deleteSentenceGlobal(sid) {
    try {
      const res = await api(`/api/courses/${state.course.meta.id}/sentences/${sid}/delete`,
                            { method: "POST" });
      await applyDeletedResult(res);
      toast(`第 ${sid + 1} 句已删除`);
    } catch (e) {
      toast(e.message);
    }
  }

  async function restoreSentenceGlobal(sid) {
    try {
      const res = await api(`/api/courses/${state.course.meta.id}/sentences/${sid}/restore`,
                            { method: "POST" });
      await applyDeletedResult(res);
      toast("已恢复");
    } catch (e) {
      toast(e.message);
    }
  }

  async function restoreAllSentences() {
    try {
      const res = await api(`/api/courses/${state.course.meta.id}/sentences/restore-all`,
                            { method: "POST" });
      await applyDeletedResult(res);
      toast("已全部恢复默认");
    } catch (e) {
      toast(e.message);
    }
  }

  function openDeletedDialog() {
    const renderDialog = () => {
      document.querySelectorAll(".cal-overlay").forEach((el) => el.remove());
      const items = (state.course.deleted_sentences || [])
        .slice().sort((a, b) => Number(a.id) - Number(b.id));
      const overlay = document.createElement("div");
      overlay.className = "cal-overlay";
      overlay.innerHTML = `
        <div class="cal-panel share-panel" style="width:min(560px,94%)">
          <div class="cal-head"><b>已删除的句子</b><button class="cal-close" title="关闭">✕</button></div>
          <div class="share-hint">删除是全局的：所有用户都看不到这些句子。可单独恢复，也可全部恢复默认。</div>
          <div class="deleted-list">
            ${items.length ? items.map((it) => `
              <div class="deleted-item">
                <div class="deleted-meta">⏱ ${fmtTime(it.start)} → ${fmtTime(it.end)}</div>
                <div class="deleted-text">${esc(it.text || "")}</div>
                <button class="deleted-restore" data-restore="${esc(it.id)}">恢复</button>
              </div>`).join("") : `<div class="panel-empty">没有已删除的句子</div>`}
          </div>
          <div class="form-actions" style="margin-top:14px">
            <button class="primary deleted-restore-all" ${items.length ? "" : "disabled"}>全部恢复默认</button>
            <button class="cal-close" style="flex-shrink:0">关闭</button>
          </div>
        </div>`;
      overlay.addEventListener("click", (e) => {
        if (e.target === overlay || e.target.closest(".cal-close")) overlay.remove();
      });
      overlay.querySelectorAll("[data-restore]").forEach((btn) => {
        btn.onclick = async () => {
          await restoreSentenceGlobal(btn.dataset.restore);
          if (!(state.course.deleted_sentences || []).length) { overlay.remove(); return; }
          renderDialog();
        };
      });
      const all = overlay.querySelector(".deleted-restore-all");
      if (all && !all.disabled) all.onclick = async () => {
        await restoreAllSentences();
        overlay.remove();
      };
      document.body.appendChild(overlay);
      wireDialog(overlay, "已删除的句子");
    };
    renderDialog();
  }

  function wireSentenceActions(root) {
    root.querySelectorAll("[data-cal]").forEach((btn) => {
      btn.onclick = (e) => { e.stopPropagation(); calibrateSentence(+btn.dataset.cal); };
    });
    root.querySelectorAll("[data-delsent]").forEach((btn) => {
      btn.onclick = (e) => {
        e.stopPropagation();
        const sid = +btn.dataset.delsent;
        confirmDialog("删除此句", `确定删除第 ${sid + 1} 句？所有用户都将看不到它，可在「🗑 已删除」里恢复。`, () => deleteSentenceGlobal(sid));
      };
    });
    root.querySelectorAll("[data-edit]").forEach((btn) => {
      btn.onclick = (e) => {
        e.stopPropagation();
        const box = btn.closest(".s-actions").querySelector(".s-editbox");
        box.style.display = box.style.display === "none" ? "block" : "none";
      };
    });
    root.querySelectorAll(".s-actions .edit-cancel").forEach((btn) => {
      btn.onclick = (e) => {
        e.stopPropagation();
        btn.closest(".s-actions").querySelector(".s-editbox").style.display = "none";
      };
    });
    root.querySelectorAll(".s-actions .edit-save").forEach((btn) => {
      btn.onclick = (e) => {
        e.stopPropagation();
        const ta = btn.closest(".s-actions").querySelector("textarea");
        saveSentenceText(+btn.dataset.save, ta.value);
      };
    });
  }

  function renderReadTab() {
    const panel = document.getElementById("tab-panel");
    const visible = sentences.filter((s) => !s.deleted);
    panel.innerHTML = visible.length ? visible.map((s) => {
      const read = state.progress.read.includes(s.id);
      const flags = [];
      if (s.edited) flags.push(`<span class="s-flags flag-embedded" title="已手动修正">✎ 已修正</span>`);
      if (s.uncertain) flags.push(`<span class="s-flags flag-uncertain" title="字幕轨与转写不一致，建议对照原声确认">⚠ 不确定</span>`);
      if (s.source === "subtitle" && !s.uncertain) flags.push(`<span class="s-flags flag-embedded" title="取自平台下载的字幕轨">平台字幕</span>`);
      if (s.source === "embedded" && !s.uncertain) flags.push(`<span class="s-flags flag-embedded" title="取自内嵌字幕轨">内嵌字幕</span>`);
      if (s.source === "OCR" && !s.uncertain) flags.push(`<span class="s-flags flag-embedded" title="取自画面 OCR 字幕">OCR 字幕</span>`);
      if (s.source === "arbitrated" && !s.uncertain) flags.push(`<span class="s-flags flag-embedded" title="字幕与转写由模型仲裁合并">已仲裁</span>`);
      return `
      <div class="sent ${s.lang === "zh" ? "zh" : ""}" data-idx="${s.id}">
        <span class="s-time">${fmtTime(s.start)} → ${fmtTime(s.end)}${flags.join("")}${read ? " ✓" : ""}</span>
        <div class="s-text" lang="${s.lang === "zh" ? "zh-CN" : "en"}">${markVocab(s.text, s.lang, vocabIndex)}</div>
        ${s.translation ? `<div class="s-trans">${esc(s.translation)}</div>` : ""}
        ${s.grammar ? `<div class="s-grammar">语法: ${esc(s.grammar)}</div>` : ""}
        ${sentenceActionsHtml(s.id)}
      </div>`;
    }).join("") : `<div class="panel-empty">所有句子都已删除</div>`;

    panel.querySelectorAll(".sent").forEach((el) => {
      el.onclick = (e) => {
        if (e.target.closest(".vmark") || e.target.closest(".s-actions")) return;
        const idx = parseInt(el.dataset.idx, 10);
        player.currentTime = sentences[idx].start;
        player.play();
        if (!state.progress.read.includes(idx)) {
          state.progress.read.push(idx);
          saveProgress();
        }
      };
    });
    wireSentenceActions(panel);
    // re-apply the highlight after a re-render, otherwise it disappears on
    // tab switches / text edits while playback continues
    if (activeId >= 0) highlightSentence(activeId);
  }

  function renderCardsTab() {
    const panel = document.getElementById("tab-panel");
    const vocab = lesson.vocabulary || [];
    if (!vocab.length) { panel.innerHTML = `<div class="panel-empty">本课程暂无生词数据</div>`; return; }
    const order = shuffle([...vocab.keys()]);
    panel.innerHTML = `
      <div style="margin-bottom:12px;color:var(--ink-2);font-size:13px">
        点击卡片翻面 · 底部按钮标记认识/不认识
      </div>
      <div class="card-grid">${order.map((vi) => cardHtml(vocab[vi], vi)).join("")}</div>`;

    panel.querySelectorAll(".lcard").forEach((card) => {
      card.onclick = (e) => {
        if (e.target.closest("a,button,.s-actions")) return;
        card.classList.toggle("flipped");
      };
    });
    panel.querySelectorAll("[data-mark]").forEach((btn) => {
      btn.onclick = (e) => {
        e.stopPropagation();
        const card = btn.closest(".lcard");
        const term = card.dataset.term;
        state.progress.cards[term] = btn.dataset.mark;
        saveProgress();
        card.classList.remove("flipped");
        btn.classList.add(btn.dataset.mark === "known" ? "mark-known" : "mark-unknown");
      };
    });
    panel.querySelectorAll("[data-speak]").forEach((b) => {
      b.onclick = (e) => { e.stopPropagation(); speak(b.dataset.speak); };
    });
    panel.querySelectorAll(".jump").forEach((a) => {
      a.onclick = (e) => { e.preventDefault(); window.__jumpTo(sentences[+a.dataset.sid].start); };
    });
    wireSentenceActions(panel);
  }

  // speak an English word/phrase with the browser's built-in TTS
  function speak(text) {
    if (!("speechSynthesis" in window) || !text) return;
    speechSynthesis.cancel();
    const u = new SpeechSynthesisUtterance(text);
    u.lang = "en-US";
    u.rate = 0.9;
    speechSynthesis.speak(u);
  }

  function cardHtml(v, vi) {
    const known = state.progress.cards[v.term];
    return `
    <div class="lcard" data-term="${esc(v.term)}">
      <div class="face front">
        <div class="term">${esc(v.term)}<span class="pos">${esc(v.pos || "")}</span>
          <button class="speak-btn" data-speak="${esc(v.term)}" title="朗读发音" aria-label="朗读发音">🔊</button></div>
        <div class="phon">${esc(v.phonetic || "")}</div>
        <div class="def" style="visibility:hidden"></div>
        <div class="lcard-actions">
          <button data-mark="unknown" class="${known === "unknown" ? "mark-unknown" : ""}">不认识</button>
          <button data-mark="known" class="${known === "known" ? "mark-known" : ""}">认识</button>
        </div>
      </div>
      <div class="face back">
        <div class="def">${esc(v.definition || "")}</div>
        <div class="ex">${markVocab(v.example || "", "en", vocabIndex)}</div>
      </div>
    </div>`;
  }

  function renderExpressTab() {
    const panel = document.getElementById("tab-panel");
    const expr = lesson.expressions || [];
    const dom = lesson.domain || [];
    const cult = lesson.culture || [];
    const item = (x) => {
      const sid = (x.sentenceIds || [])[0];
      const s = sid !== undefined && sentences[sid] ? sentences[sid] : null;
      const phrase = x.phrase || x.term || x.topic || "";
      return `
      <div class="hs-card">
        <div class="hs-orig">${esc(phrase)}${phrase ? ` <button class="speak-btn" data-speak="${esc(phrase)}" title="朗读发音" aria-label="朗读发音">🔊</button>` : ""}</div>
        <div class="hs-structure">${esc(x.meaning || x.explanation || x.note || "")}</div>
        ${x.usage ? `<div class="hs-breakdown">${esc(x.usage)}</div>` : ""}
        ${s ? `<div class="hs-jump"><span class="hs-snip">${esc(s.text.slice(0, 60))}</span></div>` : ""}
      </div>`;
    };
    panel.innerHTML = `
      <div class="section-title">💬 口语表达</div>
      ${expr.length ? expr.map((x) => item(x)).join("") : `<div class="panel-empty">暂无</div>`}
      <div class="section-title">⚖ 行业词汇</div>
      ${dom.length ? dom.map((x) => item(x)).join("") : `<div class="panel-empty">暂无</div>`}
      <div class="section-title">🌍 文化背景</div>
      ${cult.length ? cult.map((x) => item(x)).join("") : `<div class="panel-empty">暂无</div>`}`;
    panel.querySelectorAll("[data-speak]").forEach((b) => {
      b.onclick = (e) => { e.stopPropagation(); speak(b.dataset.speak); };
    });
    panel.querySelectorAll(".jump").forEach((a) => {
      a.onclick = (e) => { e.preventDefault(); window.__jumpTo(sentences[+a.dataset.sid].start); };
    });
    wireSentenceActions(panel);
  }

  function renderHardTab() {
    const panel = document.getElementById("tab-panel");
    const hs = (lesson.hardSentences || []).filter((h) => {
      const s = sentences[h.sentenceId];
      return s && !s.deleted;
    });
    if (!hs.length) { panel.innerHTML = `<div class="panel-empty">本课程暂无长难句拆解</div>`; return; }
    // Same sentence-row markup as 精读全文: time → text → translation → notes →
    // play → calibrate/delete, so the three study tabs feel like one reader.
    panel.innerHTML = hs.map((h) => {
      const s = sentences[h.sentenceId] || {};
      const read = state.progress.read.includes(h.sentenceId);
      return `
      <div class="sent" data-idx="${h.sentenceId}">
        <span class="s-time">${fmtTime(s.start)} → ${fmtTime(s.end)}${read ? " ✓" : ""}</span>
        <div class="s-text" lang="en">${markVocab(s.text || "", "en", vocabIndex)}</div>
        ${s.translation ? `<div class="s-trans">${esc(s.translation)}</div>` : ""}
        <div class="s-grammar">结构: ${esc(h.structure || "")}</div>
        ${h.breakdown ? `<div class="s-trans">${esc(h.breakdown)}</div>` : ""}
        <div class="hs-jump"><a class="jump jump-btn" data-sid="${h.sentenceId}" href="#">▶ 播放原句</a></div>
        ${sentenceActionsHtml(h.sentenceId)}
      </div>`;
    }).join("");
    panel.querySelectorAll(".sent").forEach((el) => {
      el.onclick = (e) => {
        if (e.target.closest(".jump") || e.target.closest(".s-actions")) return;
        const sent = sentences[+el.dataset.idx];
        window.__playRange(sent.start, sent.end);
      };
    });
    panel.querySelectorAll(".jump").forEach((a) => {
      a.onclick = (e) => {
        e.preventDefault();
        // hard-tab playback stays inside the sentence: stop at its end instead
        // of streaming into the rest of the video (express/vocab cards keep
        // plain __jumpTo, they narrate forward context)
        const sent = sentences[+a.dataset.sid];
        window.__playRange(sent.start, sent.end);
      };
    });
    wireSentenceActions(panel);
  }

  function renderShadowTab() {
    const panel = document.getElementById("tab-panel");
    const sh = (lesson.shadowing || []).filter((s) => {
      const sent = sentences[s.sentenceId];
      return sent && !sent.deleted;
    });
    if (!sh.length) { panel.innerHTML = `<div class="panel-empty">本课程暂无跟读数据</div>`; return; }
    panel.innerHTML = `
    <div class="sh-hint" style="margin-bottom:12px;color:var(--ink-2);font-size:13px">
      🔁 A-B 循环 + 0.75x 慢速播放 → 暂停 → 影子跟读
    </div>` + sh.map((s) => {
      const sent = sentences[s.sentenceId];
      const read = state.progress.read.includes(s.sentenceId);
      // Same sentence-row markup as 精读全文 / 长难句.
      return `
      <div class="sent" data-idx="${s.sentenceId}">
        <span class="s-time">${fmtTime(sent.start)} → ${fmtTime(sent.end)}${read ? " ✓" : ""}</span>
        <div class="s-text" lang="en">${markVocab(sent.text, "en", vocabIndex)}</div>
        ${s.tip ? `<div class="sh-tip">${esc(s.tip)}</div>` : ""}
        <div class="hs-jump sh-btns">
          <button class="jump-btn" data-play="${s.sentenceId}">▶ 原速</button>
          <button class="jump-btn" data-slow="${s.sentenceId}">🐢 慢速</button>
          <button class="jump-btn" data-ab="${s.sentenceId}">🔁 A-B循环</button>
        </div>
        ${sentenceActionsHtml(s.sentenceId)}
      </div>`;
    }).join("");

    panel.querySelectorAll("[data-play]").forEach((b) => {
      b.onclick = (e) => { e.stopPropagation(); window.__playRange(sentences[+b.dataset.play].start, sentences[+b.dataset.play].end); };
    });
    panel.querySelectorAll("[data-slow]").forEach((b) => {
      b.onclick = (e) => { e.stopPropagation(); window.__playRange(sentences[+b.dataset.slow].start, sentences[+b.dataset.slow].end, 0.75); };
    });
    panel.querySelectorAll("[data-ab]").forEach((b) => {
      b.onclick = (e) => {
        e.stopPropagation();
        const s = sentences[+b.dataset.ab];
        state.abLoop = { a: s.start, b: s.end };
        document.getElementById("ctl-ab").textContent = "循环中";
        document.getElementById("ctl-ab").classList.add("on");
        window.__jumpTo(s.start);
      };
    });
    wireSentenceActions(panel);
  }
}

/* ---------------- dialog a11y plumbing ---------------- */
/* Every dialog is one .cal-overlay. wireDialog() gives it the semantics the
 * browser needs (role/aria-modal), keeps Tab inside it, and hands focus back to
 * whatever opened it. Scroll locking is pure CSS — see
 * `body:has(.cal-overlay) { overflow: hidden }` — so a missed .remove() can
 * never leave the page permanently unscrollable. */
const FOCUSABLE = 'a[href], button:not([disabled]), input:not([disabled]):not([type="hidden"]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';
let __dialogObserver = null;

function wireDialog(overlay, label) {
  overlay.setAttribute("role", "dialog");
  overlay.setAttribute("aria-modal", "true");
  if (label) overlay.setAttribute("aria-label", label);
  overlay.__returnFocus = document.activeElement;

  overlay.addEventListener("keydown", (e) => {
    if (e.key !== "Tab") return;
    const items = [...overlay.querySelectorAll(FOCUSABLE)].filter((el) => el.offsetParent !== null);
    if (!items.length) return;
    const first = items[0], last = items[items.length - 1], active = document.activeElement;
    if (!overlay.contains(active) || active === overlay) {
      e.preventDefault();
      (e.shiftKey ? last : first).focus();
      return;
    }
    if (e.shiftKey && active === first) { e.preventDefault(); last.focus(); }
    else if (!e.shiftKey && active === last) { e.preventDefault(); first.focus(); }
  });

  if (!__dialogObserver) {
    __dialogObserver = new MutationObserver((records) => {
      for (const r of records) {
        for (const n of r.removedNodes) {
          if (n.nodeType === 1 && n.classList && n.classList.contains("cal-overlay") && n.__returnFocus) {
            const back = n.__returnFocus;
            n.__returnFocus = null;
            if (back.isConnected) { try { back.focus(); } catch {} }
          }
        }
      }
    });
    __dialogObserver.observe(document.body, { childList: true });
  }
}

/* ---------------- centered confirm / input dialogs ---------------- */
/* All dialogs sit on .cal-overlay: ESC and mask click cancel, Enter submits
 * (input dialog). They replace the native prompt()/confirm() everywhere. */

function confirmDialog(title, message, onOk) {
  document.querySelectorAll(".cal-overlay").forEach((el) => el.remove());
  const overlay = document.createElement("div");
  overlay.className = "cal-overlay";
  overlay.tabIndex = -1;   // focusable so the ESC keydown lands on the overlay
  overlay.innerHTML = `
    <div class="cal-panel confirm-panel" style="width:min(380px,92%)">
      <div class="cal-head"><b>${esc(title)}</b><button class="cal-close" aria-label="关闭">✕</button></div>
      <div class="confirm-msg">${esc(message)}</div>
      <div class="form-actions" style="margin-top:16px">
        <button class="primary confirm-ok" style="flex:1">确定</button>
        <button class="cal-close" style="flex-shrink:0">取消</button>
      </div>
    </div>`;
  overlay.querySelector(".confirm-ok").onclick = () => { overlay.remove(); onOk(); };
  overlay.addEventListener("click", (e) => {
    if (e.target === overlay || e.target.closest(".cal-close")) overlay.remove();
  });
  overlay.addEventListener("keydown", (e) => {
    if (e.key === "Escape") { e.preventDefault(); overlay.remove(); }
  });
  document.body.appendChild(overlay);
  wireDialog(overlay, title);
  // land on the confirm button so Enter does the obvious thing and the focus
  // ring shows where the keyboard is
  overlay.querySelector(".confirm-ok").focus();
}

function inputDialog(title, label, opts) {
  /** Promise-based text input on .cal-overlay. Resolves the trimmed value,
   *  or null on cancel (ESC / mask / 取消). opts: {password, placeholder, value}. */
  opts = opts || {};
  return new Promise((resolve) => {
    document.querySelectorAll(".cal-overlay").forEach((el) => el.remove());
    const overlay = document.createElement("div");
    overlay.className = "cal-overlay";
    overlay.innerHTML = `
      <div class="cal-panel input-panel" style="width:min(380px,92%)">
        <div class="cal-head"><b>${esc(title)}</b><button class="cal-close" aria-label="关闭">✕</button></div>
        <div class="input-label" style="margin-top:12px;color:var(--muted,#666);font-size:13px">${esc(label)}</div>
        <input class="input-field" type="${opts.password ? "password" : "text"}"
               placeholder="${esc(opts.placeholder || "")}" value="${esc(opts.value || "")}"
               autocomplete="off" style="width:100%;margin-top:8px">
        <div class="form-actions" style="margin-top:16px">
          <button class="primary input-ok" style="flex:1">确定</button>
          <button class="cal-close" style="flex-shrink:0">取消</button>
        </div>
      </div>`;
    const input = overlay.querySelector(".input-field");
    const done = (val) => { overlay.remove(); resolve(val); };
    overlay.querySelector(".input-ok").onclick = () => done(input.value.trim());
    overlay.addEventListener("click", (e) => {
      if (e.target === overlay || e.target.closest(".cal-close")) done(null);
    });
    overlay.addEventListener("keydown", (e) => {
      if (e.key === "Escape") { e.preventDefault(); done(null); }
      else if (e.key === "Enter") { e.preventDefault(); done(input.value.trim()); }
    });
    document.body.appendChild(overlay);
    wireDialog(overlay, title);
    input.focus();
    input.select();
  });
}

/* Two-field time dialog for per-sentence calibration. Returns {start, end}
   in seconds (0.1s steps), or null on cancel. */
function calibrationDialog(title, start, end, max, now) {
  return new Promise((resolve) => {
    document.querySelectorAll(".cal-overlay").forEach((el) => el.remove());
    const overlay = document.createElement("div");
    overlay.className = "cal-overlay";
    const f = (v) => Number(v || 0).toFixed(1);
    overlay.innerHTML = `
      <div class="cal-panel input-panel" style="width:min(420px,94%)">
        <div class="cal-head"><b>${esc(title)}</b><button class="cal-close" aria-label="关闭">✕</button></div>
        <div class="input-label" style="margin-top:12px;color:var(--muted,#666);font-size:13px">
          输入这句的开始和结束时间（秒，精确到 0.1 秒）
        </div>
        <div class="cal-time-grid" style="display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-top:10px">
          <label>开始时间
            <input class="input-field cal-start" type="number" min="0" step="0.1"
                   value="${f(start)}" style="width:100%;margin-top:6px">
          </label>
          <label>结束时间
            <input class="input-field cal-end" type="number" min="0" step="0.1"
                   value="${f(end)}" style="width:100%;margin-top:6px">
          </label>
        </div>
        ${now !== undefined ? `<div class="cal-now" style="margin-top:8px;font-size:12px;color:var(--ink-3)">
          当前播放位置 ${fmtTime(now)}　<button type="button" class="cal-use-now">用当前位置作开始</button>
        </div>` : ""}
        <div class="form-actions" style="margin-top:16px">
          <button class="primary cal-ok" style="flex:1">保存校准</button>
          <button class="cal-close" style="flex-shrink:0">取消</button>
        </div>
      </div>`;
    const a = overlay.querySelector(".cal-start");
    const b = overlay.querySelector(".cal-end");
    const done = (val) => { overlay.remove(); resolve(val); };
    overlay.querySelector(".cal-ok").onclick = () => {
      const s = Number(a.value), e = Number(b.value);
      if (!isFinite(s) || !isFinite(e) || s < 0 || e <= s + 0.05) {
        toast("结束时间必须大于开始时间，且都必须是非负数");
        return;
      }
      if (max && e > Number(max) + 1) {
        toast(`结束时间不能超过媒体时长 ${fmtTime(max)}`);
        return;
      }
      done({ start: Math.round(s * 10) / 10, end: Math.round(e * 10) / 10 });
    };
    const useNow = overlay.querySelector(".cal-use-now");
    if (useNow) useNow.onclick = () => { a.value = Number(now).toFixed(1); a.focus(); };
    overlay.addEventListener("click", (e) => {
      if (e.target === overlay || e.target.closest(".cal-close")) done(null);
    });
    overlay.addEventListener("keydown", (e) => {
      if (e.key === "Escape") { e.preventDefault(); done(null); }
      else if (e.key === "Enter") { e.preventDefault(); overlay.querySelector(".cal-ok").click(); }
    });
    document.body.appendChild(overlay);
    wireDialog(overlay, title);
    a.focus();
    a.select();
  });
}

function choiceDialog(title, label, options, defaultValue) {
  /** Promise-based single-choice dialog on .cal-overlay. options:
   *  [{value, label}]. Resolves the chosen value, or null on cancel. */
  return new Promise((resolve) => {
    document.querySelectorAll(".cal-overlay").forEach((el) => el.remove());
    const overlay = document.createElement("div");
    overlay.className = "cal-overlay";
    overlay.innerHTML = `
      <div class="cal-panel input-panel" style="width:min(380px,92%)">
        <div class="cal-head"><b>${esc(title)}</b><button class="cal-close" aria-label="关闭">✕</button></div>
        <div class="input-label" style="margin-top:12px;color:var(--muted,#666);font-size:13px">${esc(label)}</div>
        <select class="choice-field" style="width:100%;margin-top:8px">
          ${options.map((o) => `<option value="${esc(o.value)}" ${o.value === defaultValue ? "selected" : ""}>${esc(o.label)}</option>`).join("")}
        </select>
        <div class="form-actions" style="margin-top:16px">
          <button class="primary choice-ok" style="flex:1">确定</button>
          <button class="cal-close" style="flex-shrink:0">取消</button>
        </div>
      </div>`;
    const sel = overlay.querySelector(".choice-field");
    const done = (val) => { overlay.remove(); resolve(val); };
    overlay.querySelector(".choice-ok").onclick = () => done(sel.value);
    overlay.addEventListener("click", (e) => {
      if (e.target === overlay || e.target.closest(".cal-close")) done(null);
    });
    overlay.addEventListener("keydown", (e) => {
      if (e.key === "Escape") { e.preventDefault(); done(null); }
      else if (e.key === "Enter") { e.preventDefault(); done(sel.value); }
    });
    document.body.appendChild(overlay);
    wireDialog(overlay, title);
    sel.focus();
  });
}

/* ---------------- course sharing dialog (owner side) ---------------- */
function openShareDialog(cid, title) {
  document.querySelectorAll(".cal-overlay").forEach((el) => el.remove());
  const overlay = document.createElement("div");
  overlay.className = "cal-overlay";
  overlay.innerHTML = `
    <div class="cal-panel share-panel" style="width:min(520px,94%)">
      <div class="cal-head"><b>共享课程</b><button class="cal-close" title="关闭">✕</button></div>
      <div class="share-sub" title="${esc(title)}">${esc(title)}</div>
      <div class="share-hint">被共享的人可以学习这门课，但不能删除、重新生成或再次共享。勾选用户即可共享 / 取消共享。</div>
      <div class="share-list"><div class="share-empty">加载中…</div></div>
    </div>`;

  const listEl = overlay.querySelector(".share-list");
  let grantees = [], allUsers = [];

  const render = () => {
    if (!allUsers.length) {
      listEl.innerHTML = `<div class="share-empty">暂无可共享的用户</div>`;
      return;
    }
    listEl.innerHTML = allUsers.map((u) => `
      <label class="share-row share-user-row">
        <input type="checkbox" data-uid="${esc(u.id)}" ${grantees.includes(u.id) ? "checked" : ""}>
        <span class="share-name">${esc(u.username)}</span>
        ${u.disabled ? `<span class="share-dis">已禁用</span>` : ""}
      </label>`).join("");
    listEl.querySelectorAll("input").forEach((cb) => {
      cb.onchange = async () => {
        cb.disabled = true;
        const uid = cb.dataset.uid;
        try {
          if (cb.checked) {
            await api(`/api/courses/${encodeURIComponent(cid)}/shares`, {
              method: "POST", body: JSON.stringify({ user_id: uid }),
            });
            toast("已共享");
          } else {
            await api(`/api/courses/${encodeURIComponent(cid)}/shares/${encodeURIComponent(uid)}`,
                      { method: "DELETE" });
            toast("已取消共享");
          }
          grantees = (await api(`/api/courses/${encodeURIComponent(cid)}/shares`)).grantees.map((g) => g.user_id);
        } catch (err) {
          cb.checked = !cb.checked;   // revert on failure
          toast(err.message);
        } finally {
          cb.disabled = false;
        }
      };
    });
  };

  const load = async () => {
    try {
      const [g, u] = await Promise.all([
        api(`/api/courses/${encodeURIComponent(cid)}/shares`),
        api(`/api/users`),
      ]);
      grantees = (g.grantees || []).map((x) => x.user_id);
      // never list the current user: the backend rejects self-sharing, and an
      // unticked self row was the obvious bug in the first picker version
      allUsers = (u.users || []).filter((x) => x.id !== state.user?.id);
      render();
    } catch (err) {
      listEl.innerHTML = `<div class="share-empty">加载失败：${esc(err.message)}</div>`;
    }
  };

  overlay.addEventListener("click", (e) => {
    if (e.target === overlay || e.target.closest(".cal-close")) overlay.remove();
  });
  document.body.appendChild(overlay);
  wireDialog(overlay, "共享课程");
  load();
}

/* ---------------- material video player dialog ---------------- */
function openMaterialPlayer(mid) {
  document.querySelectorAll(".cal-overlay").forEach((el) => el.remove());
  // captions exist when CC sidecars were downloaded, or when the linked course
  // already has a lesson timeline to borrow (see /api/materials/{mid}/subtitles.vtt)
  const mat = (state.materials || []).find((x) => x.id === mid) || {};
  const hasSubs = Boolean(mat.subtitle_count) || Boolean(mat.course_id);
  const subSrc = `/api/materials/${encodeURIComponent(mid)}/subtitles.vtt`;
  const overlay = document.createElement("div");
  overlay.className = "cal-overlay";
  overlay.innerHTML = `
    <div class="cal-panel" style="width:min(720px,96%);padding:14px">
      <div class="cal-head"><b>播放素材</b><button class="cal-close" aria-label="关闭">✕</button></div>
      <video class="mat-player" src="/media/${encodeURIComponent(mid)}/material"
             controls autoplay style="width:100%;max-height:70vh;border-radius:8px;background:#000;margin-top:10px">
        ${hasSubs ? `<track kind="subtitles" srclang="en" label="双语字幕" src="${subSrc}" default>` : ""}
      </video>
    </div>`;
  const video = overlay.querySelector("video");
  const closePlayer = () => { video.pause(); video.src = ""; overlay.remove(); };
  overlay.addEventListener("click", (e) => {
    if (e.target === overlay || e.target.closest(".cal-close")) closePlayer();
  });
  overlay.addEventListener("keydown", (e) => {
    if (e.key === "Escape") { e.preventDefault(); closePlayer(); }
  });
  document.body.appendChild(overlay);
  wireDialog(overlay, "播放素材");
  overlay.querySelector(".cal-close").focus();
}

/* ---------------- material subtitle text viewer ---------------- */
function vttSeconds(ts) {
  const parts = String(ts || "0").split(":").map(Number);
  if (parts.some((n) => !isFinite(n))) return 0;
  return parts.reduce((acc, n) => acc * 60 + n, 0);
}

/** Parse the bilingual VTT into {start, lines[]} cues. */
function parseVtt(text) {
  const cues = [];
  for (const block of String(text || "").replace(/\r/g, "").split(/\n{2,}/)) {
    const lines = block.split("\n").filter((l) => l.trim());
    const at = lines.findIndex((l) => l.includes("-->"));
    if (at < 0) continue;
    const [a, b] = lines[at].split("-->").map((s) => s.trim().split(/\s+/)[0]);
    cues.push({ start: vttSeconds(a), end: vttSeconds(b), lines: lines.slice(at + 1) });
  }
  return cues;
}

async function openMaterialSubtitles(mid) {
  const mat = (state.materials || []).find((x) => x.id === mid) || {};
  document.querySelectorAll(".cal-overlay").forEach((el) => el.remove());
  const overlay = document.createElement("div");
  overlay.className = "cal-overlay";
  overlay.innerHTML = `
    <div class="cal-panel" style="width:min(760px,96%);padding:14px">
      <div class="cal-head"><b>字幕 · ${esc(mat.title || "")}</b><button class="cal-close" aria-label="关闭">✕</button></div>
      <div class="subs-view"><div class="subs-empty"><span class="spinner"></span> 加载字幕…</div></div>
    </div>`;
  const close = () => overlay.remove();
  overlay.addEventListener("click", (e) => {
    if (e.target === overlay || e.target.closest(".cal-close")) close();
  });
  overlay.addEventListener("keydown", (e) => {
    if (e.key === "Escape") { e.preventDefault(); close(); }
  });
  document.body.appendChild(overlay);
  wireDialog(overlay, "查看字幕");
  overlay.querySelector(".cal-close").focus();

  const box = overlay.querySelector(".subs-view");
  try {
    const resp = await fetch(`/api/materials/${encodeURIComponent(mid)}/subtitles.vtt`);
    if (!resp.ok) {
      let detail = "没有可用的字幕";
      try { detail = (await resp.json()).detail || detail; } catch (_) { /* not json */ }
      throw new Error(detail);
    }
    const cues = parseVtt(await resp.text());
    if (!cues.length) throw new Error("没有可用的字幕");
    box.innerHTML = cues.map((c) => {
      const en = c.lines[0] || "";
      const tr = c.lines.slice(1).join(" ");
      return `<div class="subs-line">
        <span class="subs-ts" title="${fmtTime(c.start)} – ${fmtTime(c.end)}">${fmtTime(c.start)}</span>
        <div class="subs-text"><div class="subs-en">${esc(en)}</div>${tr ? `<div class="subs-zh">${esc(tr)}</div>` : ""}</div>
      </div>`;
    }).join("");
  } catch (err) {
    box.innerHTML = `<div class="subs-empty">${esc(err.message || "加载字幕失败")}</div>`;
  }
}

/* ================= Settings (model config) ================= */
function normBase(url) { return (url || "").replace(/\/+$/, ""); }

function renderSettings() {
  document.title = "模型配置 · DeepRead";
  // state declared BEFORE the template — the template interpolates these
  let providers = [];
  let cfgCache = null;
  let modelCache = {};            // provider_id -> {models, asr_models}
  // Tencent recognition-engine catalog — free-quota engines first (the 10h/
  // monthly grant only covers 基础版), then the per-second billed 大模型版.
  // Inside each group the best English engine leads. These live in
  // global_models[pid] exactly like an OpenAI-compatible provider's models:
  // checkboxes curate the pool here, the 转写设置 page picks from it.
  const TC_ENGINES = [
    ["16k_en", "英语 · 基础版 · 免费"],
    ["16k_zh-PY", "中英粤混合 · 基础版 · 免费"],
    ["16k_zh", "普通话 · 基础版 · 免费"],
    ["16k_en_large", "英语大模型 · 大模型版 · 收费"],
    ["16k_zh_en_2.0", "中英大模型 2.0 · 大模型版 · 收费"],
    ["16k_zh_en", "中英大模型 1.0 · 大模型版 · 收费"],
    ["16k_multi_lang", "多语种 · 大模型版 · 收费"],
  ];
  const tcEngineLabel = (code) =>
    (TC_ENGINES.find(([v]) => v === code) || [code, code])[1];
  $app.innerHTML = shell("settings", `
    <div class="page settings-split mc-page">
      <h1>模型配置</h1>
      <div class="mc-layout">
        <aside class="mc-left" id="mc-provider-list"></aside>
        <section class="mc-right">
          <div class="cfg-card" id="mc-detail-card">
            <div class="cfg-card-head"><span class="cfg-card-title" id="mc-detail-title">API 提供商</span>
              <span class="cfg-card-sub" id="mc-detail-sub">从左侧选择一个提供商查看详情</span></div>
            <div id="stab-providers" class="stab"></div>
          </div>
          <div class="test-result" id="test-result"></div>
        </section>
        <section class="run-log mc-log">
          <div class="run-log-head">
            <span>运行日志</span>
            <button id="run-log-clear" title="清空日志">清空</button>
          </div>
          <div class="run-log-body" id="run-log">
            <div class="run-log-empty">测试连接 / 获取模型时，这里会打印过程日志。</div>
          </div>
        </section>
      </div>
    </div>`);

  /* ---- run log (bottom panel) ---- */
  function logLine(level, text) {
    const el = document.getElementById("run-log");
    if (!el) return;
    const empty = el.querySelector(".run-log-empty");
    if (empty) empty.remove();
    const row = document.createElement("div");
    row.className = "run-log-row " + (level || "info");
    const t = new Date().toLocaleTimeString("zh-CN", { hour12: false });
    row.textContent = `[${t}] ${text}`;
    el.appendChild(row);
    while (el.children.length > 400) el.removeChild(el.firstChild);
    el.scrollTop = el.scrollHeight;
  }

  const runLogClearBtn = document.getElementById("run-log-clear");
  if (runLogClearBtn) {
    runLogClearBtn.onclick = () => {
      document.getElementById("run-log").innerHTML = `<div class="run-log-empty">日志已清空</div>`;
    };
  }

  /* ---- last connection-test result per provider (keyed by base url) ---- */
  function loadProvStatuses() {
    try { return JSON.parse(localStorage.getItem("dr.provStatus") || "{}"); } catch { return {}; }
  }
  let provStatuses = loadProvStatuses();

  function provStatus(p) {
    const st = provStatuses[normBase(p.base_url)];
    if (!st) return { cls: "", text: "未测试" };
    return st.ok
      ? { cls: "ok", text: `✓ 已连通 · ${st.count} 个模型` }
      : { cls: "fail", text: "✗ 连接失败" };
  }

  function setProvStatus(p, val) {
    provStatuses[normBase(p.base_url)] = { ...val, at: Date.now() };
    try { localStorage.setItem("dr.provStatus", JSON.stringify(provStatuses)); } catch {}
  }

  async function init() {
    cfgCache = await api("/api/config");
    providers = (cfgCache.providers || []).map((p) => ({ ...p }));
    globalPool = {};
    for (const [pid, models] of Object.entries(cfgCache.global_models || {})) {
      if (Array.isArray(models) && models.length) globalPool[pid] = [...models];
    }
    selectedProvider = providers.length ? 0 : -1;
    drawProviders();
  }

  // Selected provider index for the left list / right detail layout
  let selectedProvider = -1;

  function drawProviders() {
    drawProviderList();
    drawProviderDetail();
  }

  // Left column: compact 2/3-size provider cards; click selects, ＋ adds.
  function drawProviderList() {
    const wrap = document.getElementById("mc-provider-list");
    if (!wrap) return;
    if (!providers.length) selectedProvider = -1;
    else if (selectedProvider >= providers.length) selectedProvider = providers.length - 1;
    wrap.innerHTML = `
      <div class="prov-head">
        <span class="prov-head-title">提供商</span>
        <button id="prov-add" class="primary" style="padding:4px 12px">＋</button>
      </div>
      ${providers.length ? providers.map((p, i) => {
        const st = provStatus(p);
        const n = (globalPool[p.id] || []).length;
        return `
        <div class="prov-mini ${selectedProvider === i ? "on" : ""}" data-select="${i}" title="${esc(p.base_url)}" draggable="true">
          <div class="prov-mini-head">
            <span class="prov-grip" title="拖动排序">⠿</span>
            <span class="prov-dot ${st.cls}"></span>
            <span class="prov-mini-name">${esc(p.name || `API ${i + 1}`)}</span>
            <span class="prov-mini-order-btns">
              <button class="pm-up" data-move="${i}" data-dir="-1" draggable="false" title="上移" ${i === 0 ? "disabled" : ""}>▲</button>
              <button class="pm-down" data-move="${i}" data-dir="1" draggable="false" title="下移" ${i === providers.length - 1 ? "disabled" : ""}>▼</button>
            </span>
            <button class="p-del" data-del="${i}" draggable="false" title="删除">✕</button>
          </div>
          <div class="prov-mini-sub">${st.text}${n ? ` · ${n} 个模型` : ""}</div>
        </div>`;
      }).join("") : `<div class="panel-empty" style="padding:18px">还没有 API</div>`}`;

    wrap.querySelectorAll("[data-select]").forEach((el) => {
      el.onclick = (e) => {
        if (e.target.closest("[data-del],[data-move]")) return;
        collectProviders();
        selectedProvider = +el.dataset.select;
        drawProviders();
      };
    });
    wrap.querySelectorAll(".p-del").forEach((btn) => {
      btn.onclick = (e) => {
        e.stopPropagation();
        const i = +btn.dataset.del;
        confirmDialog("删除 API", `删除 API「${providers[i].name}」？`, () => {
          providers.splice(i, 1);
          if (selectedProvider >= providers.length) selectedProvider = providers.length - 1;
          saveProviders().then(() => { drawProviders(); });
        });
      };
    });
    wrap.querySelectorAll("[data-move]").forEach((btn) => {
      btn.onclick = (e) => {
        e.stopPropagation();
        moveProvider(+btn.dataset.move, +btn.dataset.move + +btn.dataset.dir);
      };
    });
    // HTML5 drag-and-drop reorder (the ⠿ grip and card body both drag)
    let dragFrom = -1;
    const clearDropMarks = () => {
      wrap.querySelectorAll(".drop-before,.drop-after").forEach((x) =>
        x.classList.remove("drop-before", "drop-after"));
    };
    wrap.querySelectorAll(".prov-mini").forEach((el) => {
      el.ondragstart = (e) => {
        if (e.target.closest("button")) { e.preventDefault(); return; }
        dragFrom = +el.dataset.select;
        e.dataTransfer.effectAllowed = "move";
        try { e.dataTransfer.setData("text/plain", String(dragFrom)); } catch {}
        el.classList.add("dragging");
      };
      el.ondragover = (e) => {
        if (dragFrom < 0) return;
        e.preventDefault();
        e.dataTransfer.dropEffect = "move";
        const r = el.getBoundingClientRect();
        const after = e.clientY > r.top + r.height / 2;
        clearDropMarks();
        el.classList.add(after ? "drop-after" : "drop-before");
      };
      el.ondragleave = (e) => {
        if (e.relatedTarget && el.contains(e.relatedTarget)) return;
        el.classList.remove("drop-before", "drop-after");
      };
      el.ondrop = (e) => {
        if (dragFrom < 0) return;
        e.preventDefault();
        e.stopPropagation();
        const target = +el.dataset.select;
        const r = el.getBoundingClientRect();
        const after = e.clientY > r.top + r.height / 2;
        let to = target + (after ? 1 : 0);
        if (dragFrom < to) to -= 1;
        clearDropMarks();
        moveProvider(dragFrom, to);
        dragFrom = -1;
      };
      el.ondragend = () => {
        el.classList.remove("dragging");
        clearDropMarks();
        dragFrom = -1;
      };
    });
    const addBtn = wrap.querySelector("#prov-add");
    if (addBtn) addBtn.onclick = () => {
      collectProviders();
      providers.push({ id: "", name: "", base_url: "", api_key: "" });
      selectedProvider = providers.length - 1;
      drawProviders();
      const nameInput = document.querySelector("#stab-providers .prov-detail .p-name");
      if (nameInput) nameInput.focus();
    };
  }

  // Move a provider to an arbitrary index, keep the selection on it, persist.
  function moveProvider(from, to) {
    const n = providers.length;
    if (from < 0 || from >= n) return;
    to = Math.max(0, Math.min(n - 1, to));
    if (to === from) return;
    collectProviders();
    const selObj = providers[selectedProvider] || null;
    const [moved] = providers.splice(from, 1);
    providers.splice(to, 0, moved);
    selectedProvider = selObj ? providers.indexOf(selObj) : -1;
    drawProviders();
    // re-fetch so a just-added provider picks up its server-assigned id
    saveProviders().then(() => drawProviders());
  }

  // Right column: the selected provider's edit form + its model list in one card.
  function drawProviderDetail() {
    const wrap = document.getElementById("stab-providers");
    const card = document.getElementById("mc-detail-card");
    if (!wrap || !card) return;
    const titleEl = document.getElementById("mc-detail-title");
    const subEl = document.getElementById("mc-detail-sub");

    if (selectedProvider < 0 || !providers[selectedProvider]) {
      titleEl.textContent = "API 提供商";
      subEl.textContent = "";
      wrap.innerHTML = `<div class="panel-empty" style="padding:32px">还没有提供商 — 点击左侧「＋」添加第一个 API</div>`;
      return;
    }

    const p = providers[selectedProvider];
    const i = selectedProvider;
    const st = provStatus(p);
    const pid = p.id || "";
    const kind = p.kind || "openai";
    const isTc = kind === "tencent";
    const isDoubao = kind === "doubao";
    const isGroq = kind === "groq";
    const kindDesc = {
      tencent: "腾讯云语音识别（录音文件识别，需 SecretId/SecretKey）",
      doubao: "火山豆包录音文件识别（整段 URL 识别，需公网回调域名）",
      groq: "Groq（whisper-large-v3，OpenAI 兼容接口，免费档有分钟级限流）",
    }[kind] || "配置连接信息与该提供商可用的模型";
    titleEl.textContent = p.name || `API ${i + 1}`;
    subEl.textContent = kindDesc;
    // Switching provider reloads that provider's persisted catalog into the
    // dropdown; the checked list above stays the user's curated pool.
    if (poolProvider !== pid) {
      poolProvider = pid;
      poolBrowse = [...((cfgCache?.model_catalog || {})[pid] || [])];
      poolCaps = { ...(cfgCache?.model_caps || {}) };
      poolFetched = poolBrowse.length > 0;
    }
    const pool = globalPool[pid] || [];
    // capability lookup: freshly fetched list first, then the tags the server
    // sends with the config (so labels survive a page reload)
    const capFor = (m) => poolCaps[m] || (cfgCache?.model_caps || {})[m] || null;
    const modelRows = pool.length ? pool.map((m) => {
      const bad = healthFor(pid, m);
      const cap = capFor(m);
      const chip = cap
        ? `<span class="cap-chip cap-${esc(cap.kind)}">${esc(cap.label)}</span>` : "";
      return `
        <div class="mp-item ${bad ? "bad" : ""}" data-model="${esc(m)}">
          <input type="checkbox" checked data-uncheck="${esc(m)}" title="取消勾选即从全局池移除">
          <span class="mp-name" title="${esc(m)}">${esc(m)}</span>${chip}
          ${bad ? `<span class="mp-bad" title="${esc(bad.message || "上次调用失败")}">⚠ 报错</span>` : ""}
          <button class="mp-test" data-mtest="${esc(m)}" title="发一次真实请求测试这个模型">测试</button>
          <button class="mp-del" data-uncheck="${esc(m)}" title="移除">✕</button>
        </div>`;
    }).join("") : `<div class="mp-empty">还没有选择模型 — 从下方列表选择后点「＋ 添加」，或手动添加</div>`;
    const searchPh = poolFetched ? `搜索模型（${poolBrowse.length} 个）` : "直接输入模型名添加，或点「↻ 获取模型」拉取列表";
    // always rendered: typing before the first fetch must still show the
    // "no match — fetch the list first" hint instead of nothing at all
    const comboList = `<div class="mp-combo-list" hidden></div>`;
    const mpHint = `<div class="mp-hint" style="margin-top:10px">ⓘ 先点「确定」保存提供商，然后就可以在这里获取和勾选它的模型。</div>`;
    const poolHtml = p.id ? `
      <div class="mp-divider"></div>
      <div class="probe-row">
        <div class="probe-actions">
          <button id="cfg-refresh-pool" title="获取这个 API 的模型列表">↻ 获取模型</button>
          <button class="mp-manual-add" title="手动输入模型名（官方目录滞后的新模型也能加）">＋ 手动添加</button>
        </div>
      </div>
      <div class="mp-manual-box" hidden>
        <input type="text" class="mp-manual-input" placeholder="输入模型名称（按 API 文档的模型 Code）">
        <button class="mp-manual-confirm primary">添加</button>
        <button class="mp-manual-close">关闭</button>
      </div>
      <div id="global-pool">
        <div class="mp-list">${modelRows}</div>
        <div class="mp-add-row">
          <div class="mp-combo">
            <input type="text" class="mp-combo-input" placeholder="${searchPh}" autocomplete="off">
            ${comboList}
          </div>
          <button class="mp-add" disabled>＋ 添加</button>
        </div>
        <div class="mp-hint">勾选 = 全局可用；各环节用哪些模型在「转写设置」页配置。</div>
      </div>` : mpHint;
    // Tencent engine pool: same global-pool logic as OpenAI-compatible
    // models — global_models[pid] holds the curated engines in failover order.
    const engPool = globalPool[pid] || [];
    const tcEngineRows = engPool.length ? engPool.map((code, i) => `
      <div class="mp-item" data-eng="${esc(code)}">
        <span class="mp-idx">${i + 1}</span>
        <span class="mp-name" title="${esc(code)}">${esc(tcEngineLabel(code))}</span><span class="cap-chip cap-asr">语音识别</span>
        <button class="mp-up" data-eng-up="${i}" title="上移" ${i === 0 ? "disabled" : ""}>▲</button>
        <button class="mp-del" data-eng-del="${i}" title="移除">✕</button>
      </div>`).join("")
      : `<div class="mp-empty">还没有选择识别引擎 — 从下方列表「＋ 添加」；可多选，转写时按顺序兜底。</div>`;
    const tcEngineRest = TC_ENGINES.filter(([v]) => !engPool.includes(v));

    wrap.innerHTML = `
      <div class="prov-detail">
        <div class="prov-detail-status"><span class="prov-dot ${st.cls}"></span><span class="prov-status ${st.cls}">${st.text}</span></div>
        <div class="form-row"><label>接口类型</label>
          <select class="p-kind">
            <option value="openai"${kind === "openai" ? " selected" : ""}>OpenAI 兼容（通用）</option>
            <option value="tencent"${isTc ? " selected" : ""}>腾讯云语音识别</option>
            <option value="doubao"${isDoubao ? " selected" : ""}>火山豆包录音文件识别</option>
            <option value="groq"${isGroq ? " selected" : ""}>Groq（whisper）</option>
          </select></div>
        <div class="form-row"><label>名称</label>
          <input class="p-name" value="${esc(p.name)}" placeholder="名称（如 阿里云百炼）"></div>
        ${isTc ? `
        <div class="form-row"><label>SecretId</label>
          <input class="p-secret-id" value="${esc(p.secret_id || "")}" placeholder="AKID..."></div>
        <div class="form-row"><label>SecretKey</label>
          <input class="p-secret-key" type="password" value="${esc(p.secret_key || "")}" placeholder="腾讯云 API 密钥"></div>
        <div class="form-row"><label>AppID</label>
          <input class="p-app-id" value="${esc(p.app_id || "")}" placeholder="1300000000（可选）"></div>
        <div class="form-row"><label>地域</label>
          <select class="p-region">
            <option value=""${!p.region ? " selected" : ""}>请选择地域</option>
            ${["ap-guangzhou", "ap-shanghai", "ap-beijing", "ap-chengdu", "ap-nanjing"].map((r) =>
              `<option value="${r}"${p.region === r ? " selected" : ""}>${r}</option>`).join("")}
          </select></div>
        ${p.id ? `
        <div class="form-row"><label>识别引擎（可多选，按顺序兜底）</label>
          <div class="mp-list">${tcEngineRows}</div>
          ${tcEngineRest.length ? `
          <div class="mp-list" style="margin-top:6px">${tcEngineRest.map(([v, label]) =>
            `<div class="mp-item"><span class="mp-name">${esc(label)}</span>
             <button class="mp-test" data-eng-add="${esc(v)}" title="加入全局引擎列表">＋ 添加</button></div>`).join("")}</div>
          ` : ""}
        </div>
        <div class="mp-hint">ⓘ 这里勾选的引擎就是该 API 的<b>全局可用引擎</b>，可多选；第一个是主引擎，转写失败自动按顺序换下一个。每月赠送 10 小时免费额度，仅基础版引擎可用（16k_en / 16k_zh-PY / 16k_zh）；大模型版按量计费、不含免费额度。纯英语内容选 <b>16k_en</b> 最准；中英混说才选 16k_zh-PY。「转写设置」页的语音转写直接引用这里的选择。地域要你自己选，没选就转写会直接报错，不会自动套用默认值。切段直传走数据直传（≤3.6MB/段）；「整段 URL 识别」模式则给腾讯一个带签名的临时下载地址，无大小上限。</div>
        ` : `<div class="mp-hint" style="margin-top:10px">ⓘ 先点「确定」保存提供商，然后就可以在这里勾选识别引擎（可多选）。</div>`}
        ` : isDoubao ? `
        <div class="form-row"><label>API Key</label>
          <input class="p-key" type="password" value="${esc(p.api_key)}" placeholder="火山引擎 API Key（新版鉴权只填此项）"></div>
        <div class="form-row"><label>AppID（可选）</label>
          <input class="p-app-id" value="${esc(p.app_id || "")}" placeholder="旧版鉴权填 AppID + Access Token"></div>
        <div class="mp-hint">ⓘ 豆包录音文件识别<b>只支持整段 URL</b>：需在「转写设置」页配置公网回调域名（如 Tailscale Funnel 地址）。按音频时长计费，支持 ≤5GB / ≤5 小时文件。</div>
        ` : `
        <div class="form-row"><label>Base URL</label>
          <input class="p-url" value="${esc(p.base_url || "")}" placeholder="${isGroq ? "https://api.groq.com/openai/v1" : "https://.../v1"}"></div>
        <div class="form-row"><label>API Key</label>
          <input class="p-key" type="password" value="${esc(p.api_key)}" placeholder="sk-..."></div>
        ${isGroq ? `<div class="mp-hint">ⓘ 免费档限流：20 请求/分钟、2000 请求/天、7200 音频秒/小时；单文件 ≤25MB（切段自动处理）。推荐模型 whisper-large-v3。</div>` : ""}
        `}
        <div class="form-actions">
          <button class="primary prov-done" data-done="${i}" style="padding:8px 22px">确定</button>
          <button class="prov-test" data-test="${i}">测试连接</button>
        </div>
        ${(isTc || isDoubao) ? "" : poolHtml}
      </div>`;

    // switching interface type must re-render: tencent and openai use different
    // fields. Collect with the kind we are LEAVING — the DOM still holds its
    // inputs, so collecting with the NEW kind read `.p-url`/`.p-key` as empty
    // and wiped base_url / api_key on every openai -> tencent switch.
    const kindSel = wrap.querySelector(".p-kind");
    if (kindSel) kindSel.onchange = () => {
      const previousKind = providers[selectedProvider]?.kind || "openai";
      collectProviders(previousKind);
      if (providers[selectedProvider]) providers[selectedProvider].kind = kindSel.value;
      drawProviderDetail();
    };

    // ---- tencent engine pool mutations (same contract as the model pool) --
    // every mutation persists immediately via saveModelsPage, then re-renders
    const engineMutated = async (mutate) => {
      const pool = [...(globalPool[pid] || [])];
      mutate(pool);
      if (pool.length) globalPool[pid] = pool;
      else delete globalPool[pid];
      await saveModelsPage();
      drawProviderDetail();
    };
    wrap.querySelectorAll("[data-eng-add]").forEach((btn) => {
      btn.onclick = () => engineMutated((pool) => {
        if (!pool.includes(btn.dataset.engAdd)) pool.push(btn.dataset.engAdd);
      });
    });
    wrap.querySelectorAll("[data-eng-del]").forEach((btn) => {
      btn.onclick = () => engineMutated((pool) => pool.splice(+btn.dataset.engDel, 1));
    });
    wrap.querySelectorAll("[data-eng-up]").forEach((btn) => {
      btn.onclick = () => engineMutated((pool) => {
        const i = +btn.dataset.engUp;
        if (i > 0 && i < pool.length) [pool[i - 1], pool[i]] = [pool[i], pool[i - 1]];
      });
    });

    wrap.querySelectorAll("[data-done]").forEach((btn) => {
      btn.onclick = async () => {
        collectProviders();
        const p = providers[selectedProvider];
        if (p && p.kind === "tencent") {
          if (!p.secret_id || !p.secret_key) { toast("请填写 SecretId 与 SecretKey"); return; }
          if (!p.region) { toast("请选择地域"); return; }
          // engine is not validated here: it is a multi-select pool (possibly
          // empty for now) — the 转写设置 page requires ≥1 engine on save
        } else if (p && p.kind === "doubao") {
          if (!p.api_key) { toast("请填写豆包 API Key"); return; }
        } else if (p && !p.base_url) { toast("请填写 Base URL"); return; }
        const ok = await saveProviders();
        if (!ok) return;
        drawProviders();
        logLine("ok", "✓ 已保存 API 配置");
        toast("已保存");
      };
    });
    wrap.querySelectorAll("[data-test]").forEach((btn) => {
      btn.onclick = async () => {
        collectProviders();
        const p = providers[selectedProvider];
        if (!p) return;
        if (p.kind === "tencent") {
          if (!p.secret_id || !p.secret_key) { toast("请填写 SecretId 与 SecretKey"); return; }
          // test_connection only signs a DescribeTaskStatus probe, so the engine
          // is irrelevant here — the region is not: it goes into the signature.
          if (!p.region) { toast("请选择地域"); return; }
        } else if (p.kind === "doubao") {
          if (!p.api_key) { toast("请填写豆包 API Key"); return; }
        } else if (!p.base_url) { toast("请填写 Base URL"); return; }
        const statusEl = wrap.querySelector(".prov-status");
        const dotEl = wrap.querySelector(".prov-dot");
        btn.disabled = true;
        if (statusEl) { statusEl.textContent = "测试中…"; statusEl.className = "prov-status"; }
        logLine("info", `测试连接「${p.name || "API"}」 ${kindDesc || p.base_url}`);
        try {
          const payload = p.kind === "tencent"
            ? { provider_id: p.id, kind: "tencent", secret_id: p.secret_id,
                secret_key: p.secret_key, region: p.region }
            : p.kind === "doubao"
            ? { provider_id: p.id, kind: "doubao", api_key: p.api_key, app_id: p.app_id }
            : { provider_id: p.id, base_url: p.base_url, api_key: p.api_key };
          const res = await api("/api/config/test_provider", {
            method: "POST",
            body: JSON.stringify(payload),
          });
          const ok = !!res.ok;
          setProvStatus(p, { ok, count: res.count || 0 });
          if (statusEl) {
            statusEl.textContent = ok
              ? (p.kind === "tencent" || p.kind === "doubao" ? "✓ 凭证有效" : `✓ 已连通 · ${res.count} 个模型`)
              : "✗ 连接失败";
            statusEl.className = "prov-status " + (ok ? "ok" : "fail");
          }
          if (dotEl) dotEl.className = "prov-dot " + (ok ? "ok" : "fail");
          logLine(ok ? "ok" : "fail", ok ? "✓ 连接成功" : `✗ ${res.detail || "连接失败"}`);
        } catch (err) {
          setProvStatus(p, { ok: false, count: 0 });
          if (statusEl) { statusEl.textContent = "✗ 连接失败"; statusEl.className = "prov-status fail"; }
          if (dotEl) dotEl.className = "prov-dot fail";
          logLine("fail", "✗ " + err.message);
        } finally {
          btn.disabled = false;
        }
      };
    });
    // pool actions (model list lives inside the provider detail card)
    wrap.querySelectorAll("[data-uncheck]").forEach((el) => {
      const m = el.dataset.uncheck;
      const handler = async () => {
        globalPool[pid] = (globalPool[pid] || []).filter((x) => x !== m);
        if (!(globalPool[pid] || []).length) delete globalPool[pid];
        await saveModelsPage();      // auto-save on uncheck
        drawProviderDetail();
      };
      if (el.tagName === "INPUT") el.onchange = handler;
      else el.onclick = handler;
    });
    wrap.querySelectorAll("[data-mtest]").forEach((btn) => {
      btn.onclick = async () => {
        const model = btn.dataset.mtest;
        btn.disabled = true;
        logLine("info", `—— 测试模型 ${model} @ ${p.name || pid} ——`);
        try {
          const res = await api("/api/config/test_model", {
            method: "POST",
            // "auto": let the server infer chat / asr / vision from the model
            // name — sending "chat" made every ASR model fail with 400
            body: JSON.stringify({ provider_id: pid, model, kind: "auto" }),
          });
          logLine(res.ok ? "ok" : "fail",
            `${res.ok ? "✓" : "✗"} ${model}：${res.ok ? `可用（${res.elapsed_ms}ms）` : res.detail}`);
        } catch (err) {
          logLine("fail", "✗ 测试失败: " + err.message);
        }
        btn.disabled = false;
        drawProviderDetail();
      };
    });
    const refreshBtn = wrap.querySelector("#cfg-refresh-pool");
    if (refreshBtn) {
      refreshBtn.onclick = async () => {
        if (!p.id) { toast("请先点「确定」保存提供商"); return; }
        await saveModelsPage();
        refreshBtn.disabled = true;
        logLine("info", `—— 获取模型 @ ${p.name || pid} ——`);
        try {
          delete modelCache[pid];
          const res = await fetchModels(pid);
          poolBrowse = res.models || [];
          poolCaps = res.caps || {};
          poolFetched = true;
          poolProvider = pid;
          logLine("ok", `✓ 获取到 ${poolBrowse.length} 个模型（仅更新列表，未自动添加）`);
          toast(`获取到 ${poolBrowse.length} 个模型，请从列表中选择添加`);
        } catch (err) {
          logLine("fail", "✗ 获取失败: " + err.message);
          toast("获取失败: " + err.message);
        } finally {
          refreshBtn.disabled = false;
        }
        drawProviderDetail();
      };
    }
    // no explicit "save" button anymore: every mutation persists immediately
    // searchable combobox: type to filter the fetched list, pick one, add it
    const comboInput = wrap.querySelector(".mp-combo-input");
    const comboListEl = wrap.querySelector(".mp-combo-list");
    const addBtn = wrap.querySelector(".mp-add");
    let picked = "";
    const renderComboList = () => {
      if (!comboListEl) return;
      const q = (comboInput ? comboInput.value : "").toLowerCase();
      // show already-added models too (dimmed, "已添加") — hiding them made
      // people think the model had disappeared from the provider
      const matches = poolBrowse
        .filter((m) => !q || m.toLowerCase().includes(q))
        .slice(0, 300);
      comboListEl.innerHTML = matches.length
        ? matches.map((m) => {
            const already = pool.includes(m);
            const cap = capFor(m);
            const chip = cap
              ? `<span class="cap-chip cap-${esc(cap.kind)}">${esc(cap.label)}</span>` : "";
            return already
              ? `<div class="mp-combo-item picked">${esc(m)}${chip}<span class="mp-combo-tag">已添加</span></div>`
              : `<div class="mp-combo-item" data-pick="${esc(m)}">${esc(m)}${chip}</div>`;
          }).join("")
        : `<div class="mp-combo-none">无匹配模型${poolBrowse.length ? "" : "（先点「↻ 获取模型」拉取列表）"}</div>`;
      comboListEl.hidden = false;
      comboListEl.querySelectorAll("[data-pick]").forEach((el) => {
        el.onclick = () => {
          picked = el.dataset.pick;
          comboInput.value = picked;
          comboListEl.hidden = true;
          if (addBtn) addBtn.disabled = false;
        };
      });
    };
    if (comboInput && addBtn) {
      comboInput.oninput = () => {
        picked = "";
        // a typed name is addable on its own (hand-typed models must not need
        // a fetched list); the button used to stay disabled forever, which
        // made the `picked || value.trim()` fallback in onclick unreachable
        addBtn.disabled = !comboInput.value.trim();
        if (comboListEl) renderComboList();
      };
      comboInput.onfocus = () => { if (comboListEl) renderComboList(); };
      comboInput.onkeydown = (e) => {
        if (e.key === "Escape" && comboListEl) { comboListEl.hidden = true; return; }
        if (e.key !== "Enter") return;
        // Enter: pick the first visible match, or add what's already picked
        const first = comboListEl && !comboListEl.hidden && comboListEl.querySelector("[data-pick]");
        if (first && !picked) {
          picked = first.dataset.pick;
          comboInput.value = picked;
          comboListEl.hidden = true;
          addBtn.disabled = false;
        } else if (picked) {
          addBtn.click();
        }
      };
    }
    if (addBtn) {
      addBtn.onclick = async () => {
        const name = picked || (comboInput ? comboInput.value.trim() : "");
        if (!name) return;
        globalPool[pid] = [...new Set([...(globalPool[pid] || []), name])];
        await saveModelsPage();      // auto-save: no separate 保存 button
        drawProviderDetail();
        toast(`已添加 ${name}`);
      };
    }
    // outside-click closing is registered once at module level (see below) so
    // it works for every dropdown open — the old per-render `{ once: true }`
    // fired only on the first click and left later dropdowns stuck open.
    const manualBtn = wrap.querySelector(".mp-manual-add");
    const manualBox = wrap.querySelector(".mp-manual-box");
    const manualInput = wrap.querySelector(".mp-manual-input");
    if (manualBtn && manualBox) {
      manualBtn.onclick = () => {
        manualBox.hidden = !manualBox.hidden;
        if (!manualBox.hidden && manualInput) manualInput.focus();
      };
      const confirmBtn = wrap.querySelector(".mp-manual-confirm");
      const closeBtn = wrap.querySelector(".mp-manual-close");
      const doAdd = async () => {
        const name = (manualInput ? manualInput.value : "").trim();
        if (!name) { toast("请输入模型名称"); return; }
        globalPool[pid] = [...new Set([...(globalPool[pid] || []), name])];
        await saveModelsPage();      // auto-save
        drawProviderDetail();
        toast(`已添加 ${name}`);
      };
      if (confirmBtn) confirmBtn.onclick = doAdd;
      if (manualInput) manualInput.onkeydown = (e) => { if (e.key === "Enter") doAdd(); };
      if (closeBtn) closeBtn.onclick = () => {
        manualBox.hidden = true;
        if (manualInput) manualInput.value = "";
      };
    }
  }

  // Persist just the provider list (ids for new entries come back from the server).
  async function saveProviders() {
    try {
      await api("/api/config", { method: "PUT", body: JSON.stringify({ providers }) });
      cfgCache = await api("/api/config");
      providers = (cfgCache.providers || []).map((p) => ({ ...p }));
      return true;
    } catch (err) {
      toast("保存失败: " + err.message);
      return false;
    }
  }

  /**
   * Read the provider edit form back into `providers[selectedProvider]`.
   *
   * `forcedKind` collects the fields of a kind other than the one the <select>
   * currently shows — required when the interface type was just switched and
   * the form still renders the old kind's inputs.
   */
  function collectProviders(forcedKind = "") {
    if (selectedProvider < 0 || !providers[selectedProvider]) return;
    const body = document.querySelector("#stab-providers .prov-detail");
    if (!body) return;
    const cur = providers[selectedProvider];
    cur.name = body.querySelector(".p-name").value.trim() || `API ${selectedProvider + 1}`;
    const kindEl = body.querySelector(".p-kind");
    cur.kind = forcedKind || (kindEl ? kindEl.value : "openai");
    const q = (sel) => { const el = body.querySelector(sel); return el ? el.value.trim() : ""; };
    if (cur.kind === "tencent") {
      cur.secret_id = q(".p-secret-id");
      cur.secret_key = q(".p-secret-key");
      cur.app_id = q(".p-app-id");
      cur.region = q(".p-region");
      cur.base_url = "";
      cur.api_key = "";
      delete cur.engine;    // engines live in global_models[pid] now
    } else if (cur.kind === "doubao") {
      cur.api_key = q(".p-key");
      cur.app_id = q(".p-app-id");
      cur.base_url = "";
      delete cur.secret_id;
      delete cur.secret_key;
    } else {
      cur.base_url = q(".p-url");
      cur.api_key = q(".p-key");
      delete cur.secret_id;
      delete cur.secret_key;
      delete cur.app_id;
    }
  }

  /* ---- global model pool: which provider's which models are usable ---- */
  let globalPool = {};              // {provider_id: [models]} working copy
  let poolBrowse = [];              // models fetched for the selected provider
  let poolCaps = {};                // model id -> {kind, label, testable}
  let poolFetched = false;          // has 获取模型 run this session
  let poolProvider = null;          // which provider poolBrowse belongs to

  function healthKey(pid, model) { return `${pid || ""}||${model || ""}`; }

  function healthFor(pid, model) {
    return (cfgCache?.model_health || {})[healthKey(pid, model)] || null;
  }

  async function fetchModels(providerId) {
    if (modelCache[providerId]) return modelCache[providerId];
    const res = await api(`/api/config/models?provider_id=${encodeURIComponent(providerId)}`);
    modelCache[providerId] = res;
    // the server persisted the fetched catalog; mirror it for this page only.
    // global_models (the checked pool) is deliberately NOT touched — fetching
    // shows what exists, the user decides what to add.
    if (cfgCache && Array.isArray(res.catalog)) {
      cfgCache.model_catalog = {
        ...(cfgCache.model_catalog || {}), [providerId]: [...res.catalog],
      };
    }
    return res;
  }

  // Save the provider list + the working global model pool in one PUT.
  async function saveModelsPage() {
    collectProviders();
    try {
      await api("/api/config", {
        method: "PUT",
        body: JSON.stringify({
          providers,
          global_models: globalPool,
        }),
      });
      cfgCache = await api("/api/config");
      providers = (cfgCache.providers || []).map((p) => ({ ...p }));
      return true;
    } catch (err) { toast(err.message); return false; }
  }

  init();
}

/* ================= Transcribe settings ================= */
function renderTranscribeSettings() {
  document.title = "转写设置 · DeepRead";
  let cfgCache = null;
  let providers = [];             // filled by init() — the provider <select>s read it
  // per-role ordered selection (first = primary, failover order)
  const rolePicked = { chat: [], asr: [], vision: [] };
  const roleFilter = { chat: "", asr: "", vision: "" };
  const ROLE_META = [
    { key: "asr", name: "🎙 语音转写", tag: "ASR", provKey: "asr_provider" },
    { key: "vision", name: "🖼 画面字幕 OCR", tag: "Vision", provKey: "vision_provider" },
    { key: "chat", name: "📝 翻译与精讲", tag: "Chat", provKey: "chat_provider" },
  ];

  $app.innerHTML = shell("transcribe", `
    <div class="page settings-split">
      <h1>转写设置</h1>
      <section class="set-main">

        <div class="cfg-card" data-sec="asr">
          <div class="cfg-card-head"><span class="cfg-card-title">🎙 语音转写</span></div>
          <div class="fbox-stack">
            <div class="fbox">
              <div class="fbox-label">语音转写用哪个 API 提供商</div>
              <select id="tr-prov-asr" class="fbox-ctl"></select>
            </div>
            <div class="fbox">
              <div class="fbox-label">转写模型（可多选，按顺序兜底）</div>
              <div class="mp-slot" id="tr-mp-asr"></div>
            </div>
            <div class="fbox">
              <div class="fbox-label">转写并发数</div>
              <input type="number" id="cfg-asr-workers" class="fbox-ctl" min="1" max="8">
              <div class="fbox-desc">切段兜底模式的分段转写并发（2-6），整段 URL 模式不适用</div>
            </div>
            <div class="fbox">
              <div class="fbox-label">识别模式</div>
              <div id="tr-asr-mode" class="asr-mode-radios">
                <label><input type="radio" name="tr-asr-mode" value="segmented">切段直传（本地切段后分片直传）</label>
                <label><input type="radio" name="tr-asr-mode" value="filetrans">整段 URL 识别（腾讯云 filetrans / 豆包）<span id="tr-asr-filetrans-note"></span></label>
              </div>
              <div class="fbox-desc">切段直传：本地切片后分片直传，可多选模型/引擎按顺序 fallback。整段 URL 识别：整段交厂商拉取识别，无大小上限，识别中途失败会自动降级回切段。两种方式都不预选，需自己指定；未选择时生成课程会报错。腾讯云的引擎在「模型配置」页该 API 下勾选，这里按顺序引用。</div>
            </div>
            <div class="fbox">
              <div class="fbox-label">公网回调域名</div>
              <input id="tr-public-url" class="fbox-ctl" placeholder="https://你的主机名.ts.net">
              <div class="fbox-desc">整段 URL 识别时由云厂商回源拉取录音，必须能从公网访问本服务</div>
            </div>
          </div>
          <div class="fbox-foot">
            <button class="primary" id="tr-save-asr">保存语音转写</button>
            <span class="fbox-dirty">未保存的改动</span>
          </div>
        </div>

        <div class="cfg-card" data-sec="vision">
          <div class="cfg-card-head"><span class="cfg-card-title">🖼 画面字幕 OCR</span></div>
          <div class="fbox-stack">
            <div class="fbox">
              <div class="fbox-label">画面字幕识别用哪个 API 提供商</div>
              <select id="tr-prov-vision" class="fbox-ctl"></select>
            </div>
            <div class="fbox">
              <div class="fbox-label">OCR 模型（留空则复用翻译与精讲的主模型）</div>
              <div class="mp-slot" id="tr-mp-vision"></div>
            </div>
            <div class="fbox">
              <div class="fbox-label">OCR 并发数</div>
              <input type="number" id="cfg-ocr-workers" class="fbox-ctl" min="1" max="12">
              <div class="fbox-desc">每帧图片识别并发（3-10，默认 8）</div>
            </div>
            <div class="fbox">
              <div class="fbox-label">抽帧方式（影响生成速度）</div>
              <select id="cfg-ocr-extract-mode" class="fbox-ctl">
                <option value="single_pass">单遍解码出帧（最快 · 默认）</option>
                <option value="seek">逐帧精确 seek（旧方式 · 慢）</option>
              </select>
              <div class="fbox-desc">单遍解码：完整过一遍视频、在每个采样点精确出帧，N1 上 12 分钟竖屏视频约 3-5 分钟。逐帧 seek：每个采样点单独起 ffmpeg、从关键帧逐帧解码到目标点，同样的视频可能要 30 分钟以上。单遍失败会自动回退逐帧 seek。</div>
            </div>
            <div class="fbox">
              <div class="fbox-label">抽帧解码线程数</div>
              <input type="number" id="cfg-ocr-extract-threads" class="fbox-ctl" min="1" max="8">
              <div class="fbox-desc">ffmpeg 单进程解码线程数，N1 四核建议 4（单遍模式跑满全部核心）。逐帧 seek 模式下 4 个并发进程会互相争抢，建议改 2。</div>
            </div>
            <div class="fbox">
              <div class="fbox-label">字幕区域</div>
              <div class="fbox-desc">自动识别：生成课程时按画面像素定位字幕条（字幕偏上、双语两行、无字幕都能适配），无需手动设置。定位失败时回退到画面底部 30%。</div>
            </div>
          </div>
          <div class="fbox-foot">
            <button class="primary" id="tr-save-vision">保存画面字幕 OCR</button>
            <span class="fbox-dirty">未保存的改动</span>
          </div>
        </div>

        <div class="cfg-card" data-sec="chat">
          <div class="cfg-card-head"><span class="cfg-card-title">📝 翻译与精讲</span></div>
          <div class="fbox-stack">
            <div class="fbox">
              <div class="fbox-label">翻译与精讲讲解用哪个 API 提供商</div>
              <select id="tr-prov-chat" class="fbox-ctl"></select>
            </div>
            <div class="fbox">
              <div class="fbox-label">翻译与精讲模型（可多选，按顺序兜底）</div>
              <div class="mp-slot" id="tr-mp-chat"></div>
            </div>
            <div class="fbox">
              <div class="fbox-label">翻译并发数</div>
              <input type="number" id="cfg-tr-workers" class="fbox-ctl" min="1" max="8">
              <div class="fbox-desc">翻译批次并发（1-6）</div>
            </div>
          </div>
          <div class="fbox-foot">
            <button class="primary" id="tr-save-chat">保存翻译与精讲</button>
            <span class="fbox-dirty">未保存的改动</span>
          </div>
        </div>

        <div class="cfg-card" data-sec="cache">
          <div class="cfg-card-head"><span class="cfg-card-title">💾 结果缓存</span></div>
          <div class="fbox-stack">
            <div class="fbox">
              <label class="switch-row">
                <input type="checkbox" id="cfg-cache-enabled">
                <span class="switch-ui"></span>
                <div class="switch-text"><b>启用转写 / OCR 结果缓存</b><small>同一视频、同一配置下重新生成时直接复用上次结果，不再调用付费 API（省时省钱，但改了结果也看不到）</small></div>
              </label>
              <div class="fbox-desc">默认关闭：每次生成都重新识别。打开后 ASR / OCR 结果按「视频内容 + 提供商 + 模型 + 参数」缓存，参数或视频变了会自动失效重新调用。</div>
            </div>
          </div>
          <div class="fbox-foot">
            <button class="primary" id="tr-save-cache">保存缓存设置</button>
            <span class="fbox-dirty">未保存的改动</span>
          </div>
        </div>

      </section>
    </div>`);

  // ---- sectioned saving -------------------------------------------------
  // Each card PUTs only its own fields. put_config overwrites just the keys
  // present in the body, so saving OCR can neither clobber an unsaved ASR
  // edit nor be blocked by another section's validation.
  function numOf(id, dflt) {
    return parseInt(document.getElementById(id)?.value, 10) || dflt;
  }

  /** Provider + ordered model list for one role, model-free kinds forced empty. */
  function roleBody(role) {
    const pid = document.getElementById(`tr-prov-${role}`)?.value || "";
    const models = isModelFreeRole(role) ? [] : [...rolePicked[role]];
    return {
      [`${role}_provider`]: pid,
      [`${role}_models`]: models,
      [`${role}_model`]: models[0] || "",
    };
  }

  function asrSectionBody() {
    return {
      ...roleBody("asr"),
      // no fallback: an unselected mode must stay empty so validateAsrSection
      // can refuse it, instead of silently writing "segmented" on the user's
      // behalf and then reading it back as if they had chosen it
      asr_mode: document.querySelector('input[name="tr-asr-mode"]:checked')?.value || "",
      public_base_url: document.getElementById("tr-public-url").value.trim(),
      asr_workers: numOf("cfg-asr-workers", 4),
    };
  }
  function visionSectionBody() {
    return {
      ...roleBody("vision"),                                   // may stay empty -> chat fallback
      ocr_workers: numOf("cfg-ocr-workers", 8),
      ocr_extract_mode: document.getElementById("cfg-ocr-extract-mode")?.value || "single_pass",
      ocr_extract_threads: numOf("cfg-ocr-extract-threads", 4),
    };
  }
  function chatSectionBody() {
    return { ...roleBody("chat"), translate_workers: numOf("cfg-tr-workers", 3) };
  }
  function cacheSectionBody() {
    return { cache_enabled: !!document.getElementById("cfg-cache-enabled")?.checked };
  }

  function validateAsrSection() {
    // tencent / doubao transcribe without any model name — skip the check
    if (!isModelFreeRole("asr") && !rolePicked.asr.length) {
      toast("请为「语音转写」选择至少一个模型");
      return false;
    }
    const mode = document.getElementById("tr-asr-mode").value;
    const kind = providerKind(roleProviderId("asr"));
    // openai-compatible engines have exactly one submission path, so the
    // choice is meaningless there — only a signed-credential engine branches
    if (kind === "tencent" && !mode) {
      toast("请选择语音转写的提交方式（切段直传 / 整段 URL 识别）");
      return false;
    }
    if (mode === "filetrans") {
      const kindOk = FILETRANS_KINDS.has(kind);
      const url = document.getElementById("tr-public-url").value.trim();
      if (!kindOk || !url) {
        toast("整段 URL 识别需要腾讯云/豆包提供商，并填写公网回调域名");
        return false;
      }
    }
    return true;
  }
  function validateVisionSection() { return true; }   // empty vision is legal: OCR reuses chat
  function validateChatSection() {
    if (!rolePicked.chat.length) { toast("请为「翻译与精讲」选择至少一个模型"); return false; }
    return true;
  }

  const SECTION_SAVE = {
    asr:    { btn: "tr-save-asr",    ok: "语音转写设置已保存",      validate: validateAsrSection,    body: asrSectionBody },
    vision: { btn: "tr-save-vision", ok: "画面字幕 OCR 设置已保存", validate: validateVisionSection, body: visionSectionBody },
    chat:   { btn: "tr-save-chat",   ok: "翻译与精讲设置已保存",    validate: validateChatSection,   body: chatSectionBody },
    cache:  { btn: "tr-save-cache",  ok: "缓存设置已保存",          validate: () => true,            body: cacheSectionBody },
  };

  async function saveSection(sec) {
    const spec = SECTION_SAVE[sec];
    if (!spec || !spec.validate()) return;
    const btn = document.getElementById(spec.btn);
    const foot = btn?.closest(".fbox-foot");
    if (btn) btn.disabled = true;
    try {
      await api("/api/config", { method: "PUT", body: JSON.stringify(spec.body()) });
      cfgCache = await api("/api/config");   // refresh pools / health, keep in-page edits
      foot?.classList.remove("dirty");
      toast(spec.ok);
    } catch (err) {
      toast("保存失败: " + err.message);
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  // ---- unsaved-change marker -------------------------------------------
  // input/change bubble from the card's controls; programmatic `.value = …`
  // in init() fires neither, so bootstrapping cannot mark anything dirty.
  let booting = true;
  function cardOf(sec) { return $app.querySelector(`.cfg-card[data-sec="${sec}"]`); }
  function markDirty(sec) {
    if (booting) return;
    cardOf(sec)?.querySelector(".fbox-foot")?.classList.add("dirty");
  }
  ["asr", "vision", "chat", "cache"].forEach((sec) => {
    const card = cardOf(sec);
    if (!card) return;
    const onEdit = () => markDirty(sec);
    card.addEventListener("input", onEdit);
    card.addEventListener("change", onEdit);
  });

  function globalPoolFor(pid) {
    return (cfgCache?.global_models || {})[pid] || [];
  }

  function healthFor(pid, model) {
    return (cfgCache?.model_health || {})[`${pid || ""}||${model || ""}`] || null;
  }

  /**
   * Provider kinds whose ASR path ignores the model/engine name completely
   * (see pipeline/transcribe.py::_provider(): kind="doubao" -> Volcano async
   * task reads credentials only). Tencent used to be here too, but its
   * engines are now a multi-select pool in global_models — the picker below
   * references them exactly like any model list. Doubao exposes no model
   * list, so asking for a model there is an unresolvable dead end: the
   * picker is dropped and Save skips the "at least one model" check.
   */
  const MODEL_FREE_ASR_KINDS = {
    doubao: "火山豆包录音文件识别无需选择模型 —— 识别能力由该 API 的 API Key / AppID 决定，在「模型配置」页里填写即可。",
  };

  // Which provider kinds each role can actually drive. Mirrors ROLE_KINDS in
  // server.py: chat / vision go through the OpenAI-compatible
  // /chat/completions path (groq speaks it too), while asr additionally
  // supports the two cloud channels that read credentials and ignore the model.
  // The server rejects an explicitly submitted tencent/doubao chat/vision
  // pick with 400, so these dropdowns must never offer one.
  const OPENAI_LIKE_KINDS = ["openai", "groq"];
  const ROLE_PROVIDER_KINDS = {
    chat: OPENAI_LIKE_KINDS,
    vision: OPENAI_LIKE_KINDS,
    asr: [...OPENAI_LIKE_KINDS, "tencent", "doubao"],
  };
  // the only provider kinds with an async 整段 URL (filetrans) channel
  const FILETRANS_KINDS = new Set(["tencent", "doubao"]);
  // per-role cap on the failover list — mirrors lesson.py::_MODEL_LIMIT. The
  // pipeline truncates silently; doing it here lets us say so out loud.
  const ROLE_MODEL_LIMIT = { chat: 8, asr: 6, vision: 6 };
  // Capability kinds no text/audio role can use. model_kind.py guesses these
  // from model NAMES, so a wrong guess must never hide a model the user knows
  // works: these are only ordered last and labelled, never filtered out.
  const JUNK_KINDS = new Set(["tts", "embed", "rerank", "image", "video"]);

  function capOf(model) {
    return (cfgCache?.model_caps || {})[model] || null;
  }

  /** Capability chip, same markup the model page uses. */
  function capChip(model) {
    const cap = capOf(model);
    if (!cap) return "";
    return `<span class="cap-chip cap-${esc(cap.kind)}">${esc(cap.label)}</span>`;
  }

  function isJunkForRole(model) {
    return JUNK_KINDS.has(capOf(model)?.kind || "");
  }

  /** Providers this role may use, in the order the model page lists them. */
  function roleProviderOptions(role) {
    const kinds = ROLE_PROVIDER_KINDS[role] || OPENAI_LIKE_KINDS;
    return providers.filter((p) => kinds.includes(p.kind || "openai"));
  }

  function providerKind(pid) {
    const prov = providers.find((p) => p.id === pid);
    return (prov && prov.kind) || "openai";
  }

  /** Provider id currently selected for a role ("" when the select is empty). */
  function roleProviderId(role) {
    return document.getElementById(`tr-prov-${role}`)?.value || "";
  }

  /**
   * True when the role's current provider has no model to pick.
   * Only ASR can be model-free today (tencent / doubao).
   */
  function isModelFreeRole(role) {
    if (role !== "asr") return false;
    return Boolean(MODEL_FREE_ASR_KINDS[providerKind(roleProviderId(role))]);
  }

  /**
   * Whether 整段 URL 识别 can be used right now.
   *
   * Only tencent / doubao have an async filetrans channel, and both need a
   * public callback domain because the provider downloads the audio from us
   * (doubao has no other channel at all; tencent degrades to segmented mode).
   */
  function filetransAvailability() {
    const kind = providerKind(roleProviderId("asr"));
    const url = (document.getElementById("tr-public-url")?.value || "").trim();
    return { kindOk: FILETRANS_KINDS.has(kind), urlOk: Boolean(url) };
  }

  /**
   * Grey out / annotate the 识别模式 option that the current setup cannot do.
   *
   * Rendered as two radios with NO preselection (a select needs a placeholder
   * or a default — radios can simply sit unchecked), so nothing is picked on
   * the user's behalf and an empty save is refused with a named error.
   */
  function applyAsrModeOptions() {
    const wrapEl = document.getElementById("tr-asr-mode");
    if (!wrapEl) return;
    const av = filetransAvailability();
    // keep whatever the user picked in this page, else the stored value.
    // No default: this page must never pre-pick a mode for the user.
    const checked = wrapEl.querySelector('input[name="tr-asr-mode"]:checked');
    const want = (checked && checked.value) || cfgCache?.asr_mode || "";
    const fileRadio = wrapEl.querySelector('input[name="tr-asr-mode"][value="filetrans"]');
    if (fileRadio) fileRadio.disabled = !av.kindOk;
    const noteEl = document.getElementById("tr-asr-filetrans-note");
    if (noteEl) {
      noteEl.textContent = av.kindOk
        ? (av.urlOk ? "" : "（需先填公网回调域名）")
        : "（仅腾讯云/豆包支持）";
    }
    // an option we just disabled must not stay checked, and no checked radio
    // stays unchecked so the save is refused instead of guessed
    wrapEl.querySelectorAll('input[name="tr-asr-mode"]').forEach((r) => {
      r.checked = r.value === want && !(want === "filetrans" && !av.kindOk);
    });
  }

  /** Redraw a role picker (and anything that quotes it). */
  function redrawRole(role) {
    // model add/remove/reorder and provider switches never fire input/change
    markDirty(role);
    drawRolePicker(role);
    // the OCR picker states which chat model it falls back to, so it has to
    // follow the chat selection
    if (role === "chat") drawRolePicker("vision");
  }

  /**
   * Append one model to a provider's global pool and re-read the config.
   *
   * put_config prunes role model lists against a *known* pool, so a model that
   * only exists in this page's picker would be dropped by the next Save. The
   * PUT replaces the whole `global_models` table, hence the spread of the
   * existing keys.
   */
  async function addToGlobalPool(pid, model) {
    if (!pid) { toast("请先选择一个 API 提供商"); return false; }
    const pool = { ...(cfgCache?.global_models || {}) };
    pool[pid] = [...new Set([...(pool[pid] || []), model])];
    try {
      await api("/api/config", { method: "PUT", body: JSON.stringify({ global_models: pool }) });
      cfgCache = await api("/api/config");
      return true;
    } catch (err) {
      toast("保存模型到全局列表失败: " + err.message);
      return false;
    }
  }

  function drawRolePicker(role) {
    const slot = document.getElementById(`tr-mp-${role}`);
    if (!slot) return;
    const pid = document.getElementById(`tr-prov-${role}`)?.value || "";
    const chosen = rolePicked[role];
    // doubao: no model to choose — explain what is actually used
    // instead of rendering an empty picker the user can never satisfy
    if (isModelFreeRole(role)) {
      slot.innerHTML = `<div class="mp-empty">${esc(MODEL_FREE_ASR_KINDS[providerKind(pid)])}</div>`;
      return;
    }
    // no provider at all (provider list empty): nothing to add models to
    if (!pid) {
      slot.innerHTML = `<div class="mp-empty">请先在上方选择一个 API 提供商（没有可选时，先到「模型配置」页添加 API），再回来挑模型。</div>`;
      return;
    }
    const pool = globalPoolFor(pid);
    const availAll = pool;                    // everything, incl. already chosen
    const avail = pool.filter((m) => !chosen.includes(m));   // still addable
    const maxModels = ROLE_MODEL_LIMIT[role] || 8;
    const rows = chosen.length ? chosen.map((m, i) => {
      const bad = healthFor(pid, m);
      return `
        <div class="mp-item ${bad ? "bad" : ""}">
          <span class="mp-idx">${i + 1}</span>
          <span class="mp-name" title="${esc(m)}">${esc(m)}</span>${capChip(m)}
          ${bad ? `<span class="mp-bad" title="${esc(bad.message || "上次调用失败")}">⚠ 报错</span>` : ""}
          <button class="mp-up" data-up="${i}" title="上移" ${i === 0 ? "disabled" : ""}>▲</button>
          <button class="mp-del" data-del="${i}" title="移除">✕</button>
        </div>`;
    }).join("") : `<div class="mp-empty">还没有选择模型 — 从下方搜索框或「＋ 手动添加」加入该 API 的模型。</div>`;
    // A provider with no global model pool used to render no add-row at all,
    // which left the user with no button to click. Always render the entry
    // points and explain how to fill the pool.
    const poolHint = pool.length
      ? ""
      : `<div class="mp-warn">该 API 还没有全局模型 —— 可到「模型配置」页点「↻ 获取模型」，或直接用下方「＋ 手动添加」输入模型名。</div>`;
    // vision may stay empty: OCR then reuses the chat primary (same provider
    // chain), which may not accept images at all — say so instead of guessing
    const visionHint = (role === "vision" && !chosen.length)
      ? (rolePicked.chat.length
        ? `<div class="mp-hint" id="tr-vision-fallback">未选择 OCR 模型时，将使用「翻译与精讲」的主模型 <b>${esc(rolePicked.chat[0])}</b>（可能不支持图片输入）。</div>`
        : `<div class="mp-hint" id="tr-vision-fallback">未选择任何模型，OCR 将被跳过（不提取画面字幕，只保留语音字幕）。</div>`)
      : "";
    const recommendHint = role === "asr"
      ? (OPENAI_LIKE_KINDS.includes(providerKind(pid))
        ? `<div class="mp-hint" style="margin-top:8px">💡 推荐 <b>qwen-audio-3.0-asr-flash</b>：走原生识别接口，返回<b>逐词精确时间戳</b>，字幕对得准。<b>qwen3.x-omni-flash</b> 也能转写，但没有时间戳（字幕只能估算）。</div>`
        : `<div class="mp-hint" style="margin-top:8px">💡 列表来自「模型配置」页该 API 勾选的识别引擎；第一个是主引擎，转写失败自动按顺序换下一个。</div>`)
      : "";
    slot.innerHTML = `
      <div class="mp-list">${rows}</div>
      ${poolHint}
      <div class="mp-add-row">
        <div class="mp-combo">
          <input type="text" class="mp-combo-input" placeholder="搜索并添加模型（${avail.length} 个可选）" autocomplete="off">
          <div class="mp-combo-list" hidden></div>
        </div>
        <button class="mp-manual-add" title="手动输入模型名">＋ 手动添加</button>
      </div>
      <div class="mp-hint">点候选项直接加入；可多选，按顺序尝试：第一个是主模型，报错时自动换下一个。每个环节最多 ${maxModels} 个。</div>${recommendHint}${visionHint}`;

    slot.querySelectorAll("[data-up]").forEach((btn) => {
      btn.onclick = () => {
        const i = +btn.dataset.up;
        if (i > 0) {
          [chosen[i - 1], chosen[i]] = [chosen[i], chosen[i - 1]];
          redrawRole(role);
        }
      };
    });
    slot.querySelectorAll("[data-del]").forEach((btn) => {
      btn.onclick = () => {
        chosen.splice(+btn.dataset.del, 1);
        redrawRole(role);
      };
    });
    // same searchable-dropdown behaviour as the model page: type to filter,
    // click a candidate to add it — no separate search box + <select> + button
    const comboInput = slot.querySelector(".mp-combo-input");
    const comboList = slot.querySelector(".mp-combo-list");
    if (comboInput && comboList) {
      const renderCombo = () => {
        const q = comboInput.value.toLowerCase().trim();
        // include already-chosen models (dimmed) so it's clear they are in the
        // list, not missing from the provider. Capability chips + a stable
        // sort put the can-never-work kinds (tts / embed / image …) last —
        // they are still offered, because the classifier guesses from names.
        const matches = availAll
          .filter((m) => !q || m.toLowerCase().includes(q))
          .slice()
          .sort((a, b) => (isJunkForRole(a) ? 1 : 0) - (isJunkForRole(b) ? 1 : 0))
          .slice(0, 300);
        comboList.innerHTML = matches.length
          ? matches.map((m) => {
              const already = chosen.includes(m);
              const warn = isJunkForRole(m)
                ? `<span class="mp-combo-tag" style="color:#b45309">可能不适用</span>`
                : "";
              return already
                ? `<div class="mp-combo-item picked">${esc(m)}${capChip(m)}${warn}<span class="mp-combo-tag">已添加</span></div>`
                : `<div class="mp-combo-item" data-pick="${esc(m)}">${esc(m)}${capChip(m)}${warn}</div>`;
            }).join("")
          : `<div class="mp-combo-none">无匹配模型</div>`;
        comboList.hidden = false;
        comboList.querySelectorAll("[data-pick]").forEach((el) => {
          el.onclick = (ev) => {
            ev.stopPropagation();
            const m = el.dataset.pick;
            if (!m || chosen.includes(m)) return;
            if (chosen.length >= maxModels) {
              toast(`每个环节最多 ${maxModels} 个模型，超出部分不会生效`);
              return;
            }
            chosen.push(m);
            roleFilter[role] = "";
            redrawRole(role);
          };
        });
      };
      comboInput.onfocus = renderCombo;
      comboInput.oninput = renderCombo;
      comboInput.onkeydown = (e) => {
        if (e.key === "Escape") { comboList.hidden = true; return; }
        if (e.key !== "Enter") return;
        const first = comboList.hidden ? null : comboList.querySelector("[data-pick]");
        if (first) first.click();
      };
    }
    const manualBtn = slot.querySelector(".mp-manual-add");
    if (manualBtn) {
      manualBtn.onclick = async () => {
        const name = await inputDialog("添加模型", "输入模型名称：");
        const clean = (name || "").trim();
        if (!clean) return;
        if (chosen.includes(clean)) { toast(`${clean} 已在列表中`); return; }
        if (chosen.length >= maxModels) {
          toast(`每个环节最多 ${maxModels} 个模型，超出部分不会生效`);
          return;
        }
        // Write it into the provider's global pool FIRST: put_config prunes
        // role lists against a pool it knows, so a name that only lives in
        // this picker would vanish on the next Save. If the PUT fails we do
        // NOT add it to the picker — an entry that cannot be saved is a lie.
        const saved = await addToGlobalPool(pid, clean);
        if (!saved) return;
        chosen.push(clean);
        redrawRole(role);
      };
    }
  }

  function drawAllRolePickers() { ROLE_META.forEach((r) => drawRolePicker(r.key)); }

  function drawRoleProviders() {
    ROLE_META.forEach((r) => {
      const sel = document.getElementById(`tr-prov-${r.key}`);
      if (!sel) return;
      const prev = sel.value || cfgCache?.[r.provKey] || "";
      // Only the kinds this role can drive. put_config answers an explicitly
      // submitted tencent/doubao chat/vision provider with 400, so offering
      // one here would only produce a save that fails.
      const legal = roleProviderOptions(r.key);
      sel.innerHTML = legal.length
        ? legal.map((p) => `<option value="${esc(p.id)}">${esc(p.name || p.id)}</option>`).join("")
        : `<option value="">（请先在模型配置页添加 API）</option>`;
      // Assigning a value that is not among the options silently does nothing
      // and the browser keeps the FIRST option — which may itself be an
      // illegal kind. So pick explicitly: keep a still-legal stored value,
      // otherwise fall back to the first legal provider.
      if (prev && legal.some((p) => p.id === prev)) {
        sel.value = prev;
      } else {
        sel.value = legal.length ? legal[0].id : "";
      }
      // switching provider must reload that provider's chosen models: the old
      // selection belongs to the previous provider's pool and no longer applies
      sel.onchange = () => {
        // switching to a model-free provider (tencent/doubao) means the old
        // selection is meaningless — drop it so Save cannot write stale model
        // names that belong to the previous provider
        if (isModelFreeRole(r.key)) {
          rolePicked[r.key] = [];
        } else {
          const pool = globalPoolFor(sel.value);
          rolePicked[r.key] = rolePicked[r.key].filter((m) => pool.includes(m));
        }
        if (r.key === "asr") applyAsrModeOptions();   // filetrans depends on kind
        redrawRole(r.key);
      };
    });
    applyAsrModeOptions();
  }

  async function init() {
    cfgCache = await api("/api/config");
    providers = (cfgCache.providers || []).map((p) => ({ ...p }));
    ROLE_META.forEach((r) => {
      const models = (cfgCache[`${r.key}_models`] || []).length
        ? cfgCache[`${r.key}_models`]
        : [cfgCache?.[`${r.key}_model`]].filter(Boolean);
      rolePicked[r.key] = [...models];
    });
    document.getElementById("cfg-ocr-workers").value = cfgCache.ocr_workers || 8;
    document.getElementById("cfg-ocr-extract-mode").value =
      cfgCache.ocr_extract_mode === "seek" ? "seek" : "single_pass";
    document.getElementById("cfg-ocr-extract-threads").value = cfgCache.ocr_extract_threads || 4;
    document.getElementById("cfg-asr-workers").value = cfgCache.asr_workers || 4;
    document.getElementById("cfg-tr-workers").value = cfgCache.translate_workers || 3;
    document.getElementById("tr-public-url").value = cfgCache.public_base_url || "";
    document.getElementById("cfg-cache-enabled").checked = !!cfgCache.cache_enabled;
    const urlInput = document.getElementById("tr-public-url");
    // the domain decides whether filetrans is usable at all — re-evaluate live
    if (urlInput) urlInput.oninput = () => applyAsrModeOptions();
    drawRoleProviders();
    // a model-free ASR provider (tencent/doubao) has no model to carry over —
    // discard whatever the stored config still holds so the picker state and
    // the eventual Save body agree
    ROLE_META.forEach((r) => {
      if (isModelFreeRole(r.key)) rolePicked[r.key] = [];
    });
    drawAllRolePickers();
    booting = false;            // from here on, edits mark their card dirty
  }

  document.getElementById("tr-save-asr").onclick = () => saveSection("asr");
  document.getElementById("tr-save-vision").onclick = () => saveSection("vision");
  document.getElementById("tr-save-chat").onclick = () => saveSection("chat");
  document.getElementById("tr-save-cache").onclick = () => saveSection("cache");

  init();
}

/* ================= Import settings (platform cookies) ================= */
const COOKIE_ICONS = { douyin: "🎵", bilibili: "📺", youtube: "▶️" };

function renderImportSettings() {
  document.title = "导入设置 · DeepRead";
  $app.innerHTML = shell("import", `
    <div class="page page-narrow">
      <h1>导入设置</h1>

      <div class="cfg-card">
        <div class="cfg-card-head">
          <span class="cfg-card-title">🔑 平台 Cookies</span>
          <span class="cfg-card-sub">下载 B站 CC 双语字幕、YouTube 字幕、需要登录的抖音视频时自动使用。
            Cookie 只保存在服务器的 data/cookies/，保存后不会回显内容。</span>
        </div>
        <div class="cookie-list" id="cookie-list">
          <div class="panel-empty" style="padding:14px">读取中…</div>
        </div>
      </div>

      <div class="cfg-card">
        <div class="cfg-card-head"><span class="cfg-card-title">📖 如何获取</span></div>
        <div class="cookie-help">
          <p><b>B站 / YouTube：</b>在浏览器登录对应网站，安装 Cookie-Editor 一类扩展，
            选择 Export → 复制 JSON，粘贴到上方对应平台的「粘贴」窗口；也可以直接上传导出的
            cookies.txt。B站 CC 字幕必须有 <code>SESSDATA</code>，否则平台不会返回字幕列表。</p>
          <p><b>抖音：</b>登录 douyin.com 后导出 cookies（含 <code>sessionid</code>）。公开视频不配置也能下载，
            配置后风控失败更少。</p>
          <p><b>接入流程：</b>保存 cookies → 到素材库对链接素材点「下载字幕」单独下载字幕
            → 再点「重新生成课程」。生成时字幕会优先于画面 OCR，并自动带上官方中文翻译。</p>
          <p class="cal-hint">安全提示：Cookie 等同于登录态，请只在自己的服务器使用，不要粘贴到公共环境。</p>
        </div>
      </div>
    </div>`);

  const listEl = document.getElementById("cookie-list");

  function stateHtml(p) {
    if (!p.configured) return `<span class="cookie-state">未配置</span>`;
    if (p.has_login) return `<span class="cookie-state ok">已配置 · ${p.count} 条</span>`;
    return `<span class="cookie-state warn" title="${esc((p.warnings || [])[0] || "")}">已配置 · 未含登录态</span>`;
  }

  async function loadCookies() {
    try {
      const data = await api("/api/cookies");
      listEl.innerHTML = (data.platforms || []).map((p) => `
        <div class="cookie-row">
          <div class="cookie-main">
            <span class="cookie-icon">${COOKIE_ICONS[p.platform] || "🔑"}</span>
            <div class="cookie-text">
              <div class="cookie-name">${esc(p.label)}</div>
              <div class="cookie-sub">${esc(p.hint)}</div>
              ${p.configured ? `<div class="cookie-meta">${p.count} 条 · ${p.domains.map(esc).join(", ")}${p.updated_at ? " · 更新于 " + fmtCNTime(p.updated_at) : ""}</div>` : ""}
              ${p.configured && !p.has_login && p.warnings?.length ? `<div class="cookie-warn">${esc(p.warnings[0])}</div>` : ""}
            </div>
          </div>
          <div class="cookie-actions">
            ${stateHtml(p)}
            <button class="primary" data-cookie-edit="${esc(p.platform)}">${p.configured ? "更新" : "粘贴"}</button>
            ${p.configured ? `<button class="danger" data-cookie-del="${esc(p.platform)}">清除</button>` : ""}
          </div>
        </div>`).join("");

      listEl.querySelectorAll("[data-cookie-edit]").forEach((btn) => {
        btn.onclick = () => {
          const p = (data.platforms || []).find((x) => x.platform === btn.dataset.cookieEdit);
          if (p) openCookieDialog(p, loadCookies);
        };
      });
      listEl.querySelectorAll("[data-cookie-del]").forEach((btn) => {
        btn.onclick = () => {
          const p = (data.platforms || []).find((x) => x.platform === btn.dataset.cookieDel);
          if (!p) return;
          confirmDialog(`清除 ${p.label} Cookies`, "清除后，下载将不再携带该平台登录态。确定清除？", async () => {
            try {
              await api(`/api/cookies/${p.platform}`, { method: "DELETE" });
              toast(`${p.label} Cookies 已清除`);
              loadCookies();
            } catch (err) { toast(err.message); }
          });
        };
      });
    } catch (err) {
      listEl.innerHTML = `<div class="panel-empty" style="padding:14px">${esc(err.message || "读取失败")}</div>`;
    }
  }

  loadCookies();
}

function openCookieDialog(profile, onSaved) {
  document.querySelectorAll(".cal-overlay").forEach((el) => el.remove());
  const overlay = document.createElement("div");
  overlay.className = "cal-overlay";
  overlay.tabIndex = -1;
  overlay.innerHTML = `
    <div class="cal-panel cookie-panel" style="width:min(760px,96%)">
      <div class="cal-head">
        <b>${COOKIE_ICONS[profile.platform] || "🔑"} ${esc(profile.label)} Cookies</b>
        <button class="cal-close" aria-label="关闭">✕</button>
      </div>
      <div class="cal-hint" style="margin-top:6px">
        支持 Netscape cookies.txt、Cookie-Editor 导出的 JSON，或 <code>a=b; c=d</code> 格式。
        保存后内容不会回显，只能更新或清除。
      </div>
      <textarea id="cookie-text" class="cookie-textarea" spellcheck="false"
        placeholder="# Netscape HTTP Cookie File&#10;.bilibili.com&#9;TRUE&#9;/&#9;TRUE&#9;0&#9;SESSDATA&#9;…"></textarea>
      <div class="cookie-file-row">
        <label class="cookie-file-btn">从文件读取<input type="file" id="cookie-file"
          accept=".txt,.json,text/plain,application/json" hidden></label>
        <span id="cookie-file-name" class="cal-hint"></span>
      </div>
      <div class="form-actions" style="margin-top:12px">
        <button class="primary" id="cookie-save" style="flex:1">保存</button>
        <button class="cal-close" style="flex-shrink:0">取消</button>
      </div>
    </div>`;
  document.body.appendChild(overlay);
  wireDialog(overlay, `${profile.label} Cookies`);

  const ta = overlay.querySelector("#cookie-text");
  const btn = overlay.querySelector("#cookie-save");
  const fileInput = overlay.querySelector("#cookie-file");
  const fileName = overlay.querySelector("#cookie-file-name");

  overlay.addEventListener("click", (e) => {
    if (e.target === overlay || e.target.closest(".cal-close")) overlay.remove();
  });
  overlay.addEventListener("keydown", (e) => {
    if (e.key === "Escape") { e.preventDefault(); overlay.remove(); }
  });
  fileInput.onchange = async () => {
    const file = fileInput.files?.[0];
    if (!file) return;
    try {
      ta.value = await file.text();
      fileName.textContent = `已读取 ${file.name}`;
    } catch {
      toast("读取文件失败");
    }
  };
  btn.onclick = async () => {
    const text = ta.value.trim();
    if (!text) { toast("请先粘贴或选择 Cookie 文件"); ta.focus(); return; }
    btn.disabled = true;
    const old = btn.textContent;
    btn.textContent = "保存中…";
    try {
      const res = await api(`/api/cookies/${profile.platform}`, {
        method: "PUT", body: JSON.stringify({ text }),
      });
      overlay.remove();
      toast(`${profile.label} Cookies 已保存`);
      if (res.status?.warnings?.length) toast(res.status.warnings[0], 5200);
      onSaved?.();
    } catch (err) {
      toast(err.message, 5200);
      btn.disabled = false;
      btn.textContent = old;
    }
  };
  ta.focus();
}

/* ================= Backup ================= */
function renderBackup() {
  document.title = "备份恢复 · DeepRead";
  $app.innerHTML = shell("backup", `
    <div class="page page-narrow">
      <h1>备份恢复</h1>

      <div class="cfg-card">
        <div class="cfg-card-head"><span class="cfg-card-title">⏰ 自动备份</span>
          <button id="bk-now" class="primary" style="padding:6px 16px">立即备份</button>
        </div>
        <div class="bk-settings-grid">
          <label class="switch-row">
            <input type="checkbox" id="bk-enabled">
            <span class="switch-ui"></span>
            <div class="switch-text"><b>每日自动备份</b><small>每天在设定时间自动创建备份</small></div>
          </label>
          <div class="bk-field">
            <label>备份时间</label>
            <input type="time" id="bk-time">
          </div>
          <div class="bk-field">
            <label>保留数量（份）</label>
            <input type="number" id="bk-keep" min="1" max="90">
          </div>
          <label class="switch-row" style="grid-column:1/-1">
            <input type="checkbox" id="bk-media">
            <span class="switch-ui"></span>
            <div class="switch-text"><b>包含媒体文件</b><small>备份原始视频/音频（每份备份可达数百 MB）；关闭则只备份数据，恢复后需补传媒体</small></div>
          </label>
        </div>
        <div class="form-actions" style="margin-top:12px">
          <button id="bk-save-settings" class="primary">保存设置</button>
        </div>
      </div>

      <div class="cfg-card">
        <div class="cfg-card-head"><span class="cfg-card-title">♻ 恢复</span></div>
        <div class="bk-restore-row">
          <input type="file" id="bk-restore-file" accept=".zip" style="flex:1;min-width:0">
          <button id="bk-restore" class="danger" style="flex-shrink:0;white-space:nowrap">恢复（覆盖数据）</button>
        </div>
        <div class="cal-hint" style="margin-top:8px">
          备份包含 API 配置与全部课程/素材数据。换部署环境：新机器 docker compose up 后在此上传备份，再按提示补传媒体即可。
        </div>
      </div>

      <div class="cfg-card">
        <div class="cfg-card-head"><span class="cfg-card-title">🗄 备份列表</span></div>
        <div id="bk-list"></div>
        <div id="bk-missing" style="margin-top:10px"></div>
      </div>
    </div>`);

  let cfgCache = null;
  let providers = [];

  async function loadBackupSettings() {
    cfgCache = await api("/api/config");
    document.getElementById("bk-enabled").checked = !!cfgCache.backup_enabled;
    document.getElementById("bk-time").value = cfgCache.backup_time || "04:00";
    document.getElementById("bk-keep").value = cfgCache.backup_keep || 3;
    document.getElementById("bk-media").checked = cfgCache.backup_include_media !== false;
  }

  async function refreshBackups() {
    const listEl = document.getElementById("bk-list");
    try {
      const items = await api("/api/backups");
      if (!items.length) {
        listEl.innerHTML = `<div class="panel-empty" style="padding:14px">暂无备份</div>`;
        return;
      }
      listEl.innerHTML = `<div class="table-scroll"><table class="bk-table"><tr><th>时间</th><th>类型</th><th>大小</th><th></th></tr>` +
        items.map((b) => `
        <tr>
          <td>${esc((b.created_at || "").replace("T", " ").slice(0, 19))}</td>
          <td>${b.auto ? "自动" : "手动"}${b.has_media ? ' <span class="badge">含媒体</span>' : ""}</td>
          <td>${b.size_mb} MB</td>
          <td>
            <a href="/api/backups/${esc(b.file)}/download" download>下载</a>
            <button class="danger bk-del" data-f="${esc(b.file)}" style="padding:2px 8px;font-size:12px">删除</button>
          </td>
        </tr>`).join("") + `</table></div>`;
      listEl.querySelectorAll(".bk-del").forEach((btn) => {
        btn.onclick = () => {
          confirmDialog("删除备份", "删除这个备份？", async () => {
            try {
              await api(`/api/backups/${btn.dataset.f}`, { method: "DELETE" });
            } catch (err) { toast(err.message); }
            refreshBackups();
          });
        };
      });
    } catch (err) {
      listEl.innerHTML = `<div class="panel-empty" style="padding:14px">加载失败: ${esc(err.message)}</div>`;
    }
  }

  document.getElementById("bk-save-settings").onclick = async () => {
    try {
      await api("/api/config", {
        method: "PUT",
        body: JSON.stringify({
          backup_enabled: document.getElementById("bk-enabled").checked,
          backup_time: document.getElementById("bk-time").value || "04:00",
          backup_keep: parseInt(document.getElementById("bk-keep").value, 10) || 3,
          backup_include_media: document.getElementById("bk-media").checked,
        }),
      });
      toast("备份设置已保存");
    } catch (err) { toast(err.message); }
  };

  document.getElementById("bk-now").onclick = async () => {
    try {
      await api("/api/backups/create", { method: "POST" });
      toast("备份完成");
      refreshBackups();
    } catch (err) { toast(err.message); }
  };

  document.getElementById("bk-restore").onclick = () => {
    const fi = document.getElementById("bk-restore-file");
    if (!fi.files[0]) { toast("请先选择备份 zip"); return; }
    confirmDialog("恢复备份", "恢复会覆盖当前的 API 配置和所有课程数据，确定继续？", async () => {
      const fd = new FormData();
      fd.append("file", fi.files[0]);
      try {
        const res = await api("/api/backups/restore", { method: "POST", body: fd });
        let msg = `恢复完成：${res.courses} 门课程${res.config ? " + API 配置" : ""}`;
        if (res.media_restored) msg += `；媒体 ${res.media_restored} 个`;
        if (res.missing_media?.length) {
          msg += `；${res.missing_media.length} 个课程缺媒体（见下方）`;
          renderMissingMedia(res.missing_media);
        } else {
          document.getElementById("bk-missing").innerHTML = "";
        }
        toast(msg, 5000);
        loadBackupSettings();
        refreshBackups();
      } catch (err) { toast("恢复失败: " + err.message, 5000); }
    });
  };

  function renderMissingMedia(missing) {
    document.getElementById("bk-missing").innerHTML = `
      <div class="section-title">缺媒体文件的课程（重新上传后自动关联）</div>` +
      missing.map((m) => `
      <div class="hs-card" style="padding:10px 14px">
        <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap">
          <span style="flex:1">${esc(m.title)}</span>
          <span class="cal-hint">需要文件名: ${esc(m.media_file)}</span>
          <label style="margin:0">
            <input type="file" class="mm-file" data-cid="${esc(m.course_id)}" style="width:auto">
          </label>
        </div>
      </div>`).join("");
    document.querySelectorAll(".mm-file").forEach((inp) => {
      inp.onchange = async () => {
        if (!inp.files[0]) return;
        const fd = new FormData();
        fd.append("file", inp.files[0]);
        fd.append("course_id", inp.dataset.cid);
        try {
          await api("/api/backups/media", { method: "POST", body: fd });
          toast("媒体已关联");
          inp.closest(".hs-card").style.display = "none";
        } catch (err) { toast(err.message); }
      };
    });
  }

  loadBackupSettings();
  refreshBackups();
}

/* ================= Logs ================= */
function renderLogs() {
  document.title = "日志 · DeepRead";
  $app.innerHTML = shell("logs", `
    <div class="page">
      <h1>日志</h1>

      <div class="cfg-card">
        <div class="cfg-card-head"><span class="cfg-card-title">📋 查询</span>
          <span style="display:flex;gap:12px;align-items:center">
            <a id="log-download-cat" href="/api/logs/export?category=audit" style="font-size:12.5px">导出当前视图</a>
            <a href="/api/logs/export?category=all" style="font-size:12.5px">导出全部 ZIP</a>
            <button id="log-clear" style="font-size:12.5px">清空日志</button>
          </span>
        </div>
        <div class="log-scope">
          <button data-scope="audit" class="active">审计日志</button>
          <button data-scope="run">运行日志</button>
          <span class="cal-hint" id="log-scope-hint">谁在什么时候对什么做了什么</span>
        </div>
        <div class="log-filter-row">
          <div class="log-tabs" id="log-tabs"></div>
          <input id="log-kw" type="text" placeholder="关键字（消息/详情/课程ID）" style="flex:1;min-width:160px">
          <input id="log-user" type="text" placeholder="用户" style="width:110px;flex-shrink:0">
          <input id="log-course" type="text" placeholder="课程ID" style="width:150px;flex-shrink:0">
          <select id="log-level" style="width:110px;flex-shrink:0">
            <option value="">全部级别</option>
            <option value="debug">debug</option>
            <option value="info">info</option>
            <option value="warn">warn</option>
            <option value="error">error</option>
          </select>
          <button id="log-refresh" style="flex-shrink:0">查询</button>
        </div>
        <div id="log-list" class="log-list"><div class="spinner"></div></div>
        <div style="display:flex;gap:12px;align-items:center;margin-top:8px">
          <button id="log-more" hidden>加载更多</button>
          <span class="cal-hint" id="log-live-hint">实时推送已连接（SSE）</span>
        </div>
      </div>
    </div>`);

  const SCOPES = {
    audit: {
      hint: "谁、在什么时候、对哪个用户/素材做了什么",
      tabs: [
        { cat: "audit", label: "全部" },
        { cat: "action", label: "用户操作" },
        { cat: "material", label: "素材" },
      ],
    },
    run: {
      hint: "课程生成过程、通道结果、运行错误与慢请求",
      tabs: [
        { cat: "run", label: "全部" },
        { cat: "pipeline", label: "课程生成" },
        { cat: "runtime", label: "运行 / 错误" },
      ],
    },
  };
  let curScope = "audit";
  let curCat = "audit";
  let cursor = null;
  const seen = new Set();
  const byId = new Map();

  const catTag = (c) => ({ runtime: "运行", pipeline: "生成", action: "操作", material: "素材", runlog: "课程日志" }[c] || c);
  const levelTag = (lv) => lv === "error" ? `<span class="log-lv err">ERROR</span>`
    : lv === "warn" ? `<span class="log-lv warn">WARN</span>`
    : lv === "debug" ? `<span class="log-lv dbg">DEBUG</span>` : "";

  function rowHtml(e) {
    const preview = e.detail == null ? "" : detailText(e.detail);
    const shown = preview.length > 140 ? preview.slice(0, 140) + "…" : preview;
    return `
      <div class="log-row ${e.level === "error" ? "log-err" : e.level === "warn" ? "log-warn" : ""}">
        <span class="log-ts">${esc((e.ts || "").replace("T", " ").slice(0, 19))}</span>
        <span class="log-cat">${catTag(e.category)}</span>
        ${levelTag(e.level)}
        ${(e.username || e.user_id) ? `<span class="log-user">${esc(e.username || e.user_id)}</span>` : ""}
        <span class="log-msg">${esc(e.message)}</span>
        ${e.course_id ? `<button class="log-cid" data-cid="${esc(e.course_id)}">课程日志</button>` : ""}
        <button class="log-more" data-id="${esc(e.id || "")}">详情</button>
        ${shown ? `<div class="log-detail">${esc(shown)}</div>` : ""}
      </div>`;
  }

  function wireRows(container, items) {
    items.forEach((e) => {
      if (e.id) { seen.add(e.id); byId.set(e.id, e); }
    });
    container.querySelectorAll(".log-more").forEach((btn) => {
      btn.onclick = () => {
        const e = byId.get(btn.dataset.id);
        if (e) showLogDetail(e);
      };
    });
    container.querySelectorAll(".log-cid").forEach((btn) => {
      btn.onclick = () => showCourseLogs(btn.dataset.cid);
    });
  }

  function filters() {
    return {
      category: curCat,
      keyword: document.getElementById("log-kw").value.trim(),
      level: document.getElementById("log-level").value,
      user_id: document.getElementById("log-user").value.trim(),
      course_id: document.getElementById("log-course").value.trim(),
    };
  }

  function queryString(f, cursorObj) {
    const p = new URLSearchParams();
    Object.entries(f).forEach(([k, v]) => { if (v) p.set(k, v); });
    p.set("limit", "200");
    if (cursorObj) {
      if (cursorObj.before_ts) p.set("before_ts", cursorObj.before_ts);
      if (cursorObj.before_id) p.set("before_id", cursorObj.before_id);
    }
    return p.toString();
  }

  function prependEntries(entries) {
    const listEl = document.getElementById("log-list");
    const fresh = entries.filter((e) => e.id && !seen.has(e.id));
    if (!fresh.length) return;
    if (listEl.querySelector(".panel-empty")) listEl.innerHTML = "";
    const html = fresh.slice().reverse().map(rowHtml).join("");
    listEl.insertAdjacentHTML("afterbegin", html);
    wireRows(listEl, fresh);
    while (listEl.children.length > 800) listEl.removeChild(listEl.lastChild);
  }

  async function refresh(reset = true) {
    const f = filters();
    const listEl = document.getElementById("log-list");
    if (reset) {
      cursor = null;
      seen.clear();
      byId.clear();
      listEl.innerHTML = `<div class="spinner"></div>`;
    }
    try {
      const data = await api(`/api/logs/page?${queryString(f, reset ? null : cursor)}`);
      const items = data.entries || [];
      cursor = data.next || null;
      const more = document.getElementById("log-more");
      if (more) more.hidden = !cursor;
      if (reset) {
        if (!items.length) {
          listEl.innerHTML = `<div class="panel-empty">暂无日志</div>`;
        } else {
          listEl.innerHTML = items.map(rowHtml).join("");
          wireRows(listEl, items);
        }
        connectLive();
      } else if (items.length) {
        listEl.insertAdjacentHTML("beforeend", items.map(rowHtml).join(""));
        wireRows(listEl, items);
      }
    } catch (err) {
      if (reset) listEl.innerHTML = `<div class="panel-empty">加载失败: ${esc(err.message)}</div>`;
    }
  }

  function connectLive() {
    if (state.logES) { state.logES.close(); state.logES = null; }
    clearInterval(state.pollTimer);
    const hint = document.getElementById("log-live-hint");
    if (hint) hint.textContent = "实时推送已连接（SSE）";
    if (!window.EventSource) {
      if (hint) hint.textContent = "浏览器不支持 SSE，每 5 秒刷新";
      clearInterval(state.pollTimer);
      state.pollTimer = setInterval(() => refresh(true), 5000);
      return;
    }
    const f = filters();
    const p = new URLSearchParams();
    Object.entries(f).forEach(([k, v]) => { if (v) p.set(k, v); });
    p.set("tail", "1");
    const es = new EventSource(`/api/logs/stream?${p.toString()}`);
    state.logES = es;
    es.addEventListener("log", (ev) => {
      let data;
      try { data = JSON.parse(ev.data); } catch { return; }
      prependEntries(data.entries || []);
    });
    es.onerror = () => {
      if (hint) hint.textContent = "实时推送重连中…";
    };
    es.onopen = () => { if (hint) hint.textContent = "实时推送已连接（SSE）"; };
  }

  function renderTabs() {
    const scope = SCOPES[curScope];
    const tabsEl = document.getElementById("log-tabs");
    tabsEl.innerHTML = scope.tabs.map((t) => `
      <button data-cat="${esc(t.cat)}" class="${t.cat === curCat ? "active" : ""}">${esc(t.label)}</button>`).join("");
    const hint = document.getElementById("log-scope-hint");
    if (hint) hint.textContent = scope.hint;
    const dl = document.getElementById("log-download-cat");
    if (dl) dl.href = `/api/logs/export?category=${encodeURIComponent(curCat)}`;
    tabsEl.querySelectorAll("button").forEach((btn) => {
      btn.onclick = () => {
        tabsEl.querySelectorAll("button").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        curCat = btn.dataset.cat;
        if (dl) dl.href = `/api/logs/export?category=${encodeURIComponent(curCat)}`;
        refresh(true);
      };
    });
  }

  function setScope(scope) {
    curScope = scope;
    document.querySelectorAll(".log-scope button[data-scope]").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.scope === scope);
    });
    curCat = SCOPES[scope].tabs[0].cat;
    renderTabs();
    refresh(true);
  }

  document.querySelectorAll(".log-scope button[data-scope]").forEach((btn) => {
    btn.onclick = () => setScope(btn.dataset.scope);
  });
  document.getElementById("log-refresh").onclick = () => refresh(true);
  document.getElementById("log-more").onclick = () => refresh(false);
  document.getElementById("log-kw").onkeydown = (e) => { if (e.key === "Enter") refresh(true); };
  document.getElementById("log-user").onkeydown = (e) => { if (e.key === "Enter") refresh(true); };
  document.getElementById("log-course").onkeydown = (e) => { if (e.key === "Enter") refresh(true); };
  document.getElementById("log-level").onchange = () => refresh(true);
  document.getElementById("log-clear").onclick = () => {
    const label = curScope === "audit" ? "审计日志" : "运行日志";
    confirmDialog("清空日志",
      `将清空「${label}」当前分类的当前文件，并删除它的归档文件。此操作不可恢复，确定继续？`,
      async () => {
        try {
          const r = await api(`/api/logs/clear?category=${encodeURIComponent(curCat)}&archives=true`,
            { method: "POST" });
          toast(`已清空 ${(r.cleared || []).join(", ") || "日志"}，删除归档 ${r.removed_archives || 0} 个`);
          refresh(true);
        } catch (err) { toast(err.message); }
      });
  };

  renderTabs();
  refresh(true);
}

/* ---------------- log detail / per-course log modals ---------------- */
function detailText(d) {
  // runlog details can be a plain string or a structured object.
  if (d == null) return "";
  if (typeof d === "string") return d;
  try { return JSON.stringify(d, null, 2); } catch { return String(d); }
}

function showLogDetail(e) {
  document.querySelectorAll(".cal-overlay").forEach((el) => el.remove());
  const overlay = document.createElement("div");
  overlay.className = "cal-overlay";
  overlay.tabIndex = -1;
  overlay.innerHTML = `
    <div class="cal-panel" style="width:min(680px,94%)">
      <div class="cal-head"><b>日志详情</b><button class="cal-close" aria-label="关闭">✕</button></div>
      <div class="log-detail-grid">
        <div><span class="log-dk">时间</span>${esc((e.ts || "").replace("T", " ").slice(0, 23))}</div>
        <div><span class="log-dk">类别</span>${esc(e.category || "")}</div>
        <div><span class="log-dk">级别</span>${esc(e.level || "info")}</div>
        ${e.username || e.user_id ? `<div><span class="log-dk">用户</span>${esc(e.username || "")}${e.user_id ? ` <span class="log-dk">${esc(e.user_id)}</span>` : ""}</div>` : ""}
        ${e.ip ? `<div><span class="log-dk">IP</span>${esc(e.ip)}</div>` : ""}
        ${e.stage ? `<div><span class="log-dk">阶段</span>${esc(e.stage)}</div>` : ""}
        ${e.course_id ? `<div><span class="log-dk">课程</span>${esc(e.course_id)}</div>` : ""}
        ${e.run_id ? `<div><span class="log-dk">运行</span>${esc(e.run_id)}</div>` : ""}
        ${e.request_id ? `<div><span class="log-dk">请求</span>${esc(e.request_id)}</div>` : ""}
        ${e.seq ? `<div><span class="log-dk">序号</span>${esc(e.seq)}</div>` : ""}
      </div>
      <div class="log-detail-msg">${esc(e.message || "")}</div>
      ${e.detail ? `<pre class="log-detail-pre">${esc(detailText(e.detail))}</pre>` : ""}
      ${e.exc ? `<pre class="log-detail-pre">${esc(e.exc)}</pre>` : ""}
      <div class="form-actions" style="margin-top:14px">
        <button class="primary cal-close" style="flex:1">关闭</button>
      </div>
    </div>`;
  overlay.addEventListener("click", (ev) => {
    if (ev.target === overlay || ev.target.closest(".cal-close")) overlay.remove();
  });
  overlay.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape") { ev.preventDefault(); overlay.remove(); }
  });
  document.body.appendChild(overlay);
  wireDialog(overlay, "日志详情");
  overlay.focus();
}

async function showCourseLogs(cid) {
  document.querySelectorAll(".cal-overlay").forEach((el) => el.remove());
  const overlay = document.createElement("div");
  overlay.className = "cal-overlay";
  overlay.tabIndex = -1;
  overlay.innerHTML = `
    <div class="cal-panel" style="width:min(820px,96%)">
      <div class="cal-head">
        <b>课程日志 · ${esc(cid)}</b>
        <div style="display:flex;gap:8px;align-items:center">
          <select id="course-run-select" style="width:auto;max-width:280px" title="切换历史运行"></select>
          <a id="course-run-download" href="/api/courses/${encodeURIComponent(cid)}/runlog/download" download style="font-size:12.5px">下载</a>
          <button class="cal-close" aria-label="关闭">✕</button>
        </div>
      </div>
      <div class="course-log-list" style="max-height:60vh;overflow-y:auto;margin-top:10px">
        <div class="panel-empty">加载中…</div>
      </div>
      <div class="form-actions" style="margin-top:14px">
        <button class="primary cal-close" style="flex:1">关闭</button>
      </div>
    </div>`;
  overlay.addEventListener("click", (ev) => {
    if (ev.target === overlay || ev.target.closest(".cal-close")) overlay.remove();
  });
  overlay.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape") { ev.preventDefault(); overlay.remove(); }
  });
  document.body.appendChild(overlay);
  wireDialog(overlay, `课程日志 · ${cid}`);
  overlay.focus();

  const listEl = overlay.querySelector(".course-log-list");
  const selectEl = overlay.querySelector("#course-run-select");
  const dlEl = overlay.querySelector("#course-run-download");
  const catTag = (c) => ({ runtime: "运行", pipeline: "生成", action: "操作", runlog: "课程日志" }[c] || c);
  const statusLabel = (s) => ({ running: "进行中", ready: "完成", error: "失败",
    cancelled: "已取消", interrupted: "中断" }[s] || s || "未知");

  function render(items) {
    if (!items.length) { listEl.innerHTML = `<div class="panel-empty">暂无日志</div>`; return; }
    // Fold entries into per-minute groups; each group shows its first 2 rows
    // and a 「N 条」 header. A detail payload opens the structured JSON dialog.
    const groups = [];
    for (const e of items) {
      const key = (e.ts || "").slice(0, 16);
      const last = groups[groups.length - 1];
      if (last && last.key === key) last.items.push(e);
      else groups.push({ key, ts: (e.ts || "").replace("T", " ").slice(0, 16), items: [e] });
    }
    listEl.innerHTML = groups.map((g, gi) => `
      <div class="log-group collapsed" data-g="${gi}">
        <button class="log-group-head" data-toggle="${gi}">
          <span class="log-group-arrow">▸</span>
          <span class="log-group-ts">${esc(g.ts)}</span>
          <span class="log-group-n">${g.items.length} 条</span>
        </button>
        <div class="log-group-body">
          ${g.items.map((e, ei) => `
            <div class="log-row ${e.level === "error" ? "log-err" : e.level === "warn" ? "log-warn" : ""} ${ei >= 2 ? "log-extra" : ""}">
              <span class="log-ts">${esc((e.ts || "").replace("T", " ").slice(11, 19))}</span>
              <span class="log-cat">${catTag(e.category || "runlog")}</span>
              <span class="log-msg">${esc(e.message || "")}</span>
              ${e.detail || e.exc ? `<button class="log-detail-btn" data-detail="${gi}:${ei}">详情</button>` : ""}
            </div>`).join("")}
        </div>
      </div>`).join("");
    listEl.querySelectorAll("[data-toggle]").forEach((btn) => {
      btn.onclick = () => {
        const gEl = btn.closest(".log-group");
        const collapsed = gEl.classList.toggle("collapsed");
        btn.querySelector(".log-group-arrow").textContent = collapsed ? "▸" : "▾";
      };
    });
    listEl.querySelectorAll("[data-detail]").forEach((btn) => {
      btn.onclick = () => {
        const [gi, ei] = btn.dataset.detail.split(":").map(Number);
        const entry = groups[gi] && groups[gi].items[ei];
        if (entry) showLogDetail({ ...entry, category: entry.category || "runlog", course_id: cid });
      };
    });
  }

  async function load(runId) {
    listEl.innerHTML = `<div class="panel-empty">加载中…</div>`;
    if (dlEl) dlEl.href = `/api/courses/${encodeURIComponent(cid)}/runlog/download?run=${encodeURIComponent(runId || "")}`;
    try {
      const q = new URLSearchParams({ limit: "1000" });
      if (runId) q.set("run", runId);
      if (runId) q.set("include_global", "0");
      const data = await api(`/api/logs/course/${encodeURIComponent(cid)}?${q.toString()}`);
      render(data.entries || []);
    } catch (err) {
      listEl.innerHTML = `<div class="panel-empty">加载失败: ${esc(err.message)}</div>`;
    }
  }

  try {
    const data = await api(`/api/courses/${encodeURIComponent(cid)}/runs`);
    const runs = data.runs || [];
    selectEl.innerHTML = runs.map((r) => `
      <option value="${esc(r.run_id)}">
        ${r.current ? "当前 · " : ""}${esc(r.run_id)} · ${statusLabel(r.status)} · ${esc((r.started_at || "").replace("T", " ").slice(0, 19))}
      </option>`).join("");
    if (data.current) selectEl.value = data.current;
    selectEl.onchange = () => load(selectEl.value);
    await load(selectEl.value);
  } catch (err) {
    listEl.innerHTML = `<div class="panel-empty">加载失败: ${esc(err.message)}</div>`;
  }
}

/* ---------------- helpers ---------------- */
function findSentenceAt(t, sentences) {
  // Sentences are contiguous (end_i === start_i+1), so a "+0.5s tail" must not
  // win over a sentence that has already started — otherwise the highlight
  // lags one sentence behind for the first half second of every line.
  // Deleted (hidden) sentences are skipped but keep their array index, so the
  // caller's `sentences[idx]` lookup still resolves.
  let last = null;
  for (let i = 0; i < sentences.length; i++) {
    const s = sentences[i];
    if (s.deleted) continue;
    if (s.start > t) break;
    last = i;
    if (t < s.end) return i;
  }
  if (last === null) return null;
  // Inside a short pause after a sentence: keep the highlight there.
  if (t - sentences[last].end <= 0.5) return last;
  const hasLater = sentences.slice(last + 1).some((s) => !s.deleted);
  return !hasLater && t >= sentences[last].end ? last : null;
}

function shuffle(arr) {
  for (let i = arr.length - 1; i > 0; i--) {
    const j = Math.floor(Math.random() * (i + 1));
    [arr[i], arr[j]] = [arr[j], arr[i]];
  }
  return arr;
}

function buildVocabIndex(lesson) {
  const idx = [];
  for (const v of lesson.vocabulary || []) {
    if (!v.term || v.term.length < 2) continue;
    if (!/[一-鿿]/.test(v.term)) idx.push(v);
  }
  idx.sort((a, b) => b.term.length - a.term.length);
  return idx;
}

function markVocab(text, lang, vocabIndex) {
  if (lang !== "en" || !vocabIndex.length) return esc(text);
  let html = esc(text);
  for (const v of vocabIndex) {
    const term = esc(v.term);
    // word-char class is fixed; the term itself only goes into the escaped group.
    // (embedding the term in the char class breaks on hyphens/spaces -> Range out of order)
    try {
      const re = new RegExp(`(?<![\\w'’-])(${term.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")})(?![\\w'’-])`, "gi");
      html = html.replace(re, (m) =>
        `<span class="vmark" data-term="${term}">${m}<span class="vpop">${esc(v.definition || "")}</span></span>`);
    } catch {
      // pathological term: fall back to plain escaped occurrence highlight
      const safe = term.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
      html = html.replace(new RegExp(safe, "gi"), (m) =>
        `<span class="vmark" data-term="${term}">${m}<span class="vpop">${esc(v.definition || "")}</span></span>`);
    }
  }
  return html;
}

/* ================= Admin: users, grants, settings ================= */
async function renderAdmin() {
  document.title = "用户管理 · DeepRead";
  $app.innerHTML = shell("admin", `
    <div class="page">
      <h1>用户管理</h1>
      <div class="cfg-card" style="margin-bottom:16px">
        <div class="cfg-card-head"><span class="cfg-card-title">👥 用户列表</span>
          <a class="badge ready" style="text-decoration:none" href="#/permissions">权限管理 →</a></div>
        <div id="adm-users"><div class="panel-empty">加载中…</div></div>
      </div>
      <div class="cfg-card">
        <div class="cfg-card-head"><span class="cfg-card-title">📚 课程分配</span></div>
        <div id="adm-grants"><div class="panel-empty">加载中…</div></div>
      </div>
    </div>`);

  async function loadUsers() {
    const users = await api("/api/admin/users");
    const el = document.getElementById("adm-users");
    el.innerHTML = `<div class="adm-users-toolbar"><button class="primary" id="adm-add-user">＋ 新增用户</button></div>
      <div class="table-scroll"><table class="bk-table">
      <tr><th>用户名</th><th>角色</th><th>状态</th><th>操作</th></tr>
      ${users.map((u) => `<tr>
        <td>${esc(u.username)}</td>
        <td>${u.role === "admin" ? "管理员" : "用户"}${u.builtin_admin ? "（内置）" : ""}</td>
        <td>${u.disabled ? "已禁用" : "正常"}</td>
        <td>
          ${u.builtin_admin ? "内置账号" : `
            <button data-toggle="${u.id}" data-disabled="${u.disabled ? "1" : "0"}">${u.disabled ? "启用" : "禁用"}</button>
            <button data-role="${u.id}" data-role-to="${u.role === "admin" ? "user" : "admin"}">设为${u.role === "admin" ? "用户" : "管理员"}</button>
            <button data-reset="${u.id}">重置密码</button>
            <button class="danger" data-del="${u.id}">删除</button>`}
        </td></tr>`).join("")}
      </table></div>`;
    const addBtn = document.getElementById("adm-add-user");
    if (addBtn) addBtn.onclick = async () => {
      const username = await inputDialog("新增用户", "用户名：");
      if (!username) return;
      const password = await inputDialog("新增用户", "初始密码：", { password: true });
      if (!password) return;
      const role = await choiceDialog("新增用户", "角色：", [
        { value: "user", label: "普通用户" },
        { value: "admin", label: "管理员" },
      ], "user");
      if (!role) return;
      try {
        await api("/api/admin/users", { method: "POST", body: JSON.stringify({ username, password, role }) });
        loadUsers();
      } catch (err) { toast(err.message); }
    };
    el.querySelectorAll("[data-toggle]").forEach((b) => b.onclick = async () => {
      await api(`/api/admin/users/${b.dataset.toggle}`, { method: "PUT", body: JSON.stringify({ disabled: b.dataset.disabled !== "1" }) });
      loadUsers();
    });
    el.querySelectorAll("[data-role]").forEach((b) => b.onclick = async () => {
      await api(`/api/admin/users/${b.dataset.role}`, { method: "PUT", body: JSON.stringify({ role: b.dataset.roleTo }) });
      loadUsers();
    });
    el.querySelectorAll("[data-reset]").forEach((b) => b.onclick = async () => {
      const p = await inputDialog("重置密码", "输入新密码：", { password: true });
      if (!p) return;
      await api(`/api/admin/users/${b.dataset.reset}`, { method: "PUT", body: JSON.stringify({ password: p }) });
      toast("密码已重置");
    });
    el.querySelectorAll("[data-del]").forEach((b) => b.onclick = () => {
      confirmDialog("删除用户", "确定删除该用户？", async () => {
        try {
          await api(`/api/admin/users/${b.dataset.del}`, { method: "DELETE" });
          loadUsers();
        } catch (err) { toast(err.message); }
      });
    });
  }
  async function loadGrants() {
    const [courses, users] = await Promise.all([api("/api/courses"), api("/api/admin/users")]);
    const el = document.getElementById("adm-grants");
    if (!courses.length) { el.innerHTML = `<div class="panel-empty">暂无课程</div>`; return; }
    el.innerHTML = courses.map((c) => `
      <div class="grant-row" data-cid="${esc(c.id)}">
        <div class="grant-title">${esc(c.title)}</div>
        <div class="grant-users">加载中…</div>
      </div>`).join("");
    for (const row of el.querySelectorAll(".grant-row")) {
      const cid = row.dataset.cid;
      const g = await api(`/api/admin/courses/${cid}/grants`);
      const box = row.querySelector(".grant-users");
      const render = (ids) => {
        box.innerHTML = users.filter((u) => u.role !== "admin").map((u) => `
          <label class="grant-chip"><input type="checkbox" data-uid="${u.id}" ${ids.includes(u.id) ? "checked" : ""}> ${esc(u.username)}</label>`).join("") || `<span class="panel-empty">暂无普通用户</span>`;
        box.querySelectorAll("input").forEach((cb) => cb.onchange = async () => {
          if (cb.checked) await api(`/api/admin/courses/${cid}/grants`, { method: "POST", body: JSON.stringify({ user_id: cb.dataset.uid }) });
          else await api(`/api/admin/courses/${cid}/grants/${cb.dataset.uid}`, { method: "DELETE" });
          toast("已更新授权");
        });
      };
      render(g.grantees);
    }
  }
  try {
    await Promise.all([loadUsers(), loadGrants()]);
  } catch (err) { toast(err.message); }
}

/* ================= Admin: permissions ================= */
const PERMISSION_META = [
  { key: "generate", label: "生成课程", desc: "调用 ASR / OCR / 翻译模型生成新课程" },
  { key: "import", label: "导入素材", desc: "上传文件或从链接导入、下载字幕" },
  { key: "share", label: "共享课程", desc: "把自己可管理的课程共享给其他用户" },
  { key: "delete", label: "删除课程与素材", desc: "删除生成的课程或已导入的素材" },
];

async function renderPermissions() {
  document.title = "权限管理 · DeepRead";
  $app.innerHTML = shell("permissions", `
    <div class="page">
      <h1>权限管理</h1>
      <div class="cfg-card" style="margin-bottom:16px">
        <div class="cfg-card-head"><span class="cfg-card-title">⚙ 默认权限</span></div>
        <div class="perm-defaults" id="perm-defaults"><div class="panel-empty">加载中…</div></div>
        <div class="mp-hint">默认权限作用于所有普通用户；可在下方按用户单独放行或禁止。管理员始终拥有全部权限。</div>
      </div>
      <div class="cfg-card">
        <div class="cfg-card-head"><span class="cfg-card-title">👥 用户权限</span></div>
        <div class="table-scroll"><table class="bk-table perm-table" id="perm-users">
          <tr><th>用户名</th><th>角色</th>${PERMISSION_META.map((p) => `<th>${p.label}</th>`).join("")}</tr>
        </table></div>
      </div>
    </div>`);

  let data = null;
  const users = () => data?.users || [];

  function renderDefaults() {
    const box = document.getElementById("perm-defaults");
    box.innerHTML = PERMISSION_META.map((p) => `
      <div class="adm-setting-row perm-default-row">
        <span class="adm-setting-label">${p.label}</span>
        <label class="switch"><input type="checkbox" data-perm-default="${p.key}"
          ${data.defaults[p.key] ? "checked" : ""}><span></span></label>
        <small>${p.desc}</small>
      </div>`).join("");
    box.querySelectorAll("[data-perm-default]").forEach((cb) => {
      cb.onchange = async () => {
        cb.disabled = true;
        try {
          await api("/api/admin/permissions", { method: "PUT", body: JSON.stringify({
            defaults: { [cb.dataset.permDefault]: cb.checked },
          }) });
          data.defaults[cb.dataset.permDefault] = cb.checked;
          toast("默认权限已保存");
        } catch (err) { cb.checked = !cb.checked; toast(err.message); }
        cb.disabled = false;
      };
    });
  }

  function renderUsers() {
    const table = document.getElementById("perm-users");
    table.innerHTML = `<tr><th>用户名</th><th>角色</th>${PERMISSION_META.map((p) => `<th>${p.label}</th>`).join("")}</tr>`
      + users().map((u) => {
        const admin = u.role === "admin";
        return `<tr>
          <td>${esc(u.username)}${u.disabled ? ' <span class="flag-uncertain">已禁用</span>' : ""}</td>
          <td>${admin ? "管理员" : "用户"}</td>
          ${PERMISSION_META.map((p) => {
            if (admin) return `<td class="perm-cell"><span class="perm-fixed">允许</span></td>`;
            const v = u.permissions?.[p.key];
            const val = v === true ? "1" : v === false ? "0" : "";
            return `<td class="perm-cell"><select class="perm-select" data-uid="${esc(u.id)}" data-perm="${p.key}" data-prev="${val}">
              <option value=""${val === "" ? " selected" : ""}>跟随默认</option>
              <option value="1"${val === "1" ? " selected" : ""}>允许</option>
              <option value="0"${val === "0" ? " selected" : ""}>禁止</option>
            </select></td>`;
          }).join("")}
        </tr>`;
      }).join("");
    table.querySelectorAll(".perm-select").forEach((sel) => {
      sel.onchange = async () => {
        const oldVal = sel.dataset.prev ?? "";
        const val = sel.value === "" ? null : sel.value === "1";
        sel.disabled = true;
        try {
          await api("/api/admin/permissions", { method: "PUT", body: JSON.stringify({
            users: { [sel.dataset.uid]: { [sel.dataset.perm]: val } },
          }) });
          const u = users().find((x) => x.id === sel.dataset.uid);
          if (u) {
            u.permissions = { ...(u.permissions || {}) };
            if (val === null) delete u.permissions[sel.dataset.perm];
            else u.permissions[sel.dataset.perm] = val;
          }
          sel.dataset.prev = sel.value;
          toast("权限已保存");
        } catch (err) { sel.value = oldVal; toast(err.message); }
        sel.disabled = false;
      };
    });
  }

  try {
    data = await api("/api/admin/permissions");
    renderDefaults();
    renderUsers();
  } catch (err) {
    document.getElementById("perm-defaults").innerHTML = `<div class="panel-empty">${esc(err.message)}</div>`;
  }
}

boot();
