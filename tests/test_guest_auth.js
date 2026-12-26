"use strict";

const assert = require("assert");
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const GUEST_AUTH_PATH = path.resolve(__dirname, "..", "web_assets", "guest_auth.js");
const GUEST_AUTH_CODE = fs.readFileSync(GUEST_AUTH_PATH, "utf8");

function makeHarness(options = {}) {
  const store = Object.create(null);
  if (options.initialApiKey !== undefined) {
    store.comfy_api_key = options.initialApiKey;
  }

  const origFetchCalls = [];
  const origSendCalls = [];
  const fetchHandler =
    options.fetchHandler ||
    (async () => {
      throw new Error("unexpected real fetch");
    });
  const sendHandler =
    options.sendHandler ||
    function (xhr, body) {
      origSendCalls.push({ method: xhr.__origMethod, url: xhr.__origUrl, body });
      setTimeout(() => {
        xhr.readyState = 4;
        xhr.status = 200;
        xhr.statusText = "OK";
        xhr.responseText = '{"ok":true,"real":true}';
        xhr.response = xhr.responseType === "json" ? { ok: true, real: true } : xhr.responseText;
        if (typeof xhr.onreadystatechange === "function") xhr.onreadystatechange({ type: "readystatechange" });
        xhr.dispatchEvent({ type: "readystatechange" });
        if (typeof xhr.onload === "function") xhr.onload({ type: "load" });
        xhr.dispatchEvent({ type: "load" });
        if (typeof xhr.onloadend === "function") xhr.onloadend({ type: "loadend" });
        xhr.dispatchEvent({ type: "loadend" });
      }, 0);
    };

  class MockXMLHttpRequest {
    constructor() {
      this.readyState = 0;
      this.status = 0;
      this.statusText = "";
      this.responseURL = "";
      this.responseText = "";
      this.response = "";
      this.responseType = "";
      this.withCredentials = false;
      this._listeners = Object.create(null);
      this._reqHeaders = Object.create(null);
      this.onreadystatechange = null;
      this.onload = null;
      this.onloadend = null;
    }
    open(method, url) {
      this.__origMethod = method;
      this.__origUrl = url;
      this.readyState = 1;
    }
    setRequestHeader(name, value) {
      this._reqHeaders[String(name).toLowerCase()] = String(value);
    }
    send(body) {
      sendHandler(this, body);
    }
    abort() {
      this.__aborted = true;
    }
    getAllResponseHeaders() {
      return "";
    }
    getResponseHeader() {
      return null;
    }
    addEventListener(type, fn) {
      if (!this._listeners[type]) this._listeners[type] = [];
      this._listeners[type].push(fn);
    }
    dispatchEvent(ev) {
      const list = this._listeners[ev.type] || [];
      for (const fn of list) fn(ev);
    }
  }

  class MockResponse {
    constructor(bodyText, init = {}) {
      this._bodyText = String(bodyText ?? "");
      this.status = init.status !== undefined ? init.status : 200;
      this.statusText = init.statusText || "OK";
      this.ok = this.status >= 200 && this.status < 300;
      const hdrMap = new Map();
      if (init.headers) {
        for (const [k, v] of Object.entries(init.headers)) {
          hdrMap.set(String(k).toLowerCase(), String(v));
        }
      }
      this.headers = {
        get: (k) => hdrMap.get(String(k).toLowerCase()) || null,
        forEach: (cb) => hdrMap.forEach((v, k) => cb(v, k))
      };
    }
    async text() {
      return this._bodyText;
    }
    async json() {
      return JSON.parse(this._bodyText);
    }
  }

  class MockEvent {
    constructor(type) {
      this.type = type;
    }
  }

  const localStorage = {
    getItem: (k) => (Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null),
    setItem: (k, v) => {
      store[k] = String(v);
    },
    removeItem: (k) => {
      delete store[k];
    }
  };

  const originStr = options.origin || "http://100.79.42.120:8188";
  const parsedOrigin = new URL(originStr);
  const windowObj = {
    location: { origin: parsedOrigin.origin, hostname: parsedOrigin.hostname },
    localStorage,
    XMLHttpRequest: MockXMLHttpRequest,
    __rpGuestDisabled: Boolean(options.disabled),
    __rpCloudProxyEnabled: options.cloudProxyEnabled === true,
    ...(options.crypto !== undefined ? { crypto: options.crypto } : {}),
    fetch: (input, init) => {
      const url = typeof input === "string" ? input : input && input.url;
      origFetchCalls.push({ url, init });
      return fetchHandler(input, init, MockResponse);
    }
  };

  const context = {
    window: windowObj,
    URL,
    Response: MockResponse,
    Event: MockEvent,
    ProgressEvent: MockEvent,
    AbortController,
    TextEncoder,
    TextDecoder,
    atob: (s) => Buffer.from(s, "base64").toString("binary"),
    btoa: (s) => Buffer.from(s, "binary").toString("base64"),
    setTimeout,
    clearTimeout,
    Promise,
    Uint8Array,
    Uint32Array,
    DataView,
    ArrayBuffer
  };
  windowObj.window = windowObj;

  vm.runInNewContext(GUEST_AUTH_CODE, context, { filename: "guest_auth.js" });

  function runXhr(method, url, headers = {}, body = null, responseType = "") {
    return new Promise((resolve) => {
      const xhr = new windowObj.XMLHttpRequest();
      xhr.responseType = responseType;
      xhr.open(method, url, true);
      for (const [k, v] of Object.entries(headers)) {
        xhr.setRequestHeader(k, v);
      }
      xhr.onloadend = () => {
        resolve({
          status: xhr.status,
          statusText: xhr.statusText,
          readyState: xhr.readyState,
          responseText: xhr.responseText,
          response: xhr.response,
          contentType: xhr.getResponseHeader("content-type"),
          allHeaders: xhr.getAllResponseHeaders(),
          xhr
        });
      };
      xhr.send(body);
    });
  }

  return { window: windowObj, store, origFetchCalls, origSendCalls, runXhr };
}

