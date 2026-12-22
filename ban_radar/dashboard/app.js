/* ============================================================================
   Ban Radar — dashboard logic
   Vanilla JS, zero dependencies, no build step.
   Exports `globalThis.BanRadarCharts` for headless SVG verification under Node.
   ========================================================================== */
(function (global) {
  "use strict";

  /* ---------------------------------------------------------------- utils -- */

  var ESCAPES = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };

  function esc(value) {
    return String(value == null ? "" : value).replace(/[&<>"']/g, function (c) {
      return ESCAPES[c];
    });
  }

  function int(value) {
    var n = Number(value);
    return Number.isFinite(n) ? n : 0;
  }

  function fmtInt(value) {
    return int(value).toLocaleString("en-US");
  }

  function debounce(fn, wait) {
    var timer = null;
    return function () {
      var args = arguments, self = this;
      clearTimeout(timer);
      timer = setTimeout(function () { fn.apply(self, args); }, wait);
    };
  }

  function clip(text, max) {
    var s = String(text == null ? "" : text);
    return s.length > max ? s.slice(0, Math.max(1, max - 1)) + "…" : s;
  }

  function safeHref(url) {
    var s = String(url == null ? "" : url).trim();
    if (!/^https?:\/\//i.test(s)) return "";
    return s;
  }

  function axisMax(peak) {
    var need = Math.max(1, int(peak)) / 4;
    var mantissas = [1, 2, 2.5, 5];
    for (var power = 0; power < 8; power++) {
      var base = Math.pow(10, power);
      for (var i = 0; i < mantissas.length; i++) {
        var step = mantissas[i] * base;
        if (step >= need) return Math.round(step * 4);
      }
    }
    return Math.round(Math.pow(10, 8) * 4);
  }

  function sum(list) {
    var total = 0;
    for (var i = 0; i < list.length; i++) total += int(list[i]);
    return total;
  }

  /* ---------------------------------------------------- 8-bit SVG charts -- */

  function tag(name, attrs, children) {
    var out = "<" + name;
    var key;
    for (key in attrs) {
      if (attrs[key] === null || attrs[key] === undefined) continue;
      out += " " + key + '="' + esc(attrs[key]) + '"';
    }
    if (children === null || children === undefined || children === "") return out + "/>";
    return out + ">" + children + "</" + name + ">";
  }

  function svgDocument(width, height, label, body) {
    return tag("svg", {
      viewBox: "0 0 " + width + " " + height,
      width: width,
      height: height,
      role: "img",
      "aria-label": label,
      "shape-rendering": "crispEdges",
      preserveAspectRatio: "xMidYMid meet"
    }, body);
  }

  var CHART_FONT = 'font-family="ui-monospace, Menlo, Consolas, monospace" font-size="10"';

  function yAxis(opts) {
    var out = "";
    var steps = 4;
    for (var i = 0; i <= steps; i++) {
      var value = (opts.max / steps) * i;
      var y = Math.round(opts.yFor(value));
      out += tag("line", {
        x1: opts.left, x2: opts.left + opts.plotW, y1: y, y2: y,
        stroke: i === 0 ? opts.axisColor : opts.gridColor,
        "stroke-width": 1
      });
      out += tag("text", {
        x: opts.left - 6, y: y + 3, fill: opts.labelColor,
        "text-anchor": "end", style: CHART_FONT
      }, String(Math.round(value)));
    }
    return out;
  }

  function xAxis(opts) {
    var n = opts.dates.length;
    if (!n) return "";
    var every = Math.max(1, Math.ceil(n / Math.max(2, Math.floor(opts.plotW / 68))));
    var out = "";
    for (var i = 0; i < n; i++) {
      if (i !== 0 && i !== n - 1 && i % every !== 0) continue;
      var x = Math.round(opts.xFor(i));
      out += tag("text", {
        x: x, y: opts.baseline + 14, fill: opts.labelColor,
        "text-anchor": i === 0 ? "start" : (i === n - 1 ? "end" : "middle"),
        style: CHART_FONT
      }, String(opts.dates[i]).slice(5));
    }
    return out;
  }

  function emptyChartSvg(width, height, message) {
    var body = tag("rect", {
      x: 1, y: 1, width: Math.max(2, width - 2), height: Math.max(2, height - 2),
      fill: "none", stroke: "#2f3336", "stroke-width": 1
    }) + tag("text", {
      x: width / 2, y: height / 2 + 4, fill: "#71767b",
      "text-anchor": "middle", style: CHART_FONT
    }, message || "No data for this window");
    return svgDocument(width, height, message || "Empty chart", body);
  }

  function renderStackedBars(spec) {
    var width = Math.max(260, int(spec.width || 620));
    var height = Math.max(150, int(spec.height || 180));
    var dates = spec.dates || [];
    var series = spec.series || [];
    if (!dates.length || !series.length) {
      return emptyChartSvg(width, height, "No daily activity in this window");
    }
    var totals = dates.map(function (_, i) {
      var t = 0;
      for (var s = 0; s < series.length; s++) t += int((series[s].values || [])[i]);
      return t;
    });
    var peak = Math.max.apply(null, totals.concat([0]));
    if (peak <= 0) return emptyChartSvg(width, height, "No daily activity in this window");

    var left = 34, right = 10, top = 10, bottom = 26;
    var plotW = width - left - right;
    var plotH = height - top - bottom;
    var max = axisMax(peak);
    var colW = plotW / dates.length;
    var barW = Math.max(2, Math.floor(colW * 0.72));
    var yFor = function (v) { return top + plotH - (v / max) * plotH; };
    var xFor = function (i) { return left + colW * i + colW / 2; };

    var body = yAxis({
      left: left, top: top, plotW: plotW, plotH: plotH, max: max, yFor: yFor,
      axisColor: "#536471", gridColor: "#1d1f23", labelColor: "#71767b"
    });
    body += xAxis({ dates: dates, plotW: plotW, xFor: xFor, baseline: top + plotH, labelColor: "#71767b" });

    var bars = "";
    var hits = "";
    for (var i = 0; i < dates.length; i++) {
      var acc = 0;
      var x = Math.round(left + colW * i + (colW - barW) / 2);
      for (var s = 0; s < series.length; s++) {
        var v = int((series[s].values || [])[i]);
        if (!v) continue;
        var yTop = Math.round(yFor(acc + v));
        var yBot = Math.round(yFor(acc));
        var h = Math.max(1, yBot - yTop);
        bars += tag("rect", { x: x, y: yTop, width: barW, height: h, fill: series[s].color || "#ffffff" });
        acc += v;
      }
      hits += tag("rect", {
        x: Math.round(left + colW * i), y: top, width: Math.ceil(colW), height: plotH,
        fill: "transparent", "data-index": i, class: "chart-hit"
      });
    }
    return svgDocument(width, height, spec.label || "Daily volume by category", body + bars + hits);
  }

  function renderProviderBars(spec) {
    var width = Math.max(260, int(spec.width || 620));
    var items = (spec.items || []).filter(function (it) { return int(it.count) > 0; });
    if (!items.length) return emptyChartSvg(width, 130, "No provider data");
    var rowH = 24, top = 8, bottom = 8, left = 148, right = 42;
    var height = Math.max(100, top + bottom + items.length * rowH);
    var plotW = Math.max(60, width - left - right);
    var peak = Math.max.apply(null, items.map(function (it) { return int(it.count); }).concat([1]));
    var body = "";
    for (var i = 0; i < items.length; i++) {
      var it = items[i];
      var y = top + i * rowH;
      var bw = Math.max(2, Math.round((int(it.count) / peak) * plotW));
      body += tag("rect", {
        x: 0, y: y, width: width, height: rowH, fill: "transparent",
        class: "chart-hit chart-provider-hit", "data-index": i, "data-provider": it.slug || ""
      });
      body += tag("text", {
        x: left - 8, y: y + 15, fill: "#e7e9ea", "text-anchor": "end", style: CHART_FONT
      }, clip(it.display || it.slug, 22));
      body += tag("rect", { x: left, y: y + 5, width: plotW, height: 12, fill: "#16181c" });
      body += tag("rect", {
        x: left, y: y + 5, width: bw, height: 12,
        fill: it.active ? "#ffffff" : "#b8bcc2",
        "data-provider": it.slug || "", class: "chart-provider-hit"
      });
      body += tag("text", {
        x: left + plotW + 6, y: y + 15, fill: "#71767b", "text-anchor": "start", style: CHART_FONT
      }, fmtInt(it.count));
    }
    return svgDocument(width, height, spec.label || "Posts by provider", body);
  }

  function renderPlatformLines(spec) {
    var width = Math.max(260, int(spec.width || 620));
    var height = Math.max(140, int(spec.height || 170));
    var dates = spec.dates || [];
    var series = spec.series || [];
    if (!dates.length || !series.length) return emptyChartSvg(width, height, "No platform timeline");
    var peak = 0;
    series.forEach(function (s) {
      (s.values || []).forEach(function (v) { peak = Math.max(peak, int(v)); });
    });
    if (peak <= 0) return emptyChartSvg(width, height, "No platform timeline");

    var left = 34, right = 12, top = 12, bottom = 26;
    var plotW = width - left - right;
    var plotH = height - top - bottom;
    var max = axisMax(peak);
    var yFor = function (v) { return top + plotH - (v / max) * plotH; };
    var xFor = function (i) {
      return dates.length === 1 ? left + plotW / 2 : left + (plotW * i) / (dates.length - 1);
    };

    var body = yAxis({
      left: left, top: top, plotW: plotW, plotH: plotH, max: max, yFor: yFor,
      axisColor: "#536471", gridColor: "#1d1f23", labelColor: "#71767b"
    });
    body += xAxis({ dates: dates, plotW: plotW, xFor: xFor, baseline: top + plotH, labelColor: "#71767b" });

    series.forEach(function (s, sIdx) {
      var pts = [];
      var marks = "";
      for (var i = 0; i < dates.length; i++) {
        var x = Math.round(xFor(i));
        var y = Math.round(yFor(int((s.values || [])[i])));
        pts.push(x + "," + y);
        marks += tag("rect", { x: x - 2, y: y - 2, width: 4, height: 4, fill: s.color || "#ffffff" });
      }
      body += tag("polyline", {
        points: pts.join(" "), fill: "none",
        stroke: s.color || "#ffffff", "stroke-width": 2,
        "stroke-dasharray": sIdx % 2 === 1 ? "4 3" : null
      });
      body += marks;
    });

    var stepW = dates.length > 1 ? plotW / (dates.length - 1) : plotW;
    for (var j = 0; j < dates.length; j++) {
      var cx = xFor(j);
      body += tag("rect", {
        x: Math.max(left, Math.round(cx - stepW / 2)), y: top,
        width: Math.ceil(stepW), height: plotH,
        fill: "transparent", "data-index": j, class: "chart-hit"
      });
    }
    return svgDocument(width, height, spec.label || "Daily volume by platform", body);
  }

  var Charts = {
    esc: esc,
    int: int,
    fmtInt: fmtInt,
    clip: clip,
    axisMax: axisMax,
    sum: sum,
    renderStackedBars: renderStackedBars,
    renderProviderBars: renderProviderBars,
    renderPlatformLines: renderPlatformLines,
    emptyChartSvg: emptyChartSvg
  };
  global.BanRadarCharts = Charts;

  if (typeof document === "undefined" || !document.getElementById) return;

  /* ------------------------------------------------------------- app state -- */

  var CAT_COLORS = ["#ffffff", "#c8ccd0", "#9a9fa5", "#71767b", "#505458", "#373a3e"];

  var state = {
    meta: null,
    stats: null,
    allPlatformTotals: { all: 0, x: 0, reddit: 0 },
    causes: { causes: [], sample: {}, groups: [] },
    causeGroup: "",
    policyRules: [],
    sideMode: "categories",
    extrasOpen: false,
    xSampleFallback: false,
    page: { total: 0, limit: 50, offset: 0, items: [] },
    expanded: [],
    retagOpen: [],
    filters: {
      platform: "", // "" | "x" | "reddit"
      q: "",
      provider: "",
      categories: [],
      cause: "",
      policy_rule: "",
      sort: "newest", // "newest" (Recency) | "engagement" (Relevancy)
      hideIrrelevant: true,
      hideSamples: true,
      showDuplicates: false,
      limit: 50,
      offset: 0
    },
    chartModels: {}
  };

  function byId(id) { return document.getElementById(id); }

  var toastTimer = null;
  function toast(message) {
    var el = byId("toast");
    if (!el) return;
    el.textContent = message;
    el.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () { el.hidden = true; }, 2200);
  }

  function showBanner(title, text) {
    byId("banner-title").textContent = title;
    byId("banner-text").textContent = text;
    byId("banner").hidden = false;
  }

  function hideBanner() { byId("banner").hidden = true; }

  /* --------------------------------------------------------------- network -- */

  function apiUrl(path, params) {
    var qs = [];
    if (params) {
      Object.keys(params).forEach(function (k) {
        var val = params[k];
        if (val === null || val === undefined || val === "") return;
        if (Array.isArray(val)) {
          val.forEach(function (item) {
            if (item !== null && item !== undefined && item !== "") {
              qs.push(encodeURIComponent(k) + "=" + encodeURIComponent(String(item)));
            }
          });
        } else {
          qs.push(encodeURIComponent(k) + "=" + encodeURIComponent(String(val)));
        }
      });
    }
    return path + (qs.length ? "?" + qs.join("&") : "");
  }

  function request(path, params, options) {
    var url = apiUrl(path, params);
    var opts = options || {};
    var headers = Object.assign({ Accept: "application/json" }, opts.headers || {});
    return fetch(url, Object.assign({}, opts, { headers: headers })).then(function (resp) {
      return resp.text().then(function (text) {
        var data = null;
        try { data = text ? JSON.parse(text) : null; } catch (_) { data = null; }
        if (!resp.ok) {
          var err = new Error((data && data.error) || ("HTTP " + resp.status));
          err.status = resp.status;
          throw err;
        }
        return data;
      });
    });
  }

  /* ---------------------------------------------------------- URL sync -- */

  function readFiltersFromUrl() {
    var sp = new URLSearchParams(location.search);
    var f = state.filters;
    var plat = (sp.get("platform") || "").toLowerCase();
    f.platform = (plat === "x" || plat === "reddit") ? plat : "";
    f.q = sp.get("q") || "";
    f.provider = sp.get("provider") || "";
    f.categories = sp.getAll("category").reduce(function (acc, item) {
      String(item).split(",").forEach(function (part) {
        var s = part.trim();
        if (s && acc.indexOf(s) < 0) acc.push(s);
      });
      return acc;
    }, []);
    f.cause = sp.get("cause") || "";
    f.policy_rule = sp.get("policy_rule") || "";
    var sort = sp.get("sort") || "newest";
    f.sort = (sort === "engagement" || sort === "relevancy") ? "engagement" : "newest";
    if (sp.has("irrelevant")) f.hideIrrelevant = sp.get("irrelevant") === "0";
    if (sp.has("samples")) f.hideSamples = sp.get("samples") === "0";
    if (sp.has("duplicates")) f.showDuplicates = sp.get("duplicates") === "1";
    var offset = parseInt(sp.get("offset") || "0", 10);
    f.offset = Number.isFinite(offset) && offset >= 0 ? offset : 0;
  }

  function writeFiltersToUrl() {
    var f = state.filters;
    var sp = new URLSearchParams();
    if (f.platform) sp.set("platform", f.platform);
    if (f.q) sp.set("q", f.q);
    if (f.provider) sp.set("provider", f.provider);
    f.categories.forEach(function (c) { sp.append("category", c); });
    if (f.cause) sp.set("cause", f.cause);
    if (f.policy_rule) sp.set("policy_rule", f.policy_rule);
    if (f.sort !== "newest") sp.set("sort", f.sort);
    if (!f.hideIrrelevant) sp.set("irrelevant", "1");
    if (!f.hideSamples) sp.set("samples", "1");
    if (f.showDuplicates) sp.set("duplicates", "1");
    if (f.offset > 0) sp.set("offset", String(f.offset));
    var qs = sp.toString();
    var next = location.pathname + (qs ? "?" + qs : "");
    if (next !== location.pathname + location.search) {
      history.replaceState(null, "", next);
    }
  }

  function postParams(overrideSamples) {
    var f = state.filters;
    var hideSamples = overrideSamples !== undefined ? overrideSamples : f.hideSamples;
    return {
      platform: f.platform || null,
      q: f.q || null,
      provider: f.provider || null,
      category: f.categories.length ? f.categories : null,
      cause: f.cause || null,
      policy_rule: f.policy_rule || null,
      sort: f.sort,
      irrelevant: f.hideIrrelevant ? 0 : null,
      samples: hideSamples ? 0 : null,
      duplicates: f.showDuplicates ? 1 : null,
      limit: f.limit,
      offset: f.offset
    };
  }

  function updateExportLink() {
    var a = byId("btn-export-md");
    if (!a) return;
    var p = postParams(state.xSampleFallback ? false : state.filters.hideSamples);
    p.limit = 200;
    p.offset = 0;
    a.href = apiUrl("/api/report", p);
  }

  /* ---------------------------------------------------------- formatting -- */

  function categoryLabel(slug) {
    var list = (state.meta && state.meta.categories) || [];
    for (var i = 0; i < list.length; i++) {
      if (list[i].slug === slug) return list[i].label;
    }
    return slug;
  }

  function providerDisplay(slug) {
    var list = (state.meta && state.meta.providers) || [];
    for (var i = 0; i < list.length; i++) {
      if (list[i].slug === slug) return list[i].display;
    }
    return slug;
  }

  function causeLabel(id) {
    var list = (state.causes && state.causes.causes) || [];
    for (var i = 0; i < list.length; i++) {
      if (list[i].id === id) return list[i].label || id;
    }
    return id;
  }

  function policyRuleLabel(id) {
    for (var i = 0; i < state.policyRules.length; i++) {
      if (state.policyRules[i].id === id) return state.policyRules[i].label || id;
    }
    return id;
  }

  function shortUrl(url) {
    var s = String(url || "").replace(/^https?:\/\/(www\.)?/i, "");
    return s.length > 52 ? s.slice(0, 51) + "…" : s;
  }

  function authorHref(post) {
    var a = String(post.author || "").trim();
    if (!a || a === "[deleted]" || a === "unknown") return "";
    if (post.platform === "x") {
      return "https://x.com/" + encodeURIComponent(a.replace(/^@/, ""));
    }
    return "https://www.reddit.com/user/" + encodeURIComponent(a.replace(/^u\//i, ""));
  }

  function authorDisplay(post) {
    var a = String(post.author || "").trim();
    if (!a) return "";
    if (post.platform === "x") return a.charAt(0) === "@" ? a : "@" + a;
    return /^u\//i.test(a) ? a : "u/" + a;
  }

  function communityHref(post) {
    var c = String(post.community || "").trim();
    if (!c || post.platform !== "reddit") return "";
    var sub = c.replace(/^r\//i, "");
    return "https://www.reddit.com/r/" + encodeURIComponent(sub);
  }

  function linkifyText(raw) {
    var text = String(raw || "");
    var re = /https?:\/\/[^\s<>"')]+/gi;
    var out = "";
    var last = 0;
    var m;
    while ((m = re.exec(text)) !== null) {
      out += esc(text.slice(last, m.index));
      var url = m[0];
      var clean = url.replace(/[.,;:!?]+$/, "");
      var trail = url.slice(clean.length);
      out += '<a href="' + esc(clean) + '" target="_blank" rel="noopener noreferrer">' + esc(clean) + "</a>" + esc(trail);
      last = m.index + url.length;
    }
    out += esc(text.slice(last));
    return out;
  }

  function engagementText(post) {
    if (post.platform === "x") {
      return "♡ " + fmtInt(post.likes || 0) + " · ↻ " + fmtInt(post.reposts || 0);
    }
    return "▲ " + fmtInt(post.score || 0) + " · " + fmtInt(post.num_comments || 0) + " comments";
  }

  /* --------------------------------------------------- sidebar rendering -- */

  function renderCategorySidebar() {
    var list = byId("category-rank-list");
    var summary = byId("category-summary");
    if (!list) return;

    var counts = {};
    var byCat = (state.stats && state.stats.by_category) || [];
    byCat.forEach(function (row) { counts[row.slug] = int(row.count); });

    var catalog = ((state.meta && state.meta.categories) || []).filter(function (c) {
      return c.slug !== "false_positive" || !state.filters.hideIrrelevant;
    });

    var rows = catalog.map(function (c) {
      return { slug: c.slug, label: c.label, count: counts[c.slug] || 0 };
    }).sort(function (a, b) {
      if (b.count !== a.count) return b.count - a.count;
      return a.label.localeCompare(b.label);
    });

    var peak = rows.reduce(function (m, r) { return Math.max(m, r.count); }, 0) || 1;
    var totalPosts = int(state.stats && state.stats.totals && state.stats.totals.posts);
    if (summary) {
      var scopeBits = [];
      if (state.filters.platform) scopeBits.push(state.filters.platform === "x" ? "X" : "Reddit");
      if (state.filters.provider) scopeBits.push(providerDisplay(state.filters.provider));
      var scopeText = scopeBits.length ? " in " + scopeBits.join(" · ") : "";
      summary.textContent = fmtInt(totalPosts) + " verified report" + (totalPosts === 1 ? "" : "s") +
        scopeText + " — click a category to filter.";
    }

    list.innerHTML = rows.map(function (r) {
      var active = state.filters.categories.indexOf(r.slug) >= 0;
      var w = r.count ? Math.max(3, Math.round((r.count / peak) * 100)) : 0;
      return '<li class="cat-rank-item">' +
        '<button type="button" class="cat-rank-btn' + (active ? " is-active" : "") + (r.count === 0 ? " is-zero" : "") +
          '" data-cat-pick="' + esc(r.slug) + '" aria-pressed="' + (active ? "true" : "false") + '">' +
          '<span class="cat-rank-top">' +
            '<span class="cat-rank-name" title="' + esc(r.label) + '">' + esc(r.label) + "</span>" +
            '<span class="cat-rank-count">' + fmtInt(r.count) + "</span>" +
          "</span>" +
          '<span class="cat-rank-bar"><span class="cat-rank-fill" style="width:' + w + '%"></span></span>' +
        "</button>" +
      "</li>";
    }).join("");
  }

  function renderCausesSidebar() {
    var list = byId("causes-list");
    var sub = byId("causes-sub");
    var empty = byId("causes-empty");
    var groupsEl = byId("causes-groups");
    if (!list) return;

    var all = (state.causes && state.causes.causes) || [];
    var sample = (state.causes && state.causes.sample) || {};
    if (sub) {
      sub.textContent = fmtInt(sample.attributed || 0) + " of " + fmtInt(sample.posts || 0) +
        " posts attributed — click a cause to filter.";
    }

    if (!all.length) {
      list.innerHTML = "";
      if (groupsEl) groupsEl.innerHTML = "";
      if (empty) empty.hidden = false;
      return;
    }
    if (empty) empty.hidden = true;

    var groupLabels = { enforcement: "Enforcement", task: "Task", policy: "Policy" };
    if (groupsEl) {
      var gItems = [{ id: "", label: "All" }].concat((state.causes.groups || []).map(function (g) {
        return { id: g.id, label: (groupLabels[g.id] || g.id) + " " + fmtInt(g.count) };
      }));
      groupsEl.innerHTML = gItems.map(function (g) {
        return '<button type="button" class="cg-btn' + (state.causeGroup === g.id ? " is-on" : "") +
          '" data-cgroup="' + esc(g.id) + '">' + esc(g.label) + "</button>";
      }).join("");
    }

    var shown = state.causeGroup
      ? all.filter(function (c) { return c.group === state.causeGroup; })
      : all;
    var peak = shown.reduce(function (m, c) { return Math.max(m, int(c.count)); }, 0) || 1;

    list.innerHTML = shown.map(function (c) {
      var active = state.filters.cause === c.id;
      var w = Math.max(3, Math.round((int(c.count) / peak) * 100));
      var examples = (c.examples || []).slice(0, 2).map(function (ex) {
        var href = safeHref(ex.url);
        if (!href) return "";
        return '<a class="cause-ex-link" href="' + esc(href) + '" target="_blank" rel="noopener noreferrer">↗ ' +
          esc(clip(ex.title || ("Post #" + ex.id), 46)) + "</a>";
      }).filter(Boolean).join("");
      return '<li class="cat-rank-item">' +
        '<button type="button" class="cat-rank-btn' + (active ? " is-active" : "") +
          '" data-cause-pick="' + esc(c.id) + '" aria-pressed="' + (active ? "true" : "false") + '">' +
          '<span class="cat-rank-top">' +
            '<span class="cat-rank-name" title="' + esc(c.label) + '">' + esc(c.label) + "</span>" +
            '<span class="cat-rank-count">' + fmtInt(c.count) + "</span>" +
          "</span>" +
          '<span class="cat-rank-bar"><span class="cat-rank-fill" style="width:' + w + '%"></span></span>' +
        "</button>" +
        (examples ? '<div class="cause-ex-list">' + examples + "</div>" : "") +
      "</li>";
    }).join("");
  }

  /* ------------------------------------------------------ controls sync -- */

  function populateProviders() {
    var sel = byId("filter-provider");
    if (!sel || !state.meta) return;
    var cur = state.filters.provider;
    var opts = ['<option value="">All providers</option>'];
    (state.meta.providers || []).forEach(function (p) {
      var label = p.display + (p.count ? " (" + p.count + ")" : "");
      opts.push('<option value="' + esc(p.slug) + '"' + (cur === p.slug ? " selected" : "") + ">" + esc(label) + "</option>");
    });
    sel.innerHTML = opts.join("");
  }

  function syncControls() {
    var f = state.filters;
    document.querySelectorAll("#platform-tabs .ptab").forEach(function (btn) {
      var on = (btn.getAttribute("data-platform") || "") === f.platform;
      btn.classList.toggle("is-active", on);
      btn.setAttribute("aria-selected", on ? "true" : "false");
    });
    var qEl = byId("filter-q");
    if (qEl && qEl.value !== f.q) qEl.value = f.q;
    var provEl = byId("filter-provider");
    if (provEl && provEl.value !== f.provider) provEl.value = f.provider;

    document.querySelectorAll("#sort-toggle .sort-btn").forEach(function (btn) {
      var on = btn.getAttribute("data-sort") === f.sort;
      btn.classList.toggle("is-active", on);
      btn.setAttribute("aria-pressed", on ? "true" : "false");
    });

    var irr = byId("toggle-irrelevant");
    if (irr) irr.checked = f.hideIrrelevant;
    var smp = byId("toggle-samples");
    if (smp) smp.checked = f.hideSamples;
    var dup = byId("toggle-duplicates");
    if (dup) dup.checked = f.showDuplicates;

    renderActivePills();
    updateExportLink();
  }

  function renderActivePills() {
    var host = byId("active-pills");
    if (!host) return;
    var f = state.filters;
    var pills = [];
    if (f.provider) {
      pills.push('<button type="button" class="pill-btn" data-drop="provider">provider: ' +
        esc(providerDisplay(f.provider)) + " ×</button>");
    }
    f.categories.forEach(function (slug) {
      pills.push('<button type="button" class="pill-btn" data-drop="category" data-val="' +
        esc(slug) + '">category: ' + esc(categoryLabel(slug)) + " ×</button>");
    });
    if (f.cause) {
      pills.push('<button type="button" class="pill-btn" data-drop="cause">cause: ' +
        esc(causeLabel(f.cause)) + " ×</button>");
    }
    if (f.policy_rule) {
      pills.push('<button type="button" class="pill-btn" data-drop="policy_rule">§ ' +
        esc(policyRuleLabel(f.policy_rule)) + " ×</button>");
    }
    if (f.q) {
      pills.push('<button type="button" class="pill-btn" data-drop="q">"' + esc(f.q) + '" ×</button>');
    }
    if (pills.length) {
      pills.push('<button type="button" class="pill-btn" data-drop="all">Clear all</button>');
      host.innerHTML = pills.join("");
      host.hidden = false;
    } else {
      host.innerHTML = "";
      host.hidden = true;
    }
  }

  function updateTabCounts() {
    var t = state.allPlatformTotals;
    var elAll = byId("tab-count-all");
    var elX = byId("tab-count-x");
    var elR = byId("tab-count-reddit");
    if (elAll) elAll.textContent = t.all ? fmtInt(t.all) : "";
    if (elX) elX.textContent = t.x ? fmtInt(t.x) : "";
    if (elR) elR.textContent = t.reddit ? fmtInt(t.reddit) : "";
  }

  /* ------------------------------------------------------ feed rendering -- */

  function findPost(id) {
    var items = state.page.items || [];
    for (var i = 0; i < items.length; i++) {
      if (items[i].id === id) return items[i];
    }
    return null;
  }

  function postItemHtml(post) {
    var expanded = state.expanded.indexOf(post.id) >= 0;
    var retagOpen = state.retagOpen.indexOf(post.id) >= 0;
    var postHref = safeHref(post.url);
    var authHref = authorHref(post);
    var authLabel = authorDisplay(post);
    var commHref = communityHref(post);
    var platformBadge = post.platform === "x" ? "𝕏" : "r/";
    var openLabel = post.platform === "x" ? "Open on X ↗" : "Open on Reddit ↗";

    var headBits = [];
    headBits.push('<span class="post-platform">' + esc(platformBadge) + "</span>");
    if (authLabel) {
      headBits.push(authHref
        ? '<a class="post-author" href="' + esc(authHref) + '" target="_blank" rel="noopener noreferrer">' + esc(authLabel) + "</a>"
        : '<span class="post-author">' + esc(authLabel) + "</span>");
    }
    if (post.community) {
      headBits.push('<span class="post-dot">·</span>');
      headBits.push(commHref
        ? '<a class="post-community" href="' + esc(commHref) + '" target="_blank" rel="noopener noreferrer">' + esc(post.community) + "</a>"
        : '<span class="post-community">' + esc(post.community) + "</span>");
    }
    if (post.provider_display) {
      headBits.push('<span class="post-dot">·</span>');
      headBits.push('<span class="post-provider">' + esc(post.provider_display) + "</span>");
    }
    if (post.age_human) {
      headBits.push('<span class="post-dot">·</span>');
      headBits.push('<span class="post-age" title="' + esc(post.created_local || post.created_ts || "") + '">' + esc(post.age_human) + "</span>");
    }

    var titleNode = postHref
      ? '<a class="post-title" href="' + esc(postHref) + '" target="_blank" rel="noopener noreferrer">' + esc(post.title || "(untitled)") + "</a>"
      : '<div class="post-title">' + esc(post.title || "(untitled)") + "</div>";

    var bodyText = String(post.text || "").trim();
    var snippetText = String(post.snippet || "").trim();
    var showSnippet = snippetText && snippetText !== String(post.title || "").trim();
    var hasMore = bodyText && bodyText.length > snippetText.length + 10;

    var tags = [];
    (post.categories || []).forEach(function (slug, i) {
      var label = (post.category_labels || [])[i] || categoryLabel(slug);
      tags.push('<button type="button" class="tag-btn" data-cat-pick="' + esc(slug) + '" title="Filter by category">' + esc(label) + "</button>");
    });
    if (post.ban_type_label) {
      tags.push('<span class="tag-static">' + esc(post.ban_type_label) + "</span>");
    }
    if (post.policy_rule) {
      tags.push('<button type="button" class="tag-btn tag-strong" data-rule-pick="' + esc(post.policy_rule) +
        '" title="Filter by observed policy clause">§ ' + esc(policyRuleLabel(post.policy_rule)) + "</button>");
    }
    if (post.research_relevant) {
      tags.push('<span class="tag-static tag-strong">research</span>');
    }
    if (post.dup_count && post.dup_count > 0 && !post.duplicate) {
      tags.push('<span class="tag-static">dup ×' + fmtInt(post.dup_count) + "</span>");
    } else if (post.duplicate) {
      tags.push('<span class="tag-static">duplicate</span>');
    }
    if (post.override) {
      tags.push('<span class="tag-static tag-strong">✎ tagged</span>');
    }
    if (post.is_sample) {
      tags.push('<span class="tag-static">sample</span>');
    }

    var crossHtml = "";
    if (!post.duplicate && post.duplicates && post.duplicates.length) {
      var dupLinks = post.duplicates.map(function (d) {
        var dh = safeHref(d.url);
        var label = d.community || d.platform_label || ("#" + d.id);
        return dh
          ? '<a href="' + esc(dh) + '" target="_blank" rel="noopener noreferrer">' + esc(label) + " ↗</a>"
          : "<span>" + esc(label) + "</span>";
      }).join(" ");
      crossHtml = '<div class="post-crossposts"><span>Also posted:</span>' + dupLinks + "</div>";
    } else if (post.duplicate && post.dup_of_post) {
      var ch = safeHref(post.dup_of_post.url);
      var clabel = post.dup_of_post.title || post.dup_of_post.community || ("#" + post.dup_of_post.id);
      crossHtml = '<div class="post-crossposts"><span>Canonical post:</span>' +
        (ch ? '<a href="' + esc(ch) + '" target="_blank" rel="noopener noreferrer">' + esc(clip(clabel, 64)) + " ↗</a>" : esc(clabel)) +
        "</div>";
    }

    return '' +
      '<li class="post-item' + (post.irrelevant ? " is-irrelevant" : "") + '" data-id="' + esc(post.id) + '">' +
        '<div class="post-head">' + headBits.join("") + "</div>" +
        titleNode +
        (showSnippet && !expanded ? '<p class="post-snippet">' + esc(snippetText) + "</p>" : "") +
        (expanded ? '<div class="post-fulltext">' + linkifyText(bodyText || snippetText) + "</div>" : "") +
        (post.reason_summary ? '<p class="post-reason"><strong>Why:</strong> ' + esc(post.reason_summary) + "</p>" : "") +
        (tags.length ? '<div class="post-tags">' + tags.join("") + "</div>" : "") +
        crossHtml +
        '<div class="post-actions">' +
          (postHref ? '<a class="open-link" href="' + esc(postHref) + '" target="_blank" rel="noopener noreferrer">' + esc(openLabel) + "</a>" : "") +
          (postHref ? '<a class="permalink-preview" href="' + esc(postHref) + '" target="_blank" rel="noopener noreferrer" title="' + esc(postHref) + '">' + esc(shortUrl(postHref)) + "</a>" : "") +
          (postHref ? '<button type="button" class="act-btn" data-act="copy" data-url="' + esc(postHref) + '">Copy link</button>' : "") +
          (hasMore ? '<button type="button" class="act-btn" data-act="expand" aria-expanded="' + (expanded ? "true" : "false") + '">' + (expanded ? "Show less" : "Show full text") + "</button>" : "") +
          '<button type="button" class="act-btn" data-act="retag" aria-expanded="' + (retagOpen ? "true" : "false") + '">Re-tag</button>' +
          '<span class="post-eng">' + esc(engagementText(post)) + "</span>" +
        "</div>" +
        (retagOpen ? '<div class="retag-box">' + retagHtml(post) + "</div>" : "") +
      "</li>";
  }

  function retagHtml(post) {
    var override = post.override || {};
    var currentCats = post.categories || [];
    var boxes = ((state.meta && state.meta.categories) || []).map(function (cat) {
      var checked = currentCats.indexOf(cat.slug) >= 0;
      return '<label class="retag-check"><input type="checkbox" name="categories" value="' + esc(cat.slug) + '"' +
        (checked ? " checked" : "") + "> <span>" + esc(cat.label) + "</span></label>";
    }).join("");

    var banOptions = ['<option value="">Follow model (' + esc(post.ban_type_label) + ")</option>"].concat(
      ((state.meta && state.meta.ban_types) || []).map(function (bt) {
        return '<option value="' + esc(bt.slug) + '"' + (post.ban_type === bt.slug ? " selected" : "") + ">" + esc(bt.label) + "</option>";
      })
    ).join("");

    var policyOptions = ['<option value="">No policy clause override</option>'].concat(
      state.policyRules.map(function (r) {
        return '<option value="' + esc(r.id) + '"' + (post.policy_rule === r.id ? " selected" : "") + ">" + esc(r.label) + "</option>";
      })
    ).join("");

    return '' +
      '<form class="retag-form" data-id="' + esc(post.id) + '">' +
        '<div class="retag-grid">' +
          '<div>' +
            '<p class="retag-legend">Categories</p>' +
            '<div class="retag-cats">' + boxes + "</div>" +
          "</div>" +
          '<div>' +
            '<p class="retag-legend">Ban type &amp; policy</p>' +
            '<select class="input" name="ban_type" style="margin-bottom:8px">' + banOptions + "</select>" +
            '<select class="input" name="policy_rule" style="margin-bottom:8px">' + policyOptions + "</select>" +
            '<label class="retag-check"><input type="checkbox" name="irrelevant"' + (post.irrelevant ? " checked" : "") + '> <span>Mark as noise / false positive</span></label>' +
            '<textarea class="input retag-note" name="note" placeholder="Optional note…">' + esc(override.note || "") + "</textarea>" +
            '<div class="retag-actions">' +
              '<button type="submit" class="btn btn-sm btn-primary">Save</button>' +
              '<button type="button" class="btn btn-sm" data-act="clear-override"' + (post.override ? "" : " disabled") + ">Clear override</button>" +
              '<span class="retag-state" role="status"></span>' +
            "</div>" +
          "</div>" +
        "</div>" +
      "</form>";
  }

  function showSkeleton(on) {
    var host = byId("posts-loading");
    host.hidden = !on;
    if (on && !host.firstChild) {
      var row = '<div class="skeleton-row"><div class="sk-bar" style="width:42%"></div>' +
        '<div class="sk-bar tall" style="width:78%"></div><div class="sk-bar" style="width:60%"></div></div>';
      host.innerHTML = row.repeat(5);
    }
    byId("feed-list").hidden = on;
    if (on) byId("empty-state").hidden = true;
  }

  function renderFeed() {
    var list = byId("feed-list");
    var empty = byId("empty-state");
    var notice = byId("x-fallback-note");
    var items = state.page.items || [];

    if (state.xSampleFallback && items.length) {
      notice.innerHTML = '<strong>Showing bundled sample X posts</strong> — live X ingestion has 0 posts until ' +
        '<code>X_BEARER_TOKEN</code> is configured or tweets are imported via <code>python3 run.py import</code>.';
      notice.hidden = false;
    } else {
      notice.hidden = true;
      notice.innerHTML = "";
    }

    if (!items.length) {
      list.innerHTML = "";
      list.hidden = true;
      byId("empty-title").textContent = "No matching posts";
      byId("empty-text").textContent = state.filters.hideSamples
        ? "Try clearing filters, switching platform, or turning off Hide samples / Hide noise."
        : "Try clearing filters or switching platform.";
      byId("empty-actions").innerHTML =
        '<button type="button" class="btn btn-sm" data-drop="all">Clear filters</button>' +
        (state.filters.hideSamples ? '<button type="button" class="btn btn-sm" data-act="show-samples">Show sample fixtures</button>' : "");
      empty.hidden = false;
      return;
    }

    empty.hidden = true;
    list.hidden = false;
    list.innerHTML = items.map(postItemHtml).join("");
  }

  function renderPagerAndSummary() {
    var total = int(state.page.total);
    var offset = int(state.page.offset);
    var limit = int(state.page.limit || 50);
    var count = (state.page.items || []).length;

    var sumEl = byId("filter-summary");
    if (sumEl) {
      var sortWord = state.filters.sort === "engagement" ? "relevancy (hits)" : "recency";
      sumEl.textContent = fmtInt(total) + " post" + (total === 1 ? "" : "s") + " · sorted by " + sortWord;
    }

    var info = byId("pager-info");
    if (info) {
      info.textContent = total
        ? "Showing " + fmtInt(offset + 1) + "–" + fmtInt(offset + count) + " of " + fmtInt(total)
        : "0 posts";
    }
    var prev = byId("btn-prev");
    var next = byId("btn-next");
    if (prev) prev.disabled = offset <= 0;
    if (next) next.disabled = offset + count >= total;
  }

  /* --------------------------------------------------- charts & policy -- */

  function renderCharts() {
    if (!state.extrasOpen || !state.stats) return;
    var stats = state.stats;
    var trend = stats.trend || {};
    var dates = trend.dates || [];

    // 1. Stacked daily volume by category
    var volEl = byId("chart-volume");
    var byCatTrend = trend.by_category || {};
    var catKeys = Object.keys(byCatTrend).sort(function (a, b) {
      return sum(byCatTrend[b]) - sum(byCatTrend[a]);
    }).slice(0, 6);
    var volSeries = catKeys.map(function (slug, idx) {
      return { slug: slug, label: categoryLabel(slug), color: CAT_COLORS[idx % CAT_COLORS.length], values: byCatTrend[slug] };
    });
    if (volEl) {
      var w = Math.max(280, Math.floor(volEl.clientWidth || 620));
      volEl.innerHTML = renderStackedBars({ width: w, height: 180, dates: dates, series: volSeries });
      state.chartModels["chart-volume"] = { kind: "stacked", dates: dates, series: volSeries };
      byId("chart-volume-summary").textContent = dates.length + " days";
      var leg = byId("chart-volume-legend");
      if (leg) {
        leg.innerHTML = volSeries.map(function (s) {
          var on = state.filters.categories.indexOf(s.slug) >= 0;
          return '<button type="button" class="legend-item' + (on ? " is-active" : "") + '" data-cat-pick="' + esc(s.slug) + '">' +
            '<span class="legend-swatch" style="background:' + esc(s.color) + '"></span>' + esc(s.label) + "</button>";
        }).join("");
      }
    }

    // 2. Posts by provider
    var provEl = byId("chart-provider");
    var provItems = (stats.by_provider || []).map(function (p) {
      return { slug: p.slug, display: p.display || p.slug, count: p.count, active: state.filters.provider === p.slug };
    });
    if (provEl) {
      var pw = Math.max(280, Math.floor(provEl.clientWidth || 620));
      provEl.innerHTML = renderProviderBars({ width: pw, items: provItems });
      state.chartModels["chart-provider"] = { kind: "provider", items: provItems };
      byId("chart-provider-summary").textContent = provItems.length + " providers · click bar to filter";
    }

    // 3. Daily volume by platform
    var platEl = byId("chart-platform");
    var byPlat = trend.by_platform || {};
    var platSeries = [];
    if (byPlat.x) platSeries.push({ slug: "x", label: "X", color: "#ffffff", values: byPlat.x });
    if (byPlat.reddit) platSeries.push({ slug: "reddit", label: "Reddit", color: "#8b9096", values: byPlat.reddit });
    if (platEl) {
      var plw = Math.max(280, Math.floor(platEl.clientWidth || 620));
      platEl.innerHTML = renderPlatformLines({ width: plw, height: 165, dates: dates, series: platSeries });
      state.chartModels["chart-platform"] = { kind: "platform", dates: dates, series: platSeries };
      byId("chart-platform-summary").textContent = platSeries.map(function (s) {
        return s.label + " " + fmtInt(sum(s.values));
      }).join(" · ") || "—";
      var pleg = byId("chart-platform-legend");
      if (pleg) {
        pleg.innerHTML = platSeries.map(function (s) {
          return '<span class="legend-item"><span class="legend-swatch" style="background:' + esc(s.color) + '"></span>' + esc(s.label) + "</span>";
        }).join("");
      }
    }
  }

  function renderPolicyClauses() {
    var list = byId("policy-list");
    var empty = byId("policy-empty");
    var sub = byId("policy-sub");
    if (!list) return;
    var rules = state.policyRules || [];
    if (!rules.length) {
      list.innerHTML = "";
      if (empty) empty.hidden = false;
      return;
    }
    if (empty) empty.hidden = true;
    var withHits = rules.filter(function (r) { return int(r.count) > 0; }).length;
    if (sub) sub.textContent = rules.length + " clauses · " + withHits + " matched";

    list.innerHTML = rules.map(function (rule) {
      var active = state.filters.policy_rule === rule.id;
      var srcHref = safeHref(rule.source_url);
      var posts = (rule.posts || []).slice(0, 5);
      var refs = posts.map(function (p) {
        var href = safeHref(p.url);
        var title = p.title || ("Post #" + p.id);
        return href
          ? '<a class="policy-post-link" href="' + esc(href) + '" target="_blank" rel="noopener noreferrer">↗ ' + esc(title) + "</a>"
          : "<span>" + esc(title) + "</span>";
      }).join("");
      return '<li class="policy-item' + (active ? " is-active" : "") + '">' +
        '<div class="policy-top">' +
          '<button type="button" class="policy-name" data-rule-pick="' + esc(rule.id) + '">' + esc(rule.label) + "</button>" +
          '<span class="mono" style="font-size:12px;color:#71767b">' + fmtInt(rule.count) + "</span>" +
        "</div>" +
        '<div class="policy-meta">' +
          (rule.provider_label ? "<span>" + esc(rule.provider_label) + "</span>" : "") +
          (rule.source ? (srcHref
            ? '<a class="policy-source" href="' + esc(srcHref) + '" target="_blank" rel="noopener noreferrer">' + esc(rule.source) + " ↗</a>"
            : '<span class="mono">' + esc(rule.source) + "</span>") : "") +
        "</div>" +
        (rule.quote ? '<blockquote class="policy-quote">' + esc(clip(rule.quote, 260)) + "</blockquote>" : "") +
        (refs ? '<div class="policy-refs">' + refs + "</div>" : "") +
      "</li>";
    }).join("");
  }

  /* ---------------------------------------------------------- data loading -- */

  var refreshSeq = 0;

  function refresh() {
    var seq = ++refreshSeq;
    var f = state.filters;
    showSkeleton(true);
    syncControls();

    var postsReq = request("/api/posts", postParams()).then(function (data) {
      // If user explicitly picked X and there are 0 live X posts, fall back to sample X posts so the X tab isn't blank.
      if (f.platform === "x" && f.hideSamples && int(data && data.total) === 0) {
        return request("/api/posts", postParams(false)).then(function (fallback) {
          return { data: fallback, fallbackUsed: int(fallback && fallback.total) > 0 };
        });
      }
      return { data: data, fallbackUsed: false };
    });

    var statsReq = request("/api/stats", {
      days: 90,
      irrelevant: f.hideIrrelevant ? 0 : null,
      samples: f.hideSamples ? 0 : null,
      platform: f.platform || null,
      provider: f.provider || null
    });

    var tabCountsReq = request("/api/stats", {
      days: 90,
      irrelevant: f.hideIrrelevant ? 0 : null,
      samples: f.hideSamples ? 0 : null
    });

    var causesReq = request("/api/causes", {
      irrelevant: f.hideIrrelevant ? 0 : null,
      samples: f.hideSamples ? 0 : null,
      platform: f.platform || null,
      provider: f.provider || null
    }).catch(function () { return { causes: [], sample: {}, groups: [] }; });

    var policyReq = request("/api/policy", {
      irrelevant: f.hideIrrelevant ? 0 : null,
      samples: f.hideSamples ? 0 : null,
      duplicates: f.showDuplicates ? 1 : null
    }).catch(function () { return { items: [] }; });

    return Promise.all([postsReq, statsReq, tabCountsReq, causesReq, policyReq]).then(function (res) {
      if (seq !== refreshSeq) return;
      hideBanner();
      showSkeleton(false);

      state.page = res[0].data || { total: 0, limit: 50, offset: 0, items: [] };
      state.xSampleFallback = !!res[0].fallbackUsed;
      state.stats = res[1] || null;
      var globalTotals = (res[2] && res[2].totals) || {};
      var bp = globalTotals.by_platform || {};
      state.allPlatformTotals = {
        all: int(globalTotals.posts),
        x: int(bp.x),
        reddit: int(bp.reddit)
      };
      state.causes = res[3] || { causes: [], sample: {}, groups: [] };
      state.policyRules = (res[4] && res[4].items) || [];

      updateTabCounts();
      renderCategorySidebar();
      renderCausesSidebar();
      renderFeed();
      renderPagerAndSummary();
      renderActivePills();
      updateExportLink();
      if (state.extrasOpen) {
        renderCharts();
        renderPolicyClauses();
      }
      var footerMeta = byId("footer-meta");
      if (footerMeta && state.stats && state.stats.totals) {
        footerMeta.textContent = fmtInt(state.stats.totals.posts) + " verified · " +
          fmtInt(state.stats.totals.irrelevant) + " filtered noise";
      }
    }).catch(function (err) {
      if (seq !== refreshSeq) return;
      showSkeleton(false);
      showBanner("API error", err && err.message ? err.message : "Could not load Ban Radar data.");
      renderFeed();
    });
  }

  /* ------------------------------------------------------------- mutations -- */

  function setFilter(patch, keepOffset) {
    Object.assign(state.filters, patch);
    if (!keepOffset) state.filters.offset = 0;
    writeFiltersToUrl();
    refresh();
  }

  function toggleCategory(slug) {
    var list = state.filters.categories.slice();
    var idx = list.indexOf(slug);
    if (idx >= 0) list.splice(idx, 1);
    else list.push(slug);
    setFilter({ categories: list });
  }

  function saveOverride(form) {
    var id = int(form.getAttribute("data-id"));
    var statusEl = form.querySelector(".retag-state");
    var cats = [];
    form.querySelectorAll('input[name="categories"]:checked').forEach(function (el) {
      cats.push(el.value);
    });
    var banType = form.querySelector('select[name="ban_type"]').value || null;
    var policyRule = form.querySelector('select[name="policy_rule"]').value;
    var irrelevant = !!form.querySelector('input[name="irrelevant"]').checked;
    var note = (form.querySelector('textarea[name="note"]').value || "").trim();

    var payload = {
      categories: cats.length ? cats : null,
      ban_type: banType,
      policy_rule: policyRule || "",
      irrelevant: irrelevant,
      note: note
    };
    if (statusEl) statusEl.textContent = "Saving…";
    request("/api/posts/" + id + "/tag", null, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload)
    }).then(function () {
      toast("Saved override for #" + id);
      state.retagOpen = state.retagOpen.filter(function (x) { return x !== id; });
      refresh();
    }).catch(function (err) {
      if (statusEl) statusEl.textContent = "Error: " + (err.message || "failed");
    });
  }

  function clearOverride(id) {
    request("/api/posts/" + id + "/tag", null, { method: "DELETE" }).then(function () {
      toast("Cleared override for #" + id);
      state.retagOpen = state.retagOpen.filter(function (x) { return x !== id; });
      refresh();
    }).catch(function (err) {
      toast("Error: " + (err.message || "failed"));
    });
  }

  /* --------------------------------------------------------------- events -- */

  function bindEvents() {
    var debouncedSearch = debounce(function (val) {
      setFilter({ q: val.trim() });
    }, 240);

    var qEl = byId("filter-q");
    if (qEl) qEl.addEventListener("input", function () { debouncedSearch(qEl.value); });

    var provEl = byId("filter-provider");
    if (provEl) provEl.addEventListener("change", function () { setFilter({ provider: provEl.value }); });

    var irr = byId("toggle-irrelevant");
    if (irr) irr.addEventListener("change", function () { setFilter({ hideIrrelevant: irr.checked }); });

    var smp = byId("toggle-samples");
    if (smp) smp.addEventListener("change", function () { setFilter({ hideSamples: smp.checked }); });

    var dup = byId("toggle-duplicates");
    if (dup) dup.addEventListener("change", function () { setFilter({ showDuplicates: dup.checked }); });

    var prev = byId("btn-prev");
    if (prev) prev.addEventListener("click", function () {
      setFilter({ offset: Math.max(0, state.filters.offset - state.filters.limit) }, true);
    });

    var next = byId("btn-next");
    if (next) next.addEventListener("click", function () {
      setFilter({ offset: state.filters.offset + state.filters.limit }, true);
    });

    var retry = byId("banner-retry");
    if (retry) retry.addEventListener("click", refresh);
    var dismiss = byId("banner-dismiss");
    if (dismiss) dismiss.addEventListener("click", hideBanner);

    document.addEventListener("click", function (ev) {
      var target = ev.target && ev.target.closest ? ev.target : null;
      if (!target) return;

      var ptab = target.closest("#platform-tabs .ptab");
      if (ptab) {
        setFilter({ platform: ptab.getAttribute("data-platform") || "" });
        return;
      }

      var sbtn = target.closest("#sort-toggle .sort-btn");
      if (sbtn) {
        setFilter({ sort: sbtn.getAttribute("data-sort") || "newest" });
        return;
      }

      var sideTab = target.closest("[data-side-mode]");
      if (sideTab) {
        state.sideMode = sideTab.getAttribute("data-side-mode") || "categories";
        document.querySelectorAll("[data-side-mode]").forEach(function (b) {
          var on = b.getAttribute("data-side-mode") === state.sideMode;
          b.classList.toggle("is-active", on);
          b.setAttribute("aria-selected", on ? "true" : "false");
        });
        byId("sidebar-categories-pane").hidden = state.sideMode !== "categories";
        byId("sidebar-causes-pane").hidden = state.sideMode !== "causes";
        return;
      }

      var cgroup = target.closest("[data-cgroup]");
      if (cgroup) {
        state.causeGroup = cgroup.getAttribute("data-cgroup") || "";
        renderCausesSidebar();
        return;
      }

      var catBtn = target.closest("[data-cat-pick]");
      if (catBtn) {
        toggleCategory(catBtn.getAttribute("data-cat-pick"));
        return;
      }

      var causeBtn = target.closest("[data-cause-pick]");
      if (causeBtn) {
        var cid = causeBtn.getAttribute("data-cause-pick");
        setFilter({ cause: state.filters.cause === cid ? "" : cid });
        return;
      }

      var ruleBtn = target.closest("[data-rule-pick]");
      if (ruleBtn) {
        var rid = ruleBtn.getAttribute("data-rule-pick");
        setFilter({ policy_rule: state.filters.policy_rule === rid ? "" : rid });
        return;
      }

      var provBar = target.closest(".chart-provider-hit");
      if (provBar) {
        var slug = provBar.getAttribute("data-provider") || "";
        if (slug) setFilter({ provider: state.filters.provider === slug ? "" : slug });
        return;
      }

      var drop = target.closest("[data-drop]");
      if (drop) {
        var what = drop.getAttribute("data-drop");
        if (what === "all") {
          setFilter({ q: "", provider: "", categories: [], cause: "", policy_rule: "" });
        } else if (what === "category") {
          var v = drop.getAttribute("data-val");
          setFilter({ categories: state.filters.categories.filter(function (c) { return c !== v; }) });
        } else if (what === "provider") {
          setFilter({ provider: "" });
        } else if (what === "cause") {
          setFilter({ cause: "" });
        } else if (what === "policy_rule") {
          setFilter({ policy_rule: "" });
        } else if (what === "q") {
          setFilter({ q: "" });
        }
        return;
      }

      if (target.closest("#btn-toggle-extras") || target.closest("#btn-hide-extras")) {
        state.extrasOpen = !state.extrasOpen;
        var drawer = byId("extras-drawer");
        var btn = byId("btn-toggle-extras");
        if (drawer) drawer.hidden = !state.extrasOpen;
        if (btn) {
          btn.setAttribute("aria-expanded", state.extrasOpen ? "true" : "false");
          btn.textContent = state.extrasOpen ? "Hide charts & policy clauses" : "Show charts & policy clauses";
        }
        if (state.extrasOpen) {
          renderCharts();
          renderPolicyClauses();
          if (drawer && drawer.scrollIntoView) drawer.scrollIntoView({ behavior: "smooth", block: "start" });
        }
        return;
      }

      var act = target.closest("[data-act]");
      if (act) {
        var name = act.getAttribute("data-act");
        if (name === "show-samples") {
          setFilter({ hideSamples: false });
          return;
        }
        if (name === "copy") {
          var url = act.getAttribute("data-url") || "";
          if (url && navigator.clipboard && navigator.clipboard.writeText) {
            navigator.clipboard.writeText(url).then(function () { toast("Copied post link"); });
          } else {
            toast(url);
          }
          return;
        }
        var row = act.closest(".post-item");
        var id = row ? int(row.getAttribute("data-id")) : 0;
        if (!id) return;
        if (name === "expand") {
          var idx = state.expanded.indexOf(id);
          if (idx >= 0) state.expanded.splice(idx, 1);
          else state.expanded.push(id);
          renderFeed();
          return;
        }
        if (name === "retag") {
          var ridx = state.retagOpen.indexOf(id);
          if (ridx >= 0) state.retagOpen.splice(ridx, 1);
          else state.retagOpen.push(id);
          renderFeed();
          return;
        }
        if (name === "clear-override") {
          clearOverride(id);
        }
      }
    });

    document.addEventListener("submit", function (ev) {
      var form = ev.target && ev.target.closest ? ev.target.closest(".retag-form") : null;
      if (!form) return;
      ev.preventDefault();
      saveOverride(form);
    });

    // Tooltip on chart hover
    var tip = byId("chart-tip");
    document.addEventListener("mousemove", function (ev) {
      var hit = ev.target && ev.target.closest ? ev.target.closest(".chart-hit") : null;
      if (!hit || !tip) {
        if (tip) tip.hidden = true;
        return;
      }
      var chartEl = hit.closest(".chart");
      var model = chartEl && state.chartModels[chartEl.id];
      if (!model) { tip.hidden = true; return; }
      var idx = int(hit.getAttribute("data-index"));
      var html = "";
      if (model.kind === "provider") {
        var it = model.items[idx];
        if (!it) return;
        html = '<div class="tip-title">' + esc(it.display) + '</div><div class="tip-row"><span>Reports</span><span>' + fmtInt(it.count) + "</span></div>";
      } else {
        var date = model.dates[idx];
        if (!date) return;
        html = '<div class="tip-title">' + esc(date) + "</div>";
        model.series.forEach(function (s) {
          var val = int((s.values || [])[idx]);
          if (!val) return;
          html += '<div class="tip-row"><span><span class="tip-swatch" style="background:' + esc(s.color) + '"></span>' +
            esc(s.label) + "</span><span>" + fmtInt(val) + "</span></div>";
        });
      }
      tip.innerHTML = html;
      tip.hidden = false;
      tip.style.left = Math.min(window.innerWidth - 200, ev.clientX + 14) + "px";
      tip.style.top = Math.min(window.innerHeight - 120, ev.clientY + 14) + "px";
    });

    window.addEventListener("resize", debounce(renderCharts, 180));
  }

  /* ------------------------------------------------------------------ boot -- */

  function boot() {
    readFiltersFromUrl();
    bindEvents();
    request("/api/meta").then(function (meta) {
      state.meta = meta;
      populateProviders();
      syncControls();
      return refresh();
    }).catch(function (err) {
      showSkeleton(false);
      showBanner("API unreachable", (err && err.message) || "Start the server with `python3 run.py serve`.");
      renderFeed();
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot);
  } else {
    boot();
  }
})(typeof globalThis !== "undefined" ? globalThis : this);
