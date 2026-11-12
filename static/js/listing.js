// Страница объявления: кнопка «Поделиться» и ипотечный калькулятор. Работает и без JS: цифры по умолчанию уже в разметке.
(function () {
  var share = document.querySelector("[data-share]");
  if (share) {
    share.addEventListener("click", function () {
      var url = location.href.split("#")[0];
      if (navigator.share) {
        navigator.share({ title: document.title, url: url }).catch(function () {});
        return;
      }
      var done = function () { share.textContent = "Ссылка скопирована"; setTimeout(function () { share.textContent = "Поделиться"; }, 2000); };
      if (navigator.clipboard) navigator.clipboard.writeText(url).then(done, function () { prompt("Скопируйте ссылку:", url); });
      else prompt("Скопируйте ссылку:", url);
    });
  }

  var box = document.getElementById("mortgage");
  if (!box) return;
  var price = parseFloat(box.dataset.price) || 0;
  var field = function (name) { return box.querySelector('[data-m="' + name + '"]'); };
  var out = function (name, text) { var el = box.querySelector('[data-out="' + name + '"]'); if (el) el.textContent = text; };
  var show = function (name, text) { var el = box.querySelector('[data-show="' + name + '"]'); if (el) el.textContent = text; };
  var money = function (v) { return Math.round(v).toLocaleString("ru-RU").replace(/,/g, " ") + " сом"; };
  var round = function (v, step) { return Math.round(v / step) * step; };
  var years = function (n) { var d = n % 10, h = n % 100; return n + (d === 1 && h !== 11 ? " год" : d >= 2 && d <= 4 && (h < 12 || h > 14) ? " года" : " лет"); };

  function update() {
    var down = parseFloat(field("down").value) || 0;
    var term = parseInt(field("years").value, 10) || 1;
    var rate = Math.max(0, parseFloat(String(field("rate").value).replace(",", ".")) || 0);
    show("down", down + "%");
    show("years", years(term));
    var loan = price * (1 - down / 100), months = term * 12, r = rate / 100 / 12;
    var pay = loan <= 0 ? 0 : r === 0 ? loan / months : loan * r / (1 - Math.pow(1 + r, -months));
    out("pay", money(round(pay, 100)));
    out("first", money(round(price * down / 100, 1000)));
    out("over", money(round(Math.max(0, pay * months - loan), 1000)));
    out("income", pay > 0 ? "от " + money(round(pay / 0.4, 1000)) + " в месяц" : "—");
  }
  box.addEventListener("input", update);
  update();
})();
