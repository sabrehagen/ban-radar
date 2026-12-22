/* ============================================================================
   Ban Radar — dashboard logic
   Vanilla JS (no modules, no build step, no dependencies) so the page works
   both from the Python server and opened straight off disk. Everything the
   charts produce is a plain string, which keeps the SVG builders pure and
   testable outside a browser: requiring this file under Node leaves
   `globalThis.BanRadarCharts` populated and touchable without a DOM.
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

  function pct(value) {
    return Math.round(int(value) * 100) + "%";
  }

  function debounce(fn, wait) {
    var timer = null;
    return function () {
      var args = arguments, self = this;
      clearTimeout(timer);
      timer = setTimeout(function () { fn.apply(self, args); }, wait);
    };
  }

  /** Trim a label for SVG rendering — canvas/SVG has no text-overflow. */
  function clip(text, max) {
    var s = String(text == null ? "" : text);
    return s.length > max ? s.slice(0, Math.max(1, max - 1)) + "…" : s;
  }

  /** Smallest "nice" axis maximum, always a multiple of 4 so the four tick
      labels the charts draw are whole numbers (e.g. peak 100 -> axis 100). */
  function axisMax(peak) {
    var need = Math.max(1, int(peak)) / 4; // one gridline's worth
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

  /* ------------------------------------------------------------ SVG core -- */
  /* Tiny builders. Every tag is explicitly closed so the output parses as XML,
     which is how the chart code is verified headlessly. */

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
      preserveAspectRatio: "xMidYMid meet"
    }, body);
  }

  var CHART_FONT = 'font-family="inherit" font-size="10"';

  /** Horizontal gridlines + y tick labels. Shared by the volume charts. */
  function yAxis(opts) {
    var out = "";
    var steps = 4;
    for (var i = 0; i <= steps; i++) {
      var value = (opts.max / steps) * i;
      var y = opts.yFor(value);
      out += tag("line", {
        x1: opts.left, x2: opts.left + opts.plotW, y1: y, y2: y,
        stroke: i === 0 ? opts.axisColor : opts.gridColor,
        "stroke-width": 1
      });
      out += tag("text", {
        x: opts.left - 6, y: y + 3.5, fill: opts.labelColor,
        "text-anchor": "end", style: CHART_FONT
      }, String(Math.round(value)));
    }
    out += tag("text", {
      x: 11, y: opts.top + opts.plotH / 2, fill: opts.labelColor,
      "text-anchor": "middle",
      transform: "rotate(-90 11 " + (opts.top + opts.plotH / 2) + ")",
      style: CHART_FONT + ' letter-spacing="0.06em"'
    }, esc(opts.yTitle));
    return out;
  }

  /** Thinned-out x axis date labels + an axis title. */
  function xAxis(opts) {
    var out = "";
    var every = Math.max(1, Math.ceil(opts.dates.length / opts.maxLabels));
    for (var i = 0; i < opts.dates.length; i += every) {
      var x = opts.xFor(i) + opts.band / 2;
      out += tag("text", {
        x: x, y: opts.bottom + 13, fill: opts.labelColor,
        "text-anchor": "middle", style: CHART_FONT
      }, esc(opts.dates[i].slice(5)));
    }
    out += tag("text", {
      x: opts.left + opts.plotW, y: opts.bottom + 27, fill: opts.labelColor,
      "text-anchor": "end", style: CHART_FONT + ' letter-spacing="0.06em"'
    }, esc(opts.xTitle));
    return out;
  }

  /** Column highlight that follows the pointer / keyboard cursor. */
  function highlightRect(opts) {
    return tag("rect", {
      class: "chart-hl",
      x: opts.left, y: opts.top - 2, width: opts.band, height: opts.plotH + 4,
      rx: 2, style: "fill:var(--grid-line)", opacity: 0, "pointer-events": "none"
    });
  }

  /** Invisible per-day hit targets: one tooltip per day column, not per bar. */
  function hitColumns(opts) {
    var out = "";
    for (var i = 0; i < opts.dates.length; i++) {
      out += tag("rect", {
        class: "chart-hit", "data-day": i,
        x: opts.xFor(i), y: opts.top, width: opts.band, height: opts.plotH,
        fill: "#fff", "fill-opacity": 0, "pointer-events": "all"
      });
    }
    return out;
  }

  /* ------------------------------------------------- chart: stacked bars -- */
  /**
   * Stacked daily volume by category.
   * spec = { dates:[], series:[{key,label,color,values:[]}], yTitle, xTitle,
   *          width, height, emptyMessage }
   */
  function renderStackedBars(spec) {
    var width = Math.max(320, int(spec.width) || 720);
    var height = Math.max(150, int(spec.height) || 210);
    var left = 42, right = 12, top = 10, bottom = 34;
    var plotW = Math.max(40, width - left - right);
    var plotH = Math.max(40, height - top - bottom);
    var dates = spec.dates || [];
    var series = spec.series || [];

    if (!dates.length) return emptyChartSvg(width, height, spec.emptyMessage);

    var totals = dates.map(function (_, i) {
      return sum(series.map(function (s) { return s.values[i]; }));
    });
    var peak = Math.max.apply(null, totals.concat([0]));
    // An empty window gets the placeholder rather than an axis full of zeroes.
    if (!peak) return emptyChartSvg(width, height, spec.emptyMessage);
    var max = axisMax(peak);
    var band = plotW / dates.length;
    var barW = Math.max(1.5, Math.min(22, band - Math.min(3, band * 0.28)));

    var gridColor = "var(--grid-line-soft)";
    var axisColor = "var(--grid-line)";
    var labelColor = "var(--muted)";

    function yFor(value) { return top + plotH - (value / max) * plotH; }
    function xFor(i) { return left + i * band + (band - barW) / 2; }

    var body = yAxis({
      left: left, plotW: plotW, plotH: plotH, top: top, max: max,
      yFor: yFor, gridColor: gridColor, axisColor: axisColor,
      labelColor: labelColor, yTitle: spec.yTitle || "posts / day"
    });

    for (var i = 0; i < dates.length; i++) {
      var acc = 0;
      for (var s = 0; s < series.length; s++) {
        var value = int(series[s].values[i]);
        if (!value) continue;
        var y0 = yFor(acc);
        var y1 = yFor(acc + value);
        acc += value;
        body += tag("rect", {
          x: xFor(i).toFixed(2), y: y1.toFixed(2),
          width: barW.toFixed(2), height: Math.max(0.6, y0 - y1).toFixed(2),
          style: "fill:" + series[s].color, rx: 1
        });
      }
    }

    body += highlightRect({ left: left, top: top, band: band, plotH: plotH });
    body += hitColumns({ dates: dates, xFor: xFor, band: band, top: top, plotH: plotH });
    body += xAxis({
      dates: dates, xFor: xFor, band: band, left: left, plotW: plotW,
      bottom: top + plotH, maxLabels: Math.max(3, Math.floor(plotW / 62)),
      labelColor: labelColor, xTitle: spec.xTitle || "date (UTC)"
    });

    return svgDocument(width, height, spec.ariaLabel || "Stacked bar chart of daily volume", body);
  }

  /* ------------------------------------------- chart: horizontal provider -- */
  /**
   * Posts by provider, horizontal bars.
   * spec = { rows:[{label,value,color}], width, emptyMessage }
   */
  function renderProviderBars(spec) {
    var width = Math.max(300, int(spec.width) || 520);
    var rows = (spec.rows || []).filter(function (r) { return int(r.value) > 0; });
    if (!rows.length) {
      var h0 = 150;
      return emptyChartSvg(width, h0, spec.emptyMessage);
    }
    var rowH = 22, gap = 5;
    var labelW = Math.min(150, Math.max(96, Math.round(width * 0.3)));
    var right = 40, top = 8, bottom = 30;
    var height = Math.max(150, top + rows.length * (rowH + gap) + bottom);
    var plotW = Math.max(40, width - labelW - right);
    var max = axisMax(Math.max.apply(null, rows.map(function (r) { return int(r.value); })));

    var body = "";
    // Vertical gridlines so bar length is readable without counting pixels.
    for (var g = 1; g <= 3; g++) {
      var gx = labelW + (plotW / 3) * g;
      body += tag("line", {
        x1: gx, x2: gx, y1: top - 2, y2: top + rows.length * (rowH + gap),
        stroke: "var(--grid-line-soft)", "stroke-width": 1
      });
      body += tag("text", {
        x: gx, y: top + rows.length * (rowH + gap) + 14, fill: "var(--muted)",
        "text-anchor": "middle", style: CHART_FONT
      }, String(Math.round((max / 3) * g)));
    }

    for (var i = 0; i < rows.length; i++) {
      var row = rows[i];
      var y = top + i * (rowH + gap);
      var w = Math.max(1.5, (int(row.value) / max) * plotW);
      body += tag("text", {
        x: labelW - 7, y: y + rowH / 2 + 3.5, fill: "var(--text-dim)",
        "text-anchor": "end", style: CHART_FONT + ' font-size="10.5"'
      }, esc(clip(row.label, Math.floor(labelW / 5.6))));
      body += tag("rect", {
        x: labelW, y: y + 2, width: plotW, height: rowH - 4, rx: 3,
        style: "fill:var(--grid-line-soft)"
      });
      body += tag("rect", {
        x: labelW, y: y + 2, width: w.toFixed(2), height: rowH - 4, rx: 3,
        style: "fill:" + (row.color || "var(--accent)")
      });
      body += tag("text", {
        x: labelW + w + 6, y: y + rowH / 2 + 3.5, fill: "var(--text-dim)",
        style: CHART_FONT + ' font-weight="600"'
      }, fmtInt(row.value));
      body += tag("rect", {
        class: "chart-hit", "data-row": i,
        x: 0, y: y, width: width, height: rowH,
        fill: "#fff", "fill-opacity": 0, "pointer-events": "all"
      });
    }

    body += tag("text", {
      x: labelW + plotW, y: height - 4, fill: "var(--muted)",
      "text-anchor": "end", style: CHART_FONT + ' letter-spacing="0.06em"'
    }, esc(spec.xTitle || "posts"));

    return svgDocument(width, height, spec.ariaLabel || "Bar chart of posts by provider", body);
  }

  /* ------------------------------------------------ chart: platform lines -- */
  /**
   * Daily volume by platform, as lines with a soft area fill.
   * spec = { dates:[], series:[{key,label,color,values:[]}], width, height }
   */
  function renderPlatformLines(spec) {
    var width = Math.max(300, int(spec.width) || 520);
    var height = Math.max(150, int(spec.height) || 180);
    var left = 38, right = 12, top = 10, bottom = 34;
    var plotW = Math.max(40, width - left - right);
    var plotH = Math.max(40, height - top - bottom);
    var dates = spec.dates || [];
    var series = spec.series || [];

    if (!dates.length) return emptyChartSvg(width, height, spec.emptyMessage);

    var peak = 0;
    series.forEach(function (s) {
      s.values.forEach(function (v) { if (int(v) > peak) peak = int(v); });
    });
    if (!peak) return emptyChartSvg(width, height, spec.emptyMessage);
    var max = axisMax(peak);
    var band = plotW / dates.length;

    function xFor(i) { return left + i * band + band / 2; }
    function yFor(value) { return top + plotH - (int(value) / max) * plotH; }

    var body = yAxis({
      left: left, plotW: plotW, plotH: plotH, top: top, max: max, yFor: yFor,
      gridColor: "var(--grid-line-soft)", axisColor: "var(--grid-line)",
      labelColor: "var(--muted)", yTitle: spec.yTitle || "posts / day"
    });

    series.forEach(function (s) {
      var pts = dates.map(function (_, i) { return xFor(i).toFixed(1) + "," + yFor(s.values[i]).toFixed(1); });
      if (!pts.length) return;
      var areaPath = "M" + xFor(0).toFixed(1) + "," + (top + plotH) + " L" + pts.join(" L") +
        " L" + xFor(dates.length - 1).toFixed(1) + "," + (top + plotH) + " Z";
      body += tag("path", { d: areaPath, style: "fill:" + s.color, "fill-opacity": 0.12, stroke: "none" });
      body += tag("path", {
        d: "M" + pts.join(" L"), fill: "none",
        style: "stroke:" + s.color, "stroke-width": 1.8,
        "stroke-linejoin": "round", "stroke-linecap": "round"
      });
      // Markers only when the window is short enough not to turn into soup.
      if (dates.length <= 14) {
        dates.forEach(function (_, i) {
          if (!int(s.values[i])) return;
          body += tag("circle", { cx: xFor(i), cy: yFor(s.values[i]), r: 2.4, style: "fill:" + s.color });
        });
      }
    });

    body += highlightRect({ left: left, top: top, band: band, plotH: plotH });
    body += hitColumns({ dates: dates, xFor: xFor, band: band, top: top, plotH: plotH });
    body += xAxis({
      dates: dates, xFor: xFor, band: band, left: left, plotW: plotW,
      bottom: top + plotH, maxLabels: Math.max(3, Math.floor(plotW / 58)),
      labelColor: "var(--muted)", xTitle: spec.xTitle || "date (UTC)"
    });

    return svgDocument(width, height, spec.ariaLabel || "Line chart of daily volume by platform", body);
  }

  function emptyChartSvg(width, height, message) {
    var body = tag("rect", {
      x: 0.5, y: 0.5, width: width - 1, height: height - 1, rx: 8,
      style: "fill:var(--panel-2);stroke:var(--border)", "stroke-dasharray": "4 4"
    });
    body += tag("text", {
      x: width / 2, y: height / 2, fill: "var(--muted)", "text-anchor": "middle",
      style: CHART_FONT + ' font-size="11"'
    }, esc(message || "No data in this window"));
    return svgDocument(width, height, "Chart with no data", body);
  }

  global.BanRadarCharts = {
    esc: esc,
    fmtInt: fmtInt,
    tag: tag,
    svgDocument: svgDocument,
    axisMax: axisMax,
    renderStackedBars: renderStackedBars,
    renderProviderBars: renderProviderBars,
    renderPlatformLines: renderPlatformLines,
    emptyChartSvg: emptyChartSvg
  };
})(typeof globalThis !== "undefined" ? globalThis : this);
/* ==========================================================================
   Application: state, URL sharing, API client
   ========================================================================== */
