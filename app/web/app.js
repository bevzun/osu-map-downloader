(() => {
  "use strict";

  window.__errors = window.__errors || [];
  window.addEventListener("error", (e) => {
    window.__errors.push(String(e.message || e.error || "Unknown error"));
  });
  window.addEventListener("unhandledrejection", (e) => {
    window.__errors.push(String(e.reason || "Unhandled promise rejection"));
  });

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));
  const api = () => window.pywebview && window.pywebview.api;

  const MOD_ORDER = ["HD", "HR", "DT", "EZ", "HT", "FL"];
  const MOD_BUTTONS = ["NM", "HD", "HR", "DT", "EZ", "HT", "FL"];
  const MODE_NAMES = ["osu", "taiko", "catch", "mania"];
  const PAGE_SIZE = 30;
  const STATUS_GROUPS = {
    ranked: "ranked",
    approved: "ranked",
    loved: "loved",
    qualified: "qualified",
    pending: "pending",
    wip: "pending",
    graveyard: "graveyard",
  };

  const STAR_STOPS = [
    [0.0, [79, 192, 255]],   // #4fc0ff
    [1.5, [79, 255, 213]],   // #4fffd5
    [2.5, [124, 255, 79]],   // #7cff4f
    [3.5, [246, 240, 92]],   // #f6f05c
    [4.8, [255, 128, 104]],  // #ff8068
    [6.0, [255, 78, 111]],   // #ff4e6f
    [7.2, [198, 69, 184]],   // #c645b8
    [8.5, [101, 99, 222]],   // #6563de
    [10.0, [24, 21, 142]],   // #18158e
  ];

  const state = {
    lang: "uk",
    version: "",
    author: "",
    repoUrl: "",
    changelogUrl: "",
    changelogUrls: {},
    copyright: "",
    hasKey: false,
    clientId: "",
    songsDir: "",
    songsOk: false,
    lastPlayer: "",
    source: { kind: "default", name: "" },
    totalSets: 0,
    lastVersion: -1,
    shownCount: 0,
    lastQuery: null,
    lastStatus: null,
    wasLoadBusy: false,
    wasDlRunning: false,
    dlRunning: false,
    dlPaused: false,
    dlLogCollapsed: false,
    listView: "todo",
    onlyInPack: false,
    srReqId: 0,
    lastSrVersion: 0,
    lastLocalVersion: -1,
    pendingSrBids: new Set(),
    srRequeryTimer: null,
    srFetchTimer: null,
    pollTimer: null,
    queryTimer: null,
    saveFiltersTimer: null,
    querySeq: 0,
    queryInFlight: false,
    queuedQueryReset: null,
    lastFilterInputAt: 0,
    lastBgRefreshAt: 0,
    logSig: "",
    loadErrSticky: "",
    mods: [],
    expanded: new Map(),
    playerStyle: null,
    autoCollection: false,
    useOsuDirect: false,
    colInfo: null,
    lastAutoCol: null,
    checkUpdates: true,
    updateStatus: null,
  };

  // ---------------------------------------------------------------- helpers
  function t(key, vars) {
    const dict = (window.I18N && window.I18N[state.lang]) || (window.I18N && window.I18N.uk) || {};
    const fallback = (window.I18N && window.I18N.uk) || {};
    let str = dict[key] !== undefined ? dict[key] : (fallback[key] !== undefined ? fallback[key] : key);
    if (Array.isArray(str)) return str;
    str = String(str);
    if (vars) {
      for (const [k, v] of Object.entries(vars)) {
        str = str.replaceAll(`{${k}}`, String(v));
      }
    }
    return str;
  }

  function pluralSets(n) {
    const forms = t("sets_word");
    if (!Array.isArray(forms)) return String(forms);
    if (state.lang === "uk" || state.lang === "ru") {
      const m10 = n % 10;
      const m100 = n % 100;
      if (m10 === 1 && m100 !== 11) return forms[0];
      if (m10 >= 2 && m10 <= 4 && (m100 < 12 || m100 > 14)) return forms[1];
      return forms[2];
    }
    return n === 1 ? forms[0] : (forms[1] || forms[0]);
  }

  function escapeHtml(s) {
    return String(s ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function fmtTime(sec) {
    const s = Math.max(0, Math.round(Number(sec) || 0));
    const m = Math.floor(s / 60);
    const rem = s % 60;
    return `${m}:${String(rem).padStart(2, "0")}`;
  }

  function fmtDuration(sec) {
    const s = Math.max(0, Math.round(Number(sec) || 0));
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    const r = s % 60;
    if (h > 0) return `${h}h ${m}m`;
    if (m > 0) return `${m}m ${r}s`;
    return `${r}s`;
  }

  function formatBytes(bytes) {
    const n = Number(bytes) || 0;
    if (n <= 0) return "0 MB";
    if (n >= 1024 * 1024 * 1024) return `${(n / (1024 * 1024 * 1024)).toFixed(2)} GB`;
    if (n >= 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(1)} MB`;
    return `${Math.max(1, Math.round(n / 1024))} KB`;
  }

  function formatSpeed(bps) {
    const n = Number(bps) || 0;
    if (n <= 0) return "";
    if (n >= 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(1)} MB/s`;
    return `${Math.round(n / 1024)} KB/s`;
  }

  function starColor(sr) {
    const v = Math.max(0, Math.min(10, Number(sr) || 0));
    let c = STAR_STOPS[STAR_STOPS.length - 1][1];
    for (let i = 0; i < STAR_STOPS.length - 1; i++) {
      const [s0, rgb0] = STAR_STOPS[i];
      const [s1, rgb1] = STAR_STOPS[i + 1];
      if (v <= s1) {
        const p = s1 === s0 ? 0 : Math.max(0, Math.min(1, (v - s0) / (s1 - s0)));
        c = [
          Math.round(rgb0[0] + (rgb1[0] - rgb0[0]) * p),
          Math.round(rgb0[1] + (rgb1[1] - rgb0[1]) * p),
          Math.round(rgb0[2] + (rgb1[2] - rgb0[2]) * p),
        ];
        break;
      }
    }
    const bg = `rgb(${c[0]}, ${c[1]}, ${c[2]})`;
    const lum = 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2];
    const fg = lum > 142 ? "#16121e" : "#ffffff";
    return { bg, fg };
  }

  function statusGroup(st) {
    return STATUS_GROUPS[String(st || "").toLowerCase()] || "graveyard";
  }

  function statusLabel(st) {
    const g = statusGroup(st);
    return t(`st_${g}`);
  }

  function errorText(code, detail) {
    if (!code) return "";
    if (code === "format") return t("key_err_format");
    const k = `err_${code}`;
    const dict = (window.I18N && window.I18N[state.lang]) || {};
    if (dict[k] !== undefined) return t(k);
    return t("err_unknown", { d: detail || code });
  }

  function showDlNotice(msg, isOk = false) {
    let el = $("#sumErr");
    if (!el) {
      el = document.createElement("div");
      el.id = "sumErr";
      el.className = "sum-err";
      $(".sum-side").appendChild(el);
    }
    el.textContent = msg || "";
    el.classList.toggle("sum-notice-ok", Boolean(isOk));
    el.classList.toggle("hidden", !msg);
  }

  // ---------------------------------------------------------------- i18n
  function renderBrand() {
    const ver = state.version ? `v${state.version}` : "";
    const by = state.author ? t("by_author", { author: state.author }) : "";
    $("#appVersion").textContent = [ver, by].filter(Boolean).join(" · ");
    const meta = $("#aboutMeta");
    if (meta) {
      const authorPart = state.author ? (" — " + t("about_author") + ": " + state.author) : "";
      meta.textContent = ("osu! Map Downloader " + ver + authorPart).trim();
    }
    const cp = $("#aboutCopy");
    if (cp) cp.textContent = state.copyright || "";
    const repoBtn = $("#btnOpenRepo");
    if (repoBtn) repoBtn.classList.toggle("hidden", !state.repoUrl);
    const chBtn = $("#btnOpenChangelog");
    if (chBtn) chBtn.classList.toggle("hidden", !currentChangelogUrl());
  }

  function currentChangelogUrl() {
    return (state.changelogUrls && state.changelogUrls[state.lang]) || state.changelogUrl || state.repoUrl || "";
  }

  function applyI18n() {
    document.documentElement.lang = state.lang;
    $$("[data-t]").forEach((el) => {
      el.textContent = t(el.dataset.t);
    });
    $$("[data-tp]").forEach((el) => {
      el.placeholder = t(el.dataset.tp);
    });
    $$("[data-tt]").forEach((el) => {
      el.title = t(el.dataset.tt);
    });
    $$("#langSeg button").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.lang === state.lang);
    });

    updateDualLabels();
    updateStyleFilterUI();
    updatePatternFilterUI();
    renderBrand();
    renderGlobalMods();
    renderFolderInfo();
    renderKeySection();
    renderSourceUI();
    updateDownloadButton();
    const toggleLogBtn = $("#btnDlToggleLog");
    if (toggleLogBtn) {
      toggleLogBtn.textContent = state.dlLogCollapsed ? t("dl_show_log") : t("dl_hide_log");
    }
    if (state.lastQuery) {
      renderSummary(state.lastQuery);
      renderListHeadAndMore(state.lastQuery);
      rerenderListItems();
    }
    if (state.lastStatus) {
      renderStatus(state.lastStatus);
    } else if (state.updateStatus) {
      renderUpdateBanner(state.updateStatus);
    }
  }

  // ---------------------------------------------------------------- dual sliders
  function setupDual(containerId, formatFn, onCommit, onRelease) {
    const box = $(containerId);
    const inputs = $$("input[type='range']", box);
    const lo = inputs[0];
    const hi = inputs[1];
    const fill = $(".fill", box);
    const min = parseFloat(lo.min);
    const max = parseFloat(lo.max);
    const step = parseFloat(lo.step) || 1;

    function updateVisual() {
      const a = parseFloat(lo.value);
      const b = parseFloat(hi.value);
      const pctA = ((a - min) / (max - min)) * 100;
      const pctB = ((b - min) / (max - min)) * 100;
      fill.style.left = `${pctA}%`;
      fill.style.width = `${Math.max(0, pctB - pctA)}%`;
      if (a >= max - step) {
        lo.style.zIndex = "3";
        hi.style.zIndex = "2";
      } else {
        lo.style.zIndex = "2";
        hi.style.zIndex = "3";
      }
      formatFn(a, b);
    }

    lo.addEventListener("input", () => {
      if (parseFloat(lo.value) > parseFloat(hi.value)) {
        lo.value = hi.value;
      }
      updateVisual();
      state.lastFilterInputAt = Date.now();
      onCommit();
    });

    hi.addEventListener("input", () => {
      if (parseFloat(hi.value) < parseFloat(lo.value)) {
        hi.value = lo.value;
      }
      updateVisual();
      state.lastFilterInputAt = Date.now();
      onCommit();
    });

    if (typeof onRelease === "function") {
      lo.addEventListener("change", () => {
        state.lastFilterInputAt = Date.now();
        onRelease();
      });
      hi.addEventListener("change", () => {
        state.lastFilterInputAt = Date.now();
        onRelease();
      });
    }

    return {
      set(a, b) {
        lo.value = String(Math.max(min, Math.min(max, a)));
        hi.value = String(Math.max(min, Math.min(max, b)));
        updateVisual();
      },
      get() {
        return [parseFloat(lo.value), parseFloat(hi.value)];
      },
      refresh: updateVisual,
    };
  }

  let srSlider;
  let lenSlider;

  function updateDualLabels() {
    if (srSlider) srSlider.refresh();
    if (lenSlider) lenSlider.refresh();
  }

  function normalizeStyleObj(raw) {
    if (!raw) return null;
    let a, s, tc;
    if (Array.isArray(raw) && raw.length === 3) {
      a = Math.round(Number(raw[0]) || 0);
      s = Math.round(Number(raw[1]) || 0);
      tc = Math.round(Number(raw[2]) || 0);
    } else if (typeof raw === "object" && raw.aim != null && raw.stream != null && raw.tech != null) {
      a = Math.round(Number(raw.aim) || 0);
      s = Math.round(Number(raw.stream) || 0);
      tc = Math.round(Number(raw.tech) || 0);
    } else {
      return null;
    }
    let dom = raw.dom;
    if (!dom) {
      const ranked = [["aim", a], ["stream", s], ["tech", tc]].sort((x, y) => y[1] - x[1]);
      dom = ranked[0][1] >= 45 && (ranked[0][1] - ranked[1][1]) >= 8 ? ranked[0][0] : "hybrid";
    }
    return { aim: a, stream: s, tech: tc, dom };
  }

  function createStyleBar(styleRaw, compact = false, opts = {}) {
    const st = normalizeStyleObj(styleRaw);
    if (!st) return null;
    const strip = document.createElement("div");
    strip.className = "style-strip" + (compact ? " compact" : "");
    strip.title = t("style_tooltip", { a: st.aim, s: st.stream, t: st.tech });

    const bar = document.createElement("div");
    bar.className = "style-bar";

    const segA = document.createElement("span");
    segA.className = "seg-aim";
    segA.style.width = `${st.aim}%`;

    const segS = document.createElement("span");
    segS.className = "seg-stream";
    segS.style.width = `${st.stream}%`;

    const segT = document.createElement("span");
    segT.className = "seg-tech";
    segT.style.width = `${st.tech}%`;

    bar.append(segA, segS, segT);

    const pcts = document.createElement("div");
    pcts.className = "style-pcts" + (st.dom === "hybrid" ? " is-hybrid" : "");

    const mkPart = (cls, label, val, isDom) => {
      const sp = document.createElement("span");
      sp.className = cls + (isDom ? " dom" : "");
      sp.textContent = `${label} ${val}%`;
      return sp;
    };

    const sep1 = document.createElement("span");
    sep1.className = "sp-sep";
    sep1.textContent = "·";
    const sep2 = document.createElement("span");
    sep2.className = "sp-sep";
    sep2.textContent = "·";

    pcts.append(
      mkPart("sp-aim", "Aim", st.aim, st.dom === "aim"),
      sep1,
      mkPart("sp-str", "Str", st.stream, st.dom === "stream"),
      sep2,
      mkPart("sp-tech", "Tech", st.tech, st.dom === "tech")
    );

    if (st.dom === "hybrid" && !opts.hideHybridBadge) {
      const hyb = document.createElement("span");
      hyb.className = "sp-hyb";
      hyb.textContent = "Hybrid";
      pcts.appendChild(hyb);
    }

    strip.append(bar, pcts);
    return strip;
  }

  function updateStyleFilterUI() {
    const active = $$("#styleChips .chip.on").map((b) => b.dataset.style);
    const needMin = active.some((k) => k === "aim" || k === "stream" || k === "tech");
    const minVal = parseInt($("#styleMin").value || "45", 10) || 45;
    $("#styleMinBox").classList.toggle("hidden", !needMin);
    $("#styleMinVal").textContent = `${minVal}%+`;
    if (!active.length) {
      $("#styleVal").textContent = t("any");
    } else {
      const names = active.map((k) => t(`style_${k}`));
      $("#styleVal").textContent = needMin ? `${names.join(" / ")} · ${minVal}%+` : names.join(" / ");
    }
  }

  function updatePatternFilterUI() {
    const active = $$("#patternChips .chip.on").map((b) => b.dataset.pattern);
    const valEl = $("#patternVal");
    if (!valEl) return;
    if (!active.length) {
      valEl.textContent = t("any");
    } else {
      valEl.textContent = active.map((k) => t("pat_" + k)).join(" / ");
    }
  }

  function hasBaeFilter() {
    if ($$("#patternChips .chip.on").length > 0) return true;
    return optNum("#bpmMin") !== null || optNum("#bpmMax") !== null || optNum("#arMin") !== null || optNum("#arMax") !== null;
  }

  function optNum(id) {
    const raw = ($(id)?.value || "").trim();
    if (!raw) return null;
    const v = Number(raw);
    return Number.isFinite(v) ? v : null;
  }

  function fmtSrVal(v) {
    const n = Number(v);
    if (!Number.isFinite(n)) return "0.0";
    const r1 = Math.round(n * 10) / 10;
    if (Math.abs(n - r1) < 0.001) return r1.toFixed(1);
    return (Math.round(n * 100) / 100).toString();
  }

  function getSrRange() {
    const rawLo = optNum("#srMin");
    const rawHi = optNum("#srMax");
    let lo = rawLo !== null ? Math.max(0, rawLo) : 0;
    let hi = rawHi !== null ? Math.max(0, rawHi) : null;
    if (hi !== null && lo > hi) {
      const tmp = lo;
      lo = hi;
      hi = tmp;
    }
    return [lo, hi];
  }

  function updateSrLabel() {
    const el = $("#srVal");
    if (!el) return;
    const [a, b] = getSrRange();
    if (a <= 0 && b === null) el.textContent = t("any");
    else if (a <= 0) el.textContent = `≤ ${fmtSrVal(b)}★`;
    else if (b === null) el.textContent = `${fmtSrVal(a)}★+`;
    else el.textContent = `${fmtSrVal(a)} – ${fmtSrVal(b)}★`;
  }

  function syncSrSliderFromInputs() {
    if (!srSlider) return;
    const [lo, hi] = getSrRange();
    const sLo = Math.min(10, Math.max(0, lo));
    const sHi = hi === null ? 10 : Math.min(10, Math.max(sLo, hi));
    srSlider.set(sLo, sHi);
  }

  function syncSrInputsFromSlider(a, b) {
    const minEl = $("#srMin");
    const maxEl = $("#srMax");
    if (minEl) minEl.value = a <= 0 ? "" : a.toFixed(1);
    if (maxEl) maxEl.value = b >= 10 ? "" : b.toFixed(1);
    updateSrLabel();
  }

  function parseLenInput(id) {
    const raw = ($(id)?.value || "").trim();
    if (!raw) return null;
    if (raw.includes(":")) {
      const parts = raw.split(":").map((s) => s.trim());
      if (parts.length === 2) {
        const m = Number(parts[0]);
        const s = Number(parts[1].replace(",", "."));
        if (parts[0] !== "" && parts[1] !== "" && Number.isFinite(m) && Number.isFinite(s) && m >= 0 && s >= 0) {
          return Math.round(m * 60 + s);
        }
        return null;
      }
      if (parts.length === 3) {
        const h = Number(parts[0]);
        const m = Number(parts[1]);
        const s = Number(parts[2].replace(",", "."));
        if (parts[0] !== "" && parts[1] !== "" && parts[2] !== "" && Number.isFinite(h) && Number.isFinite(m) && Number.isFinite(s) && h >= 0 && m >= 0 && s >= 0) {
          return Math.round(h * 3600 + m * 60 + s);
        }
        return null;
      }
      return null;
    }
    const v = Number(raw.replace(",", "."));
    return Number.isFinite(v) && v >= 0 ? Math.round(v * 60) : null;
  }

  function fmtLenInput(sec) {
    const s = Math.max(0, Math.round(Number(sec) || 0));
    if (s <= 0) return "";
    if (s % 60 === 0) return String(s / 60);
    return fmtTime(s);
  }

  function getLenRange() {
    const rawLo = parseLenInput("#lenMin");
    const rawHi = parseLenInput("#lenMax");
    let lo = rawLo !== null ? Math.max(0, rawLo) : 0;
    let hi = rawHi !== null ? Math.max(0, rawHi) : null;
    if (hi !== null && lo > hi) {
      const tmp = lo;
      lo = hi;
      hi = tmp;
    }
    return [lo, hi];
  }

  function updateLenLabel() {
    const el = $("#lenVal");
    if (!el) return;
    const [a, b] = getLenRange();
    if (a <= 0 && b === null) el.textContent = t("no_limit");
    else if (a <= 0) el.textContent = `≤ ${fmtTime(b)}`;
    else if (b === null) el.textContent = `${fmtTime(a)}+`;
    else el.textContent = `${fmtTime(a)} – ${fmtTime(b)}`;
  }

  function syncLenSliderFromInputs() {
    if (!lenSlider) return;
    const [lo, hi] = getLenRange();
    const sLo = Math.min(600, Math.max(0, lo));
    const sHi = hi === null ? 600 : Math.min(600, Math.max(sLo, hi));
    lenSlider.set(sLo, sHi);
  }

  function syncLenInputsFromSlider(a, b) {
    const minEl = $("#lenMin");
    const maxEl = $("#lenMax");
    if (minEl) minEl.value = a <= 0 ? "" : fmtLenInput(a);
    if (maxEl) maxEl.value = b >= 600 ? "" : fmtLenInput(b);
    updateLenLabel();
  }

  // ---------------------------------------------------------------- filters
  function getFilters() {
    const modes = $$("#modeChips .chip.on").map((b) => parseInt(b.dataset.mode, 10));
    const statuses = $$("#statusChips .chip.on").map((b) => b.dataset.st);
    const styles = $$("#styleChips .chip.on").map((b) => b.dataset.style);
    const patterns = $$("#patternChips .chip.on").map((b) => b.dataset.pattern);
    const [srLo, srHi] = getSrRange();
    const [lenLo, lenHi] = getLenRange();
    return {
      modes,
      statuses,
      styles,
      patterns,
      mods: state.mods.length ? state.mods.join("") : "NM",
      style_min: parseInt($("#styleMin").value || "45", 10) || 45,
      sr: [srLo, srHi],
      len: [lenLo, lenHi],
      len_exact: true,
      bpm: [optNum("#bpmMin"), optNum("#bpmMax")],
      ar: [optNum("#arMin"), optNum("#arMax")],
      min_plays: Math.max(0, parseInt($("#minPlays").value || "0", 10) || 0),
      search: $("#search").value || "",
      video: $("#optVideo").checked,
      skip_have: true,
      view: state.listView || "todo",
      only_in_pack: state.listView === "local" && Boolean(state.onlyInPack),
      played_only: $("#optPlayedOnly").checked,
    };
  }

  function applyFilters(f) {
    const cfg = f || {};
    const modes = new Set((cfg.modes || [0, 1, 2, 3]).map(Number));
    const statuses = new Set(cfg.statuses || ["ranked", "loved", "qualified", "pending", "graveyard"]);
    const styles = new Set(cfg.styles || []);
    const patterns = new Set(cfg.patterns || []);
    $$("#modeChips .chip").forEach((b) => b.classList.toggle("on", modes.has(Number(b.dataset.mode))));
    $$("#statusChips .chip").forEach((b) => b.classList.toggle("on", statuses.has(b.dataset.st)));
    $$("#styleChips .chip").forEach((b) => b.classList.toggle("on", styles.has(b.dataset.style)));
    $$("#patternChips .chip").forEach((b) => b.classList.toggle("on", patterns.has(b.dataset.pattern)));
    $("#styleMin").value = String(cfg.style_min != null ? cfg.style_min : 45);
    updateStyleFilterUI();
    updatePatternFilterUI();

    const srMinEl = $("#srMin");
    const srMaxEl = $("#srMax");
    if (srMinEl) {
      srMinEl.value = (cfg.sr && cfg.sr[0] != null && Number(cfg.sr[0]) > 0) ? String(cfg.sr[0]) : "";
    }
    if (srMaxEl) {
      srMaxEl.value = (cfg.sr && cfg.sr[1] != null && Number(cfg.sr[1]) !== 10) ? String(cfg.sr[1]) : "";
    }
    syncSrSliderFromInputs();
    updateSrLabel();

    const lenMinEl = $("#lenMin");
    const lenMaxEl = $("#lenMax");
    const cfgLenLo = cfg.len && cfg.len[0] != null ? Number(cfg.len[0]) : 0;
    const cfgLenHiRaw = cfg.len && cfg.len[1] != null ? Number(cfg.len[1]) : null;
    const isLegacyLenUnlimited = !cfg.len_exact && cfgLenHiRaw === 600 && (cfgLenLo <= 0 || cfgLenLo === 600);
    const cfgLenHi = isLegacyLenUnlimited ? null : cfgLenHiRaw;
    if (lenMinEl) lenMinEl.value = cfgLenLo > 0 ? fmtLenInput(cfgLenLo) : "";
    if (lenMaxEl) lenMaxEl.value = cfgLenHi !== null ? fmtLenInput(cfgLenHi) : "";
    syncLenSliderFromInputs();
    updateLenLabel();

    $("#bpmMin").value = cfg.bpm && cfg.bpm[0] != null ? String(cfg.bpm[0]) : "";
    $("#bpmMax").value = cfg.bpm && cfg.bpm[1] != null ? String(cfg.bpm[1]) : "";
    $("#arMin").value = cfg.ar && cfg.ar[0] != null ? String(cfg.ar[0]) : "";
    $("#arMax").value = cfg.ar && cfg.ar[1] != null ? String(cfg.ar[1]) : "";

    $("#minPlays").value = String(cfg.min_plays ?? 0);
    $("#search").value = cfg.search ?? "";
    $("#optVideo").checked = cfg.video !== undefined ? Boolean(cfg.video) : true;
    $("#optPlayedOnly").checked = cfg.played_only !== undefined ? Boolean(cfg.played_only) : true;
  }

  function setListView(view, opts = {}) {
    const next = (view === "local" || view === "have") ? "local" : "todo";
    let changed = state.listView !== next;
    state.listView = next;
    if (next === "todo") {
      if (state.onlyInPack) changed = true;
      state.onlyInPack = false;
    } else if (opts && opts.onlyInPack !== undefined) {
      const nextOnly = Boolean(opts.onlyInPack);
      if (state.onlyInPack !== nextOnly) changed = true;
      state.onlyInPack = nextOnly;
    }
    if (!changed) return;
    $$("#listViewTabs button").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.view === next);
    });
    refreshQuery(true);
  }

  function updateDownloadButton() {
    const btn = $("#btnDownload");
    if (!btn) return;
    const count = (state.lastQuery && state.lastQuery.count) || 0;
    btn.disabled = count === 0;
    btn.textContent = state.dlRunning ? ("+ " + t("dl_enqueue")) : ("⬇ " + t("download"));
  }

  function scheduleSaveFilters(delay = 900) {
    clearTimeout(state.saveFiltersTimer);
    state.saveFiltersTimer = setTimeout(async () => {
      if (!api()) return;
      try {
        await api().save_filters(getFilters());
      } catch (e) {
        // Ignore transient save error
      }
    }, delay);
  }

  function scheduleFilterChange(delay = 140) {
    state.lastFilterInputAt = Date.now();
    clearTimeout(state.queryTimer);
    clearTimeout(state.srFetchTimer);
    clearTimeout(state.srRequeryTimer);
    state.srReqId++;
    state.pendingSrBids.clear();
    scheduleSaveFilters(900);
    state.queryTimer = setTimeout(() => {
      refreshQuery(true);
    }, delay);
  }

  // ---------------------------------------------------------------- query & list rendering
  const renderedItems = [];

  function hasSrChangingMod(modsList) {
    return Array.isArray(modsList) && modsList.some((m) => m !== "HD" && m !== "NM");
  }

  function applyModSrMap(srMap) {
    if (!srMap || typeof srMap !== "object") return;
    for (const it of renderedItems) {
      for (const d of it.diffs || []) {
        if (d.id != null && srMap[String(d.id)] != null) {
          d.sr = Number(srMap[String(d.id)]);
          d.sr_exact = true;
        }
      }
    }
    const modTag = state.mods.join("");
    const [srLo, srHi] = getSrRange();
    const hasSrFilter = srLo > 0 || srHi !== null;
    const maxSr = srHi === null ? Infinity : srHi;
    let outOfRangeResolved = false;
    $$("#list .diff-pill[data-bid]").forEach((pill) => {
      const bidStr = pill.dataset.bid;
      if (!bidStr || srMap[bidStr] == null) return;
      const val = Number(srMap[bidStr]);
      if (!Number.isFinite(val)) return;
      if (hasSrFilter && (val < srLo || val > maxSr)) {
        outOfRangeResolved = true;
      }
      const { bg, fg } = starColor(val);
      pill.style.background = bg;
      pill.style.color = fg;
      pill.classList.remove("sr-pending");
      const srSpan = $(".diff-sr", pill);
      if (srSpan) srSpan.textContent = `${val.toFixed(2)}★`;
      const baseSr = Number(pill.dataset.baseSr || val);
      if (Math.abs(val - baseSr) >= 0.01 && modTag) {
        pill.title = `${baseSr.toFixed(2)}★ → ${val.toFixed(2)}★ (${modTag})`;
      }
      state.pendingSrBids.delete(Number(bidStr));
    });
    if (outOfRangeResolved) {
      clearTimeout(state.srRequeryTimer);
      state.srRequeryTimer = setTimeout(() => {
        refreshQuery(false);
      }, 150);
    }
  }

  function scheduleVisibleModSr(itemsSubset, resetPending = true, delay = 110) {
    clearTimeout(state.srFetchTimer);
    if (!api() || typeof api().calc_visible_sr !== "function" || !hasSrChangingMod(state.mods)) {
      if (!hasSrChangingMod(state.mods)) state.pendingSrBids.clear();
      return;
    }
    const seqAtSchedule = state.querySeq;
    state.srFetchTimer = setTimeout(() => {
      if (seqAtSchedule !== state.querySeq || state.queryInFlight) return;
      requestVisibleModSr(itemsSubset, resetPending, seqAtSchedule);
    }, delay);
  }

  async function requestVisibleModSr(itemsSubset, resetPending = true, expectedQuerySeq = null) {
    const reqId = ++state.srReqId;
    if (resetPending) state.pendingSrBids.clear();
    if (!api() || typeof api().calc_visible_sr !== "function" || !hasSrChangingMod(state.mods)) {
      if (!hasSrChangingMod(state.mods)) state.pendingSrBids.clear();
      return;
    }
    if (expectedQuerySeq !== null && expectedQuerySeq !== state.querySeq) return;
    const sourceItems = resetPending ? (itemsSubset || []) : renderedItems;
    const payload = [];
    for (const it of sourceItems) {
      const need = [];
      for (const d of it.diffs || []) {
        if (d.id && d.sr_exact === false) {
          need.push({ id: d.id, v: d.v || "" });
          state.pendingSrBids.add(Number(d.id));
        }
      }
      if (need.length) {
        payload.push({ sid: it.id, diffs: need });
      }
    }
    if (!payload.length) return;
    try {
      const res = await api().calc_visible_sr(payload, state.mods);
      if (reqId !== state.srReqId) return;
      if (expectedQuerySeq !== null && expectedQuerySeq !== state.querySeq) return;
      if (res && res.values) {
        applyModSrMap(res.values);
      }
    } catch (e) {
      // Ignore transient calc errors
    }
  }

  async function refreshQuery(reset = true) {
    if (!api()) return;
    const mySeq = ++state.querySeq;
    clearTimeout(state.srFetchTimer);
    clearTimeout(state.srRequeryTimer);
    if (state.queryInFlight) {
      state.queuedQueryReset = (state.queuedQueryReset === true) || Boolean(reset);
      return;
    }
    state.queryInFlight = true;
    try {
      const f = getFilters();
      const sort = $("#sort").value || "plays";
      const limit = reset ? PAGE_SIZE : Math.max(PAGE_SIZE, state.shownCount || PAGE_SIZE);
      const res = await api().query(f, sort, 0, limit);
      if (!res || res.stale || mySeq !== state.querySeq || state.queuedQueryReset !== null) {
        return;
      }
      state.lastQuery = res;
      state.totalSets = res.total_sets;
      state.lastVersion = res.version;
      if (res.local_version != null) state.lastLocalVersion = res.local_version;
      renderedItems.length = 0;
      renderedItems.push(...(res.items || []));
      state.shownCount = renderedItems.length;

      renderSummary(res);
      renderListHeadAndMore(res);
      renderSourceUI();
      rerenderListItems();
      scheduleVisibleModSr(renderedItems, true, hasSrChangingMod(state.mods) ? 100 : 0);
      if (reset && state.expanded.size > 0) {
        for (const sid of state.expanded.keys()) {
          if (findItemById(sid)) loadSetDetails(sid);
        }
      }
    } finally {
      state.queryInFlight = false;
      if (state.queuedQueryReset !== null) {
        const nextReset = state.queuedQueryReset;
        state.queuedQueryReset = null;
        refreshQuery(nextReset);
      }
    }
  }

  async function loadMore() {
    if (!api() || !state.lastQuery || state.queryInFlight) return;
    const seqBefore = state.querySeq;
    const f = getFilters();
    const sort = $("#sort").value || "plays";
    const res = await api().query(f, sort, state.shownCount, PAGE_SIZE);
    if (!res || res.stale || seqBefore !== state.querySeq) return;
    state.lastQuery = res;
    state.totalSets = res.total_sets;
    const newItems = res.items || [];
    const list = $("#list");
    const frag = document.createDocumentFragment();
    for (const item of newItems) {
      renderedItems.push(item);
      frag.appendChild(createMapRow(item));
    }
    list.appendChild(frag);
    state.shownCount = renderedItems.length;
    renderListHeadAndMore(res);
    scheduleVisibleModSr(newItems, false, 60);
  }

  function renderSummary(res) {
    const count = Number(res.count || 0);
    const have = Number(res.have || 0);
    $("#sumCount").textContent = count.toLocaleString();
    $("#sumWord").textContent = `${pluralSets(count)} ${t("to_download")}`;

    const todoTabCnt = $("#tabTodoCount");
    if (todoTabCnt) todoTabCnt.textContent = count.toLocaleString();
    const localCntEl = $("#tabLocalCount");
    if (localCntEl) {
      const scanning = Boolean(res.local_scanning) && !(Number(res.local_total || 0) > 0);
      localCntEl.textContent = scanning ? "…" : Number(res.local_count || 0).toLocaleString();
    }
    const overlapEl = $("#tabPackOverlap");
    if (overlapEl) {
      const matched = Number(res.matched || 0);
      if (matched > 0) {
        overlapEl.textContent = t("tab_pack_overlap", { a: have.toLocaleString(), b: matched.toLocaleString() });
        overlapEl.classList.remove("hidden");
      } else {
        overlapEl.textContent = "";
        overlapEl.classList.add("hidden");
      }
    }

    const isApprox = count > 0 && res.size_exact < count;
    $("#sumSize").textContent = `${isApprox ? t("approx") + " " : ""}${formatBytes(res.size)}`;
    $("#sumExact").textContent = count > 0 ? t("exact_note", { a: res.size_exact, b: count }) : "";
    const sumHaveBtn = $("#sumHave");
    if (sumHaveBtn) {
      sumHaveBtn.textContent = have > 0 ? `· ${t("already_have", { n: have })}` : "";
      sumHaveBtn.classList.toggle("hidden", have <= 0);
    }
    $("#sumBlocked").textContent = res.blocked > 0 ? `· ${t("unavailable", { n: res.blocked })}` : "";

    updateDownloadButton();
    updateRefineButton();
    renderStyleStatus();
    renderBaeStatus();
  }

  function renderBaeStatus() {
    const res = state.lastQuery;
    const st = state.lastStatus && state.lastStatus.bae;
    const covEl = $("#baeCovText");
    const btn = $("#btnAnalyzeBae");
    const progBox = $("#baeProgBox");
    const hintEl = $("#baeFilterHint");
    if (!covEl || !btn || !progBox) return;

    const eligible = (res && res.bae_eligible) || 0;
    const analyzed = (res && res.bae_analyzed) || 0;
    const unanalyzed = (res && res.bae_unanalyzed_diffs) || 0;
    covEl.textContent = eligible > 0 ? t("bae_cov", { a: analyzed, b: eligible }) : "";
    if (hintEl) hintEl.classList.toggle("hidden", !(hasBaeFilter() && unanalyzed > 0));

    if (st && st.running) {
      btn.classList.remove("hidden");
      btn.textContent = t("stop");
      progBox.classList.remove("hidden");
      const total = Math.max(1, st.total || 0);
      const pct = Math.min(100, ((st.done || 0) / total) * 100);
      $("#baeBar").style.width = `${pct.toFixed(1)}%`;
      $("#baeProgText").textContent = t("bae_analyzing", { done: st.done || 0, total: st.total || 0 });
    } else {
      progBox.classList.add("hidden");
      if (unanalyzed > 0) {
        btn.classList.remove("hidden");
        btn.textContent = t("bae_analyze");
      } else {
        btn.classList.add("hidden");
      }
    }

    const notice = $("#sumBaeNotice");
    const textEl = $("#sumBaeText");
    const sumBtn = $("#btnSumAnalyzeBae");
    if (notice && textEl && sumBtn) {
      const todoSets = (res && res.bae_todo_unanalyzed_sets) || 0;
      const baeActive = Boolean(res && res.bae_filter_active);
      const running = Boolean(st && st.running);
      if (!baeActive || (!running && todoSets <= 0)) {
        notice.classList.add("hidden");
      } else {
        notice.classList.remove("hidden");
        if (running) {
          notice.classList.remove("warn");
          textEl.textContent = t("bae_analyzing_found", { done: st.done || 0, total: st.total || 0, found: res.count || 0 });
          sumBtn.textContent = t("stop");
          sumBtn.className = "btn ghost small sum-bae-btn";
        } else {
          const isZero = (res.count || 0) === 0;
          notice.classList.toggle("warn", isZero);
          if (isZero) {
            textEl.textContent = (res.have || 0) > 0
              ? t("bae_todo_zero_have", { n: todoSets })
              : t("bae_todo_zero_none", { n: todoSets });
          } else {
            textEl.textContent = t("bae_todo_partial", { n: todoSets });
          }
          sumBtn.textContent = t("bae_analyze_new");
          sumBtn.className = isZero ? "btn primary small sum-bae-btn" : "btn ghost small sum-bae-btn";
        }
      }
    }
  }

  function renderStyleStatus() {
    const res = state.lastQuery;
    const st = state.lastStatus && state.lastStatus.styles;
    const covEl = $("#styleCovText");
    const btn = $("#btnAnalyzeStyles");
    const progBox = $("#styleProgBox");
    if (!covEl || !btn || !progBox) return;

    const eligible = (res && res.style_eligible) || 0;
    const analyzed = (res && res.style_analyzed) || 0;
    const unanalyzed = (res && res.style_unanalyzed_diffs) || 0;
    covEl.textContent = eligible > 0 ? t("style_cov", { a: analyzed, b: eligible }) : "";

    if (st && st.running) {
      btn.classList.remove("hidden");
      btn.textContent = t("stop");
      progBox.classList.remove("hidden");
      const total = Math.max(1, st.total || 0);
      const pct = Math.min(100, ((st.done || 0) / total) * 100);
      $("#styleBar").style.width = `${pct.toFixed(1)}%`;
      $("#styleProgText").textContent = t("style_analyzing", { done: st.done || 0, total: st.total || 0 });
    } else {
      progBox.classList.add("hidden");
      if (unanalyzed > 0) {
        btn.classList.remove("hidden");
        btn.textContent = t("style_analyze");
      } else {
        btn.classList.add("hidden");
      }
    }
  }

  function updateRefineButton() {
    const btn = $("#btnRefine");
    const sz = state.lastStatus && state.lastStatus.sizes;
    const res = state.lastQuery;
    if (sz && sz.running) {
      btn.classList.remove("hidden");
      btn.textContent = `${t("refining", { done: sz.done, total: sz.total })} · ${t("stop")}`;
      return;
    }
    if (res && res.count > 0 && res.size_exact < res.count) {
      btn.classList.remove("hidden");
      btn.textContent = t("refine");
      return;
    }
    btn.classList.add("hidden");
  }

  function renderListHeadAndMore(res) {
    const onlyPackBtn = $("#btnOnlyInPack");
    if (onlyPackBtn) {
      const overlapCount = Number((res && res.have) || 0);
      const showOnlyBtn = state.listView === "local" && overlapCount > 0;
      onlyPackBtn.classList.toggle("hidden", !showOnlyBtn);
      onlyPackBtn.classList.toggle("on", Boolean(state.onlyInPack));
      if (showOnlyBtn) {
        onlyPackBtn.textContent = t("only_in_pack", { n: overlapCount.toLocaleString() });
      }
    }

    const viewTotal = res && res.view_total != null ? res.view_total : ((res && res.matched) || 0);
    if (!res || viewTotal === 0) {
      if (state.listView === "local") {
        const scanning = Boolean(res && res.local_scanning) && !(Number((res && res.local_total) || 0) > 0);
        $("#listInfo").textContent = scanning ? t("local_scanning") : (state.songsOk ? t("empty_local") : t("empty_local_no_folder"));
      } else {
        $("#listInfo").textContent = t("empty");
      }
      $("#btnMore").classList.add("hidden");
      return;
    }
    $("#listInfo").textContent = t("showing", { a: state.shownCount, b: viewTotal });
    $("#btnMore").classList.toggle("hidden", state.shownCount >= viewTotal);
  }

  function rerenderListItems() {
    const list = $("#list");
    list.innerHTML = "";
    if (!renderedItems.length) {
      const empty = document.createElement("div");
      empty.className = "empty-state";
      const hasStyleFilter = $$("#styleChips .chip.on").length > 0;
      const baeFilter = hasBaeFilter();
      const res = state.lastQuery;
      if (state.listView === "local") {
        const scanning = Boolean(res && res.local_scanning) && !(Number((res && res.local_total) || 0) > 0);
        empty.textContent = scanning ? t("local_scanning") : (state.songsOk ? t("empty_local") : t("empty_local_no_folder"));
      } else if (hasStyleFilter && res && (res.style_unanalyzed_diffs || 0) > 0) {
        const msg = document.createElement("div");
        msg.textContent = t("style_empty_hint", { a: res.style_analyzed || 0, b: res.style_eligible || 0 });
        empty.appendChild(msg);
        const stRunning = state.lastStatus?.styles?.running;
        if (!stRunning) {
          const actBtn = document.createElement("button");
          actBtn.type = "button";
          actBtn.className = "btn primary small empty-action";
          actBtn.textContent = t("style_analyze");
          actBtn.addEventListener("click", async () => {
            await api().analyze_styles(getFilters(), $("#sort").value || "plays");
            await pollStatus();
          });
          empty.appendChild(actBtn);
        }
      } else if (baeFilter && res && (res.bae_todo_unanalyzed_sets || 0) > 0) {
        const msg = document.createElement("div");
        msg.textContent = t("bae_empty_hint", { a: res.bae_analyzed || 0, b: res.bae_eligible || 0 });
        empty.appendChild(msg);
        const baeRunning = state.lastStatus?.bae?.running;
        if (!baeRunning) {
          const actBtn = document.createElement("button");
          actBtn.type = "button";
          actBtn.className = "btn primary small empty-action";
          actBtn.textContent = t("bae_analyze");
          actBtn.addEventListener("click", async () => {
            await api().analyze_bae(getFilters(), state.mods.length ? state.mods.join("") : "NM", 0, true, true);
            await pollStatus();
          });
          empty.appendChild(actBtn);
        }
      } else {
        empty.textContent = state.totalSets === 0 && state.source?.kind === "default" ? t("no_default_list") : t("empty");
      }
      list.appendChild(empty);
      return;
    }
    const frag = document.createDocumentFragment();
    for (const item of renderedItems) {
      frag.appendChild(createMapRow(item));
    }
    list.appendChild(frag);
  }

  // ---------------------------------------------------------------- mods & expand
  function toggleModList(current, mod) {
    if (mod === "NM") return [];
    const list = Array.isArray(current) ? [...current] : [];
    const idx = list.indexOf(mod);
    if (idx >= 0) {
      list.splice(idx, 1);
    } else {
      if (mod === "DT") {
        const i = list.indexOf("HT");
        if (i >= 0) list.splice(i, 1);
      } else if (mod === "HT") {
        const i = list.indexOf("DT");
        if (i >= 0) list.splice(i, 1);
      } else if (mod === "HR") {
        const i = list.indexOf("EZ");
        if (i >= 0) list.splice(i, 1);
      } else if (mod === "EZ") {
        const i = list.indexOf("HR");
        if (i >= 0) list.splice(i, 1);
      }
      list.push(mod);
    }
    return list.sort((a, b) => MOD_ORDER.indexOf(a) - MOD_ORDER.indexOf(b));
  }

  function renderModButtons(container, activeMods) {
    const activeSet = new Set(activeMods || []);
    $$(".mod-btn", container).forEach((btn) => {
      const m = btn.dataset.mod;
      btn.classList.toggle("active", m === "NM" ? activeSet.size === 0 : activeSet.has(m));
    });
  }

  function renderGlobalMods() {
    const bar = $("#globalMods");
    if (bar) renderModButtons(bar, state.mods);
  }

  function findItemById(setId) {
    return renderedItems.find((it) => it.id === setId) || null;
  }

  function refreshExpandedPanelInDom(setId) {
    const row = $(`#list .map-row[data-set-id="${setId}"]`);
    if (!row) return;
    const item = findItemById(setId);
    const entry = state.expanded.get(setId);
    if (!item || !entry) return;

    row.classList.add("expanded");
    const pills = $(".diffs", row);
    if (pills) pills.classList.add("hidden");

    const main = $(".map-main", row);
    let panel = $(".diff-panel", main);
    if (!panel) {
      panel = document.createElement("div");
      panel.className = "diff-panel";
      panel.addEventListener("click", (e) => e.stopPropagation());
      main.appendChild(panel);
    }
    renderDiffPanel(panel, item, entry);
  }

  async function loadSetDetails(setId) {
    const entry = state.expanded.get(setId);
    if (!entry || !api()) return;
    const myReqId = ++entry.reqId;
    entry.loading = true;
    entry.error = "";
    refreshExpandedPanelInDom(setId);

    const activeMods = entry.mods !== null ? entry.mods : state.mods;
    try {
      const res = await api().set_details(setId, activeMods, getFilters(), Boolean(entry.showAll));
      if (entry.reqId !== myReqId || !state.expanded.has(setId)) return;
      entry.loading = false;
      if (res && res.ok) {
        entry.data = res;
        entry.error = "";
      } else {
        entry.error = (res && res.error) || "error";
      }
    } catch (e) {
      if (entry.reqId !== myReqId || !state.expanded.has(setId)) return;
      entry.loading = false;
      entry.error = "error";
    }
    refreshExpandedPanelInDom(setId);
  }

  function toggleExpand(item, row) {
    if (state.expanded.has(item.id)) {
      state.expanded.delete(item.id);
      row.classList.remove("expanded");
      const panel = $(".diff-panel", row);
      if (panel) panel.remove();
      const pills = $(".diffs", row);
      if (pills) pills.classList.remove("hidden");
      return;
    }
    const entry = { mods: null, data: null, loading: true, error: "", reqId: 0, showAll: false };
    state.expanded.set(item.id, entry);
    refreshExpandedPanelInDom(item.id);
    loadSetDetails(item.id);
  }

  function renderDiffPanel(panel, item, entry) {
    panel.innerHTML = "";
    const activeMods = entry.mods !== null ? entry.mods : state.mods;

    const head = document.createElement("div");
    head.className = "diff-panel-head";

    const left = document.createElement("div");
    left.className = "diff-panel-left";

    const modBar = document.createElement("div");
    modBar.className = "mod-bar mini";
    for (const m of MOD_BUTTONS) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "mod-btn";
      btn.dataset.mod = m;
      btn.textContent = m;
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        entry.mods = toggleModList(activeMods, m);
        loadSetDetails(item.id);
      });
      modBar.appendChild(btn);
    }
    renderModButtons(modBar, activeMods);
    left.appendChild(modBar);

    if (entry.mods !== null) {
      const resetBtn = document.createElement("button");
      resetBtn.type = "button";
      resetBtn.className = "link small";
      resetBtn.textContent = t("reset_mods");
      resetBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        entry.mods = null;
        loadSetDetails(item.id);
      });
      left.appendChild(resetBtn);
    }

    const meta = document.createElement("div");
    meta.className = "diff-panel-meta";
    const totalDiffs = (entry.data && entry.data.total_diffs) || item.total_diffs || (item.diffs || []).length;
    const shownDiffs = (entry.data && entry.data.diffs) ? entry.data.diffs.length : (item.diffs || []).length;
    if (entry.showAll || totalDiffs > shownDiffs) {
      const toggleAllBtn = document.createElement("button");
      toggleAllBtn.type = "button";
      toggleAllBtn.className = "link small";
      toggleAllBtn.textContent = entry.showAll
        ? t("show_matching_diffs")
        : t("show_all_diffs", { n: totalDiffs });
      toggleAllBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        entry.showAll = !entry.showAll;
        loadSetDetails(item.id);
      });
      meta.appendChild(toggleAllBtn);
    }
    const stGroup = statusGroup(item.status);
    if (stGroup !== "ranked") {
      const note = document.createElement("span");
      note.className = "pp-note";
      note.textContent = t("pp_if_ranked");
      meta.appendChild(note);
    }
    if (entry.loading) {
      const ld = document.createElement("span");
      ld.className = "pp-loading";
      ld.textContent = t("pp_loading");
      meta.appendChild(ld);
    }

    head.append(left, meta);
    panel.appendChild(head);

    const list = document.createElement("div");
    list.className = "diff-list";

    const okById = new Map();
    const okByIndex = [];
    for (const d of item.diffs || []) {
      if (d.id != null) okById.set(d.id, Boolean(d.ok));
      okByIndex.push(Boolean(d.ok));
    }

    const diffs = (entry.data && entry.data.diffs) ? entry.data.diffs : (item.diffs || []);
    diffs.forEach((d, idx) => {
      const isOk = d.id != null && okById.has(d.id) ? okById.get(d.id) : (okByIndex[idx] ?? Boolean(d.ok));
      const row = document.createElement("div");
      row.className = "diff-item" + (isOk ? "" : " dim");

      const srCol = document.createElement("div");
      srCol.className = "diff-sr-col";

      const srVal = Number(d.sr || 0);
      const baseSr = Number(d.base_sr != null ? d.base_sr : srVal);
      const { bg, fg } = starColor(srVal);
      const srBadge = document.createElement("span");
      srBadge.className = "diff-sr-badge";
      srBadge.style.background = bg;
      srBadge.style.color = fg;
      srBadge.textContent = `${srVal.toFixed(2)}★`;
      srCol.appendChild(srBadge);

      if (Math.abs(srVal - baseSr) >= 0.01) {
        const delta = document.createElement("span");
        delta.className = "sr-delta";
        delta.textContent = `${baseSr.toFixed(2)}→`;
        srCol.appendChild(delta);
      }

      const mid = document.createElement("div");
      mid.className = "diff-mid";

      const titleRow = document.createElement("div");
      titleRow.className = "diff-title-row";

      const modeTag = document.createElement("span");
      modeTag.className = "mode-tag";
      modeTag.textContent = MODE_NAMES[d.m] || "osu";
      titleRow.appendChild(modeTag);

      const nameBtn = document.createElement("button");
      nameBtn.type = "button";
      nameBtn.className = "diff-name-link";
      nameBtn.textContent = d.v || "";
      nameBtn.title = d.v || "";
      nameBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        const url = d.id ? `https://osu.ppy.sh/b/${d.id}` : `https://osu.ppy.sh/beatmapsets/${item.id}`;
        api().open_url(url);
      });
      titleRow.appendChild(nameBtn);

      if (d.p > 0) {
        const dp = document.createElement("span");
        dp.className = "diff-p-badge";
        dp.textContent = `${d.p}×`;
        titleRow.appendChild(dp);
      }

      if (item.have && d.id) {
        const osuDiffBtn = document.createElement("button");
        osuDiffBtn.type = "button";
        osuDiffBtn.className = "diff-osu-btn";
        osuDiffBtn.textContent = "▶";
        osuDiffBtn.title = t("open_in_osu_hint");
        osuDiffBtn.addEventListener("click", async (e) => {
          e.stopPropagation();
          if (api() && typeof api().open_in_osu === "function") {
            const res = await api().open_in_osu(item.id, d.id);
            if (res && res.ok) {
              osuDiffBtn.textContent = "✔";
              osuDiffBtn.classList.add("copied");
              clearTimeout(osuDiffBtn._t);
              osuDiffBtn._t = setTimeout(() => {
                osuDiffBtn.textContent = "▶";
                osuDiffBtn.classList.remove("copied");
              }, 1500);
            }
          }
        });
        titleRow.appendChild(osuDiffBtn);
      }

      const stats = document.createElement("div");
      stats.className = "diff-stats";
      const lenVal = Number(d.len || 0);
      const baseLen = Number(d.base_len != null ? d.base_len : lenVal);

      if (d.cs != null) {
        const parts = [`CS ${d.cs}`, `AR ${d.ar}`, `OD ${d.od}`, `HP ${d.hp}`];
        if (d.bpm) parts.push(`${d.bpm} BPM`);
        const infoSpan = document.createElement("span");
        infoSpan.textContent = parts.join(" · ");
        stats.appendChild(infoSpan);
      }
      const lenSpan = document.createElement("span");
      if (lenVal !== baseLen) lenSpan.className = "stat-changed";
      lenSpan.textContent = fmtTime(lenVal);
      stats.appendChild(lenSpan);

      mid.append(titleRow, stats);
      const diffStyleBar = createStyleBar(d.style || d.st, true);
      if (diffStyleBar) mid.appendChild(diffStyleBar);
      if (d.bae && d.bae.patterns) {
        const pat = d.bae.patterns;
        const pBox = document.createElement("div");
        pBox.className = "bae-pills";
        const tags = [];
        if (pat.jumps) tags.push(t("ana_pat_jumps", { n: pat.jumps }));
        if (pat.doubles) tags.push(t("ana_pat_doubles", { n: pat.doubles }));
        if (pat.triples) tags.push(t("ana_pat_triples", { n: pat.triples }));
        if (pat.bursts) tags.push(t("ana_pat_bursts", { n: pat.bursts }));
        if (pat.streams) tags.push(t("ana_pat_streams", { n: pat.streams }));
        if (pat.longest_stream >= 4) tags.push(t("ana_pat_maxst", { n: pat.longest_stream }));
        if (pat.jump_spacing_norm_p50 > 0) tags.push(t("ana_pat_spacing", { n: pat.jump_spacing_norm_p50 }));
        tags.forEach((lbl) => {
          const sp = document.createElement("span");
          sp.className = "bae-pill";
          sp.textContent = lbl;
          pBox.appendChild(sp);
        });
        if (tags.length) mid.appendChild(pBox);
      }

      const ppGroup = document.createElement("div");
      ppGroup.className = "pp-group";
      if (d.pp) {
        for (const acc of ["95", "98", "99", "100"]) {
          const pill = document.createElement("span");
          pill.className = "pp-pill" + (acc === "100" ? " pp-100" : "");
          pill.innerHTML = `<span>${acc}%</span><b>${Number(d.pp[acc] || 0)}</b><span>pp</span>`;
          ppGroup.appendChild(pill);
        }
      } else if (d.error) {
        const err = document.createElement("span");
        err.className = "pp-err";
        err.textContent = t("pp_error");
        ppGroup.appendChild(err);
      }

      row.append(srCol, mid, ppGroup);
      list.appendChild(row);
    });

    panel.appendChild(list);
  }

  function createMapRow(item) {
    const isExpanded = state.expanded.has(item.id);
    const row = document.createElement("article");
    row.className = "map-row" + (item.have ? " is-have" : "") + (isExpanded ? " expanded" : "");
    row.dataset.setId = String(item.id);
    row.addEventListener("click", (e) => {
      if (e.target.closest(".diff-panel, .map-title, button, a")) return;
      toggleExpand(item, row);
    });

    const img = document.createElement("img");
    img.className = "cover";
    img.loading = "lazy";
    img.alt = "";
    if (Number(item.id) > 0) {
      img.src = `https://assets.ppy.sh/beatmaps/${item.id}/covers/list.jpg`;
      img.onerror = () => { img.style.visibility = "hidden"; };
    } else {
      img.style.visibility = "hidden";
    }

    const main = document.createElement("div");
    main.className = "map-main";

    const top = document.createElement("div");
    top.className = "map-top";

    const titleWrap = document.createElement("div");
    titleWrap.className = "map-title-wrap";

    const titleBtn = document.createElement("button");
    titleBtn.type = "button";
    titleBtn.className = "map-title";
    titleBtn.textContent = item.title || `#${item.id}`;
    if (Number(item.id) > 0) {
      titleBtn.addEventListener("click", () => {
        api().open_url(`https://osu.ppy.sh/beatmapsets/${item.id}`);
      });
    } else {
      titleBtn.style.cursor = "default";
    }

    const artist = document.createElement("span");
    artist.className = "map-artist";
    artist.textContent = `${item.artist || ""} · ${item.creator || ""}`;

    titleWrap.append(titleBtn, artist);

    const badges = document.createElement("div");
    badges.className = "map-badges";

    const playsNum = Number(item.plays || 0) > 0 ? Number(item.plays) : Number(item.pack_plays || 0);
    if (playsNum > 0) {
      const pb = document.createElement("span");
      pb.className = "plays-badge";
      pb.textContent = t("plays", { n: playsNum });
      badges.appendChild(pb);
    }

    const sb = document.createElement("span");
    sb.className = `status-badge st-${statusGroup(item.status)}`;
    sb.textContent = statusLabel(item.status);
    badges.appendChild(sb);

    if (item.video) {
      const vb = document.createElement("span");
      vb.className = "tag video";
      vb.textContent = t("video_badge");
      badges.appendChild(vb);
    }
    if (state.listView === "local") {
      if (item.in_pack) {
        const ipb = document.createElement("span");
        ipb.className = "tag in-pack";
        ipb.textContent = t("in_pack_badge");
        badges.appendChild(ipb);
      }
    } else if (item.have) {
      const hb = document.createElement("span");
      hb.className = "tag have";
      hb.textContent = t("have_badge");
      badges.appendChild(hb);
    }
    if (item.blocked) {
      const bb = document.createElement("span");
      bb.className = "tag blocked";
      bb.textContent = t("blocked_badge");
      badges.appendChild(bb);
    }

    const sz = document.createElement("span");
    sz.className = "map-size";
    sz.textContent = `${item.size_exact ? "" : t("approx") + " "}${formatBytes(item.size)}`;
    badges.appendChild(sz);

    if (item.have) {
      const osuBtn = document.createElement("button");
      osuBtn.type = "button";
      osuBtn.className = "open-osu-btn";
      osuBtn.textContent = `▶ ${t("open_in_osu")}`;
      osuBtn.title = t("open_in_osu_hint");
      osuBtn.addEventListener("click", async (e) => {
        e.stopPropagation();
        if (api() && typeof api().open_in_osu === "function") {
          const res = await api().open_in_osu(item.id, null);
          if (res && res.ok) {
            osuBtn.textContent = `✔ ${t("open_in_osu_copied")}`;
            osuBtn.classList.add("copied");
            clearTimeout(osuBtn._t);
            osuBtn._t = setTimeout(() => {
              osuBtn.textContent = `▶ ${t("open_in_osu")}`;
              osuBtn.classList.remove("copied");
            }, 1800);
          }
        }
      });
      badges.appendChild(osuBtn);
    } else if (state.useOsuDirect && Number(item.id) > 0) {
      const directBtn = document.createElement("button");
      directBtn.type = "button";
      directBtn.className = "direct-dl-btn";
      directBtn.textContent = `⬇ ${t("dl_direct_btn")}`;
      directBtn.title = t("dl_direct_hint");
      directBtn.addEventListener("click", async (e) => {
        e.stopPropagation();
        if (api() && typeof api().open_osu_direct === "function") {
          const diffs = item.diffs || [];
          const best = diffs.find((d) => Number(d.id) > 0);
          const res = await api().open_osu_direct(item.id, best ? best.id : null);
          if (res && res.ok) {
            directBtn.textContent = `✔ ${t("dl_direct_sent")}`;
            directBtn.classList.add("sent");
            clearTimeout(directBtn._t);
            directBtn._t = setTimeout(() => {
              directBtn.textContent = `⬇ ${t("dl_direct_btn")}`;
              directBtn.classList.remove("sent");
            }, 1800);
          }
        }
      });
      badges.appendChild(directBtn);
    }

    const expBtn = document.createElement("button");
    expBtn.type = "button";
    expBtn.className = "expand-btn";
    expBtn.title = t("expand_hint");
    expBtn.textContent = "▾";
    expBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      toggleExpand(item, row);
    });
    badges.appendChild(expBtn);

    top.append(titleWrap, badges);

    const diffs = document.createElement("div");
    diffs.className = "diffs" + (isExpanded ? " hidden" : "");
    for (const d of item.diffs || []) {
      const pill = document.createElement("span");
      pill.className = "diff-pill" + (d.ok ? "" : " dim") + (d.sr_exact === false ? " sr-pending" : "");
      pill.dataset.bid = String(d.id || "");
      const baseSr = d.base_sr != null ? d.base_sr : d.sr;
      pill.dataset.baseSr = String(baseSr);
      if (d.sr_exact !== false && Math.abs(Number(d.sr) - Number(baseSr)) >= 0.01 && state.mods.length) {
        pill.title = `${Number(baseSr).toFixed(2)}★ → ${Number(d.sr).toFixed(2)}★ (${state.mods.join("")})`;
      }
      const { bg, fg } = starColor(d.sr);
      pill.style.background = bg;
      pill.style.color = fg;

      const modeTag = document.createElement("span");
      modeTag.className = "mode-tag";
      modeTag.textContent = MODE_NAMES[d.m] || "osu";

      const name = document.createElement("span");
      name.className = "diff-name";
      name.textContent = d.v || "";

      const sr = document.createElement("span");
      sr.className = "diff-sr";
      sr.textContent = (d.sr_exact === false ? "~" : "") + `${Number(d.sr || 0).toFixed(2)}★`;

      const len = document.createElement("span");
      len.className = "diff-len";
      len.textContent = fmtTime(d.len);

      pill.append(modeTag, name, sr, len);

      if (d.p > 0) {
        const dp = document.createElement("span");
        dp.className = "diff-p";
        dp.textContent = `${d.p}×`;
        pill.appendChild(dp);
      }

      diffs.appendChild(pill);
    }
    const hiddenCount = (item.total_diffs || 0) - (item.diffs || []).length;
    if (hiddenCount > 0) {
      const moreTag = document.createElement("span");
      moreTag.className = "diff-more-tag";
      moreTag.textContent = `+${hiddenCount}`;
      diffs.appendChild(moreTag);
    }

    main.append(top);
    const setStyleBar = createStyleBar(item.style, false);
    if (setStyleBar) main.appendChild(setStyleBar);
    main.append(diffs);
    if (isExpanded) {
      const panel = document.createElement("div");
      panel.className = "diff-panel";
      panel.addEventListener("click", (e) => e.stopPropagation());
      renderDiffPanel(panel, item, state.expanded.get(item.id));
      main.appendChild(panel);
    }
    row.append(img, main);
    return row;
  }

  // ---------------------------------------------------------------- source & folder UI
  function renderFolderInfo() {
    const pathEl = $("#folderPath");
    const setEl = $("#setFolderPath");
    if (state.songsOk && state.songsDir) {
      pathEl.textContent = state.songsDir;
      pathEl.title = state.songsDir;
      pathEl.classList.remove("missing");
      setEl.textContent = state.songsDir;
    } else {
      pathEl.textContent = state.songsDir || t("folder_missing");
      pathEl.title = state.songsDir || "";
      pathEl.classList.add("missing");
      setEl.textContent = state.songsDir || t("folder_missing");
    }
    $("#btnOpenFolder").disabled = !state.songsOk;
  }

  function applyFolderInfo(info) {
    if (!info) return;
    state.songsDir = info.songs_dir || "";
    state.songsOk = Boolean(info.songs_ok);
    renderFolderInfo();
  }

  function setActiveSourceTab(kind) {
    $$("#srcTabs button").forEach((b) => b.classList.toggle("active", b.dataset.src === kind));
    $("#srcDefault").classList.toggle("hidden", kind !== "default");
    $("#srcPlayer").classList.toggle("hidden", kind !== "player");
    if (kind === "player") {
      $("#needKey").classList.toggle("hidden", state.hasKey);
      $("#playerForm").classList.toggle("hidden", !state.hasKey);
      if (state.lastPlayer && !$("#playerInput").value) {
        $("#playerInput").value = state.lastPlayer;
      }
    }
  }

  function renderSourceUI() {
    const src = state.source || { kind: "default", name: "" };
    const defaultName = src.kind === "default" && src.name ? src.name : t("default_name_fallback");
    $("#defaultDesc").textContent = t("default_desc", { name: defaultName });

    $("#needKey").classList.toggle("hidden", state.hasKey);
    $("#playerForm").classList.toggle("hidden", !state.hasKey);

    const ps = state.playerStyle;
    const hasPs = Boolean(ps && ps.analyzed > 0 && ps.archetype && ps.archetype !== "none");

    const defBox = $("#defaultStyleBox");
    if (src.kind === "default" && hasPs) {
      defBox.innerHTML = "";
      const head = document.createElement("div");
      head.className = "default-style-head";
      const badge = document.createElement("span");
      badge.className = `pstyle-badge ps-${ps.archetype}`;
      badge.textContent = t(`pstyle_${ps.archetype}`);
      badge.title = t("style_tooltip", { a: ps.aim, s: ps.stream, t: ps.tech });
      const cap = document.createElement("span");
      cap.className = "muted small";
      cap.textContent = t("pstyle_basis", { a: ps.analyzed, b: ps.total });
      head.append(badge, cap);
      defBox.append(head);
      const bar = createStyleBar(ps, true, { hideHybridBadge: true });
      if (bar) defBox.appendChild(bar);
      defBox.classList.remove("hidden");
    } else {
      defBox.innerHTML = "";
      defBox.classList.add("hidden");
    }

    if (src.kind === "player") {
      $("#playerCard").classList.remove("hidden");
      if (src.avatar) {
        $("#playerAvatar").src = src.avatar;
        $("#playerAvatar").style.visibility = "visible";
      } else {
        $("#playerAvatar").style.visibility = "hidden";
      }
      $("#playerName").textContent = src.name || "";
      const prefix = src.country ? `${src.country} · ` : "";
      $("#playerInfo").textContent = `${prefix}${t("player_sets_info", { sets: state.totalSets })}`;

      const badgeEl = $("#playerStyleBadge");
      const boxEl = $("#playerStyleBox");
      boxEl.innerHTML = "";
      if (hasPs) {
        badgeEl.className = `pstyle-badge ps-${ps.archetype}`;
        badgeEl.textContent = t(`pstyle_${ps.archetype}`);
        badgeEl.title = t("style_tooltip", { a: ps.aim, s: ps.stream, t: ps.tech });
        badgeEl.classList.remove("hidden");

        const bar = createStyleBar(ps, true, { hideHybridBadge: true });
        if (bar) boxEl.appendChild(bar);
        const cap = document.createElement("div");
        cap.className = "muted small";
        cap.textContent = t("pstyle_basis", { a: ps.analyzed, b: ps.total });
        boxEl.appendChild(cap);
        boxEl.classList.remove("hidden");
      } else {
        badgeEl.className = "pstyle-badge hidden";
        badgeEl.textContent = "";
        if (ps && ps.total > 0) {
          const cap = document.createElement("div");
          cap.className = "muted small";
          cap.textContent = t("pstyle_none");
          boxEl.appendChild(cap);
          boxEl.classList.remove("hidden");
        } else {
          boxEl.classList.add("hidden");
        }
      }
    } else {
      $("#playerCard").classList.add("hidden");
    }
  }

  async function loadPlayer(force) {
    state.loadErrSticky = "";
    const raw = $("#playerInput").value.trim() || (force && state.source?.kind === "player" ? state.source.name : "");
    const statusEl = $("#loadStatus");
    const res = await api().load_player(raw, Boolean(force));
    if (!res.ok) {
      state.loadErrSticky = errorText(res.error);
      statusEl.textContent = state.loadErrSticky;
      statusEl.className = "status-line err";
      return;
    }
    statusEl.textContent = t("loading_user");
    statusEl.className = "status-line";
    await pollStatus();
  }

  // ---------------------------------------------------------------- polling & status
  function renderStatus(st) {
    state.lastStatus = st;
    state.source = st.source || state.source;
    if (st.player_style !== undefined) {
      state.playerStyle = st.player_style;
    }

    // Load status
    const loadEl = $("#loadStatus");
    const ld = st.load || {};
    if (ld.busy) {
      state.loadErrSticky = "";
      loadEl.className = "status-line";
      loadEl.textContent = ld.stage === "most_played"
        ? t("loading_maps", { n: ld.n || 0 })
        : t("loading_user");
    } else if (ld.stage === "error") {
      loadEl.className = "status-line err";
      loadEl.textContent = errorText(ld.error, ld.detail);
    } else if (state.loadErrSticky) {
      loadEl.className = "status-line err";
      loadEl.textContent = state.loadErrSticky;
    } else if (ld.stage === "done" && st.source?.kind === "player") {
      loadEl.className = "status-line ok";
      loadEl.textContent = t("loaded_player", { name: st.source.name || "", n: ld.n || 0 });
    } else if (st.source?.kind === "default" && state.totalSets === 0) {
      loadEl.className = "status-line warn";
      loadEl.textContent = t("no_default_list");
    } else {
      loadEl.className = "status-line";
      loadEl.textContent = "";
    }

    // Enrich progress
    const en = st.enrich || { done: 0, total: 0 };
    if (en.total > 0 && en.done < en.total) {
      $("#enrichBox").classList.remove("hidden");
      const pct = Math.min(100, (en.done / en.total) * 100);
      $("#enrichBar").style.width = `${pct.toFixed(1)}%`;
      $("#enrichText").textContent = `${t("enriching", { done: en.done, total: en.total })} · ${t("enriching_hint")}`;
    } else {
      $("#enrichBox").classList.add("hidden");
    }

    updateRefineButton();
    renderStyleStatus();
    renderBaeStatus();
    renderDownloadPanel(st.download || {}, st.auto_collection || null);
    renderUpdateBanner(st.update || null);
    renderSourceUI();
  }

  function updateErrText(code) {
    if (!code) return "";
    if (code === "network") return t("upd_err_network");
    if (code === "hash_mismatch") return t("upd_err_hash");
    if (code === "dev") return t("upd_err_dev");
    return t("upd_err_generic");
  }

  function renderUpdateBanner(upd) {
    const box = $("#updateBanner");
    if (!box) return;
    state.updateStatus = upd || null;
    if (!upd) {
      box.classList.add("hidden");
      return;
    }
    const busy = upd.state === "downloading" || upd.state === "verifying" || upd.state === "applying";
    const show = Boolean(upd.banner_visible || busy);
    box.classList.toggle("hidden", !show);
    if (!show) return;

    $("#updTitle").textContent = t("upd_title", { v: upd.version || "?" });

    const changesObj = upd.changes || {};
    const bullets = Array.isArray(changesObj[state.lang]) ? changesObj[state.lang] : [];
    const listEl = $("#updList");
    const sumEl = $("#updSummary");
    if (bullets && bullets.length) {
      listEl.innerHTML = "";
      bullets.slice(0, 4).forEach((item) => {
        const li = document.createElement("li");
        li.textContent = String(item);
        listEl.appendChild(li);
      });
      listEl.classList.remove("hidden");
      sumEl.classList.add("hidden");
    } else {
      listEl.innerHTML = "";
      listEl.classList.add("hidden");
      sumEl.textContent = t("upd_summary_fallback");
      sumEl.classList.remove("hidden");
    }

    const progBox = $("#updProgBox");
    progBox.classList.toggle("hidden", !busy);
    if (upd.state === "downloading") {
      const pct = upd.total > 0 ? Math.min(100, (upd.got / upd.total) * 100) : 0;
      $("#updBar").style.width = `${pct.toFixed(1)}%`;
      $("#updProgText").textContent = t("upd_downloading", {
        got: formatBytes(upd.got || 0),
        total: upd.total > 0 ? formatBytes(upd.total) : "?",
      });
    } else if (upd.state === "verifying") {
      $("#updBar").style.width = "100%";
      $("#updProgText").textContent = t("upd_verifying");
    } else if (upd.state === "applying") {
      $("#updBar").style.width = "100%";
      $("#updProgText").textContent = t("upd_applying");
    }

    const errEl = $("#updErr");
    const hasErr = upd.state === "error" && upd.error;
    errEl.classList.toggle("hidden", !hasErr);
    errEl.textContent = hasErr ? updateErrText(upd.error) : "";

    $("#btnUpdInstall").classList.toggle("hidden", busy);
    $("#btnUpdGitHub").classList.toggle("hidden", busy);
    $("#btnUpdSkip").classList.toggle("hidden", busy);
    $("#btnUpdCancel").classList.toggle("hidden", upd.state !== "downloading");
    $("#btnUpdLater").classList.toggle("hidden", busy);
  }

  function renderAutoCollectionMsg(res) {
    const el = $("#dlColMsg");
    if (!el) return;
    if (!res) {
      el.textContent = "";
      el.className = "dl-msg hidden";
      return;
    }
    if (res.ok) {
      el.className = "dl-msg ok";
      el.textContent = t("auto_col_done", { name: res.name, added: res.added, total: res.total });
    } else if (res.error === "osu_running") {
      el.className = "dl-msg warn";
      el.textContent = t("auto_col_osu_running");
    } else {
      el.className = "dl-msg warn";
      el.textContent = t("auto_col_failed");
    }
  }

  function renderDownloadPanel(dl, autoCol) {
    state.dlRunning = Boolean(dl.running);
    state.dlPaused = Boolean(dl.paused);
    state.lastAutoCol = autoCol || null;

    const show = Boolean(dl.running || dl.finished);
    $("#dlPanel").classList.toggle("hidden", !show);
    updateDownloadButton();
    if (!show) {
      renderAutoCollectionMsg(null);
      return;
    }
    $("#dlLog").classList.toggle("hidden", state.dlLogCollapsed);
    const toggleLogBtn = $("#btnDlToggleLog");
    if (toggleLogBtn) {
      toggleLogBtn.textContent = state.dlLogCollapsed ? t("dl_show_log") : t("dl_hide_log");
    }

    $("#dlOk").textContent = String(dl.ok || 0);
    $("#dlFail").textContent = String(dl.failed || 0);
    $("#dlMiss").textContent = String(dl.missing || 0);

    const total = Number(dl.total) || 0;
    const doneItems = (dl.ok || 0) + (dl.failed || 0) + (dl.missing || 0);
    const curFrac = dl.current && dl.current.size > 0 ? Math.min(1, dl.current.got / dl.current.size) : 0;
    const pct = total > 0 ? Math.min(100, ((doneItems + (dl.running ? curFrac : 0)) / total) * 100) : 0;
    $("#dlBar").style.width = `${pct.toFixed(1)}%`;

    const doneBytes = (dl.bytes_done || 0) + (dl.current ? dl.current.got || 0 : 0);
    $("#dlIndex").textContent = `${dl.index || 0} / ${total} (${formatBytes(doneBytes)} / ${formatBytes(dl.bytes_total || 0)})`;

    if (dl.speed > 0 && dl.running) {
      const remBytes = Math.max(0, (dl.bytes_total || 0) - doneBytes);
      const eta = remBytes / dl.speed;
      $("#dlSpeed").textContent = `${formatSpeed(dl.speed)} · ${t("dl_left", { t: fmtDuration(eta) })}`;
    } else {
      $("#dlSpeed").textContent = "";
    }

    if (dl.current) {
      const c = dl.current;
      const szText = c.size > 0 ? ` / ${formatBytes(c.size)}` : "";
      $("#dlCurrent").textContent = `${c.title} (${c.mirror}) — ${formatBytes(c.got)}${szText}`;
      const cpct = c.size > 0 ? Math.min(100, (c.got / c.size) * 100) : 0;
      $("#dlCurBar").style.width = `${cpct.toFixed(1)}%`;
    } else {
      $("#dlCurrent").textContent = "";
      $("#dlCurBar").style.width = "0%";
    }

    const msgEl = $("#dlMsg");
    if (dl.wait_left > 0) {
      msgEl.className = "dl-msg warn";
      msgEl.textContent = t("dl_wait", { t: fmtDuration(dl.wait_left) });
    } else if (dl.finished) {
      if (dl.cancelled) {
        msgEl.className = "dl-msg warn";
        msgEl.textContent = t("dl_cancelled", { n: dl.ok || 0 });
      } else {
        msgEl.className = "dl-msg ok";
        msgEl.textContent = t("dl_done", { n: dl.ok || 0 });
      }
    } else {
      msgEl.className = "dl-msg";
      msgEl.textContent = "";
    }
    renderAutoCollectionMsg(dl.finished ? state.lastAutoCol : null);

    $("#btnPause").classList.toggle("hidden", !dl.running);
    $("#btnPause").textContent = dl.paused ? t("dl_resume") : t("dl_pause");
    $("#btnCancel").classList.toggle("hidden", !dl.running);
    $("#btnDlClose").classList.toggle("hidden", dl.running || !dl.finished);

    const logEntries = dl.log || [];
    const last = logEntries[logEntries.length - 1];
    const sig = `${logEntries.length}:${last ? last.t + last.id + last.k : ""}`;
    if (sig !== state.logSig) {
      state.logSig = sig;
      const logBox = $("#dlLog");
      const atBottom = logBox.scrollHeight - logBox.scrollTop - logBox.clientHeight < 28;
      logBox.innerHTML = "";
      const frag = document.createDocumentFragment();
      for (const entry of logEntries) {
        const line = document.createElement("div");
        line.className = `log-line ${entry.k || ""}`;
        const icon = entry.k === "ok" ? "✔" : (entry.k === "miss" ? "∅" : "✖");
        const label = entry.title || ("#" + entry.id);
        const extra = entry.x ? ('<span class="lx">' + escapeHtml(entry.x) + "</span>") : "";
        line.innerHTML = `<span class="lt">${escapeHtml(entry.t)}</span><span class="lk">${icon}</span><span class="ltitle">${escapeHtml(label)}</span>${extra}`;
        frag.appendChild(line);
      }
      logBox.appendChild(frag);
      if (atBottom) {
        logBox.scrollTop = logBox.scrollHeight;
      }
    }
  }

  async function pollStatus() {
    if (!api()) return;
    try {
      const st = await api().status();
      const loadFinished = state.wasLoadBusy && !(st.load && st.load.busy);
      const dlFinished = state.wasDlRunning && !(st.download && st.download.running);
      state.wasLoadBusy = Boolean(st.load && st.load.busy);
      state.wasDlRunning = Boolean(st.download && st.download.running);

      renderStatus(st);

      const localVerChanged = st.local_version != null && st.local_version !== state.lastLocalVersion;
      if (localVerChanged) {
        state.lastLocalVersion = st.local_version;
      }
      if (loadFinished || dlFinished) {
        if (loadFinished) state.expanded.clear();
        await refreshQuery(loadFinished);
      } else if (st.version !== state.lastVersion || localVerChanged) {
        const now = Date.now();
        const userActive = state.queryInFlight || state.queuedQueryReset !== null || (now - state.lastFilterInputAt) < 2500;
        if (!userActive && (now - state.lastBgRefreshAt) >= 2500) {
          state.lastBgRefreshAt = now;
          await refreshQuery(false);
        }
      }
      if (st.sr_version != null && st.sr_version !== state.lastSrVersion) {
        state.lastSrVersion = st.sr_version;
        if (state.pendingSrBids.size > 0 && hasSrChangingMod(state.mods) && typeof api().get_mod_sr === "function") {
          try {
            const srMap = await api().get_mod_sr(Array.from(state.pendingSrBids), state.mods);
            applyModSrMap(srMap);
          } catch (e) {
            // Ignore transient fetch errors
          }
        }
      }
    } catch (e) {
      // Keep polling even if a single poll throws
    }
  }

  // ---------------------------------------------------------------- settings modal
  function renderKeySection() {
    const el = $("#keyStatus");
    if (state.hasKey) {
      el.className = "key-status on";
      el.textContent = t("key_status_on", { id: state.clientId || "?" });
    } else {
      el.className = "key-status off";
      el.textContent = t("key_status_off");
    }
  }

  function openSettings(focusKey = false) {
    $("#keyMsg").textContent = "";
    $("#keyMsg").className = "small";
    $("#resetMsg").textContent = "";
    $("#updCheckMsg").textContent = "";
    $("#updCheckMsg").className = "small";
    $("#keyId").value = state.clientId || "";
    $("#keySecret").value = "";
    renderKeySection();
    renderFolderInfo();
    $("#settingsModal").classList.remove("hidden");
    if (focusKey) {
      setTimeout(() => $("#keyId").focus(), 40);
    }
  }

  function closeSettings() {
    $("#settingsModal").classList.add("hidden");
  }

  // ---------------------------------------------------------------- collection modal
  function updateColExistsHint() {
    const name = ($("#colName").value || "").trim().toLowerCase();
    const existing = (state.colInfo && state.colInfo.existing_names) || [];
    const exists = Boolean(name) && existing.some((x) => String(x).toLowerCase() === name);
    $("#colExistsHint").classList.toggle("hidden", !exists);
  }

  function applyCollectionInfo(info, keepName = false) {
    state.colInfo = info || {};
    if (!keepName) {
      $("#colName").value = info.default_name || "";
    }
    $("#colOsuWarn").classList.toggle("hidden", !info.osu_running);
    $("#colCountHave").textContent = t("col_sets_count", { n: info.have_matched_sets || 0 });
    const lastN = info.last_dl_sets || 0;
    $("#colCountLast").textContent = t("col_sets_count", { n: lastN });
    const lastRadio = $('input[name="colScope"][value="last_download"]');
    if (lastRadio) {
      lastRadio.disabled = lastN === 0;
      if (lastN === 0 && lastRadio.checked) {
        const haveRadio = $('input[name="colScope"][value="have_filtered"]');
        if (haveRadio) haveRadio.checked = true;
      }
    }
    $("#colScopeLastWrap").classList.toggle("disabled", lastN === 0);
    $("#colDbPath").textContent = info.db_path || t("folder_missing");
    updateColExistsHint();
  }

  async function openCollectionModal() {
    $("#colMsg").textContent = "";
    $("#colMsg").className = "small";
    const info = await api().collection_info(getFilters());
    applyCollectionInfo(info, false);
    $("#collectionModal").classList.remove("hidden");
    setTimeout(() => $("#colName").focus(), 40);
  }

  function closeCollectionModal() {
    $("#collectionModal").classList.add("hidden");
  }

  // ---------------------------------------------------------------- wire events & boot
  function wireEvents() {
    // Language switcher
    $$("#langSeg button").forEach((btn) => {
      btn.addEventListener("click", async () => {
        state.lang = btn.dataset.lang;
        applyI18n();
        await api().set_lang(state.lang);
      });
    });

    // Source tabs
    $$("#srcTabs button").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const kind = btn.dataset.src;
        setActiveSourceTab(kind);
        state.loadErrSticky = "";
        if (kind === "default") {
          state.expanded.clear();
          await api().load_default();
          await refreshQuery(true);
          await pollStatus();
        }
      });
    });

    $("#btnSetupKey").addEventListener("click", () => openSettings(true));
    $("#btnLoadPlayer").addEventListener("click", () => loadPlayer(false));
    $("#playerInput").addEventListener("keydown", (e) => {
      if (e.key === "Enter") loadPlayer(false);
    });
    $("#btnRescan").addEventListener("click", () => loadPlayer(true));

    // Dual sliders
    srSlider = setupDual(
      "#srRange",
      () => updateSrLabel(),
      () => {
        const [a, b] = srSlider.get();
        syncSrInputsFromSlider(a, b);
        scheduleFilterChange(240);
      },
      () => {
        const [a, b] = srSlider.get();
        syncSrInputsFromSlider(a, b);
        scheduleFilterChange(25);
      }
    );

    const onSrNumInput = (delay) => {
      syncSrSliderFromInputs();
      updateSrLabel();
      scheduleFilterChange(delay);
    };
    const srMinInput = $("#srMin");
    const srMaxInput = $("#srMax");
    if (srMinInput) {
      srMinInput.addEventListener("input", () => onSrNumInput(200));
      srMinInput.addEventListener("change", () => onSrNumInput(25));
    }
    if (srMaxInput) {
      srMaxInput.addEventListener("input", () => onSrNumInput(200));
      srMaxInput.addEventListener("change", () => onSrNumInput(25));
    }

    lenSlider = setupDual(
      "#lenRange",
      () => updateLenLabel(),
      () => {
        const [a, b] = lenSlider.get();
        syncLenInputsFromSlider(a, b);
        scheduleFilterChange(240);
      },
      () => {
        const [a, b] = lenSlider.get();
        syncLenInputsFromSlider(a, b);
        scheduleFilterChange(25);
      }
    );

    const onLenNumInput = (delay) => {
      syncLenSliderFromInputs();
      updateLenLabel();
      scheduleFilterChange(delay);
    };
    const lenMinInput = $("#lenMin");
    const lenMaxInput = $("#lenMax");
    if (lenMinInput) {
      lenMinInput.addEventListener("input", () => onLenNumInput(200));
      lenMinInput.addEventListener("change", () => onLenNumInput(25));
    }
    if (lenMaxInput) {
      lenMaxInput.addEventListener("input", () => onLenNumInput(200));
      lenMaxInput.addEventListener("change", () => onLenNumInput(25));
    }

    // Chips
    $$("#modeChips .chip, #statusChips .chip").forEach((chip) => {
      chip.addEventListener("click", () => {
        chip.classList.toggle("on");
        scheduleFilterChange(90);
      });
    });

    $$("#styleChips .chip").forEach((chip) => {
      chip.addEventListener("click", () => {
        chip.classList.toggle("on");
        updateStyleFilterUI();
        scheduleFilterChange(90);
      });
    });

    $("#styleMin").addEventListener("input", () => {
      updateStyleFilterUI();
      scheduleFilterChange(220);
    });
    $("#styleMin").addEventListener("change", () => {
      updateStyleFilterUI();
      scheduleFilterChange(25);
    });

    $("#btnAnalyzeStyles").addEventListener("click", async () => {
      if (state.lastStatus?.styles?.running) {
        await api().stop_styles();
      } else {
        await api().analyze_styles(getFilters(), $("#sort").value || "plays");
      }
      await pollStatus();
    });

    $$("#patternChips .chip").forEach((chip) => {
      chip.addEventListener("click", () => {
        chip.classList.toggle("on");
        updatePatternFilterUI();
        scheduleFilterChange(90);
      });
    });

    $("#btnAnalyzeBae").addEventListener("click", async () => {
      if (state.lastStatus?.bae?.running) {
        await api().stop_bae();
      } else {
        await api().analyze_bae(getFilters(), state.mods.length ? state.mods.join("") : "NM", 0, false, true);
      }
      await pollStatus();
    });

    $("#btnSumAnalyzeBae").addEventListener("click", async () => {
      if (state.lastStatus?.bae?.running) {
        await api().stop_bae();
      } else {
        await api().analyze_bae(getFilters(), state.mods.length ? state.mods.join("") : "NM", 0, true, true);
      }
      await pollStatus();
    });

    // Inputs & toggles
    $("#minPlays").addEventListener("input", () => scheduleFilterChange(200));
    $("#bpmMin").addEventListener("input", () => scheduleFilterChange(200));
    $("#bpmMax").addEventListener("input", () => scheduleFilterChange(200));
    $("#arMin").addEventListener("input", () => scheduleFilterChange(200));
    $("#arMax").addEventListener("input", () => scheduleFilterChange(200));
    $("#search").addEventListener("input", () => scheduleFilterChange(200));
    $("#optVideo").addEventListener("change", () => scheduleFilterChange(40));
    $("#optPlayedOnly").addEventListener("change", () => scheduleFilterChange(40));
    $$("#listViewTabs button").forEach((btn) => {
      btn.addEventListener("click", () => setListView(btn.dataset.view));
    });
    const onlyPackBtn = $("#btnOnlyInPack");
    if (onlyPackBtn) {
      onlyPackBtn.addEventListener("click", () => {
        state.onlyInPack = !state.onlyInPack;
        onlyPackBtn.classList.toggle("on", state.onlyInPack);
        refreshQuery(true);
      });
    }
    $("#sumHave").addEventListener("click", () => setListView("local", { onlyInPack: true }));
    $("#btnDlToggleLog").addEventListener("click", () => {
      state.dlLogCollapsed = !state.dlLogCollapsed;
      $("#dlLog").classList.toggle("hidden", state.dlLogCollapsed);
      $("#btnDlToggleLog").textContent = state.dlLogCollapsed ? t("dl_show_log") : t("dl_hide_log");
    });
    $("#optAutoCollection").addEventListener("change", async () => {
      state.autoCollection = $("#optAutoCollection").checked;
      await api().set_auto_collection(state.autoCollection);
    });
    const odOpt = $("#optOsuDirect");
    if (odOpt) {
      odOpt.addEventListener("change", async () => {
        state.useOsuDirect = odOpt.checked;
        await api().set_use_osu_direct(state.useOsuDirect);
        rerenderListItems();
      });
    }
    $("#sort").addEventListener("change", () => {
      state.lastFilterInputAt = Date.now();
      refreshQuery(true);
    });

    $$("#globalMods .mod-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.lastFilterInputAt = Date.now();
        clearTimeout(state.srFetchTimer);
        clearTimeout(state.srRequeryTimer);
        state.srReqId++;
        state.pendingSrBids.clear();
        state.mods = toggleModList(state.mods, btn.dataset.mod);
        renderGlobalMods();
        scheduleSaveFilters(900);
        for (const [sid, entry] of state.expanded.entries()) {
          entry.mods = null;
          loadSetDetails(sid);
        }
        refreshQuery(true);
      });
    });

    $("#btnReset").addEventListener("click", async () => {
      applyFilters(null);
      await api().save_filters(getFilters());
      await refreshQuery(true);
    });

    // Summary & folder actions
    $("#btnRefine").addEventListener("click", async () => {
      if (state.lastStatus?.sizes?.running) {
        await api().stop_sizes();
      } else {
        await api().refine_sizes(getFilters());
      }
      await pollStatus();
    });

    $("#btnDownload").addEventListener("click", async () => {
      showDlNotice("");
      if (state.dlRunning) {
        const res = await api().enqueue_download(getFilters());
        if (res && res.ok) {
          showDlNotice(t("dl_enqueued", { n: res.added || 0 }), true);
          await pollStatus();
        } else {
          showDlNotice(errorText(res?.error || "unknown"));
        }
        return;
      }
      const res = await api().start_download(getFilters());
      if (res && res.ok) {
        state.logSig = "";
        $("#dlLog").innerHTML = "";
        $("#dlPanel").classList.remove("hidden");
        await pollStatus();
      } else {
        showDlNotice(errorText(res?.error || "unknown"));
      }
    });

    const pickFolder = async () => {
      const info = await api().choose_folder();
      applyFolderInfo(info);
      await refreshQuery(true);
    };
    $("#btnFolder").addEventListener("click", pickFolder);
    $("#btnFolder2").addEventListener("click", pickFolder);
    $("#btnOpenFolder").addEventListener("click", () => api().open_folder());
    $("#btnDetect").addEventListener("click", async () => {
      const info = await api().detect_folder();
      applyFolderInfo(info);
      await refreshQuery(true);
    });

    // Download controls
    $("#btnPause").addEventListener("click", async () => {
      if (state.dlPaused) await api().resume();
      else await api().pause();
      await pollStatus();
    });
    $("#btnCancel").addEventListener("click", async () => {
      await api().cancel();
      await pollStatus();
    });
    $("#btnDlClose").addEventListener("click", async () => {
      await api().clear_download();
      $("#dlPanel").classList.add("hidden");
    });

    // Pagination
    $("#btnMore").addEventListener("click", loadMore);

    // Settings modal
    $("#btnSettings").addEventListener("click", () => openSettings(false));
    $("#btnCloseSettings").addEventListener("click", closeSettings);
    $("#settingsModal").addEventListener("click", (e) => {
      if (e.target === $("#settingsModal")) closeSettings();
    });
    window.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && !$("#settingsModal").classList.contains("hidden")) {
        closeSettings();
      }
      if (e.key === "Escape" && !$("#collectionModal").classList.contains("hidden")) {
        closeCollectionModal();
      }
    });

    // Collection modal
    $("#btnCollection").addEventListener("click", openCollectionModal);
    $("#btnCloseCol").addEventListener("click", closeCollectionModal);
    $("#collectionModal").addEventListener("click", (e) => {
      if (e.target === $("#collectionModal")) closeCollectionModal();
    });
    $("#colName").addEventListener("input", updateColExistsHint);
    $("#btnColRecheck").addEventListener("click", async () => {
      const info = await api().collection_info(getFilters());
      applyCollectionInfo(info, true);
    });
    $("#btnCreateCol").addEventListener("click", async () => {
      const name = $("#colName").value.trim();
      const msgEl = $("#colMsg");
      if (!name) {
        msgEl.className = "small bad";
        msgEl.textContent = t("col_err_empty_name");
        return;
      }
      const scopeEl = $('input[name="colScope"]:checked');
      const diffsEl = $('input[name="colDiffs"]:checked');
      const modeEl = $('input[name="colMode"]:checked');
      const scope = scopeEl ? scopeEl.value : "have_filtered";
      const onlyMatching = (diffsEl ? diffsEl.value : "matching") === "matching";
      const replace = (modeEl ? modeEl.value : "merge") === "replace";

      const btn = $("#btnCreateCol");
      btn.disabled = true;
      msgEl.className = "small muted";
      msgEl.textContent = t("col_working");
      try {
        const res = await api().create_collection(name, getFilters(), scope, onlyMatching, replace);
        if (res && res.ok) {
          msgEl.className = "small ok";
          msgEl.textContent = t("col_done", {
            name: res.name,
            added: res.added,
            total: res.total,
            found: res.sets_found,
          });
          const info = await api().collection_info(getFilters());
          applyCollectionInfo(info, true);
        } else {
          const code = (res && res.error) || "unknown";
          const colKey = "col_err_" + code;
          const dict = (window.I18N && window.I18N[state.lang]) || {};
          msgEl.className = "small bad";
          msgEl.textContent = dict[colKey] !== undefined ? t(colKey) : errorText(code, res && res.detail);
        }
      } finally {
        btn.disabled = false;
      }
    });

    $("#btnOsuSettings").addEventListener("click", () => {
      api().open_url("https://osu.ppy.sh/home/account/edit#oauth");
    });

    $("#btnSaveKey").addEventListener("click", async () => {
      const id = $("#keyId").value.trim();
      const secret = $("#keySecret").value.trim();
      const msgEl = $("#keyMsg");
      if (!/^\d+$/.test(id) || secret.length < 10) {
        msgEl.className = "small bad";
        msgEl.textContent = t("key_err_format");
        return;
      }
      const btn = $("#btnSaveKey");
      btn.disabled = true;
      msgEl.className = "small muted";
      msgEl.textContent = t("checking");
      try {
        const res = await api().save_key(id, secret);
        if (res && res.ok) {
          state.hasKey = true;
          state.clientId = id;
          msgEl.className = "small ok";
          msgEl.textContent = t("key_ok");
          renderKeySection();
          renderSourceUI();
        } else {
          msgEl.className = "small bad";
          msgEl.textContent = errorText(res?.error || "unknown");
        }
      } finally {
        btn.disabled = false;
      }
    });

    $("#btnRemoveKey").addEventListener("click", async () => {
      await api().clear_key();
      state.hasKey = false;
      state.clientId = "";
      $("#keyId").value = "";
      $("#keySecret").value = "";
      $("#keyMsg").className = "small muted";
      $("#keyMsg").textContent = t("key_removed");
      renderKeySection();
      renderSourceUI();
    });

    $("#btnResetSkipped").addEventListener("click", async () => {
      await api().reset_skipped();
      $("#resetMsg").className = "small ok";
      $("#resetMsg").textContent = t("done_short");
      await refreshQuery(true);
    });

    $("#btnOpenRepo").addEventListener("click", () => {
      if (state.repoUrl) api().open_url(state.repoUrl);
    });

    $("#btnOpenChangelog").addEventListener("click", () => {
      const url = currentChangelogUrl();
      if (url) api().open_url(url);
    });

    // Updates UI & Settings controls
    $("#optCheckUpdates").addEventListener("change", async () => {
      state.checkUpdates = $("#optCheckUpdates").checked;
      await api().set_check_updates(state.checkUpdates);
    });

    $("#btnCheckUpdates").addEventListener("click", async () => {
      const msg = $("#updCheckMsg");
      const btn = $("#btnCheckUpdates");
      btn.disabled = true;
      msg.className = "small muted";
      msg.textContent = t("upd_checking");
      try {
        const res = await api().check_updates();
        renderUpdateBanner(res);
        if (res && res.state === "error") {
          msg.className = "small bad";
          msg.textContent = updateErrText(res.error);
        } else if (res && res.available) {
          msg.className = "small ok";
          msg.textContent = t("upd_found_inline", { v: res.version });
        } else {
          msg.className = "small ok";
          msg.textContent = t("upd_up_to_date");
        }
      } finally {
        btn.disabled = false;
      }
    });

    $("#btnUpdLater").addEventListener("click", async () => {
      await api().dismiss_update(false);
      $("#updateBanner").classList.add("hidden");
    });

    $("#btnUpdSkip").addEventListener("click", async () => {
      await api().dismiss_update(true);
      $("#updateBanner").classList.add("hidden");
    });

    $("#btnUpdGitHub").addEventListener("click", () => {
      const url = currentChangelogUrl() || (state.updateStatus && state.updateStatus.url) || state.repoUrl;
      if (url) api().open_url(url);
    });

    $("#btnUpdCancel").addEventListener("click", async () => {
      await api().cancel_update();
      await pollStatus();
    });

    $("#btnUpdInstall").addEventListener("click", async () => {
      const upd = state.updateStatus;
      if (!upd || !upd.can_install) {
        const url = (upd && upd.url) || state.repoUrl;
        if (url) api().open_url(url);
        return;
      }
      const res = await api().install_update();
      if (res && !res.ok) {
        const errEl = $("#updErr");
        errEl.classList.remove("hidden");
        errEl.textContent = updateErrText(res.error);
      } else {
        await pollStatus();
      }
    });
  }

  async function boot() {
    wireEvents();
    const info = await api().init();
    state.lang = (window.I18N && window.I18N[info.lang]) ? info.lang : "uk";
    state.version = info.version || "";
    state.author = info.author || "";
    state.repoUrl = info.repo_url || "";
    state.changelogUrl = info.changelog_url || "";
    state.changelogUrls = info.changelog_urls || {};
    state.copyright = info.copyright || "";
    state.hasKey = Boolean(info.has_key);
    state.clientId = info.client_id || "";
    state.songsDir = info.songs_dir || "";
    state.songsOk = Boolean(info.songs_ok);
    state.lastPlayer = info.last_player || "";
    state.source = info.source || { kind: "default", name: "" };
    state.totalSets = info.total_sets || 0;
    state.playerStyle = info.player_style || null;
    state.autoCollection = Boolean(info.auto_collection);
    $("#optAutoCollection").checked = state.autoCollection;
    state.useOsuDirect = Boolean(info.use_osu_direct);
    const odEl = $("#optOsuDirect");
    if (odEl) odEl.checked = state.useOsuDirect;
    state.checkUpdates = info.check_updates !== false;
    $("#optCheckUpdates").checked = state.checkUpdates;

    applyFilters(info.filters);
    setActiveSourceTab(state.source.kind === "player" ? "player" : "default");
    applyI18n();

    await refreshQuery(true);
    await pollStatus();
    state.pollTimer = setInterval(pollStatus, 700);
  }

  let booted = false;
  function tryBoot() {
    if (!booted && api()) {
      booted = true;
      boot().catch((err) => {
        window.__errors.push(String(err));
      });
    }
  }

  window.addEventListener("pywebviewready", tryBoot);
  document.addEventListener("DOMContentLoaded", tryBoot);
  tryBoot();
})();
