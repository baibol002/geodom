"""Состояние ремонта по фото: свёрточная сеть, дообученная командой train_renovation_cnn (или ноутбуком в Colab)."""
import io
import threading

from django.conf import settings

CLASSES = ["pso", "average", "good", "euro"]
LABELS = {"pso": "черновая / требует ремонта", "average": "среднее", "good": "хорошее", "euro": "евроремонт"}

_lock = threading.Lock()
_model = None


class Unavailable(Exception):
    pass


ARCHS = {
    # имя: (конструктор, предобученные веса ImageNet, путь к последнему слою)
    "mobilenet_v3_small": ("mobilenet_v3_small", "MobileNet_V3_Small_Weights", ("classifier", 3)),
    "mobilenet_v3_large": ("mobilenet_v3_large", "MobileNet_V3_Large_Weights", ("classifier", 3)),
    "efficientnet_v2_s": ("efficientnet_v2_s", "EfficientNet_V2_S_Weights", ("classifier", 1)),
    "convnext_tiny": ("convnext_tiny", "ConvNeXt_Tiny_Weights", ("classifier", 2)),
}


def build(classes, arch="mobilenet_v3_small", pretrained=False):
    """Сеть с новым последним слоем на наши классы. pretrained=True: начать с весов ImageNet (для обучения)."""
    from torch import nn
    from torchvision import models
    name, weights, (block, index) = ARCHS[arch]
    net = getattr(models, name)(weights=getattr(models, weights).DEFAULT if pretrained else None)
    head = getattr(net, block)
    head[index] = nn.Linear(head[index].in_features, len(classes))
    return net


def _load():
    global _model
    with _lock:
        if _model is not None:
            return _model
        try:
            import torch
            from torchvision import transforms
        except ImportError:
            raise Unavailable("Распознавание по фото не подключено: не установлен PyTorch.") from None
        if not settings.RENOVATION_CNN.exists():
            raise Unavailable("Нейросеть по фото ещё не обучена: файла renovation_cnn.pt в папке моделей нет.")
        checkpoint = torch.load(settings.RENOVATION_CNN, map_location="cpu")
        classes = list(checkpoint.get("classes") or CLASSES)
        device = "cuda" if torch.cuda.is_available() else "cpu"
        net = build(classes, checkpoint.get("arch") or "mobilenet_v3_small")
        net.load_state_dict(checkpoint["state_dict"])
        net.eval().to(device)
        prepare = transforms.Compose([transforms.Resize(256), transforms.CenterCrop(224), transforms.ToTensor(),
                                      transforms.Normalize([0.485, 0.456, 0.406], [0.229, 0.224, 0.225])])
        _model = (net, classes, prepare, device)
        return _model


def reset():
    global _model, _gate
    _model = _gate = None


class NotRoom(Unavailable):
    """На фото не жильё: сеть ремонта такие снимки не оценивает."""


# Что может оказаться на фото. CLIP сравнивает снимок с каждой подписью; сеть ремонта видела только жильё,
# поэтому остальное отсеиваем до неё. Подписи на английском: так CLIP обучен.
SCENES = [
    ("room", "a photo of a room inside an apartment"), ("room", "a photo of a kitchen"), ("room", "a photo of a bathroom"),
    ("room", "a photo of an empty unfinished room with bare concrete walls"), ("room", "a photo of a bedroom"),
    ("house", "a photo of a house exterior"), ("house", "a photo of an apartment building facade"),
    ("снимок экрана компьютера или телефона", "a screenshot of a computer screen"),
    ("снимок экрана компьютера или телефона", "a screenshot of a phone app"),
    ("документ или текст", "a photo of a document with text"), ("человек", "a photo of a person"),
    ("человек", "a selfie"), ("машина", "a photo of a car"), ("еда", "a photo of food"),
    ("животное", "a photo of an animal"), ("рисунок или мем", "a cartoon drawing or meme"),
    ("природа", "a landscape photo of nature"), ("улица или дорога", "a photo of a street with cars"),
    ("логотип или картинка", "a logo or abstract graphic"),
]
_gate = None


def _load_gate():
    """CLIP из кэша Hugging Face. Нет библиотек или модели — проверка пропускается, а не ломает сайт."""
    global _gate
    with _lock:
        if _gate is None and not settings.CLIP_MODEL:
            _gate = False
        if _gate is None:
            try:
                import torch
                from transformers import CLIPModel, CLIPProcessor
                model = CLIPModel.from_pretrained(settings.CLIP_MODEL).eval()
                processor = CLIPProcessor.from_pretrained(settings.CLIP_MODEL)
                with torch.no_grad():
                    text = model.get_text_features(**processor(text=[t for _, t in SCENES], return_tensors="pt", padding=True))
                    text = getattr(text, "pooler_output", text)
                _gate = (model, processor, text / text.norm(dim=-1, keepdim=True))
            except Exception:  # noqa: BLE001 — нет модели, сети или библиотеки: работаем без проверки
                _gate = False
        return _gate


def scene(picture):
    """(вид, уверенность): 'room', 'house' или русское описание того, что на фото; None, если CLIP недоступен."""
    import torch
    gate = _load_gate()
    if not gate:
        return None
    model, processor, text = gate
    with torch.no_grad():
        image = model.get_image_features(**processor(images=picture, return_tensors="pt"))
        image = getattr(image, "pooler_output", image)
        probs = (100 * image / image.norm(dim=-1, keepdim=True) @ text.T).softmax(-1)[0]
    totals = {}
    for (kind, _), p in zip(SCENES, probs.tolist()):
        totals[kind] = totals.get(kind, 0) + p
    kind = max(totals, key=totals.get)
    return kind, totals[kind]


def classify(image, check_scene=True):
    """image — путь, файл или байты. Вернуть {code, label, confidence 0..1, probs, outside}. Unavailable, если
    модели нет; NotRoom, если на фото не жильё."""
    import torch
    from PIL import Image, UnidentifiedImageError
    net, classes, prepare, device = _load()
    if isinstance(image, (bytes, bytearray)):
        image = io.BytesIO(image)
    try:
        picture = Image.open(image).convert("RGB")
    except (UnidentifiedImageError, OSError):
        raise Unavailable("Это не похоже на фотографию: файл не открывается как изображение.") from None
    seen = scene(picture) if check_scene else None
    if seen and seen[0] not in ("room", "house"):
        raise NotRoom(f"На фото не квартира и не дом: похоже, это {seen[0]}. Состояние ремонта определяю только "
                      "по фото комнат или дома.")
    with torch.no_grad():
        probs = torch.softmax(net(prepare(picture).unsqueeze(0).to(device)), dim=1)[0].cpu().tolist()
    best = max(range(len(classes)), key=probs.__getitem__)
    code = classes[best]
    return {"code": code, "label": LABELS.get(code, code), "confidence": probs[best],
            "probs": {c: round(p, 4) for c, p in zip(classes, probs)}, "outside": bool(seen and seen[0] == "house")}


def majority(results):
    """Итог по нескольким фото: класс с наибольшей суммой уверенности."""
    totals = {}
    for r in results:
        totals[r["code"]] = totals.get(r["code"], 0) + r["confidence"]
    if not totals:
        return None
    code = max(totals, key=totals.get)
    return {"code": code, "label": LABELS.get(code, code), "confidence": totals[code] / len(results)}
