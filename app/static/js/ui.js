// 共用的介面小功能：上傳區顯示選到的檔案、拖曳提示；外觀設定即時套用。
(function () {
  "use strict";
  var root = document.documentElement;
  root.classList.add("js");

  // 上傳區：檔案 input 蓋在整個區塊上（可點也可拖曳），選好後列出檔名
  document.querySelectorAll(".dropzone").forEach(function (zone) {
    var input = zone.querySelector("input[type=file]");
    if (!input) return;
    var picked = document.createElement("span");
    picked.className = "picked";
    picked.setAttribute("aria-live", "polite");
    zone.appendChild(picked);
    input.addEventListener("change", function () {
      var files = Array.prototype.slice.call(input.files || []);
      zone.classList.toggle("has-files", files.length > 0);
      // 選好檔案還沒送出：提示要按哪個按鈕，並把那個按鈕亮起來（選檔案和上傳是兩個動作）
      var form = zone.closest("form");
      var submit = form && form.querySelector("button[type=submit]:not([formaction])");
      var anyFiles = form ? Array.prototype.some.call(form.querySelectorAll("input[type=file]"),
        function (i) { return i.files && i.files.length; }) : files.length > 0;
      if (submit) submit.classList.toggle("ready", !!anyFiles);
      if (!files.length) { picked.textContent = ""; return; }
      var names = files.slice(0, 3).map(function (f) { return f.webkitRelativePath || f.name; });
      picked.textContent = "已選 " + files.length + " 個檔案：" + names.join("、") + (files.length > 3 ? "…" : "")
        + (submit ? "（還沒上傳，請按「" + submit.textContent.trim() + "」）" : "");
    });
    ["dragenter", "dragover"].forEach(function (type) {
      input.addEventListener(type, function () { zone.classList.add("dragging"); });
    });
    ["dragleave", "drop"].forEach(function (type) {
      input.addEventListener(type, function () { zone.classList.remove("dragging"); });
    });
  });

  // 同一頁另一個表單選了檔案還沒上傳，就按了別的表單（例如評分標準頁按「儲存」）：先問一下，避免以為已經上傳
  document.addEventListener("submit", function (event) {
    var pending = 0;
    document.querySelectorAll("form").forEach(function (other) {
      if (other === event.target) return;
      other.querySelectorAll(".dropzone input[type=file]").forEach(function (i) { pending += (i.files || []).length; });
    });
    if (pending && !window.confirm("你選了 " + pending + " 個檔案還沒上傳，送出後要重新選。確定先送出這個表單嗎？")) {
      event.preventDefault();
    }
  }, true);

  // 網址的 #錨點 指到可展開的區塊（例如 #new-course、#settings）時自動展開
  function openTarget() {
    var id = decodeURIComponent(location.hash.slice(1));
    var el = id && document.getElementById(id);
    if (el && el.tagName === "DETAILS") {
      el.open = true;
      var field = el.querySelector("input:not([type=hidden]), textarea");
      if (field) field.focus({ preventScroll: true });
    }
  }
  window.addEventListener("hashchange", openTarget);
  openTarget();

  // 表格搜尋：<input data-filter="表格 id"> 依文字篩選列
  document.querySelectorAll("input[data-filter]").forEach(function (input) {
    var table = document.getElementById(input.getAttribute("data-filter"));
    if (!table) return;
    var rows = Array.prototype.slice.call(table.tBodies[0].rows);
    var card = table.closest(".card");
    var none = card && card.querySelector(".filter-empty");
    input.addEventListener("input", function () {
      var q = input.value.trim().toLowerCase();
      var shown = 0;
      rows.forEach(function (row) {
        var hit = !q || row.textContent.toLowerCase().indexOf(q) >= 0;
        row.hidden = !hit;
        if (hit) shown++;
      });
      if (none) none.hidden = shown > 0;
    });
  });

  // 外觀：選了就套用到畫面並存起來
  var form = document.getElementById("appearance-form");
  if (form) {
    var status = document.getElementById("appearance-status");
    form.addEventListener("change", function (event) {
      var input = event.target;
      if (input.name === "theme") {
        root.setAttribute("data-theme", input.value);
        var meta = document.querySelector('meta[name="color-scheme"]');
        var dark = (form.getAttribute("data-dark") || "").split(",");
        if (meta) meta.setAttribute("content", dark.indexOf(input.value) >= 0 ? "dark" : "light");
      } else if (input.name === "size") {
        root.setAttribute("data-size", input.value);
      } else {
        return;
      }
      var body = new URLSearchParams(new FormData(form));
      fetch(form.action, { method: "POST", body: body, headers: { "X-Requested-With": "fetch" }, credentials: "same-origin" })
        .then(function (response) { status.textContent = response.ok ? "已套用並儲存。" : "儲存失敗，請按「套用」。"; })
        .catch(function () { status.textContent = "儲存失敗，請按「套用」。"; });
    });
  }
})();

