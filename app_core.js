if ("serviceWorker" in navigator) {
  navigator.serviceWorker.register("/sw.js").catch(() => {});
}

const Portal = {
  getToken: () => localStorage.getItem("af_token") || "",
  getRole: () => localStorage.getItem("af_role") || "student",
  getData: () => {
    try { return JSON.parse(localStorage.getItem("af_data") || "null"); }
    catch { return null; }
  },
  saveSession(res) {
    if (res.token) localStorage.setItem("af_token", res.token);
    if (res.role) localStorage.setItem("af_role", res.role);
    localStorage.setItem("af_data", JSON.stringify({
      syncData: res.syncData,
      announcements: res.announcements || [],
      crAssignments: res.crAssignments || []
    }));
  },
  logout() {
    localStorage.clear();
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
    return this.getData();
  },
  escapeHtml(str) {
    return String(str || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  },
  async api(url, opts = {}) {
    const headers = new Headers(opts.headers || {});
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
      alert(e.message);
      if (btnEl) { btnEl.disabled = false; btnEl.textContent = prev || "Sync"; }
    }
  },
  mountMobileDock(activeId) {
    document.body.classList.add("has-dock");
    const role = this.getRole();
    const icons = {
      dashboard: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="7" height="9" rx="1"/><rect x="14" y="3" width="7" height="5" rx="1"/><rect x="14" y="12" width="7" height="9" rx="1"/><rect x="3" y="16" width="7" height="5" rx="1"/></svg>`,
      attendance: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M9 11l3 3L22 4"/><path d="M21 12v7a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h11"/></svg>`,
      leaderboard: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 20V10"/><path d="M18 20V4"/><path d="M6 20v-4"/></svg>`,
      cr: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 20h9"/><path d="M16.5 3.5a2.12 2.12 0 0 1 3 3L7 19l-4 1 1-4Z"/></svg>`,
      admin: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/></svg>`,
      logout: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4"/><polyline points="16 17 21 12 16 7"/><line x1="21" y1="12" x2="9" y2="12"/></svg>`
    };

    const items = [
      { id: "dashboard", href: "/dashboard", label: "Home", icon: icons.dashboard },
      { id: "attendance", href: "/attendance", label: "Classes", icon: icons.attendance },
      { id: "leaderboard", href: "/leaderboard", label: "Rank", icon: icons.leaderboard }
    ];
    if (role === "cr") {
      items.push({ id: "cr", href: "/cr", label: "CR", icon: icons.cr });
    } else if (role === "admin") {
      items.push({ id: "cr", href: "/cr", label: "CR", icon: icons.cr });
      items.push({ id: "admin", href: "/admin", label: "Admin", icon: icons.admin });
    }

    const nav = document.createElement("nav");
    nav.className = "mobile-dock";
    nav.innerHTML = items.map(it => `
      <a href="${it.href}" class="dock-item ${activeId === it.id ? 'active' : ''}">
        ${it.icon}
        <span>${it.label}</span>
      </a>
    `).join("") + `
      <button type="button" class="dock-item" onclick="Portal.logout()">
        ${icons.logout}
        <span>Out</span>
      </button>
    `;
    document.body.appendChild(nav);
  }
};