(function (global) {
  "use strict";

  if (typeof document === "undefined" || !document.getElementById) return; // node: skip
  var C = global.BanRadarCharts;
  var esc = C.esc;

  /* Filter defaults. A filter equal to its default is omitted from the URL so
     shared links stay short and unambiguous. */
  var DEFAULTS = {
    platform: [], provider: "", category: [], ban_type: "", q: "",
    policy_rule: "", cause: "",
    research: false, hideIrrelevant: true, hideSamples: true, showDuplicates: false,
    range: "45", from: "", to: "", sort: "newest", limit: 50, offset: 0
  };

  var state = {
    meta: null,
    filters: Object.assign({}, DEFAULTS),
    stats: null,
    page: { total: 0, items: [], limit: 50, offset: 0 },
    loading: false,
    expanded: [],       // ids with the full text open
    retagOpen: [],      // ids with the re-tag editor open
    metaLoaded: false
  };

  /* ------------------------------------------------------------- DOM utils -- */

  function byId(id) { return document.getElementById(id); }

  function setBusy(button, busy, label) {
    if (!button) return;
    button.dataset.busy = busy ? "true" : "false";
    button.disabled = !!busy;
    var span = button.querySelector("span");
    if (span && label) span.textContent = label;
  }

  /* ------------------------------------------------------------ API client -- */
  /* Relative URLs only, so the dashboard works behind whatever host serves it. */

  function apiUrl(path, params) {
    var query = new URLSearchParams();
    Object.keys(params || {}).forEach(function (key) {
      var value = params[key];
      if (value === undefined || value === null || value === "") return;
      if (Array.isArray(value)) {
        value.forEach(function (item) { if (item) query.append(key, item); });
      } else {
        query.set(key, String(value));
      }
    });
    var qs = query.toString();
    return path + (qs ? "?" + qs : "");
  }

  function request(path, params, options) {
    var opts = Object.assign({ method: "GET", headers: { Accept: "application/json" } }, options || {});
    if (opts.body) {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(opts.body);
    }
    return fetch(apiUrl(path, opts.method === "GET" ? params : null), opts)
      .then(function (response) {
        return response.text().then(function (text) {
          var payload = null;
          try { payload = text ? JSON.parse(text) : null; } catch (err) { payload = null; }
          if (!response.ok) {
            var message = (payload && payload.error) || ("HTTP " + response.status + " " + response.statusText);
            var error = new Error(message);
            error.status = response.status;
            throw error;
          }
          if (payload === null) throw new Error("Malformed JSON from " + path);
          return payload;
        });
      });
  }

  /** Translate the in-memory filter object into /api/posts query params. */
  function postParams() {
    var f = state.filters;
    var params = {
      // Only one platform is ever meaningful: the contract documents `platform`
      // as a single value, so sending both chips would just mean "no filter".
      platform: f.platform.length === 1 ? f.platform[0] : null,
      provider: f.provider || null,
      category: f.category,
      ban_type: f.ban_type || null,
      policy_rule: f.policy_rule || null,
      cause: f.cause || null,
      q: f.q || null,
      research: f.research ? 1 : null,
      samples: f.hideSamples ? 0 : null,
      // API contract: irrelevant=0 hides irrelevant posts; absent means "show all".
      irrelevant: f.hideIrrelevant ? 0 : null,
      duplicates: f.showDuplicates ? 1 : null,
      sort: f.sort,
      limit: f.limit,
      offset: f.offset || null
    };
    if (f.range === "custom" && (f.from || f.to)) {
      params.date_from = f.from || null;
      params.date_to = f.to || null;
    } else if (f.range !== "all") {
      params.days = f.range;
    }
    return params;
  }

  /** Same filters, minus pagination/sort, for /api/stats so charts follow them. */
  function statsParams() {
    var params = postParams();
    delete params.sort;
    delete params.limit;
    delete params.offset;
    if (state.filters.range !== "custom" && state.filters.range !== "all") {
      params.days = state.filters.range;
    }
    return params;
  }

  /* -------------------------------------------------------- URL <-> filters -- */

  function readFiltersFromUrl() {
    var query = new URLSearchParams(window.location.search);
    var list = function (key) {
      return (query.get(key) || "").split(",").map(function (s) { return s.trim(); }).filter(Boolean);
    };
    var out = Object.assign({}, DEFAULTS);
    out.platform = list("platform").filter(function (p) { return p === "reddit" || p === "x"; });
    out.provider = query.get("provider") || "";
    out.category = list("category");
    out.ban_type = query.get("ban_type") || "";
    out.policy_rule = query.get("policy_rule") || "";
    out.cause = query.get("cause") || "";
    out.q = query.get("q") || "";
    out.research = query.get("research") === "1";
    out.hideIrrelevant = query.get("irrelevant") !== "1";
    out.hideSamples = query.get("samples") !== "1";
    out.showDuplicates = query.get("duplicates") === "1";
    out.sort = ["newest", "oldest", "engagement", "confidence"].indexOf(query.get("sort")) >= 0
      ? query.get("sort") : "newest";
    var limit = parseInt(query.get("limit") || "", 10);
    out.limit = [25, 50, 100, 200].indexOf(limit) >= 0 ? limit : 50;
    var offset = parseInt(query.get("offset") || "", 10);
    out.offset = Number.isFinite(offset) && offset > 0 ? offset : 0;

    var from = query.get("from") || "", to = query.get("to") || "";
    if (/^\d{4}-\d{2}-\d{2}$/.test(from) || /^\d{4}-\d{2}-\d{2}$/.test(to)) {
      out.range = "custom";
      out.from = from;
      out.to = to;
    } else {
      var days = query.get("days");
      out.range = ["7", "30", "45", "90", "all"].indexOf(days) >= 0 ? days : DEFAULTS.range;
    }
    return out;
  }

  function writeFiltersToUrl() {
    var f = state.filters;
    var query = new URLSearchParams();
    if (f.platform.length) query.set("platform", f.platform.join(","));
    if (f.provider) query.set("provider", f.provider);
    if (f.category.length) query.set("category", f.category.join(","));
    if (f.ban_type) query.set("ban_type", f.ban_type);
    if (f.policy_rule) query.set("policy_rule", f.policy_rule);
    if (f.cause) query.set("cause", f.cause);
    if (f.q) query.set("q", f.q);
    if (f.research) query.set("research", "1");
    if (!f.hideIrrelevant) query.set("irrelevant", "1");
    if (!f.hideSamples) query.set("samples", "1");
    if (f.showDuplicates) query.set("duplicates", "1");
    if (f.range === "custom") {
      if (f.from) query.set("from", f.from);
      if (f.to) query.set("to", f.to);
    } else if (f.range !== DEFAULTS.range) {
      query.set("days", f.range);
    }
    if (f.sort !== DEFAULTS.sort) query.set("sort", f.sort);
    if (f.limit !== DEFAULTS.limit) query.set("limit", String(f.limit));
    if (f.offset) query.set("offset", String(f.offset));

    var url = window.location.pathname + (query.toString() ? "?" + query.toString() : "") +
      window.location.hash;
    try {
      // file:// has an opaque origin, where replaceState throws. Sharing then
      // degrades to "current page only", which is acceptable.
      window.history.replaceState({ filters: f }, "", url);
    } catch (err) { /* not shareable from file:// — ignore */ }
  }

  /* ------------------------------------------------------------- toasts etc -- */

  var toastTimer = null;

  function toast(message, tone) {
    var box = byId("toast");
    if (!box) return;
    box.dataset.tone = tone || "info";
    box.textContent = message;
    box.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () { box.hidden = true; }, tone === "error" ? 7000 : 3200);
  }

  function showBanner(title, text, tone) {
    var banner = byId("banner");
    byId("banner-title").textContent = title;
    byId("banner-text").textContent = text;
    banner.dataset.tone = tone || "error";
    banner.hidden = false;
  }

  function hideBanner() { byId("banner").hidden = true; }

  function handleApiError(error) {
    var offline = !error || error.name === "TypeError" || /fetch/i.test(String(error.message));
    if (window.location.protocol === "file:") {
      showBanner("Opened from disk — the API is not reachable",
        "This page needs the Python server. Run " +
        "`python3 run.py serve` (or `python3 tools/mock_server.py`) and open " +
        "http://127.0.0.1:8099/ instead. Everything else on the page still works.", "warn");
      return;
    }
    if (offline) {
      showBanner("Ban Radar API unreachable",
        "Could not reach the local API. Start the server, then retry: " +
        (error && error.message ? error.message : "network error"));
    } else {
      showBanner("Request failed (" + (error.status || "?") + ")", String(error.message || error));
    }
  }

  global.BanRadarApp = {
    state: state,
    DEFAULTS: DEFAULTS,
    request: request,
    apiUrl: apiUrl,
    postParams: postParams,
    statsParams: statsParams,
    readFiltersFromUrl: readFiltersFromUrl,
    writeFiltersToUrl: writeFiltersToUrl,
    toast: toast,
    showBanner: showBanner,
    hideBanner: hideBanner,
    handleApiError: handleApiError,
    byId: byId,
    setBusy: setBusy
  };
})(typeof globalThis !== "undefined" ? globalThis : this);

/* ==========================================================================
   Application: filter controls, overview cards
   ========================================================================== */
