/**
 * RunPod-Desktop Inline Backend Selector
 *
 * Mounts as a native-styled inline pill button inside ComfyUI's composer bottom
 * action bar immediately to the left of the native "Ask" / "Model | Ask" dropdown
 * ([data-testid="run-mode-chevron"]), and opens a unified native-styled popover
 * for switching Backend (Comfy Cloud Native / Antigravity / Codex / OpenCode /
 * Claude / Local), Model, and Reasoning Effort.
 */
(function () {
  "use strict";
  if (window.__rpModelSelectorInstalled) return;
  window.__rpModelSelectorInstalled = true;

  var BTN_ID = "rp-agent-backend-btn";
  var LEGACY_BAR_ID = "rp-agent-model-bar";
  var POP_ID = "rp-agent-model-pop";
  var STYLE_ID = "rp-agent-model-bar-style";
  var CHEVRON_SELECTOR = '[data-testid="model-run-chevron"], [data-testid="run-mode-chevron"]';
  var TIER_ORDER = ["low", "medium", "high", "xhigh"];
  var TIER_LABELS = {
    "": "Auto",
    none: "Off",
    low: "Low",
    medium: "Medium",
    high: "High",
    xhigh: "XHigh"
  };
  var SHORT_PROV_LABELS = {
    comfy_cloud: "Comfy Cloud",
    codex: "Codex",
    antigravity: "Antigravity",
    claude: "Claude",
    opencode: "OpenCode",
    local_openai: "Local"
  };
  var UNIVERSAL_EFFORT_TIERS = ["", "none", "low", "medium", "high", "xhigh"];
  var ALL_EFFORT_PROVIDERS = { codex: true, claude: true, opencode: true, local_openai: true };

  var providersState = {
    selected: { provider: "codex", model: "", reasoning: "" },
    providers: []
  };
  var menuOpen = false;
  var mountTimer = null;

  function ensureStyles() {
    if (document.getElementById(STYLE_ID)) return;
    var st = document.createElement("style");
    st.id = STYLE_ID;
    st.textContent =
      "#" + BTN_ID + " { display: inline-flex; align-items: center; gap: 4px; height: 32px; padding: 0 8px; border-radius: 8px; border: 1px solid transparent; background: transparent; color: var(--descrip-text, #a1a1aa); font-family: inherit; font-size: 12px; font-weight: 500; cursor: pointer; line-height: 1; white-space: nowrap; max-width: 215px; min-width: 0; flex-shrink: 1; transition: background 0.14s, color 0.14s; }" +
      "#" + BTN_ID + ":hover, #" + BTN_ID + ".open { background: rgba(255,255,255,0.08); color: var(--fg-color, #f4f4f5); }" +
      ".rp-ctl-text { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; display: inline-flex; align-items: center; gap: 4px; min-width: 0; }" +
      ".rp-ctl-sep-txt { opacity: 0.45; flex-shrink: 0; }" +
      ".rp-ctl-sub-txt { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: #a1a1aa; font-weight: 400; }" +
      ".rp-ctl-tier { font-size: 10px; padding: 1px 5px; border-radius: 4px; background: rgba(255,255,255,0.09); color: #d4d4d8; flex-shrink: 0; line-height: 1.3; }" +
      ".rp-ctl-chev { width: 14px; height: 14px; opacity: 0.7; flex-shrink: 0; transition: transform 0.14s; }" +
      "#" + BTN_ID + ".open .rp-ctl-chev { transform: rotate(180deg); opacity: 0.95; }" +
      "#" + POP_ID + " { position: fixed; width: 268px; max-width: calc(100vw - 16px); overflow-y: auto; padding: 8px; border-radius: 10px; border: 1px solid rgba(255,255,255,0.12); background: var(--comfy-menu-bg, #1c1d22); box-shadow: 0 12px 32px rgba(0,0,0,0.62); z-index: 999999; color: var(--fg-color, #e4e4e7); font-family: inherit; font-size: 12px; box-sizing: border-box; }" +
      ".rp-pop-sec { padding: 4px 6px 4px; font-size: 11px; font-weight: 500; color: #71717a; }" +
      ".rp-pop-item { display: flex; align-items: center; justify-content: space-between; gap: 8px; padding: 5px 8px; border-radius: 7px; cursor: pointer; font-size: 12px; line-height: 1.3; color: #f4f4f5; }" +
      ".rp-pop-item:hover { background: rgba(255,255,255,0.07); color: #ffffff; }" +
      ".rp-pop-item.active { background: rgba(255,255,255,0.1); color: #ffffff; font-weight: 500; }" +
      ".rp-pop-item.is-unready { color: #71717a; cursor: default; }" +
      ".rp-pop-item.is-unready:hover { background: transparent; color: #71717a; }" +
      ".rp-pop-item-left { display: flex; align-items: center; gap: 7px; min-width: 0; flex: 1; }" +
      ".rp-pop-item-label { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }" +
      ".rp-pop-sub { font-size: 11px; color: #71717a; flex-shrink: 0; max-width: 110px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }" +
      ".rp-pop-check { width: 13px; height: 13px; color: #f4f4f5; flex-shrink: 0; }" +
      ".rp-pop-div { height: 1px; background: rgba(255,255,255,0.08); margin: 5px 2px; }" +
      ".rp-pop-tiers { display: flex; flex-wrap: wrap; gap: 4px; padding: 2px 4px 4px; }" +
      ".rp-pop-tier { border: 1px solid rgba(255,255,255,0.1); background: rgba(255,255,255,0.03); color: #a1a1aa; border-radius: 6px; padding: 4px 8px; font-size: 11px; font-weight: 500; cursor: pointer; font-family: inherit; }" +
      ".rp-pop-tier:hover { background: rgba(255,255,255,0.08); color: #f4f4f5; }" +
      ".rp-pop-tier.active { background: rgba(255,255,255,0.14); border-color: rgba(255,255,255,0.22); color: #ffffff; }" +
      ".rp-pop-action { display: flex; align-items: center; justify-content: center; gap: 6px; width: 100%; padding: 5px 8px; border: none; border-radius: 7px; background: transparent; color: #a1a1aa; font-size: 11px; cursor: pointer; font-family: inherit; }" +
      ".rp-pop-action:hover { background: rgba(255,255,255,0.07); color: #f4f4f5; }" +
      "#rp-switch-local-recovery { margin-top: 8px; padding: 5px 10px; border-radius: 7px; border: 1px solid rgba(255,255,255,0.18); background: rgba(255,255,255,0.09); color: #f4f4f5; font-family: inherit; font-size: 12px; font-weight: 500; cursor: pointer; }" +
      "#rp-switch-local-recovery:hover { background: rgba(255,255,255,0.16); }" +
      "html.rp-local-backend-active [data-rp-native-model=\"1\"] { display: none !important; }";
    document.head.appendChild(st);
  }

  function makeChevronSvg() {
    var ns = "http://www.w3.org/2000/svg";
    var svg = document.createElementNS(ns, "svg");
    svg.setAttribute("viewBox", "0 0 16 16");
    svg.setAttribute("fill", "none");
    svg.setAttribute("class", "rp-ctl-chev");
    var path = document.createElementNS(ns, "path");
    path.setAttribute("d", "M4 6l4 4 4-4");
    path.setAttribute("stroke", "currentColor");
    path.setAttribute("stroke-width", "1.5");
    path.setAttribute("stroke-linecap", "round");
    path.setAttribute("stroke-linejoin", "round");
    svg.appendChild(path);
    return svg;
  }

  function makeCheckSvg() {
    var ns = "http://www.w3.org/2000/svg";
    var svg = document.createElementNS(ns, "svg");
    svg.setAttribute("viewBox", "0 0 16 16");
    svg.setAttribute("fill", "none");
    svg.setAttribute("class", "rp-pop-check");
    var path = document.createElementNS(ns, "path");
    path.setAttribute("d", "M3.5 8.5L6.5 11.5L12.5 5");
    path.setAttribute("stroke", "currentColor");
    path.setAttribute("stroke-width", "1.6");
    path.setAttribute("stroke-linecap", "round");
    path.setAttribute("stroke-linejoin", "round");
    svg.appendChild(path);
    return svg;
  }

  function removePortal() {
    var existing = document.getElementById(POP_ID);
    if (existing) existing.remove();
  }

  function isProviderReady(p) {
    return Boolean(p && (p.ready || p.available));
  }

  function modelIdOf(m) {
    return typeof m === "string" ? m : ((m && m.id) || "");
  }

  function modelLabelOf(m) {
    return typeof m === "string" ? m : ((m && (m.label || m.id)) || "");
  }

  function splitTierSuffix(id, label) {
    var sId = String(id || "");
    var sLabel = String(label || sId);
    for (var i = 0; i < TIER_ORDER.length; i++) {
      var tier = TIER_ORDER[i];
      var suffix = "-" + tier;
      if (sId.length > suffix.length && sId.slice(-suffix.length) === suffix) {
        var cleanLabel = sLabel
          .replace(/\s*\((low|medium|high|xhigh)\)\s*$/i, "")
          .replace(new RegExp("-" + tier + "$", "i"), "");
        return {
          baseId: sId.slice(0, -suffix.length),
          baseLabel: cleanLabel.trim() || sId.slice(0, -suffix.length),
          tier: tier,
          rawId: sId
        };
      }
    }
    return {
      baseId: sId,
      baseLabel: sLabel.trim() || sId,
      tier: "",
      rawId: sId
    };
  }

  function groupProviderModels(prov) {
    var raw = (prov && Array.isArray(prov.models)) ? prov.models : [];
    var groups = [];
    var byBase = {};
    for (var i = 0; i < raw.length; i++) {
      var mid = modelIdOf(raw[i]);
      if (!mid) continue;
      var mlabel = modelLabelOf(raw[i]);
      var info = splitTierSuffix(mid, mlabel);
      var key = info.baseId;
      if (!byBase[key]) {
        byBase[key] = {
          baseId: info.baseId,
          baseLabel: info.baseLabel,
          defaultRawId: info.rawId,
          tiers: [],
          rawByTier: {}
        };
        groups.push(byBase[key]);
      }
      if (info.tier && byBase[key].tiers.indexOf(info.tier) === -1) {
        byBase[key].tiers.push(info.tier);
        byBase[key].rawByTier[info.tier] = info.rawId;
      }
    }
    return groups;
  }

  function findProvider(pid) {
    for (var i = 0; i < providersState.providers.length; i++) {
      if (providersState.providers[i].id === pid) return providersState.providers[i];
    }
    return null;
  }

  function resolveCurrentModelGroup(prov, selModelId) {
    var groups = groupProviderModels(prov);
    if (!groups.length) return null;
    if (!selModelId) return groups[0];
    var info = splitTierSuffix(selModelId, selModelId);
    for (var i = 0; i < groups.length; i++) {
      if (groups[i].defaultRawId === selModelId || groups[i].baseId === info.baseId) {
        return groups[i];
      }
    }
    return {
      baseId: selModelId,
      baseLabel: selModelId,
      defaultRawId: selModelId,
      tiers: [],
      rawByTier: {}
    };
  }

  function availableReasoningFor(prov, group) {
    if (!prov) return [""];
    if (group && group.tiers && group.tiers.length > 0) {
      var sorted = [""];
      for (var i = 0; i < TIER_ORDER.length; i++) {
        if (group.tiers.indexOf(TIER_ORDER[i]) !== -1) sorted.push(TIER_ORDER[i]);
      }
      return sorted;
    }
    if (ALL_EFFORT_PROVIDERS[prov.id]) {
      return UNIVERSAL_EFFORT_TIERS.slice();
    }
    return [""];
  }

  function fetchProviders(forceRefresh) {
    var url = forceRefresh ? "/__rp_bridge/llm/providers?refresh=1" : "/__rp_bridge/llm/providers";
    return fetch(url, { cache: "no-store" })
      .then(function (res) {
        return res.ok ? res.json() : null;
      })
      .then(function (data) {
        if (data && data.ok) {
          providersState.selected = Object.assign(
            { provider: "codex", model: "", reasoning: "" },
            data.selected || {}
          );
          providersState.providers = Array.isArray(data.providers) ? data.providers : [];
          if (providersState.selected.provider && providersState.selected.provider !== "comfy_cloud") {
            ensureGuestAuthScript();
          }
          var curProv = findProvider(providersState.selected.provider);
          var readyProvs = providersState.providers.filter(isProviderReady);
          if (!isProviderReady(curProv) && readyProvs.length > 0) {
            var firstReady = readyProvs[0];
            var pGroups = groupProviderModels(firstReady);
            var firstModel = pGroups.length ? pGroups[0].defaultRawId : "";
            renderInlineButton();
            selectAll(firstReady.id, firstModel, "");
            return;
          }
          renderInlineButton();
        }
      })
      .catch(function () {});
  }

  function ensureGuestAuthScript() {
    window.__rpGuestDisabled = false;
    if (window.__rpGuestAuthInstalled) return;
    var existing = document.querySelector('script[src="/__rp_bridge/guest_auth.js"]');
    if (existing) return;
    var sc = document.createElement("script");
    sc.src = "/__rp_bridge/guest_auth.js";
    (document.head || document.documentElement).appendChild(sc);
  }

  function selectAll(providerId, modelId, reasoningId, keepMenuOpen) {
    var prevProviderId = (providersState.selected && providersState.selected.provider) || "";
    var hadGuestInstalled = !!window.__rpGuestAuthInstalled;
    var hasRealCloudKey = false;
    try {
      var storedKey = window.localStorage.getItem("comfy_api_key");
      hasRealCloudKey = Boolean(
        storedKey &&
        storedKey !== "null" &&
        storedKey !== "undefined" &&
        storedKey !== "rp_guest_offline_key"
      );
    } catch (_e) {}

    if (providerId === "comfy_cloud") {
      window.__rpGuestDisabled = true;
      try {
        if (window.localStorage.getItem("comfy_api_key") === "rp_guest_offline_key") {
          window.localStorage.removeItem("comfy_api_key");
        }
      } catch (_e) {}
    } else {
      window.__rpGuestDisabled = false;
      if (!hasRealCloudKey) {
        try {
          var curKey = window.localStorage.getItem("comfy_api_key");
          if (!curKey || curKey === "null" || curKey === "undefined") {
            window.localStorage.setItem("comfy_api_key", "rp_guest_offline_key");
          }
        } catch (_e) {}
      }
      ensureGuestAuthScript();
    }
    var needsReload = Boolean(
      prevProviderId && ((prevProviderId === "comfy_cloud") !== (providerId === "comfy_cloud"))
    );
    var payload = {
      provider: providerId,
      model: modelId || "",
      reasoning: reasoningId || ""
    };
    return fetch("/__rp_bridge/llm/select", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload)
    })
      .then(function (res) {
        return res.ok ? res.json() : null;
      })
      .then(function (data) {
        if (data && data.ok && data.selected) {
          providersState.selected = data.selected;
          if (!keepMenuOpen) menuOpen = false;
          renderInlineButton();
          if (needsReload) {
            window.location.reload();
          }
        }
      })
      .catch(function () {});
  }

  function findInlineMountAnchor(box) {
    var chev = box.querySelector(CHEVRON_SELECTOR);
    var runModeBtn = chev ? chev.closest("button") : null;
    if (runModeBtn && runModeBtn.parentElement) {
      return { parent: runModeBtn.parentElement, refBtn: runModeBtn };
    }
    var sendBtn = box.querySelector('button[aria-label="Send"], button[aria-label="Stop"], button[data-testid="send-button"]');
    if (sendBtn && sendBtn.parentElement) {
      return { parent: sendBtn.parentElement, refBtn: sendBtn };
    }
    return null;
  }

  function addSectionHeader(pop, title) {
    var sec = document.createElement("div");
    sec.className = "rp-pop-sec";
    sec.textContent = title;
    pop.appendChild(sec);
  }

  function appendPopoverItem(pop, opt) {
    var item = document.createElement("div");
    item.className = "rp-pop-item" + (opt.active ? " active" : "") + (opt.unready ? " is-unready" : "");
    item.title = opt.title || opt.label;

    var left = document.createElement("div");
    left.className = "rp-pop-item-left";
    var lbl = document.createElement("span");
    lbl.className = "rp-pop-item-label";
    lbl.textContent = opt.label;
    left.appendChild(lbl);
    item.appendChild(left);

    if (opt.sub) {
      var sub = document.createElement("span");
      sub.className = "rp-pop-sub";
      sub.textContent = opt.sub;
      item.appendChild(sub);
    }
    if (opt.active) {
      item.appendChild(makeCheckSvg());
    }

    if (!opt.disabled) {
      item.addEventListener("click", function () {
        opt.onSelect();
      });
    }
    pop.appendChild(item);
  }

  function mountUnifiedPortal(anchorBtn) {
    removePortal();
    var pop = document.createElement("div");
    pop.id = POP_ID;
    pop.addEventListener("click", function (ev) {
      ev.stopPropagation();
    });

    var sel = providersState.selected || { provider: "codex", model: "", reasoning: "" };
    var selProvId = sel.provider || "codex";
    var curProv = findProvider(selProvId);
    var curGroup = resolveCurrentModelGroup(curProv, sel.model || "");
    var selReasoning = sel.reasoning || "";
    if (!selReasoning && sel.model) {
      var parsedSel = splitTierSuffix(sel.model, sel.model);
      if (parsedSel.tier) selReasoning = parsedSel.tier;
    }
    var reasoningTiers = availableReasoningFor(curProv, curGroup);
    if (reasoningTiers.indexOf(selReasoning) === -1) selReasoning = "";

    // Section 1: Backend (ready providers first in white, unconfigured below in gray; no green dot)
    addSectionHeader(pop, "Backend");
    var readyProvs = providersState.providers.filter(isProviderReady);
    var unreadyProvs = providersState.providers.filter(function (p) {
      return !isProviderReady(p);
    });
    if (!readyProvs.length && !unreadyProvs.length) {
      appendPopoverItem(pop, {
        label: "No desktop backends",
        unready: true,
        disabled: true
      });
    } else {
      readyProvs.forEach(function (p) {
        var pGroups = groupProviderModels(p);
        var firstModel = pGroups.length ? pGroups[0].defaultRawId : "";
        var sub = undefined;
        if (p.id === "comfy_cloud") {
          var apiKey = "";
          try {
            apiKey = window.localStorage.getItem("comfy_api_key") || "";
          } catch (_e) {}
          sub = (!apiKey || apiKey === "rp_guest_offline_key") ? "Sign in" : "Native";
        }
        appendPopoverItem(pop, {
          label: p.label || p.id,
          sub: sub,
          unready: false,
          active: p.id === selProvId,
          onSelect: function () {
            var keepOpen = p.id !== "comfy_cloud" && pGroups.length > 0;
            var firstGroup = pGroups.length ? pGroups[0] : null;
            var targetTiers = availableReasoningFor(p, firstGroup);
            var nextReasoning = targetTiers.indexOf(selReasoning) !== -1 ? selReasoning : "";
            var targetModel = firstModel;
            if (nextReasoning && firstGroup && firstGroup.rawByTier && firstGroup.rawByTier[nextReasoning]) {
              targetModel = firstGroup.rawByTier[nextReasoning];
            }
            selectAll(p.id, targetModel, nextReasoning, keepOpen);
          }
        });
      });
      unreadyProvs.forEach(function (p) {
        appendPopoverItem(pop, {
          label: p.label || p.id,
          title: p.reason || "Not configured",
          unready: true,
          disabled: true,
          active: false
        });
      });
    }

    // Section 2: Model (for non-Comfy-Cloud backends)
    if (selProvId !== "comfy_cloud") {
      var modelGroups = groupProviderModels(curProv);
      if (modelGroups.length > 0) {
        var div1 = document.createElement("div");
        div1.className = "rp-pop-div";
        pop.appendChild(div1);
        addSectionHeader(pop, "Model");
        modelGroups.forEach(function (g) {
          var isAct = curGroup && g.baseId === curGroup.baseId;
          appendPopoverItem(pop, {
            label: g.baseLabel,
            title: g.baseId,
            active: !!isAct,
            onSelect: function () {
              var targetRaw = g.defaultRawId;
              var nextReasoning = selReasoning;
              var targetTiers = availableReasoningFor(curProv, g);
              if (g.tiers.length > 0 && nextReasoning && g.rawByTier[nextReasoning]) {
                targetRaw = g.rawByTier[nextReasoning];
              }
              if (targetTiers.indexOf(nextReasoning) === -1) {
                nextReasoning = "";
              }
              selectAll(selProvId, targetRaw, nextReasoning, false);
            }
          });
        });
      }

      // Section 3: Reasoning (pill row inside the popover)
      if (reasoningTiers.length > 1) {
        var div2 = document.createElement("div");
        div2.className = "rp-pop-div";
        pop.appendChild(div2);
        addSectionHeader(pop, "Reasoning");
        var tiersRow = document.createElement("div");
        tiersRow.className = "rp-pop-tiers";
        reasoningTiers.forEach(function (tier) {
          var tBtn = document.createElement("button");
          tBtn.type = "button";
          tBtn.className = "rp-pop-tier" + (tier === selReasoning ? " active" : "");
          tBtn.textContent = TIER_LABELS[tier] || tier;
          tBtn.addEventListener("click", function () {
            var nextModel = (curGroup && curGroup.defaultRawId) || sel.model || "";
            if (tier && curGroup && curGroup.rawByTier && curGroup.rawByTier[tier]) {
              nextModel = curGroup.rawByTier[tier];
            }
            selectAll(selProvId, nextModel, tier, false);
          });
          tiersRow.appendChild(tBtn);
        });
        pop.appendChild(tiersRow);
      }
    }

    var divFoot = document.createElement("div");
    divFoot.className = "rp-pop-div";
    pop.appendChild(divFoot);

    var refBtn = document.createElement("button");
    refBtn.type = "button";
    refBtn.className = "rp-pop-action";
    refBtn.textContent = "↻ Refresh desktop backends";
    refBtn.addEventListener("click", function () {
      fetchProviders(true);
    });
    pop.appendChild(refBtn);

    var rect = anchorBtn.getBoundingClientRect();
    var maxH = Math.max(200, Math.min(560, rect.top - 12));
    pop.style.maxHeight = maxH + "px";
    pop.style.visibility = "hidden";
    document.body.appendChild(pop);

    var popRect = pop.getBoundingClientRect();
    var leftPos = Math.max(8, Math.min(rect.right - popRect.width, window.innerWidth - popRect.width - 8));
    if (leftPos < 8) leftPos = 8;
    var bottomPos = Math.max(8, window.innerHeight - rect.top + 8);
    pop.style.left = Math.round(leftPos) + "px";
    pop.style.bottom = Math.round(bottomPos) + "px";
    pop.style.visibility = "visible";
  }

  function syncNativeModelVisibility(runModeBtn) {
    if (!runModeBtn) {
      var box = document.querySelector('[data-testid="composer-input-box"]');
      var anchor = box ? findInlineMountAnchor(box) : null;
      runModeBtn = anchor ? anchor.refBtn : null;
    }
    if (runModeBtn && runModeBtn.children && runModeBtn.children.length >= 3) {
      var chevIdx = -1;
      var kids = Array.prototype.slice.call(runModeBtn.children);
      for (var i = 0; i < kids.length; i++) {
        if (kids[i].matches && (kids[i].matches(CHEVRON_SELECTOR) || kids[i].querySelector(CHEVRON_SELECTOR))) {
          chevIdx = i;
          break;
        }
      }
      // Newer ComfyUI renders: [<modelSpan>, <span>|</span>, <askSpan>, <chevron>]
      var sepIdx = -1;
      for (var j = 0; j < kids.length; j++) {
        var txt = (kids[j].textContent || "").trim();
        if (txt === "|") {
          sepIdx = j;
          break;
        }
      }
      if (sepIdx > 0 && (chevIdx === -1 || sepIdx < chevIdx)) {
        for (var k = 0; k <= sepIdx; k++) {
          kids[k].setAttribute("data-rp-native-model", "1");
        }
      }
    }

    var popovers = document.querySelectorAll('[data-radix-popper-content-wrapper], [data-reka-popper-content-wrapper], [role="menu"], [role="dialog"]');
    for (var p = 0; p < popovers.length; p++) {
      var pop = popovers[p];
      if (!pop || pop.id === POP_ID || (pop.closest && pop.closest("#" + POP_ID))) continue;
      if (pop.querySelector && pop.querySelector('[data-testid="composer-input-box"]')) continue;
      var container = pop;
      if (pop.matches && pop.matches('[role="menu"]')) {
        container = pop;
      } else {
        var menuEl = pop.querySelector ? pop.querySelector('[role="menu"]') : null;
        if (menuEl) {
          container = menuEl;
        } else {
          var wrapperKids = pop.children ? Array.prototype.slice.call(pop.children) : [];
          if (wrapperKids.length === 1 && wrapperKids[0].children && wrapperKids[0].children.length >= 2) {
            container = wrapperKids[0];
          }
        }
      }
      var text = container.textContent || "";
      var hasRunPerms =
        text.indexOf("Run permissions") !== -1 ||
        text.indexOf("Ask before running") !== -1 ||
        text.indexOf("Ask first") !== -1 ||
        text.indexOf("Auto-run") !== -1;
      if (!hasRunPerms) continue;
      var hasModelSection =
        (container.querySelector && !!container.querySelector('[role="separator"]')) ||
        text.indexOf("Model") !== -1 ||
        text.indexOf("Recommended") !== -1;
      if (!hasModelSection) continue;

      var secChildren = Array.prototype.slice.call(container.children || []);
      for (var s = 0; s < secChildren.length; s++) {
        var childText = (secChildren[s].textContent || "").trim();
        if (
          childText.indexOf("Run permissions") !== -1 ||
          childText.indexOf("Ask before running") !== -1 ||
          childText.indexOf("Ask first") !== -1 ||
          childText.indexOf("Auto-run") !== -1
        ) {
          break;
        }
        secChildren[s].setAttribute("data-rp-native-model", "1");
      }
    }
  }

  function renderInlineButton() {
    var legacyBar = document.getElementById(LEGACY_BAR_ID);
    if (legacyBar) legacyBar.remove();

    var box = document.querySelector('[data-testid="composer-input-box"]');
    if (!box) {
      removePortal();
      return;
    }
    var anchor = findInlineMountAnchor(box);
    if (!anchor || !anchor.parent || !anchor.refBtn) {
      removePortal();
      return;
    }
    ensureStyles();

    var btn = document.getElementById(BTN_ID);
    if (!btn) {
      btn = document.createElement("button");
      btn.id = BTN_ID;
      btn.type = "button";
      btn.setAttribute("data-rp-ctl", "provider");
      btn.addEventListener("click", function (ev) {
        ev.preventDefault();
        ev.stopPropagation();
        menuOpen = !menuOpen;
        if (menuOpen && !providersState.providers.length) {
          fetchProviders(false);
        }
        renderInlineButton();
      });
    }
    if (btn.parentElement !== anchor.parent || btn.nextElementSibling !== anchor.refBtn) {
      anchor.parent.insertBefore(btn, anchor.refBtn);
    }
    btn.className = menuOpen ? "open" : "";

    var sel = providersState.selected || { provider: "codex", model: "", reasoning: "" };
    var selProvId = sel.provider || "codex";
    document.documentElement.classList.toggle("rp-local-backend-active", selProvId !== "comfy_cloud");
    syncNativeModelVisibility(anchor.refBtn);
    var curProv = findProvider(selProvId);
    var provLabel = SHORT_PROV_LABELS[selProvId] || (curProv ? curProv.label : selProvId);
    var curGroup = resolveCurrentModelGroup(curProv, sel.model || "");
    var modelDisplay = curGroup ? curGroup.baseLabel : (sel.model || "");
    var selReasoning = sel.reasoning || "";
    if (!selReasoning && sel.model) {
      var parsedSel = splitTierSuffix(sel.model, sel.model);
      if (parsedSel.tier) selReasoning = parsedSel.tier;
    }

    btn.innerHTML = "";
    var textWrap = document.createElement("span");
    textWrap.className = "rp-ctl-text";

    var provSpan = document.createElement("span");
    provSpan.textContent = provLabel;
    textWrap.appendChild(provSpan);

    var fullTitle = "Backend: " + (curProv ? curProv.label : selProvId);
    if (selProvId !== "comfy_cloud" && modelDisplay) {
      var sepSpan = document.createElement("span");
      sepSpan.className = "rp-ctl-sep-txt";
      sepSpan.textContent = "|";
      textWrap.appendChild(sepSpan);

      var modelSpan = document.createElement("span");
      modelSpan.className = "rp-ctl-sub-txt";
      modelSpan.textContent = modelDisplay;
      textWrap.appendChild(modelSpan);

      fullTitle += " · " + modelDisplay;
      if (selReasoning && TIER_LABELS[selReasoning]) {
        fullTitle += " (" + TIER_LABELS[selReasoning] + ")";
      }
    }
    btn.title = fullTitle;
    btn.appendChild(textWrap);
    if (selProvId !== "comfy_cloud" && selReasoning && TIER_LABELS[selReasoning]) {
      var tierBadge = document.createElement("span");
      tierBadge.className = "rp-ctl-tier";
      tierBadge.textContent = TIER_LABELS[selReasoning];
      btn.appendChild(tierBadge);
    }
    btn.appendChild(makeChevronSvg());

    if (menuOpen && btn.isConnected) {
      mountUnifiedPortal(btn);
    } else {
      removePortal();
    }
  }

  document.addEventListener("click", function () {
    if (menuOpen) {
      menuOpen = false;
      renderInlineButton();
    }
  });

  document.addEventListener("keydown", function (ev) {
    if (ev.key === "Escape" && menuOpen) {
      menuOpen = false;
      renderInlineButton();
    }
  });

  window.addEventListener("resize", function () {
    if (menuOpen) {
      menuOpen = false;
      renderInlineButton();
    }
  });

  function isOwnUiNode(node) {
    if (!node || node.nodeType !== 1) return false;
    var el = node;
    if (
      el.id === BTN_ID ||
      el.id === POP_ID ||
      el.id === STYLE_ID ||
      el.id === LEGACY_BAR_ID ||
      el.id === "rp-switch-local-recovery"
    ) {
      return true;
    }
    return !!(el.closest && (el.closest("#" + BTN_ID) || el.closest("#" + POP_ID)));
  }

  function attachConsentErrorRecovery() {
    if (document.getElementById("rp-switch-local-recovery")) return;
    var candidates = document.querySelectorAll('[role="alert"], [role="status"], [data-sonner-toast], .p-toast-message');
    for (var i = 0; i < candidates.length; i++) {
      var el = candidates[i];
      var txt = (el && el.textContent) || "";
      if (txt.indexOf("Could not load your Agent preference") === -1) continue;
      ensureStyles();
      var btn = document.createElement("button");
      btn.id = "rp-switch-local-recovery";
      btn.type = "button";
      btn.textContent = "Use desktop backend";
      btn.addEventListener("click", function () {
        btn.disabled = true;
        btn.textContent = "Switching...";
        fetch("/__rp_bridge/llm/providers?refresh=1", { cache: "no-store" })
          .then(function (res) {
            return res.ok ? res.json() : null;
          })
          .then(function (data) {
            var list = (data && Array.isArray(data.providers)) ? data.providers : providersState.providers;
            var localProv = null;
            for (var p = 0; p < list.length; p++) {
              if (list[p].id !== "comfy_cloud" && isProviderReady(list[p])) {
                localProv = list[p];
                break;
              }
            }
            if (!localProv) {
              btn.disabled = false;
              btn.textContent = "No desktop backend ready";
              return;
            }
            var groups = groupProviderModels(localProv);
            var firstModel = groups.length ? groups[0].defaultRawId : "";
            return selectAll(localProv.id, firstModel, "", false);
          })
          .catch(function () {
            btn.disabled = false;
            btn.textContent = "Use desktop backend";
          });
      });
      el.appendChild(btn);
      break;
    }
  }

  function isButtonDetachedOrMissing() {
    var box = document.querySelector('[data-testid="composer-input-box"]');
    if (!box) return false;
    var anchor = findInlineMountAnchor(box);
    if (!anchor || !anchor.parent || !anchor.refBtn) return false;
    var btn = document.getElementById(BTN_ID);
    return !btn || !btn.isConnected || btn.parentElement !== anchor.parent || btn.nextElementSibling !== anchor.refBtn;
  }

  function scheduleMount() {
    if (mountTimer) return;
    mountTimer = setTimeout(function () {
      mountTimer = null;
      if (isButtonDetachedOrMissing()) {
        renderInlineButton();
      }
    }, 100);
  }

  function boot() {
    fetchProviders(false);
    renderInlineButton();
    if (typeof MutationObserver !== "undefined" && document.body) {
      var obs = new MutationObserver(function (mutations) {
        var relevant = false;
        for (var i = 0; i < mutations.length; i++) {
          var m = mutations[i];
          if (isOwnUiNode(m.target)) continue;
          var nodes = [];
          if (m.addedNodes) {
            for (var a = 0; a < m.addedNodes.length; a++) nodes.push(m.addedNodes[a]);
          }
          if (m.removedNodes) {
            for (var r = 0; r < m.removedNodes.length; r++) nodes.push(m.removedNodes[r]);
          }
          if (!nodes.length) {
            relevant = true;
            break;
          }
          for (var n = 0; n < nodes.length; n++) {
            if ((nodes[n] && nodes[n].id === BTN_ID) || !isOwnUiNode(nodes[n])) {
              relevant = true;
              break;
            }
          }
          if (relevant) break;
        }
        if (relevant) {
          syncNativeModelVisibility(null);
          attachConsentErrorRecovery();
          if (isButtonDetachedOrMissing()) {
            scheduleMount();
          }
        }
      });
      obs.observe(document.body, { childList: true, subtree: true });
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot);
  } else {
    boot();
  }
})();