// 名單框的「從 Excel 匯入」：檔案送到伺服器讀出名單，填進名單框讓助教檢查
(function () {
  document.querySelectorAll("[data-roster-import]").forEach(function (box) {
    var form = box.closest("form");
    var textarea = form && form.querySelector('textarea[name="roster"]');
    var input = box.querySelector('input[type="file"]');
    var status = box.querySelector('[role="status"]');
    if (!textarea || !input) return;
    box.hidden = false;
    input.addEventListener("change", function () {
      var file = input.files && input.files[0];
      if (!file) return;
      if (textarea.value.trim() && !window.confirm("名單框已經有內容，要換成檔案裡的名單嗎？")) {
        input.value = "";
        return;
      }
      var body = new FormData();
      body.append("file", file);
      status.textContent = "讀取中…";
      fetch("/roster/extract", { method: "POST", body: body, headers: { "X-Requested-With": "fetch" }, credentials: "same-origin" })
        .then(function (response) { return response.json(); })
        .then(function (data) {
          if (data.error) { status.textContent = data.error; return; }
          textarea.value = data.text;
          status.textContent = "讀到 " + data.count + " 位學生，請檢查後再儲存。" + (data.warning ? " " + data.warning : "");
        })
        .catch(function () { status.textContent = "讀取失敗，請改用複製貼上。"; })
        .then(function () { input.value = ""; });
    });
  });
})();

// 分頁標籤（作業頁）：用網址的 #區塊 決定顯示哪一頁，原本指到 #grading、#students、#settings 等的連結都能用；
// 沒有 JavaScript 時全部區塊照常顯示，標籤就是一般的跳轉連結。
(function () {
  "use strict";
  var bar = document.querySelector("[data-tabs]");
  if (!bar) return;
  var tabs = Array.prototype.slice.call(bar.querySelectorAll("[role=tab]"));
  var panels = tabs.map(function (tab) { return document.getElementById(tab.getAttribute("aria-controls")); });

  function show(name) {
    tabs.forEach(function (tab, i) {
      var on = panels[i].getAttribute("data-tab-panel") === name;
      tab.setAttribute("aria-selected", on ? "true" : "false");
      tab.tabIndex = on ? 0 : -1;
      panels[i].hidden = !on;
    });
  }

  // 找出 #id 所在的分頁；回傳 [分頁名稱, 目標元素]
  function locate(id) {
    var el = id && document.getElementById(id);
    var panel = el && el.closest("[data-tab-panel]");
    return panel ? [panel.getAttribute("data-tab-panel"), el] : null;
  }

  function go(id, scroll) {
    var found = locate(id);
    if (!found) return false;
    show(found[0]);
    var el = found[1];
    if (el.tagName === "DETAILS") el.open = true;
    if (scroll) {
      // 指到整個分頁（例如 #grading）時捲到標籤列，指到分頁裡的某一塊（例如 #settings）時捲到那一塊
      var whole = el.id === found[0] || el.matches("[data-tab-panel] > section:first-child, [data-tab-panel] > span:first-child");
      (whole ? bar : el).scrollIntoView({ block: "start" });
    }
    return true;
  }

  document.addEventListener("click", function (event) {
    var link = event.target.closest("a[href^='#']");
    if (!link) return;
    var id = decodeURIComponent(link.getAttribute("href").slice(1));
    if (!locate(id)) return;
    event.preventDefault();
    history.replaceState(null, "", "#" + id);
    go(id, link.closest("[data-tabs]") ? bar.getBoundingClientRect().top < 0 : true);
    if (link.getAttribute("role") === "tab") link.focus();
  });

  // 左右方向鍵切換標籤
  bar.addEventListener("keydown", function (event) {
    var i = tabs.indexOf(document.activeElement);
    if (i < 0 || (event.key !== "ArrowRight" && event.key !== "ArrowLeft")) return;
    event.preventDefault();
    var next = tabs[(i + (event.key === "ArrowRight" ? 1 : tabs.length - 1)) % tabs.length];
    next.click();
  });

  window.addEventListener("hashchange", function () { go(decodeURIComponent(location.hash.slice(1)), true); });
  bar.classList.add("tabs-ready");
  if (!go(decodeURIComponent(location.hash.slice(1)), true)) show("overview");
  // 瀏覽器載入完會自己捲到 #錨點，再捲一次讓標籤列留在畫面上
  window.addEventListener("load", function () { go(decodeURIComponent(location.hash.slice(1)), true); });
})();

