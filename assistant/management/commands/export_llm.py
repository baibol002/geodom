"""Влить адаптер LoRA в базовую модель и зарегистрировать её в Ollama как geodom-ai (сжатие q4_K_M, около 2 ГБ)."""
import json
import os
import shutil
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
{{- else if .ToolCalls }}{{ range $j, $c := .ToolCalls }}{{ if $j }}
{{ end }}<tool_call>
{"name": "{{ $c.Function.Name }}", "arguments": {{ $c.Function.Arguments }}}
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


class Command(BaseCommand):
    help = "Собрать модель geodom-ai для Ollama из базовой Qwen и обученного адаптера"

    def add_arguments(self, parser):
        parser.add_argument("--name", default="geodom-ai")
        parser.add_argument("--quantize", default="q4_K_M")

    def handle(self, *args, **o):
        import torch
        from peft import PeftModel
        from transformers import AutoModelForCausalLM, AutoTokenizer

        folder = settings.AI_DIR / "llm"
        adapter = folder / "geodom-lora"
        if not adapter.exists():
            raise CommandError("Адаптера нет: сначала manage.py train_llm")
        config = json.loads((adapter / "adapter_config.json").read_text(encoding="utf-8"))
        self.stdout.write(f"Базовая модель {config['base_model_name_or_path']}, вливаю адаптер…")
        model = AutoModelForCausalLM.from_pretrained(config["base_model_name_or_path"], dtype=torch.float16, device_map={"": "cpu"})
        model = PeftModel.from_pretrained(model, adapter).merge_and_unload()
        merged = folder / "merged"
        model.save_pretrained(merged, safe_serialization=True)
        AutoTokenizer.from_pretrained(adapter).save_pretrained(merged)
        del model

        system = llm.SYSTEM.replace('"', '\\"')
        (folder / "Modelfile").write_text(
            f'FROM {merged}\nTEMPLATE """{TEMPLATE}"""\nSYSTEM "{system}"\n'
            'PARAMETER stop "<|im_end|>"\nPARAMETER stop "<|endoftext|>"\nPARAMETER temperature 0.3\nPARAMETER num_ctx 8192\n',
            encoding="utf-8")
        self.stdout.write(f"Регистрирую в Ollama как {o['name']} (сжатие {o['quantize']})…")
        done = subprocess.run([ollama_bin(), "create", o["name"], "-f", str(folder / "Modelfile"), "--quantize", o["quantize"]],
                              capture_output=True, text=True, encoding="utf-8", errors="replace")
        if done.returncode:
            raise CommandError(f"ollama create не удался: {done.stderr[-800:]}")
        shutil.rmtree(merged, ignore_errors=True)  # несжатая копия на 6 ГБ больше не нужна
        self.stdout.write(f"Готово. В .env: OLLAMA_MODEL={o['name']}")
