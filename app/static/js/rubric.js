// 評分標準頁：依輸入的評分項目即時顯示預覽和滿分（格式和伺服器 rubric.py 相同）。
(function () {
  "use strict";
  var area = document.getElementById("rubric_text");
  var list = document.getElementById("rubric-preview");
  var total = document.getElementById("rubric-total");
  var hint = document.getElementById("rubric-preview-hint");
  if (!area || !list) return;

  function render() {
    list.textContent = "";
    var sum = 0, count = 0, problems = [];
    area.value.split(/\r?\n/).forEach(function (raw, index) {
      var line = raw.trim();
      if (!line || line.charAt(0) === "#") return;
      var parts = line.split(/[|｜]/);
      var title = (parts[0] || "").trim();
      var pointsText = (parts[1] || "").trim();
      var criteria = parts.slice(2).join("｜").trim();
      var match = /^(\d+(?:\.\d+)?)\s*分?$/.exec(pointsText);
      var li = document.createElement("li");
      var head = document.createElement("div");
      head.className = "rp-head";
      var name = document.createElement("b");
      name.textContent = title || "（沒有項目名稱）";
      var pts = document.createElement("span");
      pts.className = "rp-points";
      if (match && title) {
        var value = Number(match[1]);
        sum += value; count += 1;
        pts.textContent = value + " 分";
      } else {
        li.className = "bad";
        pts.textContent = parts.length < 2 ? "少了配分" : "配分不是數字";
        problems.push(index + 1);
      }
      head.appendChild(name); head.appendChild(pts); li.appendChild(head);
      if (criteria) {
        var desc = document.createElement("small");
        desc.textContent = criteria;
        li.appendChild(desc);
      }
      list.appendChild(li);
    });
    total.textContent = count ? "滿分 " + Math.round(sum * 100) / 100 + " 分" : "";
    hint.textContent = problems.length ? "第 " + problems.join("、") + " 行格式不對，儲存時會被擋下。"
      : (count ? "共 " + count + " 項，儲存後 AI 評分就會用這份標準。" : "輸入評分項目後，這裡會顯示每一項和滿分。");
    hint.classList.toggle("warn-text", problems.length > 0);
  }
  area.addEventListener("input", render);
  render();
})();