async function testGuestModeStubsFetchAndXhr() {
  const h = makeHarness();
  assert.strictEqual(h.store.comfy_api_key, "rp_guest_offline_key");

  // /customers
  const rCust = await h.window.fetch("https://api.comfy.org/customers", { method: "POST" });
  const cust = await rCust.json();
  assert.strictEqual(rCust.status, 200);
  assert.strictEqual(cust.api_key, "rp_guest_offline_key");
  assert.strictEqual(cust.id, "guest-local-user");

  // /api/workspaces/current via XHR
  const xWsCur = await h.runXhr("GET", "https://cloud.comfy.org/api/workspaces/current");
  assert.strictEqual(xWsCur.status, 200);
  const wsCur = JSON.parse(xWsCur.responseText);
  assert.strictEqual(wsCur.id, "w-cloud-agent");
  assert.strictEqual(wsCur.type, "personal");
  assert.strictEqual(wsCur.role, "owner");
  assert.strictEqual(wsCur.auth_method, "api_key");
  assert.deepStrictEqual(wsCur.permissions, []);

  // /api/workspaces via XHR
  const xWsList = await h.runXhr("GET", "https://api.comfy.org/api/workspaces");
  const wsList = JSON.parse(xWsList.responseText);
  assert.strictEqual(wsList.default_workspace_id, "w-cloud-agent");
  assert.strictEqual(wsList.workspaces.length, 1);
  assert.strictEqual(wsList.workspaces[0].id, "w-cloud-agent");

  // /api/auth/token via fetch
  const rTok = await h.window.fetch("https://api.comfy.org/api/auth/token", {
    method: "POST",
    body: JSON.stringify({ workspace_id: "w-custom" })
  });
  const tok = await rTok.json();
  assert.strictEqual(typeof tok.token, "string");
  assert.strictEqual(tok.token.split(".").length, 3);
  assert.ok(tok.expires_at);
  assert.strictEqual(tok.user_id, "guest-local-user");
  assert.strictEqual(tok.workspace.id, "w-custom");
  assert.strictEqual(tok.role, "owner");

  // /api/global-settings/Comfy.AgentPanel.ConsentAccepted via fetch
  const rConsent = await h.window.fetch(
    "https://api.comfy.org/api/global-settings/Comfy.AgentPanel.ConsentAccepted"
  );
  const consent = await rConsent.json();
  assert.strictEqual(consent.key, "Comfy.AgentPanel.ConsentAccepted");
  assert.strictEqual(consent.value, true);
  assert.ok(consent.updated_at);
  assert.strictEqual(h.origFetchCalls.length, 0);
}

