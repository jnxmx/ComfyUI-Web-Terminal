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

  // On non-loopback HTTP origins (e.g. remote LAN/Tailscale IP), browsers treat the page as
  // an insecure context where crypto.subtle and crypto.randomUUID are undefined.
  // ComfyUI's Agent Panel requires crypto.subtle.digest("SHA-256", ...) when uploading chat
  // attachments and crypto.randomUUID() when attaching existing assets.
  function sha256Bytes(inputBytes) {
    var K = [
      0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
      0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
      0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
      0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
      0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
      0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
      0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
      0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2
    ];
    var h0 = 0x6a09e667, h1 = 0xbb67ae85, h2 = 0x3c6ef372, h3 = 0xa54ff53a;
    var h4 = 0x510e527f, h5 = 0x9b05688c, h6 = 0x1f83d9ab, h7 = 0x5be0cd19;

    var len = inputBytes.length;
    var paddedLen = Math.ceil((len + 9) / 64) * 64;
    var padded = new Uint8Array(paddedLen);
    padded.set(inputBytes);
    padded[len] = 0x80;

    var view = new DataView(padded.buffer);
    var hiBits = Math.floor(len / 0x20000000);
    var loBits = (len << 3) >>> 0;
    view.setUint32(paddedLen - 8, hiBits, false);
    view.setUint32(paddedLen - 4, loBits, false);

    var w = new Uint32Array(64);
    for (var offset = 0; offset < paddedLen; offset += 64) {
      for (var i = 0; i < 16; i++) {
        w[i] = view.getUint32(offset + i * 4, false);
      }
      for (var j = 16; j < 64; j++) {
        var x = w[j - 15];
        var s0 = ((x >>> 7) | (x << 25)) ^ ((x >>> 18) | (x << 14)) ^ (x >>> 3);
        var y = w[j - 2];
        var s1 = ((y >>> 17) | (y << 15)) ^ ((y >>> 19) | (y << 13)) ^ (y >>> 10);
        w[j] = (w[j - 16] + s0 + w[j - 7] + s1) >>> 0;
      }

      var a = h0, b = h1, c = h2, d = h3, e = h4, f = h5, g = h6, h = h7;
      for (var r = 0; r < 64; r++) {
        var S1 = ((e >>> 6) | (e << 26)) ^ ((e >>> 11) | (e << 21)) ^ ((e >>> 25) | (e << 7));
        var ch = (e & f) ^ (~e & g);
        var temp1 = (h + S1 + ch + K[r] + w[r]) >>> 0;
        var S0 = ((a >>> 2) | (a << 30)) ^ ((a >>> 13) | (a << 19)) ^ ((a >>> 22) | (a << 10));
        var maj = (a & b) ^ (a & c) ^ (b & c);
        var temp2 = (S0 + maj) >>> 0;

        h = g;
        g = f;
        f = e;
        e = (d + temp1) >>> 0;
        d = c;
        c = b;
        b = a;
        a = (temp1 + temp2) >>> 0;
      }

      h0 = (h0 + a) >>> 0;
      h1 = (h1 + b) >>> 0;
      h2 = (h2 + c) >>> 0;
      h3 = (h3 + d) >>> 0;
      h4 = (h4 + e) >>> 0;
      h5 = (h5 + f) >>> 0;
      h6 = (h6 + g) >>> 0;
      h7 = (h7 + h) >>> 0;
    }

    var out = new ArrayBuffer(32);
    var outView = new DataView(out);
    outView.setUint32(0, h0, false);
    outView.setUint32(4, h1, false);
    outView.setUint32(8, h2, false);
    outView.setUint32(12, h3, false);
    outView.setUint32(16, h4, false);
    outView.setUint32(20, h5, false);
    outView.setUint32(24, h6, false);
    outView.setUint32(28, h7, false);
    return out;
  }

  function installInsecureContextCryptoPolyfill() {
    var c = window.crypto;
    if (!c) return;

    function defineOnCrypto(prop, descriptor) {
      try {
        Object.defineProperty(c, prop, descriptor);
        return true;
      } catch (_e1) {
        try {
          var proto = Object.getPrototypeOf(c);
          if (proto) {
            Object.defineProperty(proto, prop, descriptor);
            return true;
          }
        } catch (_e2) {}
      }
      return false;
    }

    if (!c.subtle || typeof c.subtle.digest !== "function") {
      var subtleShim = {
        digest: function (algorithm, data) {
          var algName = typeof algorithm === "string"
            ? algorithm
            : (algorithm && typeof algorithm === "object" && algorithm.name ? String(algorithm.name) : "");
          if (algName.toUpperCase() !== "SHA-256") {
            var errMsg = "Unsupported digest algorithm in HTTP polyfill: " + (algName || "unknown");
            var err = typeof DOMException === "function"
              ? new DOMException(errMsg, "NotSupportedError")
              : new Error(errMsg);
            return Promise.reject(err);
          }
          var bytes;
          if (data instanceof ArrayBuffer) {
            bytes = new Uint8Array(data);
          } else if (ArrayBuffer.isView(data)) {
            bytes = new Uint8Array(data.buffer, data.byteOffset, data.byteLength);
          } else if (data && typeof data.byteLength === "number" && data.buffer) {
            bytes = new Uint8Array(data.buffer, data.byteOffset || 0, data.byteLength);
          } else {
            return Promise.reject(new TypeError("digest data must be an ArrayBuffer or ArrayBufferView"));
          }
          return Promise.resolve(sha256Bytes(bytes));
        }
      };
      defineOnCrypto("subtle", { value: subtleShim, configurable: true, enumerable: true });
    }

    if (typeof c.randomUUID !== "function") {
      var hex = [];
      for (var hx = 0; hx < 256; hx++) {
        hex.push((hx + 0x100).toString(16).slice(1));
      }
      var randomUUIDShim = function () {
        var buf = new Uint8Array(16);
        if (typeof c.getRandomValues === "function") {
          c.getRandomValues(buf);
        } else {
          for (var ri = 0; ri < 16; ri++) {
            buf[ri] = Math.floor(Math.random() * 256);
          }
        }
        buf[6] = (buf[6] & 0x0f) | 0x40;
        buf[8] = (buf[8] & 0x3f) | 0x80;
        return (
          hex[buf[0]] + hex[buf[1]] + hex[buf[2]] + hex[buf[3]] + "-" +
          hex[buf[4]] + hex[buf[5]] + "-" +
          hex[buf[6]] + hex[buf[7]] + "-" +
          hex[buf[8]] + hex[buf[9]] + "-" +
          hex[buf[10]] + hex[buf[11]] + hex[buf[12]] + hex[buf[13]] + hex[buf[14]] + hex[buf[15]]
        );
      };
      defineOnCrypto("randomUUID", { value: randomUUIDShim, configurable: true, writable: true });
    }
  }

  installInsecureContextCryptoPolyfill();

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
    var isWorkspaceMembers =
      path.length >= 8 &&
      path.slice(-8) === "/members" &&
      (path.indexOf("/workspaces/") === 0 || path.indexOf("/api/workspaces/") === 0);

    var isKnownStubPath = !!(STUB_PATHS[path] || isGlobalSettings || isWorkspaceMembers);
    if ((!isCloudHost && !isSameOrigin) || !isKnownStubPath) {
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
    if (path === "/api/user") {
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
