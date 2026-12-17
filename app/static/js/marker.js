// 圖片、PDF 頁面畫記編輯器。資料格式和畫法要和 app/services/marks.py 一致：
// 座標是旋轉後頁面寬高的比例，線寬、字級、符號大小是頁面寬度的比例。
(function () {
  "use strict";

  var WIDTHS = { 1: 0.003, 2: 0.006, 3: 0.012 };
  var HIGHLIGHT_FACTOR = 4;
  var TEXT_SIZES = { 1: 0.025, 2: 0.035, 3: 0.05 };
  var MARK_SIZES = { 1: 0.03, 2: 0.045, 3: 0.065 };
  var HIGHLIGHT_ALPHA = 0.35;
  var HIT_TOLERANCE = 8; // 像素
  var FONT = '"Microsoft JhengHei", "Noto Sans TC", "PingFang TC", sans-serif';

  var root = document.getElementById("marker");
  if (!root) return;
  var img = document.getElementById("mark-base");
  var canvas = document.getElementById("mark-canvas");
  var ctx = canvas.getContext("2d");
  var form = document.getElementById("mark-form");
  var status = document.getElementById("mark-status");
  var data = JSON.parse(document.getElementById("mark-data").textContent);

  var shapes = data.shapes || [];
  var rotation = data.rotation || 0;
  var tool = "pen", color = "#d32f2f", size = 2;
  var undoStack = [], redoStack = [];
  var dirty = false;
  var W = 0, H = 0; // 畫布的 CSS 像素大小
  var drawing = null, pointers = 0, eraseSnapshot = null;
  var zoom = 1, ZOOM_MAX = 4, MAX_CANVAS = 12000; // 放大倍數（1 = 符合寬度）；畫布像素上限，避免太大畫不出來
  var wrap = root.querySelector(".canvas-wrap");
  var zoomLabel = root.querySelector(".zoom-level");
  var touchPts = {}, pinch = null, pan = null;

  // ---- 狀態 ----
  function snapshot() { return JSON.stringify({ shapes: shapes, rotation: rotation }); }
  function restore(text) { var s = JSON.parse(text); shapes = s.shapes; rotation = s.rotation; }
  function remember() { undoStack.push(snapshot()); redoStack = []; markDirty(); }
  function markDirty() { dirty = true; status.textContent = "尚未儲存"; }
  function undo() { if (!undoStack.length) return; redoStack.push(snapshot()); restore(undoStack.pop()); markDirty(); layout(); }
  function redo() { if (!redoStack.length) return; undoStack.push(snapshot()); restore(redoStack.pop()); markDirty(); layout(); }

  // ---- 版面 ----
  function rotatedSize() {
    var turned = rotation === 90 || rotation === 270;
    return { w: turned ? img.naturalHeight : img.naturalWidth, h: turned ? img.naturalWidth : img.naturalHeight };
  }

  function layout() {
    var size = rotatedSize();
    W = Math.round(wrap.clientWidth * zoom);
    H = Math.round(W * size.h / size.w);
    var dpr = Math.min(window.devicePixelRatio || 1, MAX_CANVAS / W, MAX_CANVAS / H);
    canvas.width = Math.round(W * dpr);
    canvas.height = Math.round(H * dpr);
    canvas.style.width = W + "px";
    canvas.style.height = H + "px";
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    render();
  }

  // ---- 畫圖（和 marks.py 的 render 一樣的幾何） ----
  function polyline(c, pts, width) {
    c.lineWidth = width; c.lineCap = "round"; c.lineJoin = "round";
    c.beginPath();
    c.moveTo(pts[0][0], pts[0][1]);
    if (pts.length === 1) c.lineTo(pts[0][0] + 0.01, pts[0][1]);
    for (var i = 1; i < pts.length; i++) c.lineTo(pts[i][0], pts[i][1]);
    c.stroke();
  }

  function px(x, y) { return [x * W, y * H]; }

  function drawShape(c, s) {
    c.strokeStyle = s.c; c.fillStyle = s.c;
    if (s.t === "pen" || s.t === "highlight") {
      polyline(c, s.p.map(function (p) { return px(p[0], p[1]); }), Math.max(1, s.w * W));
    } else if (s.t === "rect") {
      var a = px(s.x1, s.y1), b = px(s.x2, s.y2);
      c.lineWidth = Math.max(1, s.w * W); c.lineJoin = "miter";
      c.strokeRect(Math.min(a[0], b[0]), Math.min(a[1], b[1]), Math.abs(b[0] - a[0]), Math.abs(b[1] - a[1]));
    } else if (s.t === "arrow") {
      var p1 = px(s.x1, s.y1), p2 = px(s.x2, s.y2), lw = Math.max(1, s.w * W);
      polyline(c, [p1, p2], lw);
      var angle = Math.atan2(p2[1] - p1[1], p2[0] - p1[0]), head = Math.max(4 * lw, 0.02 * W);
      [-1, 1].forEach(function (side) {
        polyline(c, [p2, [p2[0] - head * Math.cos(angle + side * Math.PI / 7), p2[1] - head * Math.sin(angle + side * Math.PI / 7)]], lw);
      });
    } else if (s.t === "check" || s.t === "cross") {
      var q = px(s.x, s.y), m = s.s * W, mw = Math.max(2, m * 0.14);
      if (s.t === "check") {
        polyline(c, [[q[0] - 0.5 * m, q[1]], [q[0] - 0.15 * m, q[1] + 0.4 * m], [q[0] + 0.6 * m, q[1] - 0.5 * m]], mw);
      } else {
        var h = 0.45 * m;
        polyline(c, [[q[0] - h, q[1] - h], [q[0] + h, q[1] + h]], mw);
        polyline(c, [[q[0] + h, q[1] - h], [q[0] - h, q[1] + h]], mw);
      }
    } else if (s.t === "text") {
      var t = px(s.x, s.y), fs = Math.max(6, s.s * W);
      c.font = fs + "px " + FONT; c.textBaseline = "top";
      s.text.split("\n").forEach(function (line, i) { c.fillText(line, t[0], t[1] + i * fs * 1.25); });
    }
  }

  var layer = document.createElement("canvas");
  function render() {
    ctx.clearRect(0, 0, W, H);
    ctx.save();
    ctx.translate(W / 2, H / 2);
    ctx.rotate(rotation * Math.PI / 180);
    var scale = W / rotatedSize().w;
    ctx.drawImage(img, -img.naturalWidth * scale / 2, -img.naturalHeight * scale / 2,
      img.naturalWidth * scale, img.naturalHeight * scale);
    ctx.restore();
    // 連續的螢光筆畫在同一個圖層再半透明疊上去，重疊處不會越來越深
    layer.width = canvas.width; layer.height = canvas.height;
    var lctx = layer.getContext("2d");
    var dpr = window.devicePixelRatio || 1;
    var pending = false;
    function flush() {
      if (!pending) return;
      ctx.save(); ctx.setTransform(1, 0, 0, 1, 0, 0); ctx.globalAlpha = HIGHLIGHT_ALPHA;
      ctx.drawImage(layer, 0, 0); ctx.restore();
      lctx.setTransform(1, 0, 0, 1, 0, 0); lctx.clearRect(0, 0, layer.width, layer.height);
      pending = false;
    }
    var all = drawing ? shapes.concat([drawing]) : shapes;
    all.forEach(function (s) {
      if (s.t === "highlight") {
        lctx.setTransform(dpr, 0, 0, dpr, 0, 0);
        drawShape(lctx, s); pending = true;
      } else {
        flush(); drawShape(ctx, s);
      }
    });
    flush();
  }

  // ---- 橡皮擦：點到哪個畫記就刪哪個 ----
  function segmentDistance(p, a, b) {
    var dx = b[0] - a[0], dy = b[1] - a[1], len = dx * dx + dy * dy;
    var t = len ? Math.max(0, Math.min(1, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / len)) : 0;
    return Math.hypot(p[0] - a[0] - t * dx, p[1] - a[1] - t * dy);
  }

  function hits(s, p) {
    var tol = HIT_TOLERANCE;
    if (s.t === "pen" || s.t === "highlight") {
      var pts = s.p.map(function (q) { return px(q[0], q[1]); });
      if (pts.length === 1) pts.push(pts[0]);
      for (var i = 1; i < pts.length; i++) if (segmentDistance(p, pts[i - 1], pts[i]) <= tol + s.w * W / 2) return true;
      return false;
    }
    if (s.t === "arrow") return segmentDistance(p, px(s.x1, s.y1), px(s.x2, s.y2)) <= tol + s.w * W;
    if (s.t === "rect") {
      var a = px(s.x1, s.y1), b = px(s.x2, s.y2), c = [a[0], b[1]], d = [b[0], a[1]];
      return [[a, d], [d, b], [b, c], [c, a]].some(function (e) { return segmentDistance(p, e[0], e[1]) <= tol + s.w * W; });
    }
    if (s.t === "check" || s.t === "cross") { var q = px(s.x, s.y); return Math.hypot(p[0] - q[0], p[1] - q[1]) <= s.s * W * 0.7 + tol; }
    if (s.t === "text") {
      var o = px(s.x, s.y), fs = Math.max(6, s.s * W), lines = s.text.split("\n");
      ctx.font = fs + "px " + FONT;
      var width = Math.max.apply(null, lines.map(function (l) { return ctx.measureText(l).width; }));
      return p[0] >= o[0] - tol && p[0] <= o[0] + width + tol && p[1] >= o[1] - tol && p[1] <= o[1] + lines.length * fs * 1.25 + tol;
    }
    return false;
  }

  function eraseAt(p) {
    for (var i = shapes.length - 1; i >= 0; i--) {
      if (hits(shapes[i], p)) { shapes.splice(i, 1); render(); return; }
    }
  }

  // ---- 滑鼠、觸控 ----
  function position(event) {
    var rect = canvas.getBoundingClientRect();
    return [(event.clientX - rect.left) / rect.width, (event.clientY - rect.top) / rect.height];
  }
  function round(v) { return Math.round(v * 100000) / 100000; }

  canvas.addEventListener("pointerdown", function (event) {
    if (tool === "hand") return;
    pointers++;
    if (pointers > 1) { drawing = null; eraseSnapshot = null; render(); return; } // 兩指：放棄這一筆
    event.preventDefault();
    canvas.setPointerCapture(event.pointerId);
    var p = position(event);
    if (tool === "pen" || tool === "highlight") {
      var w = WIDTHS[size] * (tool === "highlight" ? HIGHLIGHT_FACTOR : 1);
      drawing = { t: tool, c: color, w: w, p: [[round(p[0]), round(p[1])]] };
    } else if (tool === "arrow" || tool === "rect") {
      drawing = { t: tool, c: color, w: WIDTHS[size], x1: round(p[0]), y1: round(p[1]), x2: round(p[0]), y2: round(p[1]) };
    } else if (tool === "eraser") {
      eraseSnapshot = snapshot();
      eraseAt([p[0] * W, p[1] * H]);
    }
    render();
  });

  canvas.addEventListener("pointermove", function (event) {
    if (pointers !== 1) return;
    var p = position(event);
    if (drawing && drawing.p) {
      var last = drawing.p[drawing.p.length - 1];
      if (Math.hypot((p[0] - last[0]) * W, (p[1] - last[1]) * H) >= 1.5 && drawing.p.length < 5000) {
        drawing.p.push([round(p[0]), round(p[1])]);
        render();
      }
    } else if (drawing) {
      drawing.x2 = round(p[0]); drawing.y2 = round(p[1]);
      render();
    } else if (eraseSnapshot) {
      eraseAt([p[0] * W, p[1] * H]);
    }
  });

  function finish(event) {
    if (tool === "hand") return;
    var wasSingle = pointers === 1;
    pointers = Math.max(0, pointers - 1);
    if (!wasSingle) return;
    var p = position(event);
    if (drawing) {
      var small = drawing.x1 !== undefined && Math.hypot((drawing.x2 - drawing.x1) * W, (drawing.y2 - drawing.y1) * H) < 4;
      if (!small) { remember(); shapes.push(drawing); }
      drawing = null;
    } else if (eraseSnapshot) {
      if (eraseSnapshot !== snapshot()) { undoStack.push(eraseSnapshot); redoStack = []; markDirty(); }
      eraseSnapshot = null;
    } else if ((tool === "check" || tool === "cross") && event.type === "pointerup") {
      remember();
      shapes.push({ t: tool, c: color, x: round(p[0]), y: round(p[1]), s: MARK_SIZES[size] });
    } else if (tool === "text" && event.type === "pointerup") {
      var text = window.prompt("要寫的文字（可以用 \\n 換行）");
      if (text && text.trim()) {
        remember();
        shapes.push({ t: "text", c: color, x: round(p[0]), y: round(p[1]), s: TEXT_SIZES[size],
          text: text.replace(/\\n/g, "\n").slice(0, 500) });
      }
    }
    render();
  }
  canvas.addEventListener("pointerup", finish);
  canvas.addEventListener("pointercancel", function (event) { drawing = null; finish(event); });

  // ---- 放大縮小：以 (x, y)（畫面座標）為中心，讓那一點不動 ----
  function setZoom(next, x, y) {
    next = Math.max(1, Math.min(ZOOM_MAX, next));
    if (Math.abs(next - zoom) < 0.001) return;
    var rect = canvas.getBoundingClientRect(), wrapRect = wrap.getBoundingClientRect();
    if (x === undefined) {
      x = wrapRect.left + wrap.clientWidth / 2;
      y = Math.min(Math.max(window.innerHeight / 2, rect.top), rect.bottom);
    }
    var fx = (x - rect.left) / rect.width, fy = (y - rect.top) / rect.height;
    zoom = next;
    layout();
    var after = canvas.getBoundingClientRect();
    wrap.scrollLeft += after.left + fx * after.width - x;
    window.scrollBy(0, after.top + fy * after.height - y);
    zoomLabel.textContent = Math.round(zoom * 100) + "%";
    wrap.classList.toggle("zoomed", zoom > 1);
  }
  root.querySelector("[data-action=zoom-in]").addEventListener("click", function () { setZoom(zoom * 1.5); });
  root.querySelector("[data-action=zoom-out]").addEventListener("click", function () { setZoom(zoom / 1.5); });
  root.querySelector("[data-action=zoom-fit]").addEventListener("click", function () { setZoom(1); });
  wrap.addEventListener("wheel", function (event) {
    if (!(event.ctrlKey || event.metaKey)) return; // 一般滾輪照常捲頁面
    event.preventDefault();
    setZoom(zoom * (event.deltaY < 0 ? 1.2 : 1 / 1.2), event.clientX, event.clientY);
  }, { passive: false });

  // 兩指縮放（任何工具都可以；第二指放下時會放棄正在畫的那一筆）
  function pinchInfo() {
    var p = Object.keys(touchPts).map(function (k) { return touchPts[k]; });
    return { d: Math.hypot(p[0][0] - p[1][0], p[0][1] - p[1][1]) || 1, x: (p[0][0] + p[1][0]) / 2, y: (p[0][1] + p[1][1]) / 2 };
  }
  canvas.addEventListener("pointerdown", function (event) {
    if (event.pointerType !== "touch" || tool === "hand") return;
    touchPts[event.pointerId] = [event.clientX, event.clientY];
    if (Object.keys(touchPts).length === 2) { var m = pinchInfo(); pinch = { d: m.d, zoom: zoom }; }
  }, true);
  canvas.addEventListener("pointermove", function (event) {
    if (!touchPts[event.pointerId]) return;
    touchPts[event.pointerId] = [event.clientX, event.clientY];
    if (pinch && Object.keys(touchPts).length === 2) { var m = pinchInfo(); setZoom(pinch.zoom * m.d / pinch.d, m.x, m.y); }
  }, true);
  ["pointerup", "pointercancel"].forEach(function (type) {
    canvas.addEventListener(type, function (event) {
      delete touchPts[event.pointerId];
      if (Object.keys(touchPts).length < 2) pinch = null;
    }, true);
  });

  // 「捲動」工具用滑鼠拖曳移動（觸控時瀏覽器自己會捲）
  canvas.addEventListener("pointerdown", function (event) {
    if (tool !== "hand" || event.pointerType !== "mouse" || event.button !== 0) return;
    pan = { x: event.clientX, y: event.clientY };
    canvas.setPointerCapture(event.pointerId);
    canvas.classList.add("panning");
  });
  canvas.addEventListener("pointermove", function (event) {
    if (!pan) return;
    wrap.scrollLeft -= event.clientX - pan.x;
    window.scrollBy(0, -(event.clientY - pan.y));
    pan = { x: event.clientX, y: event.clientY };
  });
  ["pointerup", "pointercancel"].forEach(function (type) {
    canvas.addEventListener(type, function () { pan = null; canvas.classList.remove("panning"); });
  });

  // ---- 工具列 ----
  function press(selector, button) {
    root.querySelectorAll(selector).forEach(function (b) { b.setAttribute("aria-pressed", String(b === button)); });
  }

  root.querySelectorAll("button.tool").forEach(function (button) {
    button.addEventListener("click", function () {
      tool = button.getAttribute("data-tool");
      press("button.tool", button);
      canvas.style.touchAction = tool === "hand" ? "auto" : "none";
      canvas.classList.toggle("hand", tool === "hand");
    });
  });
  root.querySelectorAll("button.color").forEach(function (button) {
    button.addEventListener("click", function () {
      color = button.getAttribute("data-color");
      press("button.color", button);
      root.querySelector("label.custom").classList.remove("selected");
    });
  });
  var picker = root.querySelector("label.custom input");
  picker.addEventListener("input", function () {
    color = picker.value.toLowerCase();
    press("button.color", null);
    root.querySelector("label.custom").classList.add("selected");
  });
  root.querySelectorAll("button.size").forEach(function (button) {
    button.addEventListener("click", function () { size = Number(button.getAttribute("data-size")); press("button.size", button); });
  });

  function rotate() {
    // 順時針 90 度：(x, y) → (1 - y, x)；寬度比例要換成新的頁面寬度
    var before = rotatedSize(), factor = before.w / before.h;
    remember();
    function turn(x, y) { return [round(1 - y), round(x)]; }
    shapes = shapes.map(function (s) {
      var n = JSON.parse(JSON.stringify(s)), q;
      if (n.p) n.p = n.p.map(function (p) { return turn(p[0], p[1]); });
      if (n.x1 !== undefined) {
        q = turn(n.x1, n.y1); n.x1 = q[0]; n.y1 = q[1];
        q = turn(n.x2, n.y2); n.x2 = q[0]; n.y2 = q[1];
      }
      if (n.x !== undefined) { q = turn(n.x, n.y); n.x = q[0]; n.y = q[1]; }
      if (n.w !== undefined) n.w = round(n.w * factor);
      if (n.s !== undefined) n.s = round(n.s * factor);
      return n;
    });
    rotation = (rotation + 90) % 360;
    layout();
  }

  root.querySelector("[data-action=undo]").addEventListener("click", undo);
  root.querySelector("[data-action=redo]").addEventListener("click", redo);
  root.querySelector("[data-action=rotate]").addEventListener("click", rotate);
  root.querySelector("[data-action=clear]").addEventListener("click", function () {
    if (!shapes.length || !window.confirm("清除這一頁所有畫記？（可以按復原）")) return;
    remember(); shapes = []; render();
  });
  document.addEventListener("keydown", function (event) {
    if (!(event.ctrlKey || event.metaKey) || event.target.matches("input, textarea")) return;
    var key = event.key.toLowerCase();
    if (key === "z" && !event.shiftKey) { event.preventDefault(); undo(); }
    else if (key === "y" || (key === "z" && event.shiftKey)) { event.preventDefault(); redo(); }
  });

  form.addEventListener("submit", function () {
    form.elements.shapes.value = JSON.stringify(shapes);
    form.elements.rotation.value = String(rotation);
    dirty = false;
  });
  window.addEventListener("beforeunload", function (event) {
    if (dirty) { event.preventDefault(); event.returnValue = ""; }
  });
  document.querySelectorAll("a[data-leave]").forEach(function (link) {
    link.addEventListener("click", function (event) {
      if (dirty && !window.confirm("畫記還沒儲存，確定離開？")) event.preventDefault();
      else dirty = false;
    });
  });

  function start() {
    document.getElementById("mark-loading").hidden = true;
    layout();
    window.addEventListener("resize", layout);
  }
  if (img.complete && img.naturalWidth) start();
  else {
    img.addEventListener("load", start);
    img.addEventListener("error", function () { document.getElementById("mark-loading").textContent = "這一頁無法顯示"; });
  }
})();