async function testRealApiKeyXhrFallbackOnCorsNetworkAndHttpErrors() {
  // 1. Real fetch rejects with CORS/network error -> XHR falls back to 200 stub
  const hErr = makeHarness({
    initialApiKey: "comfyui-test-key",
    fetchHandler: async () => {
      throw new TypeError("Failed to fetch");
    }
  });
  const resNetErr = await hErr.runXhr("GET", "https://cloud.comfy.org/api/workspaces/current");
  assert.strictEqual(resNetErr.status, 200);
  const wsNetErr = JSON.parse(resNetErr.responseText);
  assert.strictEqual(wsNetErr.id, "w-cloud-agent");
  assert.strictEqual(wsNetErr.role, "owner");
  assert.strictEqual(hErr.origFetchCalls.length, 1);
  // Ensure GET request never passes a body to fetch
  assert.strictEqual(hErr.origFetchCalls[0].init.body, undefined);

  // 2. Real fetch returns 401, 403, 404 -> XHR falls back to 200 stub
  for (const badStatus of [401, 403, 404]) {
    const hHttp = makeHarness({
      initialApiKey: "comfyui-test-key",
      fetchHandler: async (_url, _init, MockResponse) =>
        new MockResponse(JSON.stringify({ code: "ERR" }), { status: badStatus, statusText: "Error" })
    });
    const resHttp = await hHttp.runXhr("GET", "https://cloud.comfy.org/api/workspaces/current");
    assert.strictEqual(resHttp.status, 200, `expected 200 fallback for HTTP ${badStatus}`);
    assert.strictEqual(JSON.parse(resHttp.responseText).id, "w-cloud-agent");
  }
}

async function testRealApiKeyPassesThrough200AndStubsConsentAndBypassesNonCloud() {
  const realWorkspace = {
    id: "w-real-123",
    name: "Personal",
    type: "personal",
    role: "owner",
    auth_method: "api_key",
    permissions: []
  };
  const h = makeHarness({
    initialApiKey: "comfyui-test-key",
    fetchHandler: async (url, _init, MockResponse) => {
      if (url === "https://cloud.comfy.org/api/workspaces/current") {
        return new MockResponse(JSON.stringify(realWorkspace), {
          status: 200,
          headers: { "content-type": "application/json", "x-real": "yes" }
        });
      }
      if (String(url).includes("/api/global-settings/")) {
        return new MockResponse(JSON.stringify({ code: "NOT_FOUND" }), { status: 404 });
      }
      return new MockResponse("{}", { status: 404 });
    }
  });

  // 200 real workspace response passes through untouched
  const xReal = await h.runXhr("GET", "https://cloud.comfy.org/api/workspaces/current");
  assert.strictEqual(xReal.status, 200);
  assert.strictEqual(JSON.parse(xReal.responseText).id, "w-real-123");
  assert.strictEqual(xReal.xhr.getResponseHeader("x-real"), "yes");

  // Consent endpoint immediately returns stubbed { value: true } even when real API has 404 NOT_FOUND
  const callsBeforeConsent = h.origFetchCalls.length;
  const rConsent = await h.window.fetch(
    "https://api.comfy.org/api/global-settings/Comfy.AgentPanel.ConsentAccepted"
  );
  const consentJson = await rConsent.json();
  assert.strictEqual(rConsent.status, 200);
  assert.strictEqual(consentJson.key, "Comfy.AgentPanel.ConsentAccepted");
  assert.strictEqual(consentJson.value, true);
  assert.ok(consentJson.updated_at);
  assert.strictEqual(h.origFetchCalls.length, callsBeforeConsent, "consent should be stubbed without hitting origFetch");

  // Non-cloud XHR goes directly to origSend without touching origFetch
  const callsBeforeLocal = h.origFetchCalls.length;
  const xLocal = await h.runXhr("POST", "http://100.79.42.120:8188/api/prompt", {}, '{"prompt":{}}');
  assert.strictEqual(xLocal.status, 200);
  assert.strictEqual(JSON.parse(xLocal.responseText).real, true);
  assert.strictEqual(h.origSendCalls.length, 1);
  assert.strictEqual(h.origSendCalls[0].url, "http://100.79.42.120:8188/api/prompt");
  assert.strictEqual(h.origFetchCalls.length, callsBeforeLocal);
}

