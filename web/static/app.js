/* geo-analytics admin: small conveniences only. No requests to the server (HTMX does that).
   Every page works without this file. */
(function () {
  "use strict";
  var root = document.documentElement;
  root.classList.add("js");

  /* (1) Menu button: opens and closes the sidebar on a narrow screen. */
  function initMenu() {
    var button = document.querySelector(".menu-toggle");
    var sidebar = document.querySelector(".sidebar");
    if (!button || !sidebar) return;
    button.setAttribute("aria-expanded", "false");
    button.addEventListener("click", function () {
      var open = sidebar.classList.toggle("open");
      button.setAttribute("aria-expanded", open ? "true" : "false");
    });
  }

  /* (2) Copy buttons: <button data-copy="#id"> copies the value/text of the target. */
  function initCopy() {
    document.addEventListener("click", function (event) {
      var button = event.target.closest ? event.target.closest("[data-copy]") : null;
      if (!button) return;
      var target = document.querySelector(button.getAttribute("data-copy"));
      if (!target || !navigator.clipboard) return;
      var text = "value" in target && target.value !== undefined ? target.value : target.textContent;
      navigator.clipboard.writeText(text).then(function () {
        var old = button.getAttribute("data-label") || button.textContent;
        button.setAttribute("data-label", old);
        button.textContent = "Скопировано";
        clearTimeout(button._copyTimer);
        button._copyTimer = setTimeout(function () {
          button.textContent = old;
        }, 1000);
      });
    });
  }

  /* (3) Charts: window.gaChart(el, option). Colors come from CSS variables. */
  var charts = []; // {el, option, chart}

  function cssVar(name) {
    return getComputedStyle(root).getPropertyValue(name).trim();
  }

  // A string "var(--token)" anywhere in the option becomes the current value of that CSS variable
  // (so a series can take theme colors and still follow the light/dark switch on redraw).
  function resolveVars(value) {
    if (typeof value === "string") {
      var m = /^var\((--[\w-]+)\)$/.exec(value);
      return m ? cssVar(m[1]) : value;
    }
    if (Array.isArray(value)) return value.map(resolveVars);
    if (Object.prototype.toString.call(value) === "[object Object]") {
      var out = {};
      Object.keys(value).forEach(function (key) { out[key] = resolveVars(value[key]); });
      return out;
    }
    return value;
  }

  function themed(option) {
    option = resolveVars(option);
    var muted = cssVar("--text-muted");
    var border = cssVar("--border");
    function axis(a) {
      a = Object.assign({}, a);
      a.axisLabel = Object.assign({ color: muted }, a.axisLabel);
      a.axisLine = Object.assign({ lineStyle: { color: border } }, a.axisLine);
      a.splitLine = Object.assign({ lineStyle: { color: border } }, a.splitLine);
      return a;
    }
    var result = Object.assign({}, option);
    result.backgroundColor = "transparent";
    result.color = option.color || ["--accent", "--info", "--ok", "--warn", "--fail"].map(cssVar);
    result.textStyle = Object.assign({ color: muted }, option.textStyle);
    result.legend = option.legend && Object.assign({ textStyle: { color: muted } }, option.legend);
    ["xAxis", "yAxis"].forEach(function (key) {
      if (!option[key]) return;
      result[key] = Array.isArray(option[key]) ? option[key].map(axis) : axis(option[key]);
    });
    return result;
  }

  function draw(item) {
    if (item.chart) item.chart.dispose();
    var height = item.el.getAttribute("data-height");
    if (height) item.el.style.height = height + "px";
    item.chart = echarts.init(item.el);
    item.chart.setOption(themed(item.option));
  }

  window.gaChart = function (el, option) {
    if (!el || typeof echarts === "undefined") return null;
    var item = { el: el, option: option, chart: null };
    charts.push(item);
    draw(item);
    return item.chart;
  };

  window.addEventListener("resize", function () {
    charts.forEach(function (item) {
      if (item.chart) item.chart.resize();
    });
  });
  if (window.matchMedia) {
    window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", function () {
      charts.forEach(draw);
    });
  }

  /* (4) Anchor tabs: highlight the tab whose section is on screen. */
  function initTabs() {
    var tabs = document.querySelectorAll('.tabs a.tab[href^="#"]');
    if (!tabs.length || !("IntersectionObserver" in window)) return;
    var seen = {};
    var observer = new IntersectionObserver(
      function (entries) {
        entries.forEach(function (e) {
          seen[e.target.id] = e.isIntersecting;
        });
        var first = null;
        tabs.forEach(function (tab) {
          var id = tab.getAttribute("href").slice(1);
          if (!first && seen[id]) first = tab;
        });
        if (!first) return;
        tabs.forEach(function (tab) {
          tab.classList.toggle("current", tab === first);
        });
      },
      { rootMargin: "0px 0px -60% 0px" }
    );
    tabs.forEach(function (tab) {
      var section = document.getElementById(tab.getAttribute("href").slice(1));
      if (section) observer.observe(section);
    });
  }

  document.addEventListener("DOMContentLoaded", function () {
    initMenu();
    initCopy();
    initTabs();
  });
})();