(function (global) {
  "use strict";

  if (typeof document === "undefined" || !document.getElementById) return;
  var A = global.BanRadarApp;
  var C = global.BanRadarCharts;
  var state = A.state;
  var esc = C.esc;

  /** "Weapons / bioweapons / dual-use" -> "Weapons". Keeps chips usable. */
  function shortLabel(label) {
    var first = String(label || "").split("/")[0].trim();
    return first || label;
  }

  function categoryLabel(slug) {
    if (!state.meta) return slug;
    var row = state.meta.categories.filter(function (c) { return c.slug === slug; })[0];
    return row ? row.label : slug;
  }

  /* --------------------------------------------------- build filter controls */

  function buildFilterControls() {
    var providerSelect = byIdSafe("filter-provider");
    providerSelect.innerHTML = '<option value="">All providers</option>' +
      state.meta.providers.map(function (p) {
        return '<option value="' + esc(p.slug) + '">' +
          esc(p.display) + (p.count ? " (" + p.count + ")" : "") + "</option>";
      }).join("");

    byIdSafe("filter-bantype").innerHTML = '<option value="">All ban types</option>' +
      state.meta.ban_types.map(function (b) {
        return '<option value="' + esc(b.slug) + '">' + esc(b.label) + "</option>";
      }).join("");

    byIdSafe("filter-category").innerHTML = state.meta.categories.map(function (c) {
      return '<button type="button" class="chip-toggle chip-cat" data-category="' + esc(c.slug) +
        '" aria-pressed="false" title="' + esc(c.label) + '">' +
        esc(shortLabel(c.label)) + '<span class="chip-count" data-count="' + esc(c.slug) + '"></span></button>';
    }).join("");
  }

  function byIdSafe(id) {
    var node = document.getElementById(id);
    if (!node) throw new Error("missing element #" + id);
    return node;
  }

  /** Push the filter object into the DOM (used after URL read and after clear). */
  function syncControls() {
    var f = state.filters;
    Array.prototype.forEach.call(document.querySelectorAll("[data-platform]"), function (button) {
      button.setAttribute("aria-pressed", f.platform.indexOf(button.dataset.platform) >= 0 ? "true" : "false");
    });
    Array.prototype.forEach.call(document.querySelectorAll("[data-category]"), function (button) {
      button.setAttribute("aria-pressed", f.category.indexOf(button.dataset.category) >= 0 ? "true" : "false");
    });
    byIdSafe("filter-provider").value = f.provider;
    byIdSafe("filter-bantype").value = f.ban_type;
    byIdSafe("filter-range").value = f.range;
    byIdSafe("custom-dates").hidden = f.range !== "custom";
    byIdSafe("filter-from").value = f.from;
    byIdSafe("filter-to").value = f.to;
    byIdSafe("filter-sort").value = f.sort;
    byIdSafe("filter-limit").value = String(f.limit);
    if (byIdSafe("filter-q").value !== f.q) byIdSafe("filter-q").value = f.q;
    byIdSafe("toggle-research").checked = f.research;
    byIdSafe("toggle-irrelevant").checked = f.hideIrrelevant;
    byIdSafe("toggle-duplicates").checked = f.showDuplicates;
    updateCategoryCounts();
  }

  /** Category chip counts follow the current stats payload. */
  function updateCategoryCounts() {
    var counts = {};
    if (state.stats) {
      state.stats.by_category.forEach(function (row) { counts[row.slug] = row.count; });
    }
    Array.prototype.forEach.call(document.querySelectorAll("[data-count]"), function (node) {
      var count = counts[node.dataset.count];
      node.textContent = count ? String(count) : "";
    });
  }

  /** Human-readable description of the active filters, for the summary line. */
  function describeFilters() {
    var f = state.filters;
    var parts = [];
    if (f.platform.length) parts.push("platform " + f.platform.join("+"));
    if (f.provider) {
      var row = state.meta ? state.meta.providers.filter(function (p) { return p.slug === f.provider; })[0] : null;
      parts.push("provider " + (row ? row.display : f.provider));
    }
    if (f.category.length) {
      parts.push("categor" + (f.category.length > 1 ? "ies" : "y") + " " +
        f.category.map(shortLabel).join("+"));
    }
    if (f.ban_type) {
      var bt = state.meta ? state.meta.ban_types.filter(function (b) { return b.slug === f.ban_type; })[0] : null;
      parts.push("ban type " + (bt ? bt.label : f.ban_type));
    }
    if (f.policy_rule) {
      parts.push("policy clause " + (A.policyRuleLabel ? A.policyRuleLabel(f.policy_rule) : f.policy_rule));
    }
    if (f.cause) {
      var causeLabel = f.cause;
      (A.getCauses ? A.getCauses() : []).forEach(function (c) {
        if (c.id === f.cause) causeLabel = c.label;
      });
      parts.push("cause: " + causeLabel);
    }
    if (f.research) parts.push("research-relevant only");
    if (!f.hideIrrelevant) parts.push("irrelevant shown");
    if (!f.hideSamples) parts.push("sample fixtures shown");
    if (f.showDuplicates) parts.push("duplicates shown");
    if (f.q) parts.push('search "' + f.q + '"');
    parts.push(f.range === "custom"
      ? "range " + (f.from || "…") + " → " + (f.to || "…")
      : (f.range === "all" ? "all time" : "last " + f.range + " days"));
    return parts;
  }

  function renderFilterSummary(total) {
    var node = byIdSafe("filter-summary");
    var parts = describeFilters();
    if (state.stats) {
      var scope = state.stats.totals.posts;
      node.innerHTML = "<b>" + C.fmtInt(scope) + "</b> post" + (scope === 1 ? "" : "s") +
        " match &mdash; " + esc(parts.join(" · "));
    } else {
      node.textContent = "Filters: " + parts.join(" · ");
    }
    void total;
  }

  /* --------------------------------------------------------- overview cards */

  function renderCards() {
    var stats = state.stats;
    if (!stats) return;
    var totals = stats.totals;
    var set = function (id, value) { var n = byIdSafe(id); if (n) n.textContent = C.fmtInt(value); };
    set("card-posts", totals.posts);
    set("card-7d", totals.last_7d);
    set("card-research", totals.research_relevant);
    set("card-dupes", totals.duplicates);
    set("card-irrelevant", totals.irrelevant);

    var share = totals.posts ? Math.round((totals.research_relevant / totals.posts) * 100) : 0;
    var researchNote = byIdSafe("card-research-note");
    if (researchNote) {
      researchNote.textContent = totals.posts ? share + "% of matching posts" : "reason is AI research";
    }
    var dupNote = byIdSafe("card-dupes-note");
    if (dupNote) dupNote.textContent = state.filters.showDuplicates ? "shown in the table" : "hidden by the dedupe toggle";
    var platformNote = byIdSafe("card-posts-note");
    if (platformNote) {
      platformNote.textContent = "reddit " + C.fmtInt(totals.by_platform.reddit || 0) +
        " · x " + C.fmtInt(totals.by_platform.x || 0);
    }
  }

  /* ------------------------------------------------- last run + source health */

  /** Parse an API timestamp; append Z only when the server omitted the zone. */
  function parseIso(value) {
    if (!value) return null;
    var text = String(value).replace(" ", "T");
    if (!/(Z|[+-]\d{2}:?\d{2})$/.test(text)) text += "Z";
    var date = new Date(text);
    return isNaN(date.getTime()) ? null : date;
  }

  function ageFromIso(isoString) {
    var then = parseIso(isoString);
    if (!isoString) return "never";
    if (!then) return "unknown";
    var seconds = Math.max(0, (Date.now() - then.getTime()) / 1000);
    if (seconds < 90) return "just now";
    if (seconds < 5400) return Math.round(seconds / 60) + "m ago";
    if (seconds < 129600) return Math.round(seconds / 3600) + "h ago";
    return Math.round(seconds / 86400) + "d ago";
  }

  function renderRunStatus() {
    var stats = state.stats;
    var pill = byIdSafe("last-run-status");
    var value = byIdSafe("last-run");
    if (!stats) return;
    var run = stats.last_run;
    if (!run) {
      value.textContent = "no cycle recorded";
      pill.textContent = "idle";
      pill.className = "pill pill-muted";
      return;
    }
    var when = parseIso(run.ts_utc);
    value.textContent = ageFromIso(run.ts_utc) + " · " +
      (when ? when.toISOString().slice(0, 16).replace("T", " ") + "Z" : run.ts_utc);
    var status = String(run.status || "unknown");
    pill.textContent = status + (run.duration_s ? " · " + Math.round(run.duration_s) + "s" : "");
    pill.className = "pill " + (status === "ok" ? "pill-ok" : status === "running" ? "pill-run" : "pill-bad");
    pill.title = run.error ? String(run.error) : "run #" + run.id + " (" + run.kind + ")";

    // One compact pill per source (not per scope) so the header stays one line;
    // the per-scope detail lives in the tooltip.
    var host = byIdSafe("source-health");
    var rows = stats.source_status || [];
    if (!rows.length) { host.innerHTML = ""; return; }
    var aggregated = {};
    rows.forEach(function (row) {
      var key = row.source || "unknown";
      var entry = aggregated[key] || (aggregated[key] = { scopes: 0, posts: 0, failed: 0, detail: [] });
      entry.scopes += 1;
      entry.posts += Number(row.posts) || 0;
      if (row.ok === false) entry.failed += 1;
      entry.detail.push(row.scope + (row.ok === false ? " — last fetch failed" : "") +
        " · " + (Number(row.posts) || 0) + " posts · updated " + ageFromIso(row.updated_utc));
    });
    host.innerHTML = Object.keys(aggregated).map(function (key) {
      var entry = aggregated[key];
      var cls = entry.failed === entry.scopes ? "bad" : (entry.failed ? "warn" : "ok");
      return '<span class="source-dot" data-state="' + cls + '" title="' +
        esc(key + " · " + entry.detail.join("\n")) + '"><i></i>' + esc(key) +
        ' <span class="source-dot-num">' + entry.scopes + "</span></span>";
    }).join("");
  }

  A.buildFilterControls = buildFilterControls;
  A.syncControls = syncControls;
  A.renderCards = renderCards;
  A.renderRunStatus = renderRunStatus;
  A.renderFilterSummary = renderFilterSummary;
  A.shortLabel = shortLabel;
  A.categoryLabel = categoryLabel;
  A.describeFilters = describeFilters;
  A.ageFromIso = ageFromIso;
  A.byIdSafe = byIdSafe;
})(typeof globalThis !== "undefined" ? globalThis : this);

/* ==========================================================================
   Application: charts (specs -> SVG strings -> mounted inline)
   ========================================================================== */