// 看大圖：<a data-lightbox="群組" data-caption="說明"> 在同一頁開圖片檢視器，不另開分頁。
// 可放大縮小（按鈕、滾輪、雙擊、手機兩指）、拖曳移動、左右鍵看同一群組的上一張／下一張，Esc 或點外面關閉。
// 沒有 JavaScript 或瀏覽器不支援 <dialog> 時，連結照舊另開分頁。
(function () {
  "use strict";
  var links = Array.prototype.slice.call(document.querySelectorAll("a[data-lightbox]"));
  if (!links.length || typeof HTMLDialogElement === "undefined") return;

  var dialog = document.createElement("dialog");
  dialog.className = "lightbox";
  dialog.setAttribute("aria-label", "看大圖");
  dialog.innerHTML =
    '<div class="lb-bar"><span class="lb-caption"></span><span class="lb-count muted"></span>' +
    '<span class="lb-tools">' +
    '<button type="button" class="secondary small-button" data-act="prev" title="上一張（←）" aria-label="上一張">‹<span class="lb-long"> 上一張</span></button>' +
    '<button type="button" class="secondary small-button" data-act="next" title="下一張（→）" aria-label="下一張"><span class="lb-long">下一張 </span>›</button>' +
    '<span class="lb-sep"></span>' +
    '<button type="button" class="secondary small-button" data-act="out" title="縮小（-）" aria-label="縮小">−</button>' +
    '<span class="lb-zoom" aria-live="polite">100%</span>' +
    '<button type="button" class="secondary small-button" data-act="in" title="放大（+）" aria-label="放大">＋</button>' +
    '<button type="button" class="secondary small-button" data-act="fit" title="符合畫面（0）"><span class="lb-long">符合畫面</span><span class="lb-short">符合</span></button>' +
    '<a class="button secondary small-button lb-open" target="_blank" rel="noopener">另開分頁</a>' +
    '<button type="button" class="small-button" data-act="close" title="關閉（Esc）" aria-label="關閉">✕<span class="lb-long"> 關閉</span></button>' +
    '</span></div>' +
    '<div class="lb-stage"><img alt="" draggable="false"></div>' +
    '<p class="lb-hint muted small">滾輪或雙擊放大，拖曳移動；← → 換張</p>';
  document.body.appendChild(dialog);
  var stage = dialog.querySelector(".lb-stage");
  var img = stage.querySelector("img");
  var caption = dialog.querySelector(".lb-caption");
  var count = dialog.querySelector(".lb-count");
  var zoomLabel = dialog.querySelector(".lb-zoom");
  var openLink = dialog.querySelector(".lb-open");
  var group = [], index = 0, scale = 1, fitWidth = 0;
  var MIN = 1, MAX = 6;

  function computeFit() {
    if (!img.naturalWidth) return;
    var ratio = Math.min(stage.clientWidth / img.naturalWidth, stage.clientHeight / img.naturalHeight, 1.5);
    fitWidth = img.naturalWidth * ratio;
  }

  // 以畫面上的 (x, y) 為中心縮放，讓手指或滑鼠下的那一點不動
  function setScale(next, x, y) {
    next = Math.max(MIN, Math.min(MAX, next));
    var rect = stage.getBoundingClientRect();
    if (x === undefined) { x = rect.left + stage.clientWidth / 2; y = rect.top + stage.clientHeight / 2; }
    var px = (stage.scrollLeft + x - rect.left - img.offsetLeft) / (img.offsetWidth || 1);
    var py = (stage.scrollTop + y - rect.top - img.offsetTop) / (img.offsetHeight || 1);
    scale = next;
    img.style.width = Math.round(fitWidth * scale) + "px";
    stage.classList.toggle("zoomed", scale > 1);
    stage.scrollLeft = img.offsetLeft + px * img.offsetWidth - (x - rect.left);
    stage.scrollTop = img.offsetTop + py * img.offsetHeight - (y - rect.top);
    zoomLabel.textContent = Math.round(scale * 100) + "%";
  }

  function show(i) {
    index = (i + group.length) % group.length;
    var link = group[index];
    var url = link.getAttribute("href");
    caption.textContent = link.getAttribute("data-caption") || "";
    count.textContent = group.length > 1 ? (index + 1) + "／" + group.length : "";
    dialog.querySelectorAll("[data-act=prev], [data-act=next]").forEach(function (b) { b.hidden = group.length < 2; });
    openLink.href = url;
    scale = 1;
    stage.classList.remove("zoomed");
    img.style.width = "";
    img.onload = function () { computeFit(); setScale(1); };
    img.src = url;
    img.alt = caption.textContent;
  }

  links.forEach(function (link) {
    link.addEventListener("click", function (event) {
      if (event.ctrlKey || event.metaKey || event.shiftKey || event.button !== 0) return; // 想另開分頁時照舊
      event.preventDefault();
      var name = link.getAttribute("data-lightbox");
      group = links.filter(function (l) { return l.getAttribute("data-lightbox") === name; });
      document.documentElement.classList.add("lightbox-open");
      dialog.showModal();
      show(group.indexOf(link));
    });
  });

  dialog.addEventListener("close", function () {
    document.documentElement.classList.remove("lightbox-open");
    img.removeAttribute("src");
    var link = group[index];
    if (link) link.focus({ preventScroll: true });
  });
  dialog.addEventListener("click", function (event) {
    var act = event.target.closest("[data-act]");
    if (act) {
      var name = act.getAttribute("data-act");
      if (name === "close") dialog.close();
      else if (name === "prev") show(index - 1);
      else if (name === "next") show(index + 1);
      else if (name === "in") setScale(scale * 1.5);
      else if (name === "out") setScale(scale / 1.5);
      else if (name === "fit") setScale(1);
      return;
    }
    if (event.target === dialog || (event.target === stage && scale === 1)) dialog.close(); // 點圖片外面關閉
  });
  dialog.addEventListener("keydown", function (event) {
    if (event.target.closest("button, a") && (event.key === "Enter" || event.key === " ")) return;
    if (event.key === "ArrowLeft" && group.length > 1) show(index - 1);
    else if (event.key === "ArrowRight" && group.length > 1) show(index + 1);
    else if (event.key === "+" || event.key === "=") setScale(scale * 1.5);
    else if (event.key === "-") setScale(scale / 1.5);
    else if (event.key === "0") setScale(1);
    else return;
    event.preventDefault();
  });
  stage.addEventListener("wheel", function (event) {
    event.preventDefault();
    setScale(scale * (event.deltaY < 0 ? 1.2 : 1 / 1.2), event.clientX, event.clientY);
  }, { passive: false });
  img.addEventListener("dblclick", function (event) {
    setScale(scale > 1 ? 1 : 2.5, event.clientX, event.clientY);
  });
  window.addEventListener("resize", function () { if (dialog.open) { computeFit(); setScale(scale); } });

  // 拖曳移動；兩指縮放
  var pointers = {}, drag = null, pinch = null;
  function distance() {
    var p = Object.keys(pointers).map(function (k) { return pointers[k]; });
    return { d: Math.hypot(p[0].x - p[1].x, p[0].y - p[1].y), x: (p[0].x + p[1].x) / 2, y: (p[0].y + p[1].y) / 2 };
  }
  stage.addEventListener("pointerdown", function (event) {
    if (event.pointerType === "mouse" && event.button !== 0) return;
    pointers[event.pointerId] = { x: event.clientX, y: event.clientY };
    stage.setPointerCapture(event.pointerId);
    var n = Object.keys(pointers).length;
    if (n === 2) { var m = distance(); pinch = { d: m.d, scale: scale }; drag = null; }
    else if (n === 1) drag = { x: event.clientX, y: event.clientY, left: stage.scrollLeft, top: stage.scrollTop, moved: false };
  });
  stage.addEventListener("pointermove", function (event) {
    if (!pointers[event.pointerId]) return;
    pointers[event.pointerId] = { x: event.clientX, y: event.clientY };
    if (pinch && Object.keys(pointers).length === 2) {
      var m = distance();
      setScale(pinch.scale * m.d / pinch.d, m.x, m.y);
    } else if (drag && scale > 1) {
      stage.scrollLeft = drag.left - (event.clientX - drag.x);
      stage.scrollTop = drag.top - (event.clientY - drag.y);
      drag.moved = true;
      stage.classList.add("dragging");
    }
  });
  function release(event) {
    delete pointers[event.pointerId];
    if (Object.keys(pointers).length < 2) pinch = null;
    if (!Object.keys(pointers).length) { drag = null; stage.classList.remove("dragging"); }
  }
  stage.addEventListener("pointerup", release);
  stage.addEventListener("pointercancel", release);
})();

