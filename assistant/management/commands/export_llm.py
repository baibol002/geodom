"""Влить адаптер LoRA в базовую модель и зарегистрировать её в Ollama как geodom-ai (сжатие q8_0, около 3,3 ГБ).

Новые версии Ollama не принимают модели Qwen2 в формате safetensors и адаптеры LoRA, поэтому модель
переводится в GGUF (родной формат Ollama) здесь же: словарь и настройки берутся из GGUF базовой модели,
которую Ollama уже скачала, а веса — из влитой модели.
"""
import contextlib
import json
import math
import os
import shutil
import struct
import subprocess
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from assistant import llm

# Шаблон диалога в формате Qwen2.5, как при обучении: системная подсказка, блок инструментов, вызовы в <tool_call>.
TEMPLATE = '''{{- if .Messages }}<|im_start|>system
{{ if .System }}{{ .System }}{{ else }}You are Qwen, created by Alibaba Cloud. You are a helpful assistant.{{ end }}
{{- if .Tools }}

# Tools

You may call one or more functions to assist with the user query.

You are provided with function signatures within <tools></tools> XML tags:
<tools>
{{- range .Tools }}
{"type": "function", "function": {{ .Function }}}
{{- end }}
</tools>

For each function call, return a json object with function name and arguments within <tool_call></tool_call> XML tags:
<tool_call>
{"name": <function-name>, "arguments": <args-json-object>}
</tool_call>
{{- end }}<|im_end|>
{{ range $i, $_ := .Messages }}
{{- $last := eq (len (slice $.Messages $i)) 1 -}}
{{- if eq .Role "user" }}<|im_start|>user
{{ .Content }}<|im_end|>
{{ else if eq .Role "assistant" }}<|im_start|>assistant
{{ if .Content }}{{ .Content }}
{{- else if .ToolCalls }}{{ range .ToolCalls }}<tool_call>
{"name": "{{ .Function.Name }}", "arguments": {{ .Function.Arguments }}}
</tool_call>{{ end }}
{{- end }}{{ if not $last }}<|im_end|>
{{ end }}
{{- else if eq .Role "tool" }}<|im_start|>user
<tool_response>
{{ .Content }}
</tool_response><|im_end|>
{{ end }}
{{- if and (ne .Role "assistant") $last }}<|im_start|>assistant
{{ end }}
{{- end }}
{{- else }}{{ if .System }}<|im_start|>system
{{ .System }}<|im_end|>
{{ end }}{{ if .Prompt }}<|im_start|>user
{{ .Prompt }}<|im_end|>
{{ end }}<|im_start|>assistant
{{ end }}{{ .Response }}{{ if .Response }}<|im_end|>{{ end }}'''


def ollama_bin():
    found = shutil.which("ollama") or Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Ollama" / "ollama.exe"
    if not Path(found).exists():
        raise CommandError("Ollama не установлена")
    return str(found)