(function (global) {
  "use strict";

  if (typeof document === "undefined" || !document.getElementById) return;
  var A = global.BanRadarApp;
  var C = global.BanRadarCharts;
  var state = A.state;
  var esc = C.esc;

  var CATEGORY_COLORS = ["--cat-1", "--cat-2", "--cat-3", "--cat-4", "--cat-5", "--cat-6"];
  var TOP_N = 6;

  function chartWidth(node) {
    var width = node.clientWidth || (node.getBoundingClientRect ? node.getBoundingClientRect().width : 0);
    return Math.max(280, Math.round(width || 640));
  }

  function tipNode() { return document.getElementById("chart-tip"); }

  function tipShow(clientX, clientY, html) {
    var tip = tipNode();
    if (!tip) return;
    tip.innerHTML = html;
    tip.hidden = false;
    var box = tip.getBoundingClientRect();
    var x = Math.min(Math.max(8, clientX + 14), Math.max(8, window.innerWidth - box.width - 8));
    var y = clientY + 16;
    if (y + box.height > window.innerHeight - 8) y = clientY - box.height - 12;
    tip.style.left = Math.round(x) + "px";
    tip.style.top = Math.round(Math.max(8, y)) + "px";
  }

  function tipHide() {
    var tip = tipNode();
    if (tip) tip.hidden = true;
  }

  function tipRow(color, label, value, muted) {
    return '<div class="tip-row"><i style="background:' + color + '"></i>' +
      esc(label) + "<span>" + C.fmtInt(value) + "</span></div>" +
      (muted ? '<div class="tip-muted">' + esc(muted) + "</div>" : "");
  }

  /* ------------------------------------------------------------- chart specs */

  /** Top 6 categories by window total, everything else aggregated into "other". */
  function volumeSpec(stats) {
    var trend = (stats && stats.trend) || {};
    var dates = trend.dates || [];
    var byCat = trend.by_category || {};
    var slugs = Object.keys(byCat);
    var totals = slugs.map(function (slug) {
      var total = 0;
      byCat[slug].forEach(function (v) { total += Number(v) || 0; });
      return { slug: slug, total: total };
    }).sort(function (a, b) { return b.total - a.total || a.slug.localeCompare(b.slug); });

    var top = totals.slice(0, TOP_N);
    var rest = totals.slice(TOP_N);
    var series = top.map(function (row, index) {
      return {
        key: row.slug,
        label: A.shortLabel(A.categoryLabel(row.slug)),
        color: "var(" + CATEGORY_COLORS[index % CATEGORY_COLORS.length] + ")",
        values: byCat[row.slug] || dates.map(function () { return 0; })
      };
    });
    if (rest.length) {
      series.push({
        key: "__other",
        label: "everything else (" + rest.length + ")",
        color: "var(--cat-other)",
        values: dates.map(function (_, i) {
          var total = 0;
          rest.forEach(function (row) { total += Number((byCat[row.slug] || [])[i]) || 0; });
          return total;
        })
      });
    }

    var peak = 0, peakIndex = -1, grand = 0;
    dates.forEach(function (_, i) {
      var dayTotal = 0;
      series.forEach(function (s) { dayTotal += Number(s.values[i]) || 0; });
      grand += dayTotal;
      if (dayTotal > peak) { peak = dayTotal; peakIndex = i; }
    });

    return {
      dates: dates,
      series: series,
      summary: dates.length
        ? "peak " + C.fmtInt(peak) + "/day on " + dates[peakIndex] + " · " + C.fmtInt(grand) + " tagged posts in window"
        : "no posts in this window",
      aria: "Stacked bar chart of daily post volume by category. Peak " + peak +
        " per day on " + (dates[peakIndex] || "n/a") + ", " + grand + " tagged posts in total."
    };
  }

  function providerSpec(stats) {
    var rows = ((stats && stats.by_provider) || []).map(function (row) {
      return { slug: row.slug, label: row.display, value: Number(row.count) || 0 };
    }).sort(function (a, b) { return b.value - a.value || a.label.localeCompare(b.label); });

    var shown = rows.slice(0, 12);
    var tail = rows.slice(12);
    if (tail.length) {
      shown.push({
        slug: "__rest",
        label: tail.length + " more providers",
        value: tail.reduce(function (acc, r) { return acc + r.value; }, 0)
      });
    }
    var total = rows.reduce(function (acc, r) { return acc + r.value; }, 0);
    return {
      rows: shown,
      total: total,
      providers: rows.length,
      summary: rows.length
        ? rows.length + " provider" + (rows.length === 1 ? "" : "s") + " · top " + rows[0].label +
          " " + C.fmtInt(rows[0].value)
        : "no providers in this window",
      aria: "Horizontal bar chart of posts by provider. " + (shown[0]
        ? "Largest is " + shown[0].label + " with " + shown[0].value + "." : "No data.")
    };
  }

  function platformSpec(stats) {
    var trend = (stats && stats.trend) || {};
    var byPlatform = trend.by_platform || {};
    var labels = {};
    ((state.meta && state.meta.platforms) || []).forEach(function (p) { labels[p.slug] = p.label; });
    var colors = { reddit: "var(--platform-reddit)", x: "var(--platform-x)" };
    var slugs = Object.keys(byPlatform).sort();
    var series = slugs.map(function (slug) {
      return {
        key: slug,
        label: labels[slug] || slug,
        color: colors[slug] || "var(--accent)",
        values: byPlatform[slug] || (trend.dates || []).map(function () { return 0; })
      };
    });
    var totals = {};
    series.forEach(function (s) {
      totals[s.key] = s.values.reduce(function (acc, v) { return acc + (Number(v) || 0); }, 0);
    });
    var dates = trend.dates || [];
    return {
      dates: dates,
      series: series,
      summary: series.length
        ? series.map(function (s) { return s.label + " " + C.fmtInt(totals[s.key]); }).join(" · ")
        : "no posts in this window",
      aria: "Line chart of daily post volume by platform. " +
        series.map(function (s) { return s.label + " " + totals[s.key]; }).join(", ") + "."
    };
  }

  /* ---------------------------------------------------------------- legends */

  function renderLegend(hostId, items, onPick) {
    var host = document.getElementById(hostId);
    if (!host) return;
    host.innerHTML = items.map(function (item) {
      var interactive = !!item.slug && !!onPick;
      var tag = interactive ? "button" : "span";
      var attrs = interactive
        ? 'type="button" class="legend-item" data-slug="' + esc(item.slug) + '"'
        : 'class="legend-item"';
      return "<" + tag + " " + attrs + ' data-dim="' + (item.dim ? "true" : "false") + '">' +
        '<i style="background:' + item.color + '"></i>' + esc(item.label) +
        ' <span class="legend-num">' + C.fmtInt(item.value) + "</span></" + tag + ">";
    }).join("");
    if (onPick) {
      host.onclick = function (event) {
        var button = event.target.closest("[data-slug]");
        if (button) onPick(button.dataset.slug);
      };
    }
  }

  function toggleCategoryFilter(slug) {
    var list = state.filters.category.slice();
    var at = list.indexOf(slug);
    if (at >= 0) list.splice(at, 1); else list.push(slug);
    state.filters.category = list;
    state.filters.offset = 0;
    if (A.applyFilters) A.applyFilters();
  }

  /* ----------------------------------------------------------- chart mounting */

  function mount(containerId, svg, model, summaryId, aria) {
    var node = document.getElementById(containerId);
    if (!node) return null;
    node.innerHTML = svg;
    node.setAttribute("aria-label", aria || "");
    node._model = model;
    if (summaryId) {
      var sub = document.getElementById(summaryId);
      if (sub) sub.textContent = model.summary;
    }
    return node;
  }

  /**
   * @param {boolean} force re-draw even when the container width is unchanged.
   *        Filter changes must force, because the numbers moved, not the box.
   */
  function renderCharts(force) {
    if (!state.stats) return;
    if (force) {
      ["chart-volume", "chart-provider", "chart-platform"].forEach(function (id) {
        var node = document.getElementById(id);
        if (node) node._w = null;
      });
    }
    var vol = volumeSpec(state.stats);
    var prov = providerSpec(state.stats);
    var plat = platformSpec(state.stats);

    var volumeHost = document.getElementById("chart-volume");
    if (volumeHost && (volumeHost._w !== chartWidth(volumeHost) || !volumeHost.firstChild)) {
      volumeHost._w = chartWidth(volumeHost);
      mount("chart-volume", C.renderStackedBars({
        width: volumeHost._w, height: 210, dates: vol.dates, series: vol.series,
        yTitle: "posts / day", xTitle: "date (UTC)",
        ariaLabel: vol.aria, emptyMessage: "No posts in this window"
      }), {
        kind: "columns", dates: vol.dates, series: vol.series,
        tip: function (i) {
          var rows = vol.series.map(function (s) {
            return tipRow(s.color, s.label, s.values[i]);
          }).join("");
          var total = vol.series.reduce(function (acc, s) { return acc + (Number(s.values[i]) || 0); }, 0);
          return '<span class="tip-title">' + esc(vol.dates[i]) + "</span>" + rows +
            '<div class="tip-row"><i style="background:var(--border-strong)"></i>total' +
            "<span>" + C.fmtInt(total) + "</span></div>";
        }
      }, "chart-volume-summary", vol.aria);

      renderLegend("chart-volume-legend", vol.series.map(function (s) {
        var total = s.values.reduce(function (acc, v) { return acc + (Number(v) || 0); }, 0);
        return {
          slug: s.key === "__other" ? null : s.key,
          label: s.label, color: s.color, value: total,
          dim: state.filters.category.length > 0 && s.key !== "__other" &&
            state.filters.category.indexOf(s.key) < 0
        };
      }), toggleCategoryFilter);
    }

    var provHost = document.getElementById("chart-provider");
    if (provHost && (provHost._w !== chartWidth(provHost) || !provHost.firstChild)) {
      provHost._w = chartWidth(provHost);
      mount("chart-provider", C.renderProviderBars({
        width: provHost._w, rows: prov.rows, xTitle: "posts",
        ariaLabel: prov.aria, emptyMessage: "No providers in this window"
      }), {
        kind: "rows",
        rows: prov.rows,
        tip: function (i) {
          var row = prov.rows[i];
          var share = prov.total ? Math.round((row.value / prov.total) * 100) : 0;
          return '<span class="tip-title">' + esc(row.label) + "</span>" +
            tipRow("var(--accent)", "posts", row.value) +
            '<div class="tip-muted">' + share + "% of " + C.fmtInt(prov.total) + " in window</div>";
        }
      }, "chart-provider-summary", prov.aria);
    }

    var platHost = document.getElementById("chart-platform");
    if (platHost && (platHost._w !== chartWidth(platHost) || !platHost.firstChild)) {
      platHost._w = chartWidth(platHost);
      // Match the neighbouring panel's height so the two charts share a row
      // without leaving a block of dead space under the shorter one.
      var providerSvg = document.querySelector("#chart-provider svg");
      var providerHeight = providerSvg ? (parseInt(providerSvg.getAttribute("height"), 10) || 0) : 0;
      mount("chart-platform", C.renderPlatformLines({
        width: platHost._w, height: Math.max(180, providerHeight), dates: plat.dates, series: plat.series,
        yTitle: "posts / day", xTitle: "date (UTC)",
        ariaLabel: plat.aria, emptyMessage: "No posts in this window"
      }), {
        kind: "columns", dates: plat.dates, series: plat.series,
        tip: function (i) {
          var rows = plat.series.map(function (s) {
            return tipRow(s.color, s.label, s.values[i]);
          }).join("");
          var total = plat.series.reduce(function (acc, s) { return acc + (Number(s.values[i]) || 0); }, 0);
          return '<span class="tip-title">' + esc(plat.dates[i]) + "</span>" + rows +
            '<div class="tip-row"><i style="background:var(--border-strong)"></i>total' +
            "<span>" + C.fmtInt(total) + "</span></div>";
        }
      }, "chart-platform-summary", plat.aria);

      renderLegend("chart-platform-legend", plat.series.map(function (s) {
        return {
          slug: null, label: s.label, color: s.color,
          value: s.values.reduce(function (acc, v) { return acc + (Number(v) || 0); }, 0)
        };
      }), null);
    }
  }

  /* -------------------------------------------------------------- interaction */

  function highlight(node, index) {
    var svg = node.querySelector("svg");
    if (!svg) return;
    var marker = svg.querySelector("[data-day='" + index + "']");
    var hl = svg.querySelector(".chart-hl");
    if (!marker || !hl) return;
    hl.setAttribute("x", marker.getAttribute("x"));
    hl.setAttribute("width", marker.getAttribute("width"));
    hl.setAttribute("opacity", "1");
  }

  function clearHighlight(node) {
    var svg = node.querySelector("svg");
    if (!svg) return;
    var hl = svg.querySelector(".chart-hl");
    if (hl) hl.setAttribute("opacity", "0");
  }

  function attachChartInteraction() {
    ["chart-volume", "chart-provider", "chart-platform"].forEach(function (id) {
      var node = document.getElementById(id);
      if (!node) return;
      node.addEventListener("mousemove", function (event) {
        var model = node._model;
        if (!model) return;
        var target = event.target.closest ? event.target.closest("[data-day],[data-row]") : null;
        if (!target) { tipHide(); clearHighlight(node); return; }
        var index = target.hasAttribute("data-row")
          ? Number(target.getAttribute("data-row"))
          : Number(target.getAttribute("data-day"));
        if (!Number.isFinite(index)) return;
        node.dataset.cursor = String(index);
        tipShow(event.clientX, event.clientY, model.tip(index));
        if (model.kind === "columns") highlight(node, index);
      });
      node.addEventListener("mouseleave", function () { tipHide(); clearHighlight(node); });
      node.addEventListener("keydown", function (event) {
        var model = node._model;
        if (!model || (event.key !== "ArrowLeft" && event.key !== "ArrowRight")) return;
        var count = model.kind === "rows" ? model.rows.length : (model.dates || []).length;
        if (!count) return;
        var current = Number(node.dataset.cursor || "0");
        var next = event.key === "ArrowRight" ? current + 1 : current - 1;
        next = Math.max(0, Math.min(count - 1, next));
        event.preventDefault();
        node.dataset.cursor = String(next);
        var marker = node.querySelector(model.kind === "rows"
          ? "[data-row='" + next + "']" : "[data-day='" + next + "']");
        var box = (marker || node).getBoundingClientRect();
        tipShow(box.left + box.width / 2, box.top + Math.min(box.height, 40), model.tip(next));
        if (model.kind === "columns") highlight(node, next);
      });
      node.addEventListener("blur", function () { tipHide(); clearHighlight(node); });
    });
  }

  var scheduleRender = function () {};

  function observeResize() {
    // Re-rendering changes the SVG height, which re-triggers the observer; the
    // debounce plus a settled height keeps that to a couple of iterations.
    var rerender = function () {
      if (state.stats) renderCharts(true);
    };
    var debounced = (function () {
      var timer = null;
      return function () { clearTimeout(timer); timer = setTimeout(rerender, 140); };
    })();
    window.addEventListener("resize", debounced);
    if (typeof window.ResizeObserver === "function") {
      var host = document.querySelector(".charts");
      if (host) {
        var observer = new window.ResizeObserver(debounced);
        observer.observe(host);
      }
    }
    scheduleRender = debounced;
  }

  A.renderCharts = renderCharts;
  A.attachChartInteraction = attachChartInteraction;
  A.observeResize = observeResize;
  A.scheduleChartRender = function () { scheduleRender(); };
  A.toggleCategoryFilter = toggleCategoryFilter;
  A.chartWidth = chartWidth;
  A.tipHide = tipHide;
})(typeof globalThis !== "undefined" ? globalThis : this);

/* ==========================================================================
   Application: post table + per-row re-tag editor
   ========================================================================== */
