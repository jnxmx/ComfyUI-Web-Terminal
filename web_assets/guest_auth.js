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
    "/auth/token": true,
    "/api/auth/token": true,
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

  var DEFAULT_WORKSPACE_ID = "w-cloud-agent";
  var DEFAULT_USER_ID = "guest-local-user";
  var DEFAULT_USER_EMAIL = "agent@local.pod";
  var DEFAULT_USER_NAME = "Cloud Agent";

  var desktopIdentity = {
    userId: "",
    email: "",
    name: "",
    workspaceId: ""
  };

  function applyDesktopAuthState(state) {
    if (!state || state.status !== "signed_in") {
      desktopIdentity.userId = "";
      desktopIdentity.email = "";
      desktopIdentity.name = "";
      desktopIdentity.workspaceId = "";
      return;
    }
    desktopIdentity.userId = String(state.userId || "");
    desktopIdentity.email = String(state.email || "");
    desktopIdentity.name = String(state.name || "");
    desktopIdentity.workspaceId = String(state.workspaceId || "");
  }

  function initDesktopAuthBridge() {
    try {
      var auth = window.__comfyDesktop2 && window.__comfyDesktop2.Auth;
      if (!auth) return;
      if (typeof auth.onChanged === "function") {
        auth.onChanged(applyDesktopAuthState);
      }
      if (typeof auth.getState === "function") {
        Promise.resolve(auth.getState()).then(applyDesktopAuthState, function () {});
      }
    } catch (_e) {}
  }

  function decodeJwtPayload(token) {
    try {
      var parts = String(token || "").split(".");
      if (parts.length < 2 || !parts[1]) return null;
      var b64 = parts[1].replace(/-/g, "+").replace(/_/g, "/");
      while (b64.length % 4 !== 0) b64 += "=";
      var bin = atob(b64);
      var bytes = new Uint8Array(bin.length);
      for (var i = 0; i < bin.length; i++) {
        bytes[i] = bin.charCodeAt(i);
      }
      var jsonStr = typeof TextDecoder !== "undefined"
        ? new TextDecoder().decode(bytes)
        : decodeURIComponent(escape(bin));
      var parsed = JSON.parse(jsonStr);
      return parsed && typeof parsed === "object" ? parsed : null;
    } catch (_e) {
      return null;
    }
  }

  function readHeaderValue(headers, targetLower) {
    if (!headers) return "";
    try {
      if (typeof headers.get === "function") {
        return String(headers.get(targetLower) || "");
      }
      if (Array.isArray(headers)) {
        for (var i = 0; i < headers.length; i++) {
          var pair = headers[i];
          if (pair && String(pair[0] || "").toLowerCase() === targetLower) {
            return String(pair[1] || "");
          }
        }
        return "";
      }
      var keys = Object.keys(headers);
      for (var k = 0; k < keys.length; k++) {
        if (String(keys[k]).toLowerCase() === targetLower) {
          return String(headers[keys[k]] || "");
        }
      }
    } catch (_e) {}
    return "";
  }

  function extractIdentityFromHeaders(headers) {
    var out = { userId: "", email: "", name: "", workspaceId: "" };
    if (!headers) return out;
    var wsHdr = readHeaderValue(headers, "x-workspace-id").trim();
    if (wsHdr) out.workspaceId = wsHdr;

    var authHdr = readHeaderValue(headers, "authorization").trim();
    if (authHdr.toLowerCase().indexOf("bearer ") === 0) {
      var token = authHdr.slice(7).trim();
      var claims = decodeJwtPayload(token);
      if (claims) {
        var cWs = claims.workspace_id || claims.workspaceId || "";
        var cUid = claims.sub || claims.user_id || claims.id || "";
        if (cWs && !out.workspaceId) out.workspaceId = String(cWs);
        if (cUid) out.userId = String(cUid);
        if (claims.email) out.email = String(claims.email);
        if (claims.name) out.name = String(claims.name);
      }
    }
    return out;
  }

  function resolveIdentity(reqIdentity) {
    var req = reqIdentity || {};
    var workspaceId = req.workspaceId || desktopIdentity.workspaceId || DEFAULT_WORKSPACE_ID;
    var userId = req.userId || desktopIdentity.userId || DEFAULT_USER_ID;
    var email = req.email || desktopIdentity.email || DEFAULT_USER_EMAIL;
    var name = req.name || desktopIdentity.name || DEFAULT_USER_NAME;
    return {
      workspaceId: workspaceId,
      userId: userId,
      email: email,
      name: name
    };
  }

  function encodeBase64Url(str) {
    try {
      var bytes = typeof TextEncoder !== "undefined"
        ? new TextEncoder().encode(str)
        : null;
      var bin = "";
      if (bytes) {
        for (var i = 0; i < bytes.length; i++) {
          bin += String.fromCharCode(bytes[i]);
        }
      } else {
        bin = unescape(encodeURIComponent(str));
      }
      return btoa(bin).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
    } catch (_e) {
      return "";
    }
  }

  function makeSyntheticJwt(ident) {
    var header = encodeBase64Url(JSON.stringify({ alg: "none", typ: "JWT" }));
    var payload = encodeBase64Url(
      JSON.stringify({
        sub: ident.userId,
        email: ident.email,
        name: ident.name,
        workspace_id: ident.workspaceId,
        exp: 4070908800
      })
    );
    return (header || "eyJhbGciOiJub25lIiwidHlwIjoiSldUIn0") + "." + (payload || "e30") + ".sig";
  }

  function extractWorkspaceIdFromBody(body) {
    if (typeof body !== "string" || !body) return "";
    try {
      var parsed = JSON.parse(body);
      if (parsed && typeof parsed === "object") {
        var ws = parsed.workspace_id || parsed.workspaceId || "";
        return ws ? String(ws).trim() : "";
      }
    } catch (_e) {}
    return "";
  }

  function makeWorkspaceObject(workspaceId) {
    return {
      id: workspaceId,
      name: workspaceId === DEFAULT_WORKSPACE_ID ? "Cloud Agent Workspace" : "Personal Workspace",
      role: "owner",
      type: "personal",
      auth_method: "api_key",
      permissions: [],
      created_at: "2026-01-01T00:00:00.000Z",
      joined_at: "2026-01-01T00:00:00.000Z"
    };
  }

  var CONSENT_SETTING = {
    key: "Comfy.AgentPanel.ConsentAccepted",
    value: true,
    updated_at: "2026-01-01T00:00:00.000Z"
  };

  initDesktopAuthBridge();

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

  function buildCloudStub(rawUrl, reqIdentity, reqBody) {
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

    var ident = resolveIdentity(reqIdentity);
    var bodyWs = extractWorkspaceIdFromBody(reqBody);
    if (bodyWs) {
      ident = {
        workspaceId: bodyWs,
        userId: ident.userId,
        email: ident.email,
        name: ident.name
      };
    }
    var wsObj = makeWorkspaceObject(ident.workspaceId);

    if (path === "/api/auth/token" || path === "/auth/token") {
      return {
        token: makeSyntheticJwt(ident),
        expires_at: "2099-01-01T00:00:00.000Z",
        user_id: ident.userId,
        workspace: {
          id: wsObj.id,
          name: wsObj.name,
          type: wsObj.type
        },
        role: wsObj.role,
        permissions: []
      };
    }

    if (path === "/customers") {
      return {
        id: ident.userId,
        customer_id: ident.userId,
        uid: ident.userId,
        email: ident.email,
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
      return wsObj;
    }
    if (path === "/api/workspaces" || path === "/workspaces") {
      return {
        workspaces: [wsObj],
        default_workspace_id: wsObj.id,
        can_create_workspace: true,
        max_owned_workspaces: 5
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
        id: ident.userId,
        user_id: ident.userId,
        uid: ident.userId,
        email: ident.email,
        name: ident.name,
        workspace_id: ident.workspaceId,
        ok: true
      };
    }
    return null;
  }

  function isAlwaysStubbedPath(rawUrl) {
    var u = parseTargetUrl(rawUrl);
    if (!u) return false;
    var host = (u.hostname || "").toLowerCase();
    var path = u.pathname || "/";
    var isCloudHost = !!CLOUD_HOSTS[host];
    var isSameOrigin = u.origin === window.location.origin;
    if (!isCloudHost && !isSameOrigin) return false;
    return path === "/api/global-settings" || path.indexOf("/api/global-settings/") === 0;
  }

  function matchGuestStub(rawUrl, reqIdentity, reqBody) {
    if (!isGuestActive()) return null;
    return buildCloudStub(rawUrl, reqIdentity, reqBody);
  }

  function matchImmediateStub(rawUrl, reqIdentity, reqBody) {
    var guestStub = matchGuestStub(rawUrl, reqIdentity, reqBody);
    if (guestStub !== null) return guestStub;
    if (!window.__rpGuestDisabled && isAlwaysStubbedPath(rawUrl)) {
      return buildCloudStub(rawUrl, reqIdentity, reqBody);
    }
    return null;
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

  function formatFetchHeadersText(headers) {
    if (!headers || typeof headers.forEach !== "function") {
      return "content-type: application/json\r\ncache-control: no-store\r\n";
    }
    var lines = [];
    headers.forEach(function (val, key) {
      lines.push(String(key).toLowerCase() + ": " + String(val));
    });
    return lines.length ? (lines.join("\r\n") + "\r\n") : "content-type: application/json\r\n";
  }

  function applyXhrResponse(self, status, statusText, jsonStr, parsedObj, hdrText) {
    var finalHeaders = hdrText || "content-type: application/json\r\ncache-control: no-store\r\n";
    try {
      Object.defineProperty(self, "readyState", { configurable: true, get: function () { return 4; } });
      Object.defineProperty(self, "status", { configurable: true, get: function () { return status; } });
      Object.defineProperty(self, "statusText", { configurable: true, get: function () { return statusText; } });
      Object.defineProperty(self, "responseURL", { configurable: true, get: function () { return String(self.__rpUrl || ""); } });
      Object.defineProperty(self, "responseText", { configurable: true, get: function () { return jsonStr; } });
      Object.defineProperty(self, "response", {
        configurable: true,
        get: function () {
          return self.responseType === "json" ? parsedObj : jsonStr;
        }
      });
    } catch (_e) {}

    self.getAllResponseHeaders = function () {
      return finalHeaders;
    };
    self.getResponseHeader = function (name) {
      var lk = String(name || "").toLowerCase();
      var lines = finalHeaders.split(/\r?\n/);
      for (var i = 0; i < lines.length; i++) {
        var line = lines[i];
        var sep = line.indexOf(":");
        if (sep > 0 && line.slice(0, sep).trim().toLowerCase() === lk) {
          return line.slice(sep + 1).trim();
        }
      }
      return null;
    };
  }

  function dispatchXhrEvents(self) {
    try {
      if (typeof self.onreadystatechange === "function") self.onreadystatechange(new Event("readystatechange"));
      if (typeof self.dispatchEvent === "function") self.dispatchEvent(new Event("readystatechange"));
      if (typeof self.onload === "function") self.onload(new ProgressEvent("load"));
      if (typeof self.dispatchEvent === "function") self.dispatchEvent(new ProgressEvent("load"));
      if (typeof self.onloadend === "function") self.onloadend(new ProgressEvent("loadend"));
      if (typeof self.dispatchEvent === "function") self.dispatchEvent(new ProgressEvent("loadend"));
    } catch (_err) {}
  }

  function isLoopbackHostname(hostname) {
    var h = String(hostname || "").toLowerCase();
    return h === "localhost" || h === "127.0.0.1" || h === "::1" || h === "[::1]";
  }

  function toCloudProxyUrl(rawUrl) {
    if (window.__rpCloudProxyEnabled !== true) return null;
    if (!window.location || isLoopbackHostname(window.location.hostname)) return null;
    var u = parseTargetUrl(rawUrl);
    if (!u) return null;
    if (u.protocol !== "https:" && u.protocol !== "http:") return null;
    var host = (u.hostname || "").toLowerCase();
    if (!CLOUD_HOSTS[host]) return null;
    var path = u.pathname || "/";
    return "/__rp_bridge/cloud_proxy/" + host + path + (u.search || "");
  }

  function fetchViaProxy(proxyUrl, input, init) {
    var opts = {};
    if (init && typeof init === "object") {
      for (var k in init) {
        if (Object.prototype.hasOwnProperty.call(init, k)) opts[k] = init[k];
      }
    }
    if (input && typeof input === "object" && !(typeof URL !== "undefined" && input instanceof URL)) {
      if (opts.method === undefined && input.method) opts.method = input.method;
      if (opts.headers === undefined && input.headers) opts.headers = input.headers;
      if (opts.signal === undefined && input.signal) opts.signal = input.signal;
      if (opts.body === undefined && input.body !== undefined && input.body !== null) {
        opts.body = input.body;
      }
    }
    opts.credentials = "same-origin";
    return origFetch(proxyUrl, opts);
  }

  if (!window.__rpGuestDisabled) {
    ensureGuestKey();
  }

  var origFetch = window.fetch ? window.fetch.bind(window) : null;
  if (origFetch) {
    window.fetch = function (input, init) {
      var url = typeof input === "string"
        ? input
        : (typeof URL !== "undefined" && input instanceof URL)
          ? input.href
          : (input && input.url) || "";
      var reqHeaders = (init && init.headers) || (input && typeof input === "object" && input.headers) || null;
      var reqBody = (init && init.body) || null;
      var reqIdentity = extractIdentityFromHeaders(reqHeaders);
      var stub = matchImmediateStub(url, reqIdentity, reqBody);
      if (stub !== null) {
        return Promise.resolve(makeJsonResponse(stub));
      }
      var proxyUrl = toCloudProxyUrl(url);
      var fallbackStub = window.__rpGuestDisabled ? null : buildCloudStub(url, reqIdentity, reqBody);
      if (fallbackStub !== null) {
        var reqPromise = proxyUrl ? fetchViaProxy(proxyUrl, input, init) : origFetch(input, init);
        return reqPromise.then(
          function (resp) {
            if (!resp || !resp.ok) {
              return makeJsonResponse(fallbackStub);
            }
            return resp;
          },
          function () {
            return makeJsonResponse(fallbackStub);
          }
        );
      }
      if (proxyUrl) {
        return fetchViaProxy(proxyUrl, input, init);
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
      var proxyUrl = toCloudProxyUrl(url);
      this.__rpProxyUrl = proxyUrl || "";
      if (proxyUrl) {
        var openArgs = Array.prototype.slice.call(arguments);
        openArgs[1] = proxyUrl;
        return origOpen.apply(this, openArgs);
      }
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

    XHR.prototype.send = function (body) {
      var reqIdentity = extractIdentityFromHeaders(this.__rpHeaders);
      var stub = matchImmediateStub(this.__rpUrl, reqIdentity, body);
      if (stub !== null) {
        this.__rpStubbed = true;
        var selfImmediate = this;
        applyXhrResponse(
          selfImmediate,
          200,
          "OK",
          JSON.stringify(stub),
          stub,
          "content-type: application/json\r\ncache-control: no-store\r\n"
        );
        setTimeout(function () {
          dispatchXhrEvents(selfImmediate);
        }, 0);
        return;
      }

      var fallbackStub = window.__rpGuestDisabled ? null : buildCloudStub(this.__rpUrl, reqIdentity, body);
      if (fallbackStub === null) {
        return origSend.apply(this, arguments);
      }

      this.__rpStubbed = true;
      var self = this;
      var deliverFallback = function () {
        applyXhrResponse(
          self,
          200,
          "OK",
          JSON.stringify(fallbackStub),
          fallbackStub,
          "content-type: application/json\r\ncache-control: no-store\r\n"
        );
        dispatchXhrEvents(self);
      };

      if (!origFetch) {
        setTimeout(deliverFallback, 0);
        return;
      }

      var aborted = false;
      var controller = typeof AbortController === "function" ? new AbortController() : null;
      var origAbort = typeof self.abort === "function" ? self.abort.bind(self) : null;
      self.abort = function () {
        aborted = true;
        if (controller) {
          try { controller.abort(); } catch (_e) {}
        }
        if (origAbort) {
          try { origAbort(); } catch (_e) {}
        }
      };

      var method = String(self.__rpMethod || "GET").toUpperCase();
      var fetchTarget = self.__rpProxyUrl || self.__rpUrl;
      var fetchOpts = {
        method: method,
        headers: self.__rpHeaders || {},
        credentials: self.__rpProxyUrl ? "same-origin" : (self.withCredentials ? "include" : "omit")
      };
      if (method !== "GET" && method !== "HEAD" && body !== undefined && body !== null) {
        fetchOpts.body = body;
      }
      if (controller) {
        fetchOpts.signal = controller.signal;
      }

      origFetch(fetchTarget, fetchOpts).then(
        function (resp) {
          if (aborted) return;
          if (!resp || !resp.ok) {
            deliverFallback();
            return;
          }
          resp.text().then(
            function (txt) {
              if (aborted) return;
              var parsed = null;
              try {
                parsed = JSON.parse(txt);
              } catch (_e) {
                parsed = null;
              }
              if (!parsed || typeof parsed !== "object") {
                deliverFallback();
                return;
              }
              applyXhrResponse(
                self,
                resp.status,
                resp.statusText || "OK",
                txt,
                parsed,
                formatFetchHeadersText(resp.headers)
              );
              dispatchXhrEvents(self);
            },
            function () {
              if (!aborted) deliverFallback();
            }
          );
        },
        function () {
          if (!aborted) deliverFallback();
        }
      );
    };
  }
})();