async function testDisabledModeNeverStubsOrFallsBack() {
  const h = makeHarness({
    initialApiKey: "comfyui-test-key",
    disabled: true,
    fetchHandler: async (_url, _init, MockResponse) =>
      new MockResponse(JSON.stringify({ code: "NOT_FOUND" }), { status: 404 })
  });

  const rConsent = await h.window.fetch(
    "https://api.comfy.org/api/global-settings/Comfy.AgentPanel.ConsentAccepted"
  );
  assert.strictEqual(rConsent.status, 404);
  assert.strictEqual(h.origFetchCalls.length, 1);

  const xWs = await h.runXhr("GET", "https://cloud.comfy.org/api/workspaces/current");
  assert.strictEqual(JSON.parse(xWs.responseText).real, true);
  assert.strictEqual(h.origSendCalls.length, 1);
}

async function testNativePassthroughCloudProxyOnRemoteOrigin() {
  // Remote origin with passthrough + proxy enabled: NO guest key seeded, real responses (including 401), proxied URLs
  const hRemote = makeHarness({
    origin: "http://100.79.42.120:8188",
    disabled: true,
    cloudProxyEnabled: true,
    fetchHandler: async (url, init, MockResponse) => {
      if (String(url).includes("/api/global-settings/")) {
        return new MockResponse(JSON.stringify({ error: "unauthorized" }), { status: 401, statusText: "Unauthorized" });
      }
      return new MockResponse(JSON.stringify({ ok: true, proxied: url, cred: init && init.credentials }), { status: 200 });
    }
  });
  assert.strictEqual(hRemote.store.comfy_api_key, undefined, "must not seed guest key when __rpGuestDisabled is true");

  const rConsent = await hRemote.window.fetch(
    "https://api.comfy.org/api/global-settings/Comfy.AgentPanel.ConsentAccepted",
    { headers: { Authorization: "Bearer real-jwt" } }
  );
  assert.strictEqual(rConsent.status, 401, "must return real upstream 401 with zero fake stub");
  assert.strictEqual(
    hRemote.origFetchCalls[0].url,
    "/__rp_bridge/cloud_proxy/api.comfy.org/api/global-settings/Comfy.AgentPanel.ConsentAccepted"
  );
  assert.strictEqual(hRemote.origFetchCalls[0].init.credentials, "same-origin");

  const xWs = await hRemote.runXhr("GET", "https://cloud.comfy.org/api/workspaces/current");
  assert.strictEqual(xWs.status, 200);
  assert.strictEqual(hRemote.origSendCalls.length, 1);
  assert.strictEqual(
    hRemote.origSendCalls[0].url,
    "/__rp_bridge/cloud_proxy/cloud.comfy.org/api/workspaces/current"
  );

  // Loopback origin must NOT rewrite URLs
  const hLoopback = makeHarness({
    origin: "http://127.0.0.1:8188",
    disabled: true,
    cloudProxyEnabled: true,
    fetchHandler: async (_url, _init, MockResponse) => new MockResponse("{}", { status: 200 })
  });
  await hLoopback.window.fetch("https://api.comfy.org/api/global-settings/Comfy.AgentPanel.ConsentAccepted");
  assert.strictEqual(
    hLoopback.origFetchCalls[0].url,
    "https://api.comfy.org/api/global-settings/Comfy.AgentPanel.ConsentAccepted"
  );

  // Unset __rpCloudProxyEnabled (RunPod mode) must NOT rewrite URLs
  const hRunpod = makeHarness({
    origin: "http://100.79.42.120:8188",
    disabled: true,
    cloudProxyEnabled: false,
    fetchHandler: async (_url, _init, MockResponse) => new MockResponse("{}", { status: 200 })
  });
  await hRunpod.window.fetch("https://api.comfy.org/api/global-settings/Comfy.AgentPanel.ConsentAccepted");
  assert.strictEqual(
    hRunpod.origFetchCalls[0].url,
    "https://api.comfy.org/api/global-settings/Comfy.AgentPanel.ConsentAccepted"
  );
}

