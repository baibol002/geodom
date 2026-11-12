// Лайв-камера: раз в секунду кадр уходит на сервер, нейросеть возвращает состояние ремонта и уверенность.
(function () {
  const video = document.getElementById("cam-video");
  const label = document.getElementById("cam-label");
  const start = document.getElementById("cam-start");
  const stop = document.getElementById("cam-stop");
  const token = document.querySelector("#cam-csrf input[name=csrfmiddlewaretoken]").value;
  const canvas = document.createElement("canvas");
  let stream = null;
  let timer = null;
  let busy = false;

  async function sendFrame() {
    if (busy || !video.videoWidth) return;
    busy = true;
    canvas.width = 320;
    canvas.height = Math.round((320 * video.videoHeight) / video.videoWidth);
    canvas.getContext("2d").drawImage(video, 0, 0, canvas.width, canvas.height);
    const blob = await new Promise((done) => canvas.toBlob(done, "image/jpeg", 0.8));
    const body = new FormData();
    body.append("photo", blob, "frame.jpg");
    body.append("csrfmiddlewaretoken", token);
    try {
      const answer = await (await fetch(start.dataset.url, { method: "POST", body })).json();
      label.textContent = answer.error || `${answer.label}: ${Math.round(answer.confidence * 100)}%`;
      label.classList.toggle("camera-error", Boolean(answer.error));
    } catch (e) {
      label.textContent = "Сервер не ответил";
    }
    busy = false;
  }

  start.addEventListener("click", async () => {
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      label.textContent = "Браузер не даёт доступ к камере: нужна ссылка https или localhost.";
      return;
    }
    try {
      stream = await navigator.mediaDevices.getUserMedia({ video: { facingMode: "environment" }, audio: false });
    } catch (e) {
      label.textContent = "Доступ к камере не разрешён.";
      return;
    }
    video.srcObject = stream;
    label.textContent = "Смотрю…";
    timer = setInterval(sendFrame, 1000);
    start.hidden = true;
    stop.hidden = false;
  });

  stop.addEventListener("click", () => {
    clearInterval(timer);
    if (stream) stream.getTracks().forEach((track) => track.stop());
    stream = null;
    video.srcObject = null;
    label.textContent = "Камера выключена";
    start.hidden = false;
    stop.hidden = true;
  });
})();