(function (global) {
  "use strict";

  if (typeof document === "undefined" || !document.getElementById) return;
  var A = global.BanRadarApp;
  var C = global.BanRadarCharts;
  var state = A.state;
  var esc = C.esc;

  var EXTERNAL_ICON = '<svg class="ext-icon" viewBox="0 0 16 16" aria-hidden="true" focusable="false">' +
    '<path d="M9 3h4v4M13 3 7.5 8.5M11.5 9.5V13h-8V5h3.5" fill="none" stroke="currentColor" ' +
    'stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/></svg>';

  function catColor(index) {
    return "var(--cat-" + ((index % 6) + 1) + ")";
  }

  function findPost(id) {
    return state.page.items.filter(function (p) { return p.id === id; })[0] || null;
  }

  function engagementLine(post) {
    if (post.platform === "x") {
      return {
        main: C.fmtInt(post.likes || 0) + " likes",
        sub: C.fmtInt(post.reposts || 0) + " reposts"
      };
    }
    return {
      main: C.fmtInt(post.score || 0) + " upvotes",
      sub: C.fmtInt(post.num_comments || 0) + " comments"
    };
  }

  /* --------------------------------------------------------------- row HTML */

  function rowHtml(post) {
    var expanded = state.expanded.indexOf(post.id) >= 0;
    var engagement = engagementLine(post);
    var confidence = Math.max(0, Math.min(1, Number(post.confidence) || 0));

    var badges = [];
    badges.push('<span class="badge badge-platform-' + esc(post.platform === "x" ? "x" : "reddit") + '">' +
      esc(post.platform_label) + "</span>");
    badges.push('<span class="badge badge-provider" title="' + esc((post.providers || []).join(", ")) + '">' +
      esc(post.provider_display) + "</span>");
    if (post.duplicate) {
      var dupTitle = post.dup_of ? "Near-duplicate of post #" + post.dup_of : "Duplicate of an earlier post";
      if (post.similarity) dupTitle += " · similarity " + Math.round(post.similarity * 100) + "%";
      badges.push('<span class="badge badge-dup" title="' + esc(dupTitle) + '">dup ×' +
        esc(post.dup_count || 1) + "</span>");
    }
    if (post.research_relevant) {
      badges.push('<span class="badge badge-research" title="Research-relevant: the stated reason involves AI ' +
        "research, capability or methodology (score " + (Number(post.research_score) || 0).toFixed(2) + ')">' +
        "research</span>");
    }
    if (post.override) {
      var note = post.override.note ? " — " + post.override.note : "";
      badges.push('<span class="badge badge-manual" title="Manually tagged' + esc(note) + '">✎ tagged</span>');
    }
    if (post.irrelevant) {
      badges.push('<span class="badge badge-irrelevant" title="Marked irrelevant / false positive">irrelevant</span>');
    }

    var cats = post.categories || [];
    var shown = cats.slice(0, 3);
    var chips = shown.map(function (slug, index) {
      var label = (post.category_labels || [])[index] || slug;
      return '<span class="cat-chip" title="' + esc(label) + '"><i style="background:' +
        catColor(index) + '"></i>' + esc(A.shortLabel(label)) + "</span>";
    });
    if (cats.length > shown.length) {
      chips.push('<span class="cat-chip cat-chip-more" title="' +
        esc(cats.slice(shown.length).join(", ")) + '">+' + (cats.length - shown.length) + "</span>");
    }

    var terms = (post.matched_terms || []).slice(0, 4).map(function (term) {
      return '<span class="term">' + esc(term) + "</span>";
    }).join("");

    var classifier = post.classifier === "manual"
      ? "manual override"
      : (post.classifier === "llm" ? "llm · " + (post.classifier_model || "?") : "keyword scorer");

    return '' +
      '<tr class="post-row" data-id="' + esc(post.id) + '" data-expanded="' + (expanded ? "true" : "false") + '">' +
        '<td class="c-main" data-label="Post">' +
          '<a class="row-title" href="' + esc(post.url) + '" target="_blank" rel="noopener noreferrer">' +
            esc(post.title) + EXTERNAL_ICON + "</a>" +
          '<span class="sr-only"> (opens ' + esc(post.platform_label) + " in a new tab)</span>" +
          '<div class="badges">' + badges.join("") + "</div>" +
          '<p class="snippet">' + esc(post.snippet || "") + "</p>" +
          '<div class="fulltext"' + (expanded ? "" : " hidden") + ">" + esc(post.text || post.snippet || "") + "</div>" +
          '<div class="row-meta">' +
            '<button type="button" class="linkbtn" data-act="expand" aria-expanded="' + (expanded ? "true" : "false") + '">' +
              (expanded ? "Hide full text" : "Show full text") + "</button>" +
            '<span class="mono">#' + esc(post.id) + "</span>" +
            '<span class="mono">' + esc(post.external_id) + "</span>" +
            (post.community ? '<span class="mono">' + esc(post.community) + "</span>" : "") +
          "</div>" +
        "</td>" +
        '<td data-label="Categories"><div class="cat-chips">' + (chips.join("") ||
          '<span class="cat-chip cat-chip-more">uncategorised</span>') + "</div></td>" +
        '<td data-label="Ban type"><span class="bt-chip bt-' + esc(post.ban_type) + '" title="' +
          esc(post.ban_type_label) + '">' + esc(post.ban_type_label) + "</span></td>" +
        '<td data-label="When"><span class="when-main">' + esc(post.created_local || post.created_ts) + "</span>" +
          '<span class="when-sub">' + esc(post.age_human || "") + " · UTC " + esc(String(post.created_ts || "").slice(11, 16)) + "</span></td>" +
        '<td data-label="Engagement"><span class="eng-main">' + esc(engagement.main) + "</span>" +
          '<span class="eng-sub">' + esc(engagement.sub) + "</span>" +
          '<span class="conf" title="Classifier confidence"><span class="conf-track"><span class="conf-fill" data-low="' +
            (confidence < 0.6 ? "true" : "false") + '" style="width:' + Math.round(confidence * 100) + '%"></span></span>' +
            '<span class="conf-num">' + Math.round(confidence * 100) + "%</span></span></td>" +
        '<td data-label="Reason"><span class="reason-text">' + esc(post.reason_summary || "") + "</span>" +
          (terms ? '<div class="reason-terms">' + terms + "</div>" : "") +
          '<span class="eng-sub mono">' + esc(classifier) + "</span></td>" +
        '<td class="c-act"><button type="button" class="btn btn-sm" data-act="retag" aria-expanded="false" ' +
          'aria-label="Re-tag post #' + esc(post.id) + '">Re-tag</button></td>' +
      "</tr>" +
      '<tr class="detail-row" data-id="' + esc(post.id) + '" hidden><td colspan="7"></td></tr>';
  }

  /* --------------------------------------------------------- re-tag editor */

  function retagHtml(post) {
    var override = post.override || {};
    var currentCats = post.categories || [];
    var boxes = (state.meta ? state.meta.categories : []).map(function (cat) {
      var checked = currentCats.indexOf(cat.slug) >= 0;
      return '<label class="retag-check" data-current="' + (checked ? "true" : "false") + '">' +
        '<input type="checkbox" name="categories" value="' + esc(cat.slug) + '"' +
        (checked ? " checked" : "") + "> " +
        '<span class="retag-check-label">' + esc(cat.label) + "</span></label>";
    }).join("");

    var banOptions = ['<option value="">follow the model (' + esc(post.ban_type_label) + ")</option>"].concat(
      (state.meta ? state.meta.ban_types : []).map(function (bt) {
        return '<option value="' + esc(bt.slug) + '"' +
          (post.ban_type === bt.slug ? " selected" : "") + ">" + esc(bt.label) + "</option>";
      })
    ).join("");

    var noteId = "note-" + post.id;
    var overrideNote = override.note
      ? '<p class="override-note"><strong>Current note:</strong> ' + esc(override.note) +
        (override.updated_utc ? " <span class=\"retag-hint\">(" + esc(override.updated_utc) + ")</span>" : "") + "</p>"
      : "";

    return '' +
      '<form class="retag" data-id="' + esc(post.id) + '">' +
        '<div class="retag-col">' +
          '<p class="retag-legend">Categories' +
            (override.categories ? ' <span class="retag-hint">(overridden)</span>' : "") + "</p>" +
          '<div class="retag-cats">' + boxes + "</div>" +
          '<p class="retag-hint">Untick everything to fall back to the model&rsquo;s categories.</p>' +
        "</div>" +
        '<div class="retag-col">' +
          '<p class="retag-legend">Ban type</p>' +
          '<label class="sr-only" for="ban-' + esc(post.id) + '">Ban type</label>' +
          '<select class="input" id="ban-' + esc(post.id) + '" name="ban_type">' + banOptions + "</select>" +
          '<label class="retag-check"><input type="checkbox" name="irrelevant"' +
            (post.irrelevant ? " checked" : "") + '> <span class="retag-check-label">Mark irrelevant</span></label>' +
          '<label class="sr-only" for="' + esc(noteId) + '">Note</label>' +
          '<textarea class="input retag-note" id="' + esc(noteId) + '" name="note" ' +
            'placeholder="Why? e.g. &quot;actually a rate limit, not a ban&quot;"></textarea>' +
          overrideNote +
          '<div class="retag-actions">' +
            '<button type="submit" class="btn btn-sm btn-primary">Save override</button>' +
            '<button type="button" class="btn btn-sm" data-act="clear-override"' +
              (post.override ? "" : " disabled") + ">Clear override</button>" +
            '<span class="retag-state" role="status"></span>' +
          "</div>" +
        "</div>" +
      "</form>";
  }

  /* ------------------------------------------------------- table rendering */

  function showSkeleton(on) {
    var host = A.byIdSafe("posts-loading");
    host.hidden = !on;
    if (on && !host.firstChild) {
      var row = '<div class="skeleton-row"><div class="sk-col">' +
        '<div class="sk-bar tall" style="width:62%"></div><div class="sk-bar" style="width:88%"></div>' +
        '<div class="sk-bar" style="width:44%"></div></div>' +
        '<div class="sk-col"><div class="sk-bar" style="width:70%"></div><div class="sk-bar" style="width:50%"></div></div>' +
        '<div class="sk-col"><div class="sk-bar" style="width:60%"></div><div class="sk-bar" style="width:80%"></div></div>' +
        '<div class="sk-col"><div class="sk-bar" style="width:55%"></div><div class="sk-bar" style="width:35%"></div></div></div>';
      host.innerHTML = row.repeat(6);
    }
    A.byIdSafe("posts-table").hidden = on;
    if (on) A.byIdSafe("empty-state").hidden = true;
  }

  function renderEmptyState() {
    var host = A.byIdSafe("empty-state");
    var filtersActive = typeof A.hasActiveFilters === "function" ? A.hasActiveFilters() : false;
    var title = A.byIdSafe("empty-title");
    var text = A.byIdSafe("empty-text");
    var actions = A.byIdSafe("empty-actions");

    if (filtersActive) {
      title.textContent = "No posts match these filters";
      text.textContent = "Nothing in the current window matches. Try widening the date range, clearing the " +
        "category chips, or turning the duplicates toggle on.";
      actions.innerHTML = '<button type="button" class="btn btn-sm" data-act="clear-filters">Clear filters</button>' +
        '<button type="button" class="btn btn-sm" data-act="widen-range">Widen to 90 days</button>';
    } else {
      title.textContent = "No posts collected yet";
      text.textContent = "Ban Radar has not stored any ban reports. Run an ingest cycle to pull from the " +
        "configured subreddits and X queries — or check that the sources in config.yaml are enabled.";
      actions.innerHTML = '<button type="button" class="btn btn-sm btn-primary" data-act="ingest">Ingest now</button>';
    }
    host.hidden = false;
  }

  function renderTable() {
    var body = A.byIdSafe("posts-tbody");
    var items = state.page.items || [];
    if (!items.length) {
      body.innerHTML = "";
      A.byIdSafe("posts-table").hidden = true;
      renderEmptyState();
      return;
    }
    A.byIdSafe("empty-state").hidden = true;
    A.byIdSafe("posts-table").hidden = false;
    body.innerHTML = items.map(rowHtml).join("");
    // Re-open anything that was open before the re-render.
    state.retagOpen.forEach(function (id) {
      var detail = body.querySelector('tr.detail-row[data-id="' + id + '"]');
      var post = A.findPost(id);
      if (!detail || !post) return;
      detail.firstElementChild.innerHTML = A.retagHtml(post);
      detail.hidden = false;
      var button = body.querySelector('tr.post-row[data-id="' + id + '"] [data-act="retag"]');
      if (button) button.setAttribute("aria-expanded", "true");
    });
  }

  /** Re-render a single row in place so open editors keep their DOM state. */
  function updateRow(id) {
    var post = findPost(id);
    var row = document.querySelector('tr.post-row[data-id="' + id + '"]');
    if (!post || !row) return;
    var scratch = document.createElement("tbody");
    scratch.innerHTML = rowHtml(post);
    var fresh = scratch.firstElementChild;
    fresh.dataset.expanded = row.dataset.expanded === "true" ? "true" : "false";
    row.replaceWith(fresh);
  }

  function renderPager() {
    var total = state.page.total || 0;
    var offset = state.page.offset || 0;
    var limit = state.page.limit || 50;
    var count = (state.page.items || []).length;
    var info = A.byIdSafe("pager-info");
    if (!total) {
      info.textContent = "No posts";
    } else {
      info.textContent = "Showing " + (offset + 1) + "–" + (offset + count) + " of " + C.fmtInt(total);
    }
    A.byIdSafe("btn-prev").disabled = offset <= 0;
    A.byIdSafe("btn-next").disabled = offset + count >= total;
    void limit;
  }

  A.rowHtml = rowHtml;
  A.retagHtml = retagHtml;
  A.showSkeleton = showSkeleton;
  A.renderTable = renderTable;
  A.renderEmptyState = renderEmptyState;
  A.updateRow = updateRow;
  A.renderPager = renderPager;
  A.findPost = findPost;
})(typeof globalThis !== "undefined" ? globalThis : this);

/* ==========================================================================
   Application: orchestration, events, ingest polling, theme, boot
   ========================================================================== */
