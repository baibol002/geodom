"""Дообучить Stable Diffusion 1.5 (LoRA) на фото интерьеров с отличным ремонтом.

1. Из архивов датасета ремонта (Excellent, Exceptional, Great) нейросеть CLIP отбирает интерьеры,
   фасады и дворы отбрасывает, заодно определяет тип комнаты для подписи.
2. Фото режем до 512×512 и один раз переводим в латентное пространство VAE: дальше видеокарта
   занята только U-Net, поэтому обучение укладывается в 8 ГБ.
3. Учим LoRA в слоях внимания U-Net на подписи «… gdm renovation». Слово gdm на сайте включает
   выученный стиль ремонта.
"""
import io
import json
import random
import time
import zipfile
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

ROOMS = ["living room", "kitchen", "bedroom", "bathroom", "dining room", "hallway"]
OUTSIDE = ["house exterior", "backyard", "garage", "basement utility room", "street"]
TRIGGER = "gdm renovation"
CLIP = "openai/clip-vit-base-patch32"


def vector(output):
    """Признаки CLIP: в transformers 5 приходят внутри объекта (pooler_output), в 4.x — сразу тензором."""
    return getattr(output, "pooler_output", output)


def caption(room):
    return f"a photo of a {room}, modern renovated interior, {TRIGGER}"


