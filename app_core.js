// Apply saved theme immediately (defaults to Dark Neo-Brutalism)
(function initThemeEarly() {
  const saved = localStorage.getItem("af_theme") || "dark";
  document.documentElement.setAttribute("data-theme", saved);
  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta) meta.setAttribute("content", saved === "dark" ? "#070709" : "#f6ebd8");
})();

if ("serviceWorker" in navigator) {
  navigator.serviceWorker.register("/sw.js").catch(() => {});
}

let _deferredInstallPrompt = null;
window.addEventListener("beforeinstallprompt", e => {
  e.preventDefault();
  _deferredInstallPrompt = e;
  if (window.Portal && Portal._onInstallPromptReady) {
    Portal._onInstallPromptReady();
  }
});

window.addEventListener("appinstalled", () => {
  _deferredInstallPrompt = null;
  localStorage.setItem("af_app_installed", "1");
  const modal = document.getElementById("afInstallModal");
  if (modal) modal.remove();
});

const Portal = {
  _sse: null,
  _pollTimer: null,
  _seenAnnIds: new Set(),
  _seenAsgnIds: new Set(),

  getToken: () => localStorage.getItem("af_token") || "",
  getRole: () => localStorage.getItem("af_role") || "student",
  getSection: () => localStorage.getItem("af_section") || "I",
  getTheme: () => localStorage.getItem("af_theme") || "dark",

  setTheme(mode) {
    const m = mode === "light" ? "light" : "dark";
    localStorage.setItem("af_theme", m);
    document.documentElement.setAttribute("data-theme", m);
    const meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.setAttribute("content", m === "dark" ? "#070709" : "#f6ebd8");
    document.querySelectorAll("[data-theme-toggle]").forEach(btn => {
      btn.textContent = m === "dark" ? "Light Theme" : "Dark Theme";
    });
    document.querySelectorAll("[data-theme-icon]").forEach(btn => {
      btn.textContent = m === "dark" ? "☀ Light" : "☾ Dark";
      btn.setAttribute("aria-label", m === "dark" ? "Switch to Light Theme" : "Switch to Dark Theme");
    });
  },

  toggleTheme() {
    this.setTheme(this.getTheme() === "dark" ? "light" : "dark");
  },

  getData: () => {
    try { return JSON.parse(localStorage.getItem("af_data") || "null"); }
    catch { return null; }
  },

  saveSession(res) {
    if (res.token) localStorage.setItem("af_token", res.token);
    if (res.role) localStorage.setItem("af_role", res.role);
    const sec = res.section || res.syncData?.profile?.section || "I";
    localStorage.setItem("af_section", sec);

    // Detect newly appeared pending ERP assignments and ring notification
    const prevRaw = localStorage.getItem("af_seen_erp_asgns");
    const newErpAsgns = (res.syncData && res.syncData.assignments) || [];
    const currentKeys = newErpAsgns.map(a => String(a.id || `${a.subjectCode}:${a.title}`));
    if (prevRaw) {
      try {
        const prevSet = new Set(JSON.parse(prevRaw));
        const newlyAdded = newErpAsgns.filter(a => {
          const k = String(a.id || `${a.subjectCode}:${a.title}`);
          return !prevSet.has(k) && a.isPending && !this.isDeadlineOverdue(a);
        });
        if (newlyAdded.length) {
          const first = newlyAdded[0];
          setTimeout(() => {
            this.showAssignmentAlert({
              id: "erp-" + (first.id || Date.now()),
              title: first.title,
              subject: first.subjectCode,
              dueDate: first.dueDate || "Check deadline"
            });
          }, 900);
        }
      } catch {}
    }
    if (currentKeys.length) {
      localStorage.setItem("af_seen_erp_asgns", JSON.stringify(currentKeys));
    }

    localStorage.setItem("af_data", JSON.stringify({
      syncData: res.syncData,
      subjects: res.subjects || [],
      announcements: res.announcements || [],
      crAssignments: res.crAssignments || []
    }));
  },

  logout() {
    const tok = this.getToken();
    if (tok) {
      try {
        fetch("/api/portal/logout", {
          method: "POST",
          headers: { "Authorization": `Bearer ${tok}` },
          keepalive: true
        }).catch(() => {});
      } catch {}
    }
    if (this._sse) { try { this._sse.close(); } catch {} }
    if (this._sseRetryTimer) clearTimeout(this._sseRetryTimer);
    if (this._pollTimer) clearInterval(this._pollTimer);
    const savedTheme = this.getTheme();
    localStorage.clear();
    localStorage.setItem("af_theme", savedTheme);
    window.location.href = "/login";
  },

  requireAuth(allowedRoles = null) {
    const tok = this.getToken();
    const role = this.getRole();
    if (!tok) {
      window.location.href = "/login";
      return null;
    }
    if (allowedRoles && !allowedRoles.includes(role)) {
      window.location.href = "/dashboard";
      return null;
    }
    this.startAnnouncementListener();
    this.scheduleInstallPopup();
    return this.getData();
  },

  escapeHtml(str) {
    return String(str || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  },





  toast(message, type = "info", durationMs = 3600) {
    let stack = document.getElementById("afToastStack");
    if (!stack) {
      stack = document.createElement("div");
      stack.id = "afToastStack";
      stack.className = "af-toast-stack";
      document.body.appendChild(stack);
    }
    const toast = document.createElement("div");
    const cls = ["success", "error", "warn", "info"].includes(type) ? type : "info";
    const labelMap = { success: "DONE", error: "ERROR", warn: "NOTICE", info: "ASHFIRE" };
    toast.className = `af-toast toast-${cls}`;
    toast.setAttribute("role", "status");
    toast.innerHTML = `
      <div style="min-width:0;flex:1;">
        <div class="mono" style="font-size:10px;font-weight:800;letter-spacing:0.4px;">${labelMap[cls]}</div>
        <div style="font-size:13px;font-weight:700;margin-top:2px;line-height:1.35;word-break:break-word;">${this.escapeHtml(message)}</div>
      </div>
      <span class="mono" style="font-size:13px;font-weight:800;line-height:1;opacity:0.75;">×</span>
    `;
    toast.onclick = () => toast.remove();
    stack.appendChild(toast);
    setTimeout(() => { if (toast.parentNode) toast.remove(); }, durationMs);
  },

  confirm(message, opts = {}) {
    return new Promise(resolve => {
      const existing = document.getElementById("afConfirmModal");
      if (existing) existing.remove();

      const title = opts.title || "Confirm Action";
      const confirmText = opts.confirmText || "Confirm";
      const cancelText = opts.cancelText || "Cancel";
      const btnCls = opts.danger === false ? "btn-mint" : "btn-danger";

      const wrap = document.createElement("div");
      wrap.id = "afConfirmModal";
      wrap.className = "af-modal-backdrop";
      wrap.innerHTML = `
        <div class="af-modal-card" role="dialog" aria-modal="true">
          <h3 style="font-size:16px;">${this.escapeHtml(title)}</h3>
          <p style="font-size:13.5px;color:var(--muted);margin-top:8px;line-height:1.45;font-weight:600;word-break:break-word;">${this.escapeHtml(message)}</p>
          <div style="display:flex;gap:8px;margin-top:16px;justify-content:flex-end;flex-wrap:wrap;">
            <button type="button" class="btn btn-ghost btn-sm" id="afConfCancel">${this.escapeHtml(cancelText)}</button>
            <button type="button" class="btn ${btnCls} btn-sm" id="afConfOk">${this.escapeHtml(confirmText)}</button>
          </div>
        </div>
      `;
      document.body.appendChild(wrap);

      const finish = (val) => {
        document.removeEventListener("keydown", onKey);
        wrap.remove();
        resolve(val);
      };
      const onKey = (ev) => {
        if (ev.key === "Escape") finish(false);
      };
      document.addEventListener("keydown", onKey);
      wrap.addEventListener("click", (ev) => { if (ev.target === wrap) finish(false); });
      wrap.querySelector("#afConfCancel").onclick = () => finish(false);
      const okBtn = wrap.querySelector("#afConfOk");
      okBtn.onclick = () => finish(true);
      okBtn.focus();
    });
  },

  skeletonHtml(count = 3) {
    return Array.from({ length: count }, () => `
      <div class="bento-card skeleton-card">
        <div class="skeleton-line lg"></div>
        <div class="skeleton-line md"></div>
        <div class="skeleton-line sm"></div>
      </div>
    `).join("");
  },

  async logoutAllDevices(btnEl = null) {
    const ok = await this.confirm("Sign out AshFire on ALL logged-in devices (including lab PCs and other phones)?", { title: "Sign Out All Devices", confirmText: "Sign Out All", danger: true });
    if (!ok) return;
    if (btnEl) { btnEl.disabled = true; btnEl.textContent = "Signing out..."; }
    try {
      await this.api("/api/portal/logout-all", { method: "POST" });
    } catch {}
    if (this._sse) { try { this._sse.close(); } catch {} }
    if (this._sseRetryTimer) clearTimeout(this._sseRetryTimer);
    if (this._pollTimer) clearInterval(this._pollTimer);
    const savedTheme = this.getTheme();
    localStorage.clear();
    localStorage.setItem("af_theme", savedTheme);
    window.location.href = "/login";
  },

  async pullCachedSync() {
    // Pulls fresh data synced on another device from Supabase cache WITHOUT hitting ERP
    try {
      const local = this.getData()?.syncData || {};
      const localMs = Number(local.syncedAtMs || 0);
      const localNeeds = Boolean(local.needsSync) || !local.syncedAt || local.syncedAt === "Not synced yet";
      const res = await this.api("/api/portal/cached-sync");
      if (res && res.hasCache && res.syncData) {
        const srvMs = Number(res.syncedAtMs || res.syncData.syncedAtMs || 0);
        if ((srvMs > localMs) || (localNeeds && (res.syncData.courses || []).length > 0 && (local.courses || []).length === 0)) {
          this.saveSession(res);
          return true;
        }
      }
    } catch {}
    return false;
  },

  renderSyncBanner(slotId) {
    const slot = document.getElementById(slotId);
    if (!slot) return;
    const data = this.getData();
    const sd = data?.syncData || {};
    const needsSync = Boolean(sd.needsSync) || !sd.syncedAt || sd.syncedAt === "Not synced yet";
    if (!needsSync) {
      slot.style.display = "none";
      return;
    }
    slot.style.display = "flex";
    slot.innerHTML = `
      <div style="min-width:0;flex:1;">
        <div class="display" style="font-size:12.5px;letter-spacing:0.3px;">STEADY MODE · NOTIFICATIONS LIVE</div>
        <div class="mono" style="font-size:11px;font-weight:700;margin-top:2px;">Tap Sync before checking live marks, attendance, or ERP files.</div>
      </div>
      <button type="button" class="btn btn-sm" style="background:#070709;color:#FFE14D;border-color:#070709;" onclick="Portal.resync(this)">Sync Now</button>
    `;
  },

  buildCalendarUrl(item) {
    const title = `${item.subjectCode || item.subject || "Assignment"}: ${item.title || "Deadline"}`;
    let endMs = Number(item.dueTs || 0);
    if (!endMs && item.dueDate) {
      const parsed = Date.parse(String(item.dueDate).replace(/,/g, ""));
      if (!Number.isNaN(parsed)) endMs = parsed;
    }
    if (!endMs) {
      // Fallback: tomorrow at 23:59 local time
      const tmr = new Date(Date.now() + 24 * 3600 * 1000);
      tmr.setHours(23, 59, 0, 0);
      endMs = tmr.getTime();
    }
    const startMs = endMs - 60 * 60 * 1000;
    const fmt = (ms) => new Date(ms).toISOString().replace(/[-:]/g, "").replace(/\.\d{3}Z$/, "Z");
    const details = [
      item.subjectName ? `Course: ${item.subjectName}` : (item.subject ? `Subject: ${item.subject}` : ""),
      item.dueDate ? `Due: ${item.dueDate}` : "",
      item.notes || item.description || "",
      item.downloadUrl ? `Resource: ${item.downloadUrl}` : "",
      "Added via AshFire"
    ].filter(Boolean).join("\n");
    const params = new URLSearchParams({
      action: "TEMPLATE",
      text: title,
      dates: `${fmt(startMs)}/${fmt(endMs)}`,
      details
    });
    return `https://calendar.google.com/calendar/render?${params.toString()}`;
  },

  isDeadlineOverdue(item) {
    if (!item) return false;
    if (item.isPending === false) return false;
    if (item.isOverdue === true) return true;
    const now = Date.now();
    if (typeof item.dueTs === "number" && item.dueTs > 0) {
      return item.dueTs < now;
    }
    const raw = String(item.dueDate || "").trim();
    if (!raw || /^(no due date|n\/a|-|none|tbd)$/i.test(raw)) return false;
    const parsed = Date.parse(raw);
    if (!Number.isNaN(parsed)) {
      return parsed < now;
    }
    return false;
  },

  bioBadgeHtml(title) {
    if (!title) return "";
    const t = String(title).trim();
    let cls = "muted";
    if (/helper\s*#1/i.test(t)) cls = "rank-1";
    else if (/helper\s*#2/i.test(t)) cls = "rank-2";
    else if (/helper\s*#3/i.test(t)) cls = "rank-3";
    else if (/helper|contributor/i.test(t)) cls = "helper";
    else if (/admin|class rep|^cr\b/i.test(t)) cls = "rank-2";
    return `<span class="bio-badge ${cls}">${this.escapeHtml(t)}</span>`;
  },

  instaBadgeHtml(handle) {
    const h = String(handle || "").trim().replace(/^@+/, "");
    if (!h) return "";
    const safe = this.escapeHtml(h);
    return `<a href="https://instagram.com/${encodeURIComponent(h)}" target="_blank" rel="noopener" class="tag urgent" onclick="event.stopPropagation()" style="text-transform:none;">@${safe}</a>`;
  },

  async api(url, opts = {}) {
    const headers = new Headers(opts.headers || {});
    headers.set("ngrok-skip-browser-warning", "true");
    const tok = this.getToken();
    if (tok) headers.set("Authorization", `Bearer ${tok}`);
    const data = this.getData();
    if (data && data.syncData && data.syncData.syncSessionToken) {
      headers.set("X-Session", data.syncData.syncSessionToken);
    }
    if (opts.body && typeof opts.body === "object") {
      headers.set("Content-Type", "application/json");
      opts.body = JSON.stringify(opts.body);
    }
    const r = await fetch(url, { ...opts, headers });
    const d = await r.json().catch(() => ({}));
    if (r.status === 401 && !url.includes("/login")) {
      // Never log out the user when an upstream ERP attachment/material session expires — just ask them to Sync!
      if (url.includes("/assignment/") || url.includes("/material/")) {
        throw new Error(d.detail || "ERP session not active. Tap Sync first to load live files from ERP.");
      }
      this.logout();
      throw new Error("Session expired.");
    }
    if (!r.ok) throw new Error(d.detail || d.error || "Request failed");
    return d;
  },

  async resync(btnEl = null) {
    const prev = btnEl ? btnEl.textContent : "";
    if (btnEl) { btnEl.disabled = true; btnEl.textContent = "Syncing..."; }
    try {
      const res = await this.api("/api/portal/sync", { method: "POST" });
      this.saveSession(res);
      window.location.reload();
    } catch (e) {
      this.toast(e.message || "Sync failed.", "error", 5500);
      if (btnEl) { btnEl.disabled = false; btnEl.textContent = prev || "Sync"; }
    }
  },

  // -------------------------------------------------------------------
  // NOTIFICATION RING + REAL-TIME ANNOUNCEMENT & ASSIGNMENT ALERTS
  // -------------------------------------------------------------------
  playNotificationRing() {
    try {
      const AudioCtx = window.AudioContext || window.webkitAudioContext;
      if (!AudioCtx) return;
      const ctx = new AudioCtx();
      const now = ctx.currentTime;
      const notes = [880, 1174.66]; // Crisp A5 -> D6 chime
      notes.forEach((freq, i) => {
        const osc = ctx.createOscillator();
        const gain = ctx.createGain();
        osc.type = "triangle";
        osc.frequency.setValueAtTime(freq, now + i * 0.14);
        gain.gain.setValueAtTime(0.001, now + i * 0.14);
        gain.gain.exponentialRampToValueAtTime(0.18, now + i * 0.14 + 0.02);
        gain.gain.exponentialRampToValueAtTime(0.0001, now + i * 0.14 + 0.32);
        osc.connect(gain);
        gain.connect(ctx.destination);
        osc.start(now + i * 0.14);
        osc.stop(now + i * 0.14 + 0.34);
      });
      setTimeout(() => { try { ctx.close(); } catch {} }, 800);
    } catch {}
  },

  _urlBase64ToUint8Array(base64String) {
    const padding = "=".repeat((4 - (base64String.length % 4)) % 4);
    const base64 = (base64String + padding).replace(/-/g, "+").replace(/_/g, "/");
    const rawData = atob(base64);
    const arr = new Uint8Array(rawData.length);
    for (let i = 0; i < rawData.length; ++i) arr[i] = rawData.charCodeAt(i);
    return arr;
  },

  async enableNotifications(btnEl = null) {
    if (!("Notification" in window)) {
      this.toast("Notifications are not supported in this browser.", "warn");
      return;
    }
    if (btnEl) { btnEl.disabled = true; btnEl.textContent = "Enabling..."; }
    try {
      const perm = await Notification.requestPermission();
      if (perm !== "granted") {
        this.toast("Notification permission was denied. Enable it in browser site settings.", "warn", 5000);
        return;
      }
      try {
        const vapid = await this.api("/api/push/vapid-key");
        if (vapid.enabled && vapid.publicKey && "serviceWorker" in navigator && "PushManager" in window) {
          const reg = await navigator.serviceWorker.ready;
          let sub = await reg.pushManager.getSubscription();
          if (!sub) {
            sub = await reg.pushManager.subscribe({
              userVisibleOnly: true,
              applicationServerKey: this._urlBase64ToUint8Array(vapid.publicKey)
            });
          }
          await this.api("/api/push/subscribe", {
            method: "POST",
            body: { subscription: sub.toJSON() }
          });
        }
      } catch {}

      this.startAnnouncementListener();
      this.showNotificationAlert({
        id: "confirm-" + Date.now(),
        title: "Alerts Enabled",
        message: "You will now receive announcement and assignment alerts on this device.",
        author: "AshFire"
      });
      this._updateNotifButtons();
    } catch (e) {
      this.toast(e.message || "Could not enable notifications.", "error");
    } finally {
      if (btnEl) btnEl.disabled = false;
      this._updateNotifButtons();
    }
  },

  _updateNotifButtons() {
    const granted = ("Notification" in window) && Notification.permission === "granted";
    document.querySelectorAll("[data-notif-btn]").forEach(btn => {
      btn.textContent = granted ? "Alerts On" : "Enable Alerts";
      btn.classList.toggle("btn-mint", granted);
      btn.classList.toggle("btn-ghost", !granted);
    });
  },

  showToast(title, message, onClickUrl = "/dashboard") {
    let stack = document.getElementById("afToastStack");
    if (!stack) {
      stack = document.createElement("div");
      stack.id = "afToastStack";
      stack.className = "af-toast-stack";
      document.body.appendChild(stack);
    }
    const toast = document.createElement("div");
    toast.className = "af-toast";
    toast.innerHTML = `
      <div class="mono" style="font-size:11px;font-weight:800;text-transform:uppercase;">${this.escapeHtml(title)}</div>
      <div style="font-size:13px;font-weight:600;margin-top:3px;">${this.escapeHtml(message)}</div>
    `;
    toast.onclick = () => {
      toast.remove();
      if (onClickUrl && window.location.pathname !== onClickUrl) {
        window.location.href = onClickUrl;
      }
    };
    stack.appendChild(toast);
    setTimeout(() => toast.remove(), 7500);
  },

  async _fireOsNotification(title, body, tag, url) {
    if (!("Notification" in window) || Notification.permission !== "granted") return;
    try {
      if ("serviceWorker" in navigator) {
        const reg = await navigator.serviceWorker.getRegistration();
        if (reg && reg.showNotification) {
          await reg.showNotification(title, {
            body,
            icon: "/icon-192.png",
            badge: "/favicon.png",
            vibrate: [180, 80, 180],
            tag,
            data: { url }
          });
          return;
        }
      }
      new Notification(title, { body, icon: "/icon-192.png" });
    } catch {}
  },

  async showNotificationAlert(item) {
    const title = item.title ? `Announcement: ${item.title}` : "New Announcement";
    const body = item.message
      ? `${item.message}${item.author ? " — " + item.author : ""}`
      : "Check the dashboard for details.";

    this.playNotificationRing();
    this.showToast(title, body, "/dashboard");
    await this._fireOsNotification(title, body, "ann-" + (item.id || Date.now()), "/dashboard");
  },

  async showAssignmentAlert(item) {
    const title = item.title ? `New Assignment: ${item.title}` : "New Assignment";
    const parts = [item.subject, item.dueDate ? `Due ${item.dueDate}` : ""].filter(Boolean);
    const body = parts.join(" · ") || "Check Courses & Assignments for details.";

    this.playNotificationRing();
    this.showToast(title, body, "/attendance#deadlines");
    await this._fireOsNotification(title, body, "asgn-" + (item.id || Date.now()), "/attendance#deadlines");
  },

  startAnnouncementListener() {
    const tok = this.getToken();
    if (!tok || this._sse) return;

    const cachedAnns = this.getData()?.announcements || [];
    cachedAnns.forEach(a => { if (a.id) this._seenAnnIds.add(a.id); });
    const cachedAsgns = this.getData()?.crAssignments || [];
    cachedAsgns.forEach(x => { if (x.id) this._seenAsgnIds.add(x.id); });

    const connectSse = async () => {
      if (!this.getToken() || this._sse) return;
      try {
        const tRes = await this.api("/api/portal/sse-ticket", { method: "POST" });
        const ticket = tRes && tRes.ticket;
        if (!ticket || !this.getToken()) return;
        const es = new EventSource(`/api/portal/events?ticket=${encodeURIComponent(ticket)}`);
        es.addEventListener("announcement", ev => {
          try {
            const payload = JSON.parse(ev.data || "{}");
            const item = payload.item;
            if (!item || (item.id && this._seenAnnIds.has(item.id))) return;
            if (item.id) this._seenAnnIds.add(item.id);
            this.showNotificationAlert(item);
          } catch {}
        });
        es.addEventListener("assignment", ev => {
          try {
            const payload = JSON.parse(ev.data || "{}");
            const item = payload.item;
            if (!item || (item.id && this._seenAsgnIds.has(item.id))) return;
            if (item.id) this._seenAsgnIds.add(item.id);
            this.showAssignmentAlert(item);
          } catch {}
        });
        es.onerror = () => {
          try { es.close(); } catch {}
          if (this._sse === es) this._sse = null;
          if (this._sseRetryTimer) clearTimeout(this._sseRetryTimer);
          if (this.getToken()) {
            this._sseRetryTimer = setTimeout(connectSse, 6000);
          }
        };
        this._sse = es;
      } catch {}
    };
    connectSse();

    if (!this._pollTimer) {
      this._pollTimer = setInterval(async () => {
        if (!this.getToken()) return;
        try {
          const feed = await this.api("/api/portal/feed");
          const anns = feed.announcements || [];
          if (!this._seenAnnIds.size && anns.length) {
            anns.forEach(a => { if (a.id) this._seenAnnIds.add(a.id); });
          } else {
            for (const a of anns) {
              if (a.id && !this._seenAnnIds.has(a.id)) {
                this._seenAnnIds.add(a.id);
                this.showNotificationAlert(a);
              }
            }
          }

          const asgns = feed.crAssignments || [];
          if (!this._seenAsgnIds.size && asgns.length) {
            asgns.forEach(x => { if (x.id) this._seenAsgnIds.add(x.id); });
          } else {
            for (const x of asgns) {
              if (x.id && !this._seenAsgnIds.has(x.id)) {
                this._seenAsgnIds.add(x.id);
                this.showAssignmentAlert(x);
              }
            }
          }
        } catch {}
      }, 45000);
    }
  },

  // -------------------------------------------------------------------
  // INSTALL APP / WEBAPK POPUP FOR HOME SCREEN
  // -------------------------------------------------------------------
  isStandalone() {
    return window.matchMedia("(display-mode: standalone)").matches || window.navigator.standalone === true;
  },

  isIos() {
    return /iphone|ipad|ipod/i.test(navigator.userAgent);
  },

  _onInstallPromptReady() {
    const btn = document.getElementById("afInstallConfirmBtn");
    if (btn) btn.textContent = "Install App";
  },

  scheduleInstallPopup() {
    if (this.isStandalone() || localStorage.getItem("af_app_installed") === "1") return;
    const dismissedAt = Number(localStorage.getItem("af_install_dismissed") || 0);
    if (dismissedAt && Date.now() - dismissedAt < 24 * 3600 * 1000) return;
    setTimeout(() => {
      if (!document.getElementById("afInstallModal")) {
        this.openInstallPopup(false);
      }
    }, 2500);
  },

  openInstallPopup(manual = true) {
    if (this.isStandalone()) {
      if (manual) this.toast("AshFire is already installed on your device.", "info");
      return;
    }
    const existing = document.getElementById("afInstallModal");
    if (existing) existing.remove();

    const ios = this.isIos();
    const hasNative = !!_deferredInstallPrompt;
    let bodyHtml = "";
    if (hasNative) {
      bodyHtml = `<p style="font-size:13px;color:var(--muted);margin-top:8px;line-height:1.45;">Install AshFire as a WebAPK on your home screen for one-tap access, offline loading, and instant announcement &amp; assignment alerts.</p>`;
    } else if (ios) {
      bodyHtml = `
        <div class="mono" style="font-size:12px;margin-top:10px;padding:10px;border:2px solid var(--border);border-radius:12px;background:var(--bg);line-height:1.5;">
          1. Tap the <strong>Share</strong> icon in Safari.<br>
          2. Select <strong>Add to Home Screen</strong>.<br>
          3. Tap <strong>Add</strong> to install the shortcut.
        </div>`;
    } else {
      bodyHtml = `
        <div class="mono" style="font-size:12px;margin-top:10px;padding:10px;border:2px solid var(--border);border-radius:12px;background:var(--bg);line-height:1.5;">
          Open your browser menu (<strong>⋮</strong>) and choose <strong>Install App</strong> or <strong>Add to Home Screen</strong>.
        </div>`;
    }

    const wrap = document.createElement("div");
    wrap.id = "afInstallModal";
    wrap.className = "af-modal-backdrop";
    wrap.innerHTML = `
      <div class="af-modal-card">
        <div style="display:flex;align-items:center;gap:12px;">
          <img src="/icon-192.png" alt="AshFire" class="brand-logo" style="width:48px;height:48px;">
          <div>
            <h3 style="font-size:16px;">Install AshFire App</h3>
            <div class="mono" style="font-size:11px;color:var(--muted);">Home Screen Shortcut &amp; WebAPK</div>
          </div>
        </div>
        ${bodyHtml}
        <div style="display:flex;gap:8px;margin-top:16px;justify-content:flex-end;flex-wrap:wrap;">
          <button type="button" class="btn btn-ghost btn-sm" id="afInstallLaterBtn">Not Now</button>
          ${hasNative ? `<button type="button" class="btn btn-mint btn-sm" id="afInstallConfirmBtn">Install App</button>` : `<button type="button" class="btn btn-yellow btn-sm" id="afInstallOkBtn">Got It</button>`}
        </div>
      </div>
    `;
    document.body.appendChild(wrap);

    const dismiss = () => {
      localStorage.setItem("af_install_dismissed", String(Date.now()));
      wrap.remove();
    };
    wrap.querySelector("#afInstallLaterBtn").onclick = dismiss;
    const okBtn = wrap.querySelector("#afInstallOkBtn");
    if (okBtn) okBtn.onclick = dismiss;
    const confirmBtn = wrap.querySelector("#afInstallConfirmBtn");
    if (confirmBtn) {
      confirmBtn.onclick = async () => {
        if (!_deferredInstallPrompt) return dismiss();
        _deferredInstallPrompt.prompt();
        const choice = await _deferredInstallPrompt.userChoice;
        _deferredInstallPrompt = null;
        if (choice && choice.outcome === "accepted") {
          localStorage.setItem("af_app_installed", "1");
        }
        wrap.remove();
      };
    }
  },

  mountMobileDock(activeId) {
    document.body.classList.add("has-dock");
    this.setTheme(this.getTheme());
    this._updateNotifButtons();

    const role = this.getRole();
    const icons = {
      dashboard: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="7" height="9" rx="1"/><rect x="14" y="3" width="7" height="5" rx="1"/><rect x="14" y="12" width="7" height="9" rx="1"/><rect x="3" y="16" width="7" height="5" rx="1"/></svg>`,
      attendance: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M9 11l3 3L22 4"/><path d="M21 12v7a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h11"/></svg>`,
      notes: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/><line x1="12" y1="18" x2="12" y2="12"/><line x1="9" y1="15" x2="15" y2="15"/></svg>`,
      leaderboard: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M12 20V10"/><path d="M18 20V4"/><path d="M6 20v-4"/></svg>`,
      people: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M23 21v-2a4 4 0 0 0-3-3.87"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/></svg>`,
      profile: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="8" r="4"/><path d="M4 21v-2a4 4 0 0 1 4-4h8a4 4 0 0 1 4 4v2"/></svg>`,
      cr: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M12 2l3 7h7l-5.5 4.5L18.5 21 12 16.5 5.5 21l2-7.5L2 9h7z"/></svg>`
    };

    const extraIcons = {
      more: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="5" r="1.5"/><circle cx="12" cy="12" r="1.5"/><circle cx="12" cy="19" r="1.5"/></svg>`,
      widget: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="8" height="8" rx="2"/><rect x="13" y="3" width="8" height="8" rx="2"/><rect x="3" y="13" width="8" height="8" rx="2"/><rect x="13" y="13" width="8" height="8" rx="2"/></svg>`,
      admin: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M12 2l8 4v6c0 5-3.5 9.5-8 10-4.5-.5-8-5-8-10V6l8-4z"/></svg>`
    };

    // Primary 5-item mobile dock (clean, never clustered)
    const primaryItems = [
      { id: "dashboard", href: "/dashboard", label: "Home", icon: icons.dashboard },
      { id: "attendance", href: "/attendance", label: "Courses", icon: icons.attendance },
      { id: "notes", href: "/notes", label: "Notes", icon: icons.notes },
      { id: "profile", href: "/profile", label: "Profile", icon: icons.profile }
    ];

    // Secondary items live in an expandable subrow right above the dock
    const subrowItems = [
      { id: "leaderboard", href: "/leaderboard", label: "Ranks", icon: icons.leaderboard },
      { id: "people", href: "/people", label: "Directory", icon: icons.people },
      { id: "widget", href: "/widget", label: "Widget", icon: extraIcons.widget }
    ];
    if (role === "cr" || role === "admin") {
      subrowItems.push({ id: "cr", href: "/cr", label: "CR Panel", icon: icons.cr });
    }
    if (role === "admin") {
      subrowItems.push({ id: "admin", href: "/admin", label: "Admin", icon: extraIcons.admin });
    }

    const isSubActive = subrowItems.some(it => it.id === activeId);

    const subrow = document.createElement("div");
    subrow.className = "dock-subrow";
    subrow.id = "dockSubrow";
    subrow.innerHTML = subrowItems.map(it => `
      <a href="${it.href}" class="dock-sub-link ${activeId === it.id ? 'active' : ''}">
        ${it.icon}
        <span>${it.label}</span>
      </a>
    `).join("");

    const nav = document.createElement("nav");
    nav.className = "mobile-dock";
    nav.innerHTML = primaryItems.map(it => `
      <a href="${it.href}" class="dock-item ${activeId === it.id ? 'active' : ''}">
        ${it.icon}
        <span>${it.label}</span>
      </a>
    `).join("") + `
      <button type="button" class="dock-item ${isSubActive ? 'active' : ''}" id="dockMoreBtn" aria-expanded="false">
        ${extraIcons.more}
        <span>More</span>
      </button>
    `;

    document.body.appendChild(subrow);
    document.body.appendChild(nav);

    const moreBtn = document.getElementById("dockMoreBtn");
    if (moreBtn) {
      moreBtn.addEventListener("click", (ev) => {
        ev.stopPropagation();
        const open = subrow.classList.toggle("open");
        moreBtn.setAttribute("aria-expanded", open ? "true" : "false");
      });
      document.addEventListener("click", (ev) => {
        if (!subrow.contains(ev.target) && !moreBtn.contains(ev.target)) {
          subrow.classList.remove("open");
          moreBtn.setAttribute("aria-expanded", "false");
        }
      });
    }
  }
};