// 學生作業頁右欄（AI 建議、助教確認）：比畫面矮就貼在上方；比畫面高就跟著頁面捲，捲到底部後停住，
// 這樣不需要在頁面裡再多一層捲軸，「儲存並看下一份」也一直看得到。
(function () {
  "use strict";
  var col = document.querySelector(".grade-layout > .score-col");
  if (!col) return;
  var GAP = 16;
  function place() {
    var h = col.offsetHeight, vh = window.innerHeight;
    col.style.top = (h + GAP * 2 > vh ? vh - h - GAP : GAP) + "px";
  }
  place();
  window.addEventListener("resize", place);
  if (window.ResizeObserver) new ResizeObserver(place).observe(col);
})();

// 紙本辨識頁：只看要確認的頁（隱藏的頁面欄位照樣送出）
(function () {
  var nav = document.querySelector("[data-page-filter]");
  var form = document.querySelector(".paper-form");
  if (!nav || !form) return;
  nav.addEventListener("click", function (event) {
    var link = event.target.closest("a[data-show]");
    if (!link) return;
    event.preventDefault();
    nav.querySelectorAll("a[data-show]").forEach(function (a) {
      if (a === link) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
    });
    form.classList.toggle("only-check", link.getAttribute("data-show") === "check");
  });
})();