async function testInsecureContextCryptoPolyfill() {
  const nodeCrypto = require("crypto");

  const getRandomValues = (arr) => nodeCrypto.randomFillSync(arr);
  const hInsecure = makeHarness({
    origin: "http://193.51.201.150:7860",
    disabled: true,
    crypto: { getRandomValues }
  });

  assert.ok(hInsecure.window.crypto.subtle, "must install crypto.subtle on insecure HTTP");
  assert.strictEqual(typeof hInsecure.window.crypto.subtle.digest, "function");
  assert.strictEqual(typeof hInsecure.window.crypto.randomUUID, "function");

  const makePseudoRandomBytes = (n) => {
    const out = new Uint8Array(n);
    let seed = 0x12345678;
    for (let i = 0; i < n; i++) {
      seed = (seed * 1664525 + 1013904223) >>> 0;
      out[i] = (seed >>> 24) & 0xff;
    }
    return out;
  };

  const fullSliceBuf = new Uint8Array(80);
  fullSliceBuf.set(makePseudoRandomBytes(80));
  const slicedView = fullSliceBuf.subarray(13, 68);

  const vectors = [
    ["empty", new Uint8Array(0), "SHA-256"],
    ["abc", Buffer.from("abc", "utf8"), { name: "sha-256" }],
    ["55-bytes", makePseudoRandomBytes(55), "SHA-256"],
    ["56-bytes", makePseudoRandomBytes(56), "SHA-256"],
    ["64-bytes", makePseudoRandomBytes(64), "SHA-256"],
    ["1000-bytes", makePseudoRandomBytes(1000), { name: "SHA-256" }],
    ["subarray-offset", slicedView, "SHA-256"]
  ];

  for (const [label, data, alg] of vectors) {
    const expectedHex = nodeCrypto.createHash("sha256").update(data).digest("hex");
    const digestInput =
      label === "empty" || label === "subarray-offset"
        ? data
        : data.buffer.slice(data.byteOffset, data.byteOffset + data.byteLength);
    const actualBuf = await hInsecure.window.crypto.subtle.digest(alg, digestInput);
    assert.ok(actualBuf instanceof ArrayBuffer, `${label}: must return ArrayBuffer`);
    const actualHex = Buffer.from(new Uint8Array(actualBuf)).toString("hex");
    assert.strictEqual(actualHex, expectedHex, `${label}: SHA-256 mismatch`);
  }

  let rejected = false;
  try {
    await hInsecure.window.crypto.subtle.digest("SHA-1", new Uint8Array([1, 2, 3]));
  } catch (err) {
    rejected = true;
    assert.match(String(err), /Unsupported digest algorithm/i);
  }
  assert.ok(rejected, "unsupported algorithm must reject");

  const uuidRe = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;
  const seen = new Set();
  for (let i = 0; i < 16; i++) {
    const u = hInsecure.window.crypto.randomUUID();
    assert.match(u, uuidRe, `invalid UUID v4: ${u}`);
    assert.ok(!seen.has(u), "UUIDs must be distinct");
    seen.add(u);
  }

  const nativeDigest = async () => new ArrayBuffer(32);
  const nativeRandomUUID = () => "native-uuid";
  const hNative = makeHarness({
    origin: "https://cloud.comfy.org",
    crypto: { subtle: { digest: nativeDigest }, randomUUID: nativeRandomUUID }
  });
  assert.strictEqual(hNative.window.crypto.subtle.digest, nativeDigest, "must not override native subtle.digest");
  assert.strictEqual(hNative.window.crypto.randomUUID, nativeRandomUUID, "must not override native randomUUID");
}

