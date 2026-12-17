// 上傳資料夾：把每個檔案在資料夾裡的相對路徑一起送出（有些瀏覽器的檔名只有最後一層）
(function () {
  "use strict";
  // 表單裡可能有好幾個檔案欄位（例如「選檔案」和「選資料夾」），路徑要照送出的順序排
  document.querySelectorAll("#folder-form, form[data-folder-paths]").forEach(function (form) {
    form.addEventListener("submit", function () {
      form.querySelectorAll("input[name=paths]").forEach(function (old) { old.remove(); });
      form.querySelectorAll("input[type=file]").forEach(function (input) {
        Array.prototype.forEach.call(input.files, function (file) {
          var hidden = document.createElement("input");
          hidden.type = "hidden";
          hidden.name = "paths";
          hidden.value = file.webkitRelativePath || file.name;
          form.appendChild(hidden);
        });
      });
    });
  });
})();