// 紙本辨識頁：沒寫身分、跟著前一頁的頁面（多半是背面），前一頁改選學生時一起改
(function () {
  var selects = Array.prototype.slice.call(document.querySelectorAll("select[data-student-select]"));
  if (!selects.length) return;
  selects.forEach(function (select, index) {
    select.addEventListener("change", function () {
      for (var i = index + 1; i < selects.length && selects[i].hasAttribute("data-follows-prev"); i++) {
        if (selects[i].disabled) break;
        selects[i].value = select.value;
        selects[i].closest(".paper-page").classList.add("followed");
      }
    });
  });
})();

// 作業頁：AI 評分進度，評分中每 2 秒更新一次
(function () {
  var box = document.querySelector("[data-grade-progress]");
  if (!box || !box.hasAttribute("data-active")) return;
  var url = box.getAttribute("data-url"), base = box.getAttribute("data-base");
  var icons = box.querySelector("template[data-gp-icons]");

  function duration(s) {
    s = Math.max(0, Math.round(s));
    if (s < 60) return s + " 秒";
    var m = Math.floor(s / 60), sec = s % 60;
    if (m < 60) return sec ? m + " 分 " + sec + " 秒" : m + " 分";
    var h = Math.floor(m / 60); m = m % 60;
    return m ? h + " 小時 " + m + " 分" : h + " 小時";
  }
  function round1(x) { return (Math.round(x * 10) / 10).toFixed(1); }
  function icon(name) {
    var holder = icons && icons.content.querySelector('[data-i="' + name + '"]');
    return holder && holder.firstElementChild ? holder.firstElementChild.cloneNode(true) : document.createElement("span");
  }
  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  }
  function who(r) { return r.account + (r.name ? " " + r.name : ""); }
  function setAll(selector, text) {
    document.querySelectorAll(selector).forEach(function (e) { e.textContent = text; });
  }

  function render(d) {
    setAll("[data-gp-finished]", d.finished);
    setAll("[data-gp-total]", d.total);
    var eta = d.active && d.eta ? "預估還要約 " + duration(d.eta) : "";
    box.querySelectorAll("[data-gp-eta]").forEach(function (e) { e.textContent = eta; });
    var banner = document.querySelector("[data-grading-banner] [data-gp-eta]");
    if (banner) banner.textContent = eta ? "，" + eta : "";
    var pct = d.total ? Math.round(d.finished / d.total * 1000) / 10 : 0;
    var bar = box.querySelector("[data-gp-bar]"), svg = box.querySelector("[data-gp-svg]");
    if (bar) bar.setAttribute("width", pct);
    if (svg) { svg.setAttribute("aria-valuemax", d.total); svg.setAttribute("aria-valuenow", d.finished); }

    var list = box.querySelector("[data-gp-list]");
    list.textContent = "";
    d.running.forEach(function (r) {
      var li = el("li", "gp-running"), text = el("span");
      li.appendChild(el("span", "spinner small"));
      text.appendChild(document.createTextNode("正在評 "));
      text.appendChild(el("b", null, who(r)));
      li.appendChild(text);
      li.appendChild(el("span", "muted small", "已 " + duration(r.elapsed)));
      list.appendChild(li);
    });
    d.waiting.forEach(function (w) {
      var li = el("li", "gp-wait"), text = el("span");
      li.appendChild(icon("wait"));
      text.appendChild(el("b", null, who(w)));
      text.appendChild(document.createTextNode("：AI 服務忙碌，" + duration(w.wait) + "後自動重試"));
      li.appendChild(text);
      list.appendChild(li);
    });
    d.recent.forEach(function (r) {
      var li = el("li", "gp-" + r.status), text = el("span");
      li.appendChild(icon(r.status));
      var a = el("a", null, who(r));
      a.href = base + "/submissions/" + r.id;
      text.appendChild(a);
      text.appendChild(document.createTextNode(" "));
      if (r.status === "done") {
        text.appendChild(el("b", null, round1(r.score)));
        text.appendChild(el("span", "muted", "／" + round1(r.max)));
      } else {
        text.appendChild(el("span", "muted", "失敗：" + (r.error || "")));
      }
      li.appendChild(text);
      if (r.seconds != null) li.appendChild(el("span", "muted small", "花了 " + duration(r.seconds)));
      list.appendChild(li);
    });

    if (!d.active) {
      box.classList.remove("is-active");
      box.classList.add("is-finished");
      var failed = d.counts.failed || 0;
      box.querySelector("[data-gp-title]").textContent = failed ? "AI 評分完成（" + failed + " 份失敗）" : "AI 評分完成";
      box.querySelector("[data-gp-note]").hidden = true;
      box.querySelector("[data-gp-finish]").hidden = false;
      var tab = document.querySelector("[data-gp-tab]");
      if (tab) tab.textContent = "完成";
      var banner2 = document.querySelector("[data-grading-banner]");
      if (banner2) banner2.hidden = true;
      var start = document.querySelector("[data-gp-start]");
      if (start) { start.disabled = false; start.lastChild.textContent = "開始 AI 評分"; }
    }
  }

  var failures = 0;
  function poll() {
    fetch(url, { headers: { "Accept": "application/json" }, cache: "no-store" })
      .then(function (r) { if (!r.ok) throw new Error(r.status); return r.json(); })
      .then(function (d) {
        failures = 0;
        render(d);
        if (d.active) setTimeout(poll, document.hidden ? 6000 : 2000);
      })
      .catch(function () {
        failures += 1;
        if (failures < 10) setTimeout(poll, 5000);   // 網路斷線：慢慢重試，不要一直打
      });
  }
  setTimeout(poll, 1500);
})();