(function (global) {
  "use strict";

  if (typeof document === "undefined" || !document.getElementById) return;
  var A = global.BanRadarApp;
  var C = global.BanRadarCharts;
  var state = A.state;
  var byId = A.byIdSafe;

  /* --------------------------------------------------------- filter changes */

  /** True when the user has narrowed things down (used to pick an empty state). */
  function hasActiveFilters() {
    var f = state.filters;
    return !!(f.platform.length || f.provider || f.category.length || f.ban_type || f.q ||
      f.policy_rule || f.cause || f.research || !f.hideIrrelevant || !f.hideSamples ||
      f.showDuplicates || f.range === "custom");
  }

  function setFilter(patch, keepOffset) {
    Object.assign(state.filters, patch || {});
    if (!keepOffset) state.filters.offset = 0;
    A.writeFiltersToUrl();
    refresh();
  }

  // Hooks other modules call after mutating state.filters themselves (the
  // chart legend and the category chips do exactly that).
  A.applyFilters = function () { setFilter({}); };

  /* --------------------------------------------------------------- fetching */

  var refreshQueued = false;

  function refresh() {
    if (state.loading) { refreshQueued = true; return; }
    state.loading = true;
    A.hideBanner();
    A.showSkeleton(true);
    byId("pager-info").textContent = "loading…";

    var metaJob = state.metaLoaded ? Promise.resolve(null) : A.request("/api/meta");
    Promise.all([
      metaJob,
      A.request("/api/stats", A.statsParams()),
      A.request("/api/posts", A.postParams())
    ]).then(function (results) {
      if (results[0]) {
        state.meta = results[0];
        state.metaLoaded = true;
        A.buildFilterControls();
      }
      state.stats = results[1];
      state.page = results[2] || { total: 0, items: [], limit: state.filters.limit, offset: 0 };

      // Filtering can leave an offset past the end of the result set; recover.
      if (!state.page.items.length && state.page.total > 0 && state.page.offset > 0) {
        state.filters.offset = 0;
        A.writeFiltersToUrl();
        return refresh();
      }

      state.loading = false;
      A.showSkeleton(false);
      A.syncControls();
      A.renderCards();
      A.renderRunStatus();
      A.renderFilterSummary(state.page.total);
      A.renderCharts(true);
      A.renderTable();
      A.renderPager();
      renderFooter();
    }).catch(function (error) {
      state.loading = false;
      A.showSkeleton(false);
      // Keep whatever is on screen readable instead of blanking the page.
      if (state.page.items && state.page.items.length) {
        A.renderTable();
        A.renderPager();
      } else {
        byId("posts-table").hidden = true;
        A.renderEmptyState();
      }
      A.handleApiError(error);
    }).then(function () {
      if (refreshQueued) { refreshQueued = false; refresh(); }
    });
  }

  function renderFooter() {
    var node = byId("footer-meta");
    if (!node || !state.stats) return;
    node.textContent = "stats generated " + (state.stats.generated_utc || "") + " · " +
      C.fmtInt(state.page.total) + " matching posts";
  }

  /** Cards/charts follow the classification, so re-poll stats after a re-tag. */
  var refreshStats = (function () {
    var timer = null;
    return function () {
      clearTimeout(timer);
      timer = setTimeout(function () {
        A.request("/api/stats", A.statsParams()).then(function (stats) {
          state.stats = stats;
          A.renderCards();
          A.renderRunStatus();
          A.renderFilterSummary(state.page.total);
          A.renderCharts(true);
          A.syncControls();
        }).catch(function () { /* the banner covers this */ });
      }, 400);
    };
  })();

  /* ------------------------------------------------------- re-tag mutations */

  function banLabel(slug) {
    var row = (state.meta && state.meta.ban_types || []).filter(function (b) { return b.slug === slug; })[0];
    return row ? row.label : slug;
  }

  function collectForm(form) {
    var categories = Array.prototype.map.call(
      form.querySelectorAll('input[name="categories"]:checked'),
      function (input) { return input.value; }
    );
    var note = (form.querySelector('input[name="note"], textarea[name="note"]') || { value: "" }).value.trim();
    return {
      // An empty category selection means "go back to the model", matching the
      // empty option in the ban-type select.
      categories: categories.length ? categories : null,
      ban_type: form.querySelector('[name="ban_type"]').value || null,
      irrelevant: !!form.querySelector('[name="irrelevant"]').checked,
      note: note || null
    };
  }

  /** Best-effort local application of an override, before the server confirms. */
  function applyOptimistic(post, payload) {
    var next = JSON.parse(JSON.stringify(post));
    var override = Object.assign({}, post.override || {});
    ["categories", "ban_type", "irrelevant", "note"].forEach(function (key) {
      if (payload[key] === null || payload[key] === undefined) delete override[key];
      else override[key] = payload[key];
    });
    override.updated_utc = new Date().toISOString().slice(0, 19) + "Z";
    next.override = Object.keys(override).length ? override : null;

    if (payload.categories) next.categories = payload.categories.slice();
    if (payload.ban_type) next.ban_type = payload.ban_type;
    if (payload.irrelevant !== null && payload.irrelevant !== undefined) next.irrelevant = !!payload.irrelevant;
    next.category_labels = next.categories.map(A.categoryLabel);
    next.ban_type_label = banLabel(next.ban_type);
    next.classifier = next.override ? "manual" : "llm";
    return next;
  }

  function editorState(id, status, message) {
    var row = document.querySelector('tr.detail-row[data-id="' + id + '"] .retag-state');
    if (!row) return;
    row.dataset.state = status;
    row.textContent = message;
  }

  function saveOverride(id) {
    var form = document.querySelector('form.retag[data-id="' + id + '"]');
    var post = A.findPost(id);
    if (!form || !post) return;
    var payload = collectForm(form);
    var snapshot = post;
    var index = state.page.items.indexOf(post);

    state.page.items[index] = applyOptimistic(post, payload);
    A.updateRow(id);
    editorState(id, "saving", "Saving…");

    A.request("/api/posts/" + id + "/tag", null, { method: "POST", body: payload })
      .then(function (updated) {
        if (index >= 0) state.page.items[index] = updated;
        A.updateRow(id);
        // Rebuild the editor from the server's answer so the "current" markers
        // and the note are authoritative.
        var detail = document.querySelector('tr.detail-row[data-id="' + id + '"]');
        if (detail) detail.firstElementChild.innerHTML = A.retagHtml(updated);
        editorState(id, "saved", "Saved");
        A.toast("Post #" + id + " re-tagged", "ok");
        refreshStats();
      })
      .catch(function (error) {
        if (index >= 0) state.page.items[index] = snapshot;
        A.updateRow(id);
        var detail = document.querySelector('tr.detail-row[data-id="' + id + '"]');
        if (detail) detail.firstElementChild.innerHTML = A.retagHtml(snapshot);
        editorState(id, "error", "Save failed: " + error.message);
        A.toast("Could not save the override — reverted. " + error.message, "error");
      });
  }

  function clearOverride(id) {
    var post = A.findPost(id);
    if (!post) return;
    var snapshot = post;
    var index = state.page.items.indexOf(post);
    var reverted = JSON.parse(JSON.stringify(post));
    reverted.override = null;
    reverted.classifier = "llm";
    state.page.items[index] = reverted;
    A.updateRow(id);
    editorState(id, "saving", "Clearing…");

    A.request("/api/posts/" + id + "/tag", null, { method: "DELETE" })
      .then(function (updated) {
        if (index >= 0) state.page.items[index] = updated;
        A.updateRow(id);
        var detail = document.querySelector('tr.detail-row[data-id="' + id + '"]');
        if (detail) detail.firstElementChild.innerHTML = A.retagHtml(updated);
        editorState(id, "saved", "Override cleared");
        A.toast("Manual override removed from post #" + id, "ok");
        refreshStats();
      })
      .catch(function (error) {
        if (index >= 0) state.page.items[index] = snapshot;
        A.updateRow(id);
        editorState(id, "error", "Could not clear: " + error.message);
        A.toast("Could not clear the override — reverted. " + error.message, "error");
      });
  }

  /* ------------------------------------------------------------ row actions */

  function toggleExpand(id, button) {
    var at = state.expanded.indexOf(id);
    var open = at < 0;
    if (open) state.expanded.push(id); else state.expanded.splice(at, 1);
    var row = document.querySelector('tr.post-row[data-id="' + id + '"]');
    if (!row) return;
    row.dataset.expanded = open ? "true" : "false";
    var full = row.querySelector(".fulltext");
    if (full) full.hidden = !open;
    button.setAttribute("aria-expanded", open ? "true" : "false");
    button.textContent = open ? "Hide full text" : "Show full text";
  }

  function toggleRetag(id, button) {
    var detail = document.querySelector('tr.detail-row[data-id="' + id + '"]');
    if (!detail) return;
    var open = detail.hidden;
    if (open && !detail.querySelector("form.retag")) {
      var post = A.findPost(id);
      if (!post) return;
      detail.firstElementChild.innerHTML = A.retagHtml(post);
    }
    detail.hidden = !open;
    button.setAttribute("aria-expanded", open ? "true" : "false");
    if (open) {
      var at = state.retagOpen.indexOf(id);
      if (at < 0) state.retagOpen.push(id);
      var focusable = detail.querySelector("input, select, textarea");
      if (focusable) focusable.focus();
    } else {
      var index = state.retagOpen.indexOf(id);
      if (index >= 0) state.retagOpen.splice(index, 1);
    }
  }

  /* ------------------------------------------------------------ ingest cycle */

  var ingestPollTimer = null;

  /**
   * Watch for the cycle we just started. `baseline` is the run that was newest
   * *before* the click: a server that answers "busy" forever, or that keeps
   * reporting some older run (an import, say) as `last_run`, must not be
   * mistaken for a cycle that finished successfully.
   */
  function pollRun(baseline) {
    clearTimeout(ingestPollTimer);
    var button = byId("btn-ingest");
    var deadline = Date.now() + 60000;
    var cutoff = new Date(Date.now() - 5000).toISOString(); // tolerate clock skew
    var step = function () {
      A.request("/api/stats", { days: state.filters.range === "custom" ? 45 : state.filters.range })
        .then(function (stats) {
          state.stats = stats;
          A.renderRunStatus();
          var run = stats.last_run || {};
          var isOurCycle = run.kind === "cycle" &&
            ((run.id || 0) > (baseline.id || 0) || String(run.ts_utc || "") >= cutoff);
          var settled = isOurCycle && run.status !== "running";
          if (!settled && Date.now() < deadline) {
            ingestPollTimer = setTimeout(step, 2500);
            return;
          }
          A.setBusy(button, false, "Ingest now");
          if (settled) {
            A.toast(run.status === "ok"
              ? "Ingest cycle finished" + (run.new ? " — " + run.new + " new posts" : "")
              : "Ingest cycle ended: " + (run.status || "unknown"), run.status === "ok" ? "ok" : "error");
          } else if (run.status === "running") {
            A.toast("Ingest is still running (started " + (run.ts_utc || "recently") + ") — check back shortly", "info");
          } else {
            A.toast("No new cycle showed up — the server may still be busy; refresh to check", "error");
          }
          refresh();
        })
        .catch(function (error) {
          A.setBusy(button, false, "Ingest now");
          A.toast("Lost the ingest cycle: " + error.message, "error");
        });
    };
    ingestPollTimer = setTimeout(step, 1500);
  }

  function ingestNow() {
    var button = byId("btn-ingest");
    var previous = (state.stats && state.stats.last_run) || {};
    var baseline = { id: previous.id || 0 };
    A.setBusy(button, true, "Ingesting…");
    A.request("/api/ingest", null, { method: "POST", body: { sources: ["reddit", "x"], classify: true } })
      .then(function (result) {
        if (result && result.status === "busy") {
          A.toast("A cycle is already running (since " + (result.running_since || "?") + ") — watching it", "info");
        } else {
          A.toast("Ingest cycle started");
        }
        pollRun(baseline);
      })
      .catch(function (error) {
        A.setBusy(button, false, "Ingest now");
        A.toast("Ingest failed: " + error.message, "error");
      });
  }

  /* ------------------------------------------------------------------ theme */

  var THEME_KEY = "banradar.theme";

  function storedTheme() {
    try { return window.localStorage.getItem(THEME_KEY); } catch (err) { return null; }
  }

  function systemTheme() {
    if (typeof window.matchMedia !== "function") return "light";
    return window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
  }

  function applyTheme(theme) {
    document.documentElement.setAttribute("data-theme", theme);
    try { window.localStorage.setItem(THEME_KEY, theme); } catch (err) { /* private mode */ }
    var button = byId("btn-theme");
    button.title = "Switch to " + (theme === "dark" ? "light" : "dark") + " theme";
    button.setAttribute("aria-label", button.title);
  }

  /* -------------------------------------------------------------- events */

  function wireEvents() {
    document.getElementById("filter-platform").addEventListener("click", function (event) {
      var button = event.target.closest("[data-platform]");
      if (!button) return;
      var slug = button.dataset.platform;
      var list = state.filters.platform.slice();
      var at = list.indexOf(slug);
      if (at >= 0) list.splice(at, 1); else list.push(slug);
      setFilter({ platform: list });
    });

    document.getElementById("filter-category").addEventListener("click", function (event) {
      var button = event.target.closest("[data-category]");
      if (button) A.toggleCategoryFilter(button.dataset.category);
    });

    byId("filter-provider").addEventListener("change", function (e) { setFilter({ provider: e.target.value }); });
    byId("filter-bantype").addEventListener("change", function (e) { setFilter({ ban_type: e.target.value }); });
    byId("filter-sort").addEventListener("change", function (e) { setFilter({ sort: e.target.value }); });
    byId("filter-range").addEventListener("change", function (e) {
      var range = e.target.value;
      var patch = { range: range };
      if (range === "custom" && !state.filters.from) {
        var to = new Date();
        var from = new Date(Date.now() - 13 * 86400000);
        patch.from = from.toISOString().slice(0, 10);
        patch.to = to.toISOString().slice(0, 10);
      }
      setFilter(patch);
    });
    byId("filter-from").addEventListener("change", function (e) { setFilter({ from: e.target.value, range: "custom" }); });
    byId("filter-to").addEventListener("change", function (e) { setFilter({ to: e.target.value, range: "custom" }); });
    byId("filter-limit").addEventListener("change", function (e) {
      setFilter({ limit: parseInt(e.target.value, 10) || 50 });
    });

    byId("toggle-research").addEventListener("change", function (e) { setFilter({ research: e.target.checked }); });
    byId("toggle-irrelevant").addEventListener("change", function (e) { setFilter({ hideIrrelevant: e.target.checked }); });
    byId("toggle-duplicates").addEventListener("change", function (e) { setFilter({ showDuplicates: e.target.checked }); });

    // Free text is debounced at 300ms per the contract.
    var search = byId("filter-q");
    var onSearch = (function () {
      var timer = null;
      return function () {
        clearTimeout(timer);
        var value = search.value;
        timer = setTimeout(function () { if (value !== state.filters.q) setFilter({ q: value }); }, 300);
      };
    })();
    search.addEventListener("input", onSearch);
    search.addEventListener("keydown", function (event) {
      if (event.key === "Enter") { event.preventDefault(); setFilter({ q: search.value }); }
      if (event.key === "Escape" && search.value) { search.value = ""; setFilter({ q: "" }); }
    });

    byId("btn-clear-filters").addEventListener("click", clearFilters);
    byId("btn-prev").addEventListener("click", function () {
      setFilter({ offset: Math.max(0, state.filters.offset - state.page.limit) }, true);
    });
    byId("btn-next").addEventListener("click", function () {
      setFilter({ offset: state.filters.offset + state.page.limit }, true);
    });
    byId("btn-refresh").addEventListener("click", function () { refresh(); });
    byId("btn-ingest").addEventListener("click", ingestNow);
    byId("btn-theme").addEventListener("click", function () {
      applyTheme(document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark");
    });
    byId("banner-dismiss").addEventListener("click", A.hideBanner);
    byId("banner-retry").addEventListener("click", function () { A.hideBanner(); refresh(); });

    var body = byId("posts-tbody");
    body.addEventListener("click", function (event) {
      var button = event.target.closest("[data-act]");
      if (!button) return;
      var row = button.closest("tr");
      if (!row || !row.dataset.id) return;
      var id = Number(row.dataset.id);
      if (button.dataset.act === "expand") toggleExpand(id, button);
      else if (button.dataset.act === "retag") toggleRetag(id, button);
      else if (button.dataset.act === "clear-override") clearOverride(id);
    });
    body.addEventListener("submit", function (event) {
      var form = event.target.closest("form.retag");
      if (!form) return;
      event.preventDefault();
      saveOverride(Number(form.dataset.id));
    });

    byId("empty-actions").addEventListener("click", function (event) {
      var button = event.target.closest("[data-act]");
      if (!button) return;
      if (button.dataset.act === "clear-filters") clearFilters();
      if (button.dataset.act === "widen-range") setFilter({ range: "90" });
      if (button.dataset.act === "ingest") ingestNow();
    });
  }

  function clearFilters() {
    state.filters = Object.assign({}, A.DEFAULTS, { limit: state.filters.limit });
    state.expanded = [];
    state.retagOpen = [];
    byId("filter-q").value = "";
    A.writeFiltersToUrl();
    refresh();
  }

  /* ------------------------------------------------------------------- boot */

  function boot() {
    var theme = storedTheme();
    if (theme === "dark" || theme === "light") applyTheme(theme);
    else applyTheme(systemTheme() === "dark" ? "dark" : "light");

    state.filters = A.readFiltersFromUrl();
    wireEvents();
    A.attachChartInteraction();
    A.observeResize();
    A.hasActiveFilters = hasActiveFilters;

    // Meta first so the controls exist before the first data render.
    A.request("/api/meta").then(function (meta) {
      state.meta = meta;
      state.metaLoaded = true;
      A.buildFilterControls();
      A.syncControls();
      refresh();
    }).catch(function (error) {
      // Nothing to show: say so, instead of leaving skeleton bars on screen.
      A.showSkeleton(false);
      A.renderEmptyState();
      A.handleApiError(error);
    });
  }

  // Exported so the feature IIFEs at the bottom of this file can hang work off
  // the refresh cycle without editing this closure.
  A.refresh = refresh;

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot);
  } else {
    boot();
  }
})(typeof globalThis !== "undefined" ? globalThis : this);