class Command(BaseCommand):
    help = "LoRA для генерации ремонта: отбор интерьеров, обучение, сохранение в AI_DIR/sd/geodom-lora"

    def add_arguments(self, parser):
        parser.add_argument("zips", type=Path, help="папка с Excellent.zip, Exceptional.zip, Great.zip")
        parser.add_argument("--images", type=int, default=2500)
        parser.add_argument("--steps", type=int, default=4000)
        parser.add_argument("--rank", type=int, default=16)
        parser.add_argument("--lr", type=float, default=1e-4)
        parser.add_argument("--batch", type=int, default=4)

    def handle(self, *args, **o):
        import torch
        if not torch.cuda.is_available():
            raise CommandError("Нужна видеокарта NVIDIA с CUDA")
        folder = settings.AI_DIR / "datasets" / "sd_interiors"
        if len(list(folder.glob("*.jpg"))) < 100:
            self.select(o["zips"], folder, o["images"])
        latents, texts = self.encode(folder)
        self.train(latents, texts, o)

    def select(self, zips, folder, wanted):
        """CLIP отбирает интерьеры и подписывает комнату. Квадрат 512 по центру."""
        import torch
        from PIL import Image, UnidentifiedImageError
        from transformers import CLIPModel, CLIPProcessor
        folder.mkdir(parents=True, exist_ok=True)
        model = CLIPModel.from_pretrained(CLIP).to("cuda").eval()
        processor = CLIPProcessor.from_pretrained(CLIP)
        labels = [f"a photo of a {x}" for x in ROOMS + OUTSIDE]
        with torch.no_grad():
            text = vector(model.get_text_features(**processor(text=labels, return_tensors="pt", padding=True).to("cuda")))
            text = text / text.norm(dim=-1, keepdim=True)
        rooms, kept, seen = {}, 0, 0
        for name in ("Exceptional.zip", "Excellent.zip", "Great.zip"):
            if not (zips / name).exists() or kept >= wanted:
                continue
            with zipfile.ZipFile(zips / name) as archive:
                entries = [e for e in archive.infolist() if e.filename.lower().endswith((".jpg", ".jpeg", ".png"))]
                random.Random(0).shuffle(entries)
                for entry in entries:
                    if kept >= wanted:
                        break
                    seen += 1
                    try:
                        picture = Image.open(io.BytesIO(archive.read(entry))).convert("RGB")
                    except (UnidentifiedImageError, OSError):
                        continue
                    if min(picture.size) < 400:
                        continue
                    with torch.no_grad():
                        image = vector(model.get_image_features(**processor(images=picture, return_tensors="pt").to("cuda")))
                        probs = (100 * image / image.norm(dim=-1, keepdim=True) @ text.T).softmax(-1)[0]
                    best = int(probs.argmax())
                    if best >= len(ROOMS) or probs[:len(ROOMS)].sum() < 0.85:
                        continue
                    side = min(picture.size)
                    left, top = (picture.width - side) // 2, (picture.height - side) // 2
                    picture = picture.crop((left, top, left + side, top + side)).resize((512, 512), Image.LANCZOS)
                    key = f"{kept:05d}"
                    picture.save(folder / f"{key}.jpg", quality=93)
                    rooms[key] = ROOMS[best]
                    kept += 1
        (folder / "rooms.json").write_text(json.dumps(rooms, indent=0), encoding="utf-8")
        del model
        torch.cuda.empty_cache()
        self.stdout.write(f"Интерьеров отобрано {kept} из {seen} просмотренных фото")

    def encode(self, folder):
        """Латенты VAE (с отражёнными копиями) и эмбеддинги подписей считаем один раз."""
        import numpy as np
        import torch
        from diffusers import AutoencoderKL
        from PIL import Image, ImageOps
        from transformers import CLIPTextModel, CLIPTokenizer
        cache = folder / "latents.pt"
        if cache.exists():
            data = torch.load(cache)
            return data["latents"], data["texts"]
        rooms = json.loads((folder / "rooms.json").read_text(encoding="utf-8"))
        vae = AutoencoderKL.from_pretrained(settings.SD_MODEL, subfolder="vae", torch_dtype=torch.float16, variant="fp16").to("cuda")
        latents, room_index = [], []
        with torch.no_grad():
            for path in sorted(folder.glob("*.jpg")):
                picture = Image.open(path).convert("RGB")
                for variant in (picture, ImageOps.mirror(picture)):
                    x = torch.from_numpy(np.asarray(variant).copy()).permute(2, 0, 1).float() / 127.5 - 1
                    z = vae.encode(x.unsqueeze(0).half().cuda()).latent_dist.sample() * vae.config.scaling_factor
                    latents.append(z[0].cpu())
                    room_index.append(ROOMS.index(rooms[path.stem]))
        del vae
        tokenizer = CLIPTokenizer.from_pretrained(settings.SD_MODEL, subfolder="tokenizer")
        encoder = CLIPTextModel.from_pretrained(settings.SD_MODEL, subfolder="text_encoder", torch_dtype=torch.float16, variant="fp16").to("cuda")
        with torch.no_grad():
            ids = tokenizer([caption(r) for r in ROOMS] + [""], padding="max_length", max_length=tokenizer.model_max_length,
                            return_tensors="pt").input_ids.cuda()
            embeds = encoder(ids)[0].cpu()
        del encoder
        torch.cuda.empty_cache()
        data = {"latents": torch.stack(latents), "texts": {"index": torch.tensor(room_index), "embeds": embeds}}
        torch.save(data, cache)
        self.stdout.write(f"Латентов {len(latents)} (с отражениями)")
        return data["latents"], data["texts"]

    def train(self, latents, texts, o):
        import torch
        import torch.nn.functional as F
        from diffusers import DDPMScheduler, StableDiffusionPipeline, UNet2DConditionModel
        from diffusers.utils import convert_state_dict_to_diffusers
        from peft import LoraConfig
        from peft.utils import get_peft_model_state_dict

        unet = UNet2DConditionModel.from_pretrained(settings.SD_MODEL, subfolder="unet", torch_dtype=torch.float16, variant="fp16").to("cuda")
        unet.requires_grad_(False)
        unet.add_adapter(LoraConfig(r=o["rank"], lora_alpha=o["rank"], init_lora_weights="gaussian",
                                    target_modules=["to_k", "to_q", "to_v", "to_out.0"]))
        params = [p for p in unet.parameters() if p.requires_grad]
        for p in params:
            p.data = p.data.float()  # сами веса LoRA учим в float32, U-Net считает в float16
        unet.enable_gradient_checkpointing()
        unet.train()
        noise_schedule = DDPMScheduler.from_pretrained(settings.SD_MODEL, subfolder="scheduler")
        optimizer = torch.optim.AdamW(params, lr=o["lr"], weight_decay=1e-2)
        schedule = torch.optim.lr_scheduler.CosineAnnealingLR(optimizer, o["steps"])
        scaler = torch.amp.GradScaler()
        embeds, index = texts["embeds"].cuda(), texts["index"]
        empty = len(ROOMS)  # пустая подпись в 10% шагов: работает подсказка без слов и guidance
        started, running = time.time(), 0.0
        self.stdout.write(f"LoRA: {sum(p.numel() for p in params) / 1e6:.1f} млн параметров, {o['steps']} шагов по {o['batch']} картинки")
        for step in range(1, o["steps"] + 1):
            pick = torch.randint(0, len(latents), (o["batch"],))
            z = latents[pick].cuda().float()
            cond = index[pick].clone()
            cond[torch.rand(o["batch"]) < 0.1] = empty
            noise = torch.randn_like(z)
            t = torch.randint(0, noise_schedule.config.num_train_timesteps, (o["batch"],), device="cuda")
            noisy = noise_schedule.add_noise(z, noise, t)
            with torch.autocast("cuda", dtype=torch.float16):
                pred = unet(noisy.half(), t, embeds[cond.cuda()]).sample
            loss = F.mse_loss(pred.float(), noise)
            optimizer.zero_grad(set_to_none=True)
            scaler.scale(loss).backward()
            scaler.unscale_(optimizer)
            torch.nn.utils.clip_grad_norm_(params, 1.0)
            scaler.step(optimizer)
            scaler.update()
            schedule.step()
            running = 0.98 * running + 0.02 * loss.item() if step > 1 else loss.item()
            if step % 200 == 0:
                self.stdout.write(f"шаг {step}/{o['steps']}: потеря {running:.4f}, {(time.time() - started) / 60:.0f} мин")
        out = settings.AI_DIR / "sd" / "geodom-lora"
        out.mkdir(parents=True, exist_ok=True)
        StableDiffusionPipeline.save_lora_weights(out, unet_lora_layers=convert_state_dict_to_diffusers(get_peft_model_state_dict(unet)),
                                                  safe_serialization=True)
        (out / "report.json").write_text(json.dumps({"steps": o["steps"], "rank": o["rank"], "images": len(latents) // 2,
                                                     "loss": round(running, 4), "minutes": round((time.time() - started) / 60, 1),
                                                     "trigger": TRIGGER}, indent=1), encoding="utf-8")
        self.stdout.write(f"Готово: {out}")
