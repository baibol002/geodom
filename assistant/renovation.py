"""Квартира после ремонта: Stable Diffusion img2img с ControlNet по контурам комнаты (diffusers).

Контуры (Canny) держат стены, окна и мебель на своих местах, меняется только отделка. Если обучен свой LoRA
(train_renovation_lora), он подключается и слово gdm в подсказке включает выученный стиль ремонта.
Нужна видеокарта от 8 ГБ: без флага GEODOM_HEAVY_AI модуль выключен.
"""
import threading
import uuid

from django.conf import settings

# Текстовый кодировщик Stable Diffusion понимает только английский: стиль из чата переводим по словарю.
STYLE = ("tidy empty room, minimal furniture, modern apartment renovation, smooth white walls, new laminate floor, "
         "recessed ceiling lights, interior photography")
STYLES = {"скандинав": "scandinavian style, white walls, light wood", "лофт": "loft style, brick wall, concrete, black metal",
          "минимал": "minimalist style, clean lines, white and grey", "классич": "classic style, moldings, warm wood",
          "тёпл": "warm beige tones, cozy lighting", "тепл": "warm beige tones, cozy lighting", "эко": "eco style, natural wood, plants",
          "светл": "bright airy interior, white walls", "современ": "contemporary style", "евро": "modern european renovation"}
# Без «роскоши» в запрете модель превращает хрущёвку во дворец с люстрами, без «хлама» оставляет коробки на месте.
NEGATIVE = ("low quality, blurry, distorted, text, watermark, people, cluttered, dirty, unfinished walls, "
            "clutter, boxes, bags, mess, debris, stains, luxury, palace, chandelier, gold, ornate")
# Подобрано на фото из выборки 12.11.2026 (по 4 случайных зерна): при 0.7 и выше иногда ломается
# геометрия комнаты, при 0.5 и ниже ремонта почти не видно.
STRENGTH = 0.6
CONTROL = 1.0
SIZE = 512

_lock = threading.Lock()
_pipe = None


class Unavailable(Exception):
    pass


def _pipeline():
    global _pipe
    if not settings.HEAVY_AI:
        raise Unavailable("Генерация ремонта выключена: нужна видеокарта от 8 ГБ и флаг GEODOM_HEAVY_AI=1.")
    with _lock:
        if _pipe is None:
            try:
                import torch
                from diffusers import ControlNetModel, StableDiffusionControlNetImg2ImgPipeline
            except ImportError:
                raise Unavailable("Генерация не подключена: не установлены torch и diffusers.") from None
            if not torch.cuda.is_available():
                raise Unavailable("Генерации нужна видеокарта NVIDIA, а CUDA недоступна.")
            controlnet = ControlNetModel.from_pretrained(settings.SD_CONTROLNET, torch_dtype=torch.float16)
            pipe = StableDiffusionControlNetImg2ImgPipeline.from_pretrained(
                settings.SD_MODEL, controlnet=controlnet, torch_dtype=torch.float16, variant="fp16", safety_checker=None)
            lora = settings.AI_DIR / "sd" / "geodom-lora"
            if (lora / "pytorch_lora_weights.safetensors").exists():
                pipe.load_lora_weights(lora)
            pipe.enable_model_cpu_offload()  # укладывается в 8 ГБ видеопамяти
            _pipe = pipe
        return _pipe


def edges(picture):
    """Крупные контуры комнаты для ControlNet: стены, окна, двери. Картинку сначала размываем, чтобы мелочь
    вроде коробок и пакетов не попала в контуры и модель могла её убрать. OpenCV даёт Canny, без него — фильтр Pillow."""
    import numpy as np
    from PIL import Image, ImageFilter
    gray = picture.convert("L").filter(ImageFilter.GaussianBlur(3))
    try:
        import cv2
        lines = cv2.Canny(np.array(gray), 60, 150)
    except ImportError:
        lines = np.array(gray.filter(ImageFilter.FIND_EDGES).point(lambda v: 255 if v > 25 else 0))
    return Image.fromarray(np.stack([lines] * 3, axis=-1))


def prompt(style=""):
    """Английская подсказка: стиль по ключевым словам, общий стиль ремонта и слово gdm для своего LoRA."""
    found = [english for key, english in STYLES.items() if key in (style or "").lower()]
    return ", ".join(found + [STYLE, "gdm renovation"])


def generate(photo, style=""):
    """Вернуть URL картинки в папке media. Unavailable, если генерация на этом компьютере невозможна."""
    from PIL import Image
    pipe = _pipeline()
    picture = Image.open(photo).convert("RGB")
    scale = SIZE / min(picture.size)  # короткая сторона 512, обе кратны 8: пропорции комнаты не искажаются
    picture = picture.resize((int(picture.width * scale) // 8 * 8, int(picture.height * scale) // 8 * 8))
    result = pipe(prompt=prompt(style), negative_prompt=NEGATIVE, image=picture, control_image=edges(picture),
                  strength=STRENGTH, controlnet_conditioning_scale=CONTROL, num_inference_steps=25,
                  guidance_scale=7.5).images[0]
    folder = settings.MEDIA_ROOT / "renovations"
    folder.mkdir(parents=True, exist_ok=True)
    name = f"{uuid.uuid4().hex}.png"
    result.save(folder / name)
    return f"{settings.MEDIA_URL}renovations/{name}"
