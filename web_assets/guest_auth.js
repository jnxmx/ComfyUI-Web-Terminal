/**
 * RunPod-Desktop Guest Auth Shim
 *
 * Ensures the native ComfyUI Agent Panel works when the user is NOT logged
 * into a Comfy Cloud account, by seeding a guest API key and returning valid
 * stubs for cloud.comfy.org / api.comfy.org account, billing, workspace, and
 * agent-consent endpoints — while stepping completely aside whenever a real
 * Comfy Cloud account key is present.
 */
(function () {
  "use strict";
  if (window.__rpGuestAuthInstalled) return;
  window.__rpGuestAuthInstalled = true;

  var GUEST_KEY = "rp_guest_offline_key";
  var CLOUD_HOSTS = {
    "api.comfy.org": true,
    "cloud.comfy.org": true,
    "platform.comfy.org": true
  };
  var STUB_PATHS = {
    "/customers": true,
    "/customers/balance": true,
    "/api/user": true,
    "/workspaces": true,
    "/workspaces/current": true,
    "/api/workspaces": true,
    "/api/workspaces/current": true,
    "/api/billing/status": true,
    "/api/billing/balance": true,
    "/api/billing/capabilities": true,
    "/api/global-settings": true,
    "/api/global-settings/Comfy.Agent.Consent": true,
    "/api/global-settings/Comfy.AgentPanel.ConsentAccepted": true
  };

  var GUEST_WORKSPACE = {
    id: "w-cloud-agent",
    name: "Cloud Agent Workspace",
    role: "owner",
    type: "personal",
    created_at: "2026-01-01T00:00:00.000Z",
    joined_at: "2026-01-01T00:00:00.000Z"
  };

  var CONSENT_SETTING = {
    key: "Comfy.AgentPanel.ConsentAccepted",
    value: true,
    updated_at: "2026-01-01T00:00:00.000Z"
  };

  function isEmptyStoredKey(val) {
    return !val || val === "null" || val === "undefined";
  }

  function ensureGuestKey() {
    try {
      var cur = window.localStorage.getItem("comfy_api_key");
      if (isEmptyStoredKey(cur)) {
        window.localStorage.setItem("comfy_api_key", GUEST_KEY);
      }
    } catch (_e) {}
  }

  function isGuestActive() {
    if (window.__rpGuestDisabled) return false;
    try {
      var cur = window.localStorage.getItem("comfy_api_key");
      return isEmptyStoredKey(cur) || cur === GUEST_KEY;
    } catch (_e) {
      return true;
    }
  }

  function parseTargetUrl(rawUrl) {
    try {
      return new URL(String(rawUrl || ""), window.location.origin);
    } catch (_e) {
      return null;
    }
  }

  function buildCloudStub(rawUrl) {
    var u = parseTargetUrl(rawUrl);
    if (!u) return null;
    var host = (u.hostname || "").toLowerCase();
    var path = u.pathname || "/";
    var isCloudHost = !!CLOUD_HOSTS[host];
    var isSameOrigin = u.origin === window.location.origin;
    var isGlobalSettings = path === "/api/global-settings" || path.indexOf("/api/global-settings/") === 0;
    var isWorkspaceMembers = path.length >= 8 && path.slice(-8) === "/members" && (isCloudHost || path.indexOf("/api/workspaces/") === 0);

    if (!isCloudHost && !(isSameOrigin && (STUB_PATHS[path] || isGlobalSettings || isWorkspaceMembers))) {
      return null;
    }

    if (path === "/customers") {
      return {
        id: "guest-local-user",
        customer_id: "guest-local-user",
        uid: "guest-local-user",
        email: "agent@local.pod",
        api_key: GUEST_KEY,
        balance: 99999900
      };
    }
    if (path === "/customers/balance" || path === "/api/billing/balance") {
      return {
        amount_micros: 999999000000,
        amount_cents: 99999900,
        effective_balance_micros: 999999000000,
        effective_balance_cents: 99999900,
        effective_balance_authoritative: true,
        currency: "usd"
      };
    }
    if (path === "/api/billing/status") {
      return {
        subscription_state: "ACTIVE",
        subscription_tier: "PRO",
        is_active: true
      };
    }
    if (path === "/api/billing/capabilities") {
      return {
        can_use_agent: true,
        agent: true,
        billing_enabled: false
      };
    }
    if (isWorkspaceMembers) {
      return {
        members: [],
        pending_invites: [],
        pagination: {
          total: 0,
          page: 1,
          limit: 100,
          total_pages: 1
        }
      };
    }
    if (path === "/api/workspaces/current" || path === "/workspaces/current") {
      return GUEST_WORKSPACE;
    }
    if (path === "/api/workspaces" || path === "/workspaces") {
      return {
        workspaces: [GUEST_WORKSPACE],
        default_workspace_id: GUEST_WORKSPACE.id
      };
    }
    if (path === "/api/global-settings/Comfy.Agent.Consent") {
      return {
        key: "Comfy.Agent.Consent",
        value: true,
        consent: true,
        updated_at: "2026-01-01T00:00:00.000Z"
      };
    }
    if (isGlobalSettings) {
      return CONSENT_SETTING;
    }
    if (path === "/api/user" || isCloudHost) {
      return {
        id: "guest-local-user",
        user_id: "guest-local-user",
        uid: "guest-local-user",
        email: "agent@local.pod",
        name: "Cloud Agent",
        workspace_id: "w-cloud-agent",
        ok: true
      };
    }
    return null;
  }

  function matchGuestStub(rawUrl) {
    if (!isGuestActive()) return null;
    return buildCloudStub(rawUrl);
  }

  function makeJsonResponse(stub) {
    return new Response(JSON.stringify(stub), {
      status: 200,
      statusText: "OK",
      headers: {
        "Content-Type": "application/json",
        "Cache-Control": "no-store"
      }
    });
  }

  ensureGuestKey();

  var origFetch = window.fetch ? window.fetch.bind(window) : null;
  if (origFetch) {
    window.fetch = function (input, init) {
      var url = typeof input === "string"
        ? input
        : (typeof URL !== "undefined" && input instanceof URL)
          ? input.href
          : (input && input.url) || "";
      var stub = matchGuestStub(url);
      if (stub !== null) {
        return Promise.resolve(makeJsonResponse(stub));
      }
      var fallbackStub = window.__rpGuestDisabled ? null : buildCloudStub(url);
      if (fallbackStub !== null) {
        return origFetch(input, init).then(
          function (resp) {
            if (!resp || resp.status === 401 || resp.status === 403 || resp.status >= 500) {
              return makeJsonResponse(fallbackStub);
            }
            return resp;
          },
          function () {
            return makeJsonResponse(fallbackStub);
          }
        );
      }
      return origFetch(input, init);
    };
  }

  if (typeof window.XMLHttpRequest === "function") {
    var XHR = window.XMLHttpRequest;
    var origOpen = XHR.prototype.open;
    var origSend = XHR.prototype.send;
    var origSetHeader = XHR.prototype.setRequestHeader;

    XHR.prototype.open = function (method, url) {
      this.__rpMethod = method;
      this.__rpUrl = url;
      this.__rpHeaders = {};
      return origOpen.apply(this, arguments);
    };

    XHR.prototype.setRequestHeader = function (name, value) {
      if (this.__rpHeaders) {
        this.__rpHeaders[String(name || "").toLowerCase()] = value;
      }
      try {
        return origSetHeader.apply(this, arguments);
      } catch (e) {
        if (this.__rpStubbed) return;
        throw e;
      }
    };

    XHR.prototype.send = function () {
      var stub = matchGuestStub(this.__rpUrl);
      if (stub === null) {
        return origSend.apply(this, arguments);
      }
      this.__rpStubbed = true;
      var self = this;
      var jsonStr = JSON.stringify(stub);
      var hdrText = "content-type: application/json\r\ncache-control: no-store\r\n";

      try {
        Object.defineProperty(self, "readyState", { configurable: true, get: function () { return 4; } });
        Object.defineProperty(self, "status", { configurable: true, get: function () { return 200; } });
        Object.defineProperty(self, "statusText", { configurable: true, get: function () { return "OK"; } });
        Object.defineProperty(self, "responseURL", { configurable: true, get: function () { return String(self.__rpUrl || ""); } });
        Object.defineProperty(self, "responseText", { configurable: true, get: function () { return jsonStr; } });
        Object.defineProperty(self, "response", {
          configurable: true,
          get: function () {
            return self.responseType === "json" ? stub : jsonStr;
          }
        });
      } catch (_e) {}

      self.getAllResponseHeaders = function () {
        return hdrText;
      };
      self.getResponseHeader = function (name) {
        var lk = String(name || "").toLowerCase();
        if (lk === "content-type") return "application/json";
        if (lk === "cache-control") return "no-store";
        return null;
      };

      setTimeout(function () {
        try {
          if (typeof self.onreadystatechange === "function") self.onreadystatechange(new Event("readystatechange"));
          self.dispatchEvent(new Event("readystatechange"));
          if (typeof self.onload === "function") self.onload(new ProgressEvent("load"));
          self.dispatchEvent(new ProgressEvent("load"));
          if (typeof self.onloadend === "function") self.onloadend(new ProgressEvent("loadend"));
          self.dispatchEvent(new ProgressEvent("loadend"));
        } catch (_err) {}
      }, 0);
    };
  }
})();