# Размеры простых значений GGUF по коду типа (8 — строка, 9 — массив разбираются отдельно).
SIZES = {0: 1, 1: 1, 2: 2, 3: 2, 4: 4, 5: 4, 6: 4, 7: 1, 10: 8, 11: 8, 12: 8}
F32, F16, Q8_0, ALIGN = 0, 1, 8, 32
FILE_TYPE = {F16: 1, Q8_0: 7}  # general.file_type: «большинство весов f16 / q8_0»
BYTES = {F32: lambda n: 4 * n, F16: lambda n: 2 * n, Q8_0: lambda n: n // 32 * 34}
# Имена слоёв: GGUF (llama.cpp) → Hugging Face. Для Qwen2 веса переносятся без перестановок.
PARTS = {"attn_norm": "input_layernorm", "ffn_norm": "post_attention_layernorm", "attn_q": "self_attn.q_proj",
         "attn_k": "self_attn.k_proj", "attn_v": "self_attn.v_proj", "attn_output": "self_attn.o_proj",
         "ffn_gate": "mlp.gate_proj", "ffn_up": "mlp.up_proj", "ffn_down": "mlp.down_proj"}
TOP = {"token_embd.weight": "model.embed_tokens.weight", "output_norm.weight": "model.norm.weight", "output.weight": "lm_head.weight"}


def _string(f):
    return f.read(struct.unpack("<Q", f.read(8))[0]).decode("utf-8")


def _pack(text):
    data = text.encode("utf-8")
    return struct.pack("<Q", len(data)) + data


def _skip(f, kind):
    if kind == 8:
        f.seek(struct.unpack("<Q", f.read(8))[0], 1)
    elif kind == 9:
        inner, count = struct.unpack("<IQ", f.read(12))
        if inner in SIZES:
            f.seek(SIZES[inner] * count, 1)
        else:
            for _ in range(count):
                _skip(f, inner)
    else:
        f.seek(SIZES[kind], 1)


def hf_name(name):
    if name.startswith("blk."):
        _, layer, part, suffix = name.split(".")
        return f"model.layers.{layer}.{PARTS[part]}.{suffix}"
    return TOP[name]


def q8_0(tensor):
    """Сжатие Q8_0 как в llama.cpp: блоки по 32 числа, у блока множитель float16 и 32 целых от -127 до 127."""
    import numpy as np
    block = np.dtype([("d", "<f2"), ("qs", "i1", 32)])
    flat = tensor.reshape(-1, 32)
    parts = []
    for start in range(0, len(flat), 1 << 20):  # частями, чтобы словарь (311 млн чисел) не занял всю память
        x = flat[start:start + (1 << 20)].float().numpy()
        d = np.abs(x).max(axis=1) / 127
        inverse = np.divide(1, d, out=np.zeros_like(d), where=d > 0)
        out = np.empty(len(x), dtype=block)
        out["d"] = d
        out["qs"] = np.clip(np.round(x * inverse[:, None]), -127, 127)
        parts.append(out.tobytes())
    return b"".join(parts)


def to_gguf(template, merged, out, kind=Q8_0):
    """GGUF из влитой модели: метаданные (словарь, токены, параметры сети) копируются из GGUF базовой
    модели, список тензоров тот же, матрицы сжимаются в kind (Q8_0 или F16), нормы и смещения во float32."""
    import torch
    from safetensors import safe_open
    with open(template, "rb") as f:
        magic, _, n_tensors, n_kv = struct.unpack("<4sIQQ", f.read(24))
        if magic != b"GGUF":
            raise CommandError(f"{template} не GGUF")
        meta = []
        for _ in range(n_kv):
            start = f.tell()
            key = _string(f)
            _skip(f, struct.unpack("<I", f.read(4))[0])
            end = f.tell()
            f.seek(start)
            raw = f.read(end - start)
            meta.append(_pack(key) + struct.pack("<II", 4, FILE_TYPE[kind]) if key == "general.file_type" else raw)
        tensors = []
        for _ in range(n_tensors):
            name = _string(f)
            n_dims = struct.unpack("<I", f.read(4))[0]
            dims = list(struct.unpack(f"<{n_dims}Q", f.read(8 * n_dims)))
            f.seek(12, 1)  # тип и смещение исходного (сжатого) тензора не нужны
            tensors.append((name, dims))

    with contextlib.ExitStack() as stack:
        where = {}
        for path in sorted(Path(merged).glob("*.safetensors")):
            handle = stack.enter_context(safe_open(str(path), framework="pt"))
            where.update({key: handle for key in handle.keys()})
        infos, plan, offset = [], [], 0
        for name, dims in tensors:
            key = hf_name(name)
            shape = list(where[key].get_slice(key).get_shape())
            if shape[::-1] != dims:  # в GGUF размеры записаны от младшего к старшему
                raise CommandError(f"{name}: форма {shape} не совпадает с базовой моделью {dims[::-1]}")
            dtype = kind if len(shape) == 2 else F32
            infos.append(_pack(name) + struct.pack(f"<I{len(dims)}QIQ", len(dims), *dims, dtype, offset))
            plan.append((key, dtype))
            offset += -(-BYTES[dtype](math.prod(shape)) // ALIGN) * ALIGN
        with open(out, "wb") as w:
            w.write(struct.pack("<4sIQQ", b"GGUF", 3, len(infos), len(meta)))
            w.writelines(meta)
            w.writelines(infos)
            w.write(b"\0" * (-w.tell() % ALIGN))
            for key, dtype in plan:
                tensor = where[key].get_tensor(key)
                if dtype == Q8_0:
                    data = q8_0(tensor)
                else:
                    data = tensor.to(torch.float16 if dtype == F16 else torch.float32).contiguous().numpy().tobytes()
                w.write(data + b"\0" * (-len(data) % ALIGN))
    return len(infos)


class Command(BaseCommand):
    help = "Собрать модель geodom-ai для Ollama из базовой Qwen и обученного адаптера"

    def add_arguments(self, parser):
        parser.add_argument("--name", default="geodom-ai")
        parser.add_argument("--quantize", default="q8_0", choices=["q8_0", "f16"], help="q8_0 — 3,3 ГБ почти без потерь, f16 — 6 ГБ")
        parser.add_argument("--base-gguf", default="qwen2.5:3b", help="та же базовая модель в Ollama: из неё берутся словарь и настройки")

    def base_gguf(self, tag):
        shown = subprocess.run([ollama_bin(), "show", "--modelfile", tag], capture_output=True, text=True, encoding="utf-8", errors="replace")
        line = next((x for x in shown.stdout.splitlines() if x.startswith("FROM ")), "")
        path = Path(line[5:].strip())
        if shown.returncode or not path.is_file():
            raise CommandError(f"Нет базовой модели {tag} в Ollama: ollama pull {tag}")
        return path

    def handle(self, *args, **o):
        import torch
        from peft import PeftModel
        from transformers import AutoModelForCausalLM, AutoTokenizer

        folder = settings.AI_DIR / "llm"
        adapter = folder / "geodom-lora"
        if not adapter.exists():
            raise CommandError("Адаптера нет: сначала manage.py train_llm")
        template = self.base_gguf(o["base_gguf"])
        merged = folder / "merged"
        weights = merged / "model.safetensors"
        if not weights.exists() or weights.stat().st_mtime < (adapter / "adapter_model.safetensors").stat().st_mtime:
            config = json.loads((adapter / "adapter_config.json").read_text(encoding="utf-8"))
            self.stdout.write(f"Базовая модель {config['base_model_name_or_path']}, вливаю адаптер…")
            model = AutoModelForCausalLM.from_pretrained(config["base_model_name_or_path"], dtype=torch.float16, device_map={"": "cpu"})
            model = PeftModel.from_pretrained(model, adapter).merge_and_unload()
            model.save_pretrained(merged, safe_serialization=True, max_shard_size="20GB")
            AutoTokenizer.from_pretrained(adapter).save_pretrained(merged)
            del model
        gguf = folder / f"geodom-{o['quantize']}.gguf"
        self.stdout.write(f"Перевожу в GGUF ({o['quantize']}) по образцу {o['base_gguf']}…")
        count = to_gguf(template, merged, gguf, Q8_0 if o["quantize"] == "q8_0" else F16)
        self.stdout.write(f"Тензоров записано: {count}, файл {gguf.stat().st_size / 2**30:.1f} ГБ")

        system = llm.SYSTEM.replace('"', '\\"')
        (folder / "Modelfile").write_text(
            f'FROM {gguf}\nTEMPLATE """{TEMPLATE}"""\nSYSTEM "{system}"\n'
            'PARAMETER stop "<|im_end|>"\nPARAMETER stop "<|endoftext|>"\nPARAMETER temperature 0.3\nPARAMETER num_ctx 8192\n',
            encoding="utf-8")
        self.stdout.write(f"Регистрирую в Ollama как {o['name']} (сжатие {o['quantize']})…")
        done = subprocess.run([ollama_bin(), "create", o["name"], "-f", str(folder / "Modelfile")],
                              capture_output=True, text=True, encoding="utf-8", errors="replace")
        if done.returncode:
            raise CommandError(f"ollama create не удался: {done.stderr[-800:]}")
        shutil.rmtree(merged, ignore_errors=True)  # несжатые копии по 6 ГБ больше не нужны
        gguf.unlink(missing_ok=True)
        self.stdout.write(f"Готово. В .env: OLLAMA_MODEL={o['name']}")