// 紙本辨識頁：辨識中每 3 秒更新進度，全部辨識完就重新載入顯示結果
(function () {
  var box = document.querySelector("[data-paper-progress]");
  if (!box) return;
  var url = box.getAttribute("data-url"), failures = 0;
  function duration(s) {
    s = Math.max(0, Math.round(s));
    if (s < 60) return s + " 秒";
    var m = Math.floor(s / 60), sec = s % 60;
    return sec ? m + " 分 " + sec + " 秒" : m + " 分";
  }
  function poll() {
    fetch(url, { cache: "no-store" })
      .then(function (r) { if (!r.ok) throw new Error(r.status); return r.json(); })
      .then(function (d) {
        failures = 0;
        box.querySelector("[data-pp-finished]").textContent = d.finished;
        box.querySelector("[data-pp-eta]").textContent = d.eta ? "預估還要約 " + duration(d.eta) : "";
        var pct = d.pages ? Math.round(d.finished / d.pages * 1000) / 10 : 0;
        box.querySelector("[data-pp-bar]").setAttribute("width", pct);
        box.querySelector("[data-pp-svg]").setAttribute("aria-valuenow", d.finished);
        if (d.active) setTimeout(poll, document.hidden ? 8000 : 3000);
        else location.reload();
      })
      .catch(function () { failures += 1; if (failures < 10) setTimeout(poll, 6000); });
  }
  setTimeout(poll, 2000);
})();