/* ==========================================================================
   Features layered on top of the core app: cause leaderboard, X strip,
   provider policy clauses.

   Each is its own IIFE. They talk to the core only through
   globalThis.BanRadarApp (A), which is how this file has always shared state
   across its closures — a direct reference to a sibling IIFE's local variable
   would be a ReferenceError.
   ========================================================================== */

/* ------------------------------------------------------ cause leaderboard */
(function (global) {
  "use strict";
  if (typeof document === "undefined" || !document.getElementById) return;
  var A = global.BanRadarApp;
  var C = global.BanRadarCharts || {};
  var esc = C.esc || function (v) { return String(v == null ? "" : v); };
  var fmtInt = C.fmtInt || function (v) { return String(Number(v) || 0); };

  var EXTERNAL_ICON = '<svg class="ext-icon" viewBox="0 0 16 16" aria-hidden="true" focusable="false">' +
    '<path d="M9 3h4v4M13 3 7.5 8.5M11.5 9.5V13h-8V5h3.5" fill="none" stroke="currentColor" ' +
    'stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/></svg>';

  /** Only http(s) URLs may reach an href: a stored "javascript:" string would run. */
  function safeHref(url) {
    var s = String(url == null ? "" : url).trim();
    if (!/^https?:\/\//i.test(s)) return "";
    return esc(s);
  }
  if (!A) return;

  var data = { causes: [], sample: {}, groups: [] };
  var group = "";

  A.getCauses = function () { return data.causes; };

  // Short labels on the row: long ones wrapped and doubled the row height.
  var LABELS = { enforcement: "Enforcement", task: "Task", policy: "Policy" };
  var HELP = {
    enforcement: "How it landed on you: quota, suspension, IP block…",
    task: "What you were doing when it happened",
    policy: "Which rule you tripped"
  };

  function params() {
    var win = A.byId("causes-window");
    var ban = A.byId("causes-banreports");
    var src = A.byId("causes-source");
    return {
      window: win ? win.value : null,
      ban_reports: ban && ban.checked ? 1 : null,
      source: src && src.value ? src.value : null
    };
  }

  function load() {
    A.request("/api/causes", params())
      .then(function (payload) {
        data = payload || { causes: [], sample: {} };
        render();
      })
      .catch(function () {
        var list = A.byId("causes-list");
        var empty = A.byId("causes-empty");
        if (list) list.innerHTML = "";
        if (empty) {
          empty.hidden = false;
          empty.textContent = "Cause leaderboard unavailable (is the API running?)";
        }
      });
  }

  function render() {
    var list = A.byId("causes-list");
    if (!list) return;
    var src = A.byId("causes-source");
    var empty = A.byId("causes-empty");
    var sub = A.byId("causes-sub");
    var foot = A.byId("causes-foot");
    var groupsEl = A.byId("causes-groups");

    var all = data.causes || [];
    if (!all.length) {
      list.innerHTML = "";
      list.hidden = true;
      if (groupsEl) groupsEl.innerHTML = "";
      if (empty) {
        empty.hidden = false;
        empty.textContent = "No causes attributed yet. Run an ingest cycle.";
      }
      if (foot) foot.textContent = "";
      return;
    }
    if (empty) empty.hidden = true;
    list.hidden = false;

    var sample = data.sample || {};
    if (sub) {
      sub.textContent =
        "Counting posts, not mentions — each cause counted once per post · " +
        Number(sample.attributed || 0) + " of " + Number(sample.posts || 0) +
        " stored posts attributed";
    }

    // The chip numbers total the rows below, so a post with two causes sits in
    // two of them. Say so, or they read as post counts and look wrong next to
    // the sample size in the subhead.
    var CHIP_NOTE = "attributions — a post with two causes counts in both";
    var totals = {};
    (data.groups || []).forEach(function (g) { totals[g.id] = Number(g.count || 0); });
    if (groupsEl) {
      var chips = [
        '<button type="button" class="chip' + (group === "" ? " is-on" : "") + '" data-cgroup="" ' +
          'title="' + esc(CHIP_NOTE) + '">' +
          "All " + fmtInt(all.reduce(function (a, c) { return a + Number(c.count || 0); }, 0)) +
        "</button>"
      ];
      Object.keys(totals).forEach(function (gid) {
        chips.push(
          '<button type="button" class="chip' + (group === gid ? " is-on" : "") +
          '" data-cgroup="' + esc(gid) + '" title="' +
            esc((HELP[gid] || "") + " · " + CHIP_NOTE) + '">' +
          esc(LABELS[gid] || gid) + " " + fmtInt(totals[gid]) + "</button>"
        );
      });
      groupsEl.innerHTML = chips.join("");
    }

    var shown = group ? all.filter(function (c) { return c.group === group; }) : all;
    var peak = shown.reduce(function (m, c) { return Math.max(m, Number(c.count || 0)); }, 0) || 1;

    list.innerHTML = shown.map(function (c, i) {
      var count = Number(c.count || 0);
      var pct = Math.round((count / peak) * 100);
      var plats = c.by_platform || {};
      var platBits = Object.keys(plats)
        .sort(function (a, b) { return plats[b] - plats[a]; })
        .map(function (k) { return k + " " + plats[k]; });

      var examples = (c.examples || []).slice(0, 3).map(function (p) {
        var href = safeHref(p.url);
        var title = p.title || "Post #" + p.id;
        var link = href
          ? '<a class="causes-ex-link" href="' + esc(href) + '" target="_blank" rel="noopener noreferrer">' +
              esc(title) + (EXTERNAL_ICON || "") + "</a>"
          : '<span class="causes-ex-link">' + esc(title) + "</span>";
        var terms = String(p.evidence || "").split(",").map(function (t) { return t.trim(); })
          .filter(Boolean).slice(0, 3).join(", ");
        var ev = terms
          ? '<span class="causes-ex-ev mono">\u201c' + esc(terms) + "\u201d</span>"
          : "";
        return '<li class="causes-ex">' + link + ev + "</li>";
      }).join("");

      return '<li class="causes-row">' +
        '<div class="causes-row-main">' +
          '<span class="causes-rank mono">' + (i + 1) + "</span>" +
          '<button type="button" class="causes-name" data-cause="' + esc(c.id) + '" ' +
            'title="Filter the report table to posts attributed to this cause">' +
            esc(c.label) + "</button>" +
          '<span class="causes-bar" aria-hidden="true"><span class="causes-bar-fill" style="width:' +
            pct + '%"></span></span>' +
          '<span class="causes-count mono">' + fmtInt(count) + "</span>" +
          '<span class="causes-share mono">' + (Number(c.share || 0) * 100).toFixed(1) + "%</span>" +
        "</div>" +
        '<div class="causes-row-meta">' +
          '<span class="causes-group-tag" data-group="' + esc(c.group) + '" title="' +
            esc(HELP[c.group] || "") + '">' + esc(LABELS[c.group] || c.group) + "</span>" +
          (c.sources && c.sources.length
            ? '<span class="causes-src" title="Which method attributed these posts">' +
                esc(c.sources.join(" + ")) + "</span>"
            : "") +
          (platBits.length
            ? '<span class="causes-plat mono">' + esc(platBits.join(" · ")) + "</span>" : "") +
          '<button type="button" class="linkbtn" data-cause="' + esc(c.id) +
            '" data-scroll="posts">See the ' + fmtInt(count) + " posts ↓</button>" +
        "</div>" +
        (examples ? '<ul class="causes-examples">' + examples + "</ul>" : "") +
        "</li>";
    }).join("");

    if (foot) {
      var srcNote = src && src.value
        ? "Showing " + (src.value === "model" ? "model" : "keyword") + " attributions only. "
        : "";
      foot.textContent =
        srcNote +
        "Counts are distinct posts, so a post with two causes counts in both rows and the column " +
        "exceeds the sample. Keyword counts quote the terms that matched; model counts are the " +
        "classifier's judgment. Enforcement = how it landed on you · Task = what you were doing · " +
        "Policy = which rule you tripped.";
    }
  }

  function drill(id) {
    var f = A.state.filters;
    f.cause = f.cause === id ? "" : id;
    f.offset = 0;
    A.writeFiltersToUrl();
    A.syncControls();
    A.refresh();
  }

  document.addEventListener("click", function (ev) {
    var el = ev.target && ev.target.closest ? ev.target : null;
    if (!el) return;
    var chip = el.closest("[data-cgroup]");
    if (chip) {
      group = chip.getAttribute("data-cgroup") || "";
      render();
      return;
    }
    var btn = el.closest("[data-cause]");
    if (btn) {
      drill(btn.getAttribute("data-cause"));
      if (btn.hasAttribute("data-scroll")) {
        var anchor = A.byId("posts");
        if (anchor && anchor.scrollIntoView) {
          anchor.scrollIntoView({ behavior: "smooth", block: "start" });
        }
      }
      return;
    }
    var toggle = el.closest("#causes-toggle");
    if (toggle) {
      var expanded = toggle.getAttribute("aria-expanded") !== "false";
      toggle.setAttribute("aria-expanded", expanded ? "false" : "true");
      var list = A.byId("causes-list");
      var groupsEl = A.byId("causes-groups");
      if (list) list.hidden = expanded;
      if (groupsEl) groupsEl.hidden = expanded;
      toggle.textContent = expanded ? "Show" : "Hide";
    }
  });

  var srcEl = A.byId("causes-source");
  if (srcEl) srcEl.addEventListener("change", load);
  var win = A.byId("causes-window");
  if (win) win.addEventListener("change", load);
  var ban = A.byId("causes-banreports");
  if (ban) ban.addEventListener("change", load);

  var coreRefresh = A.refresh;
  if (typeof coreRefresh === "function") {
    A.refresh = function () {
      var out = coreRefresh.apply(this, arguments);
      load();
      return out;
    };
  }
  load();
})(typeof globalThis !== "undefined" ? globalThis : this);

/* ----------------------------------------------------------- X tweet strip */
(function (global) {
  "use strict";
  if (typeof document === "undefined" || !document.getElementById) return;
  var A = global.BanRadarApp;
  var C = global.BanRadarCharts || {};
  var esc = C.esc || function (v) { return String(v == null ? "" : v); };
  var fmtInt = C.fmtInt || function (v) { return String(Number(v) || 0); };

  var EXTERNAL_ICON = '<svg class="ext-icon" viewBox="0 0 16 16" aria-hidden="true" focusable="false">' +
    '<path d="M9 3h4v4M13 3 7.5 8.5M11.5 9.5V13h-8V5h3.5" fill="none" stroke="currentColor" ' +
    'stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/></svg>';

  /** Only http(s) URLs may reach an href: a stored "javascript:" string would run. */
  function safeHref(url) {
    var s = String(url == null ? "" : url).trim();
    if (!/^https?:\/\//i.test(s)) return "";
    return esc(s);
  }
  if (!A) return;

  function load() {
    A.request("/api/posts", { platform: "x", limit: 12, sort: "newest" })
      .then(function (payload) {
        var items = (payload && payload.items) || [];
        var grid = A.byId("tweets-grid");
        var empty = A.byId("tweets-empty");
        var sub = A.byId("tweets-sub");
        if (!grid) return;
        if (!items.length) {
          grid.innerHTML = "";
          if (empty) empty.hidden = false;
          if (sub) sub.textContent = "none stored";
          return;
        }
        if (empty) empty.hidden = true;
        if (sub) sub.textContent = items.length + " most recent";
        grid.innerHTML = items.map(function (p) {
          var href = safeHref(p.url);
          var text = esc((p.title || p.snippet || "").slice(0, 320));
          var meta = [p.author, p.age_human].filter(Boolean).join(" · ");
          var stats = [];
          if (p.score) stats.push("▲ " + fmtInt(p.score));
          if (p.num_comments) stats.push(fmtInt(p.num_comments) + " 💬");
          var node = href
            ? '<a class="tweets-card" href="' + esc(href) + '" target="_blank" rel="noopener noreferrer">'
            : '<div class="tweets-card">';
          return node +
            '<p class="tweets-text">' + text + "</p>" +
            '<div class="tweets-meta">' +
              (meta ? '<span>' + esc(meta) + "</span>" : "") +
              (stats.length ? '<span class="tweets-stats mono">' + esc(stats.join(" · ")) + "</span>" : "") +
            "</div>" +
            (href ? "</a>" : "</div>");
        }).join("");
      })
      .catch(function () {
        var sub = A.byId("tweets-sub");
        if (sub) sub.textContent = "unavailable";
      });
  }

  document.addEventListener("click", function (ev) {
    var el = ev.target && ev.target.closest ? ev.target : null;
    if (!el) return;
    if (el.closest("#btn-filter-x")) {
      var f = A.state.filters;
      f.platform = ["x"];
      f.offset = 0;
      A.writeFiltersToUrl();
      A.syncControls();
      A.refresh();
      var anchor = A.byId("posts");
      if (anchor && anchor.scrollIntoView) anchor.scrollIntoView({ behavior: "smooth", block: "start" });
      return;
    }
    var toggle = el.closest("#tweets-toggle");
    if (toggle) {
      var expanded = toggle.getAttribute("aria-expanded") !== "false";
      toggle.setAttribute("aria-expanded", expanded ? "false" : "true");
      var grid = A.byId("tweets-grid");
      if (grid) grid.hidden = expanded;
      toggle.textContent = expanded ? "Show" : "Hide";
    }
  });

  var coreRefresh = A.refresh;
  if (typeof coreRefresh === "function") {
    A.refresh = function () {
      var out = coreRefresh.apply(this, arguments);
      load();
      return out;
    };
  }
  load();
})(typeof globalThis !== "undefined" ? globalThis : this);

/* ------------------------------------------------- provider policy clauses */
(function (global) {
  "use strict";
  if (typeof document === "undefined" || !document.getElementById) return;
  var A = global.BanRadarApp;
  var C = global.BanRadarCharts || {};
  var esc = C.esc || function (v) { return String(v == null ? "" : v); };
  var fmtInt = C.fmtInt || function (v) { return String(Number(v) || 0); };

  var EXTERNAL_ICON = '<svg class="ext-icon" viewBox="0 0 16 16" aria-hidden="true" focusable="false">' +
    '<path d="M9 3h4v4M13 3 7.5 8.5M11.5 9.5V13h-8V5h3.5" fill="none" stroke="currentColor" ' +
    'stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/></svg>';

  /** Only http(s) URLs may reach an href: a stored "javascript:" string would run. */
  function safeHref(url) {
    var s = String(url == null ? "" : url).trim();
    if (!/^https?:\/\//i.test(s)) return "";
    return esc(s);
  }
  if (!A) return;

  var rules = [];

  A.getPolicyRules = function () { return rules; };
  A.policyRuleLabel = function (id) {
    var hit = rules.filter(function (r) { return r.id === id; })[0];
    return hit ? hit.label || hit.id : id;
  };

  function params() {
    var f = A.state.filters;
    return {
      irrelevant: f.hideIrrelevant ? 0 : null,
      samples: f.hideSamples ? 0 : null,
      duplicates: f.showDuplicates ? 1 : null
    };
  }

  function load() {
    A.request("/api/policy", params())
      .then(function (payload) {
        rules = (payload && payload.items) || [];
        render();
      })
      .catch(function () {
        var list = A.byId("policy-list");
        var empty = A.byId("policy-empty");
        if (list) list.hidden = true;
        if (empty) {
          empty.hidden = false;
          empty.textContent = "Policy clauses unavailable (is the API running?)";
        }
      });
  }

  function render() {
    var list = A.byId("policy-list");
    if (!list) return;
    var empty = A.byId("policy-empty");
    var sub = A.byId("policy-sub");

    if (!rules.length) {
      list.innerHTML = "";
      list.hidden = true;
      if (empty) {
        empty.hidden = false;
        empty.textContent = "No policy clauses configured in config.yaml (policy_rules).";
      }
      if (sub) sub.textContent = "Add clauses to config.yaml to attribute refusals to a rule.";
      return;
    }
    if (empty) empty.hidden = true;

    var active = A.state.filters.policy_rule || "";
    var withHits = rules.filter(function (r) { return Number(r.count || 0) > 0; }).length;
    if (sub) {
      sub.textContent = rules.length + " clause" + (rules.length === 1 ? "" : "s") +
        " from observed system prompts · " + withHits + " with matching posts · click a clause to filter";
    }

    list.innerHTML = rules.map(function (rule) {
      var on = rule.id === active;
      var count = Number(rule.count || 0);
      var posts = rule.posts || [];
      var sourceHref = safeHref(rule.source_url);
      var sourceNode = rule.source
        ? (sourceHref
            ? '<a class="policy-source" href="' + esc(sourceHref) + '" target="_blank" rel="noopener noreferrer" ' +
                'title="View the source clause">' + esc(rule.source) + (EXTERNAL_ICON || "") + "</a>"
            : '<span class="policy-source">' + esc(rule.source) + "</span>")
        : "";

      var refs = "";
      if (posts.length) {
        var shown = posts.slice(0, 5);
        var items = shown.map(function (p) {
          var href = safeHref(p.url);
          var title = p.title || p.external_id || "Post #" + p.id;
          var link = href
            ? '<a class="policy-post-link" href="' + esc(href) + '" target="_blank" rel="noopener noreferrer">' +
                esc(title) + (EXTERNAL_ICON || "") + "</a>"
            : '<span class="policy-post-link">' + esc(title) + "</span>";
          var bits = [];
          if (p.community) bits.push(p.community);
          else if (p.platform_label) bits.push(p.platform_label);
          if (p.age_human) bits.push(p.age_human);
          if (p.is_sample) bits.push("sample");
          return '<li class="policy-post-item">' + link +
            (bits.length ? '<span class="policy-post-meta mono">' + esc(bits.join(" · ")) + "</span>" : "") +
            "</li>";
        }).join("");
        refs = '<div class="policy-refs">' +
          '<div class="policy-refs-head"><span>Referenced posts</span>' +
            '<button type="button" class="linkbtn" data-rule="' + esc(rule.id) + '">' +
              (on ? "Clear filter" : "Filter table ↓") + "</button></div>" +
          '<ul class="policy-posts">' + items + "</ul>" +
          (posts.length > shown.length
            ? '<button type="button" class="linkbtn policy-more-btn" data-rule="' + esc(rule.id) +
              '" data-scroll="posts">Show all ' + fmtInt(posts.length) + " in table ↓</button>"
            : "") +
          "</div>";
      }

      return '<li class="policy-item' + (on ? " is-active" : "") + '">' +
        '<button type="button" class="policy-name" data-rule="' + esc(rule.id) + '" ' +
          'title="Filter the table to posts hitting this clause">' + esc(rule.label) + "</button>" +
        '<div class="policy-meta">' +
          '<span class="policy-count mono">' + fmtInt(count) + "</span>" +
          (rule.provider_label ? "<span>" + esc(rule.provider_label) + "</span>" : "") +
          sourceNode +
        "</div>" +
        (rule.quote
          ? '<blockquote class="policy-quote">' + esc(String(rule.quote).slice(0, 300)) + "</blockquote>"
          : "") +
        refs +
        "</li>";
    }).join("");
  }

  document.addEventListener("click", function (ev) {
    var el = ev.target && ev.target.closest ? ev.target : null;
    if (!el) return;
    var btn = el.closest("[data-rule]");
    if (btn) {
      var id = btn.getAttribute("data-rule");
      var f = A.state.filters;
      f.policy_rule = f.policy_rule === id ? "" : id;
      f.offset = 0;
      A.writeFiltersToUrl();
      A.syncControls();
      A.refresh();
      if (btn.hasAttribute("data-scroll")) {
        var anchor = A.byId("posts");
        if (anchor && anchor.scrollIntoView) anchor.scrollIntoView({ behavior: "smooth", block: "start" });
      }
      return;
    }
    var toggle = el.closest("#policy-toggle");
    if (toggle) {
      var expanded = toggle.getAttribute("aria-expanded") !== "false";
      toggle.setAttribute("aria-expanded", expanded ? "false" : "true");
      var list = A.byId("policy-list");
      if (list) list.hidden = expanded;
      toggle.textContent = expanded ? "Show" : "Hide";
    }
  });

  var coreRefresh = A.refresh;
  if (typeof coreRefresh === "function") {
    A.refresh = function () {
      var out = coreRefresh.apply(this, arguments);
      load();
      return out;
    };
  }
  load();
})(typeof globalThis !== "undefined" ? globalThis : this);