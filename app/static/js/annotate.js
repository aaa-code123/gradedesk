// 逐行註解：點行號把新增表單移到那一行下面、帶入 AI 問題、套用註解顏色。
// 沒有 JavaScript 也能用：行號連到表單，自己填行號即可。
(function () {
  "use strict";

  // 頁面 CSP 不允許 HTML 裡的 style 屬性，顏色在這裡用 JavaScript 套上
  document.querySelectorAll(".line-comment[data-color]").forEach(function (box) {
    var color = box.getAttribute("data-color");
    if (!/^#[0-9a-fA-F]{6}$/.test(color)) return;
    box.style.borderLeftColor = color;
    var body = box.querySelector(".body");
    if (body) body.style.color = color;
  });

  function lastRowOf(row) {
    // 這一行後面已經有的註解列也要跳過，表單放在它們下面
    var next = row.nextElementSibling;
    while (next && (next.classList.contains("comment-row") || next.classList.contains("form-row"))) {
      row = next;
      next = next.nextElementSibling;
    }
    return row;
  }

  document.querySelectorAll("table.code td.ln a[data-line]").forEach(function (link) {
    link.addEventListener("click", function (event) {
      var form = document.getElementById("cf-" + link.getAttribute("data-file"));
      if (!form) return;
      event.preventDefault();
      var row = link.closest("tr");
      var old = form.closest("tr.form-row");
      var holder = document.createElement("tr");
      holder.className = "form-row";
      var cell = document.createElement("td");
      cell.colSpan = 2;
      holder.appendChild(cell);
      cell.appendChild(form);
      lastRowOf(row).after(holder);
      if (old) old.remove();
      document.querySelectorAll("tr.selected").forEach(function (r) { r.classList.remove("selected"); });
      row.classList.add("selected");
      form.querySelector(".line-input").value = link.getAttribute("data-line");
      form.querySelector("textarea").focus();
    });
  });

  document.querySelectorAll("select.preset").forEach(function (select) {
    select.addEventListener("change", function () {
      var textarea = select.form.querySelector("textarea[name=body]");
      if (select.value) {
        textarea.value = textarea.value ? textarea.value + "\n" + select.value : select.value;
        select.value = "";
        textarea.focus();
      }
    });
  });

  document.querySelectorAll("input[name=custom_color]").forEach(function (picker) {
    picker.addEventListener("input", function () {
      var radio = picker.form.querySelector("input[name=color][value=custom]");
      if (radio) radio.checked = true;
    });
  });
})();