// 作業頁「這份作業用哪個 AI」：選系統共用金鑰時才顯示「只有範例資料」的確認
(function () {
  var select = document.querySelector("#ai_choice");
  var confirm = document.querySelector(".ai-choice .confirm-shared");
  if (!select || !confirm) return;
  function sync() { confirm.hidden = select.value !== "shared"; }
  select.addEventListener("change", sync);
  sync();
})();

// 學生作業頁：分數或評語改了還沒儲存，就按上一位／下一位時先問一下
(function () {
  var form = document.querySelector("form[data-unsaved-guard]");
  if (!form) return;
  var dirty = false;
  form.addEventListener("input", function () { dirty = true; });
  form.addEventListener("submit", function () { dirty = false; });
  document.addEventListener("click", function (event) {
    var link = event.target.closest("a[data-leave-check]");
    if (link && dirty && !window.confirm("這位學生的分數或評語改了還沒儲存，確定不儲存就離開嗎？")) event.preventDefault();
  });
  document.addEventListener("keydown", function (event) {
    // Alt＋← / Alt＋→ 切換上一位／下一位（輸入框裡打字時也可用）
    if (!event.altKey || (event.key !== "ArrowLeft" && event.key !== "ArrowRight")) return;
    var link = document.querySelector(event.key === "ArrowLeft" ? ".sub-nav a[rel=prev]" : ".sub-nav a[rel=next]");
    if (!link) return;
    event.preventDefault();
    if (dirty && !window.confirm("這位學生的分數或評語改了還沒儲存，確定不儲存就離開嗎？")) return;
    location.href = link.href;
  });
})();

// 提示訊息（?message=、?error=）顯示過就從網址拿掉，重新整理或再開這個網址不會再跳出來
(function () {
  if (!window.history || !history.replaceState) return;
  var url = new URL(location.href);
  var changed = false;
  ["message", "error", "failed", "prev"].forEach(function (name) {
    if (url.searchParams.has(name)) { url.searchParams.delete(name); changed = true; }
  });
  if (changed) history.replaceState(history.state, "", url.pathname + url.search + url.hash);
})();
