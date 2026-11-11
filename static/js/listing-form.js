// Форма объявления: как только выбраны фото, нейросеть определяет состояние ремонта и сверяет его с полем «Ремонт».
(function () {
  const form = document.getElementById("listing-form");
  const input = form && form.querySelector('input[name="photos"]');
  const verdict = document.getElementById("photo-verdict");
  const condition = form && form.querySelector('select[name="condition"]');
  if (!input || !verdict || !condition) return;

  input.addEventListener("change", async () => {
    if (!input.files.length) return;
    verdict.textContent = "Смотрю фото…";
    const body = new FormData();
    [...input.files].slice(0, 5).forEach((file) => body.append("photo", file));
    body.append("csrfmiddlewaretoken", form.querySelector('input[name="csrfmiddlewaretoken"]').value);
    try {
      const answer = await (await fetch(verdict.dataset.url, { method: "POST", body })).json();
      if (answer.error) {
        verdict.textContent = answer.error;
        return;
      }
      const percent = Math.round(answer.confidence * 100);
      if (condition.value === "unknown") {
        condition.value = answer.code;
        verdict.textContent = `По фото: ${answer.label} (уверенность ${percent}%). Поле «Ремонт» заполнено автоматически.`;
      } else if (condition.value !== answer.code) {
        verdict.textContent = `По фото ремонт похож на «${answer.label}» (${percent}%), а выбрано «${condition.selectedOptions[0].text.toLowerCase()}». Проверьте.`;
        verdict.classList.add("bad");
      } else {
        verdict.textContent = `По фото тоже ${answer.label} (${percent}%).`;
        verdict.classList.remove("bad");
      }
    } catch (e) {
      verdict.textContent = "Не удалось проверить фото: сервер не ответил.";
    }
  });
})();