async function testComfyRegistryEndpointsPassThrough() {
  // 1. Guest mode: api.comfy.org Registry paths pass straight through (never fake user profile)
  const sampleRegistryPayload = { nodes: [{ id: "comfyui-videohelpersuite" }], total: 1 };
  const hGuest = makeHarness({
    fetchHandler: async (url, _init, MockResponse) =>
      new MockResponse(JSON.stringify(sampleRegistryPayload), { status: 200 })
  });
  assert.strictEqual(hGuest.store.comfy_api_key, "rp_guest_offline_key");

  const rNodes = await hGuest.window.fetch("https://api.comfy.org/nodes?limit=64&page=1");
  assert.strictEqual(rNodes.status, 200);
  const nodesData = await rNodes.json();
  assert.deepStrictEqual(nodesData, sampleRegistryPayload);
  assert.strictEqual(hGuest.origFetchCalls.length, 1);
  assert.strictEqual(hGuest.origFetchCalls[0].url, "https://api.comfy.org/nodes?limit=64&page=1");

  // XHR to Registry goes directly to origSend without touching origFetch
  const xVersions = await hGuest.runXhr("GET", "https://api.comfy.org/nodes/comfyui-videohelpersuite/versions");
  assert.strictEqual(xVersions.status, 200);
  assert.strictEqual(JSON.parse(xVersions.responseText).real, true);
  assert.strictEqual(hGuest.origSendCalls.length, 1);
  assert.strictEqual(hGuest.origFetchCalls.length, 1);

  // /publishers/*/members must NOT be misclassified as workspace members
  const rPubMembers = await hGuest.window.fetch("https://api.comfy.org/publishers/comfy/members");
  assert.strictEqual(rPubMembers.status, 200);
  assert.deepStrictEqual(await rPubMembers.json(), sampleRegistryPayload);
  assert.strictEqual(hGuest.origFetchCalls.length, 2);

  // Explicit auth/workspace endpoints remain stubbed without hitting origFetch
  const rWsMembers = await hGuest.window.fetch("https://cloud.comfy.org/workspaces/w1/members");
  assert.deepStrictEqual((await rWsMembers.json()).members, []);
  const rUser = await hGuest.window.fetch("https://api.comfy.org/api/user");
  assert.strictEqual((await rUser.json()).id, "guest-local-user");
  assert.strictEqual(hGuest.origFetchCalls.length, 2);

  // 2. Real API key mode: 404/500 from Registry must NOT be replaced with 200 user-profile fallback
  for (const errStatus of [404, 500]) {
    const hReal = makeHarness({
      initialApiKey: "comfyui-test-key",
      fetchHandler: async (_url, _init, MockResponse) =>
        new MockResponse(JSON.stringify({ message: "Registry error" }), { status: errStatus })
    });
    const rErr = await hReal.window.fetch("https://api.comfy.org/nodes/missing");
    assert.strictEqual(rErr.status, errStatus, `expected real ${errStatus} for Registry fetch`);
    assert.strictEqual((await rErr.json()).message, "Registry error");
    assert.strictEqual(hReal.origFetchCalls.length, 1);
  }
}

(async () => {
  await testGuestModeStubsFetchAndXhr();
  await testRealApiKeyXhrFallbackOnCorsNetworkAndHttpErrors();
  await testRealApiKeyPassesThrough200AndStubsConsentAndBypassesNonCloud();
  await testDisabledModeNeverStubsOrFallsBack();
  await testNativePassthroughCloudProxyOnRemoteOrigin();
  await testInsecureContextCryptoPolyfill();
  await testComfyRegistryEndpointsPassThrough();
  console.log("test_guest_auth.js: all 7 test groups passed");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
