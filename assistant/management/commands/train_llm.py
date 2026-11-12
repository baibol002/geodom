"""Дообучить открытую модель Qwen2.5-Instruct на диалогах GeoDom (make_llm_dataset) методом QLoRA.

Базовая модель грузится в 4 битах, учатся только небольшие матрицы LoRA (десятки мегабайт), поэтому
3B-модель помещается в видеокарту на 8 ГБ. Ошибку считаем только по ответам помощника: вызовам
инструментов и итоговому тексту. Реплики пользователя и ответы инструментов модель не учит, а читает.
"""
import json
import random
import time

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from assistant import tools

BASE = "Qwen/Qwen2.5-3B-Instruct"


def assistant_spans(tokenizer, messages, train_from):
    """Текст диалога в формате модели и участки ответов помощника (по символам), на которых считается ошибка."""
    full = tokenizer.apply_chat_template(messages, tools=tools.SCHEMAS, tokenize=False)
    spans = []
    for i in range(train_from, len(messages)):
        if messages[i]["role"] != "assistant":
            continue
        before = tokenizer.apply_chat_template(messages[:i], tools=tools.SCHEMAS, tokenize=False, add_generation_prompt=True)
        after = tokenizer.apply_chat_template(messages[:i + 1], tools=tools.SCHEMAS, tokenize=False)
        if not full.startswith(after) or not after.startswith(before):
            return full, None
        spans.append((len(before), len(after)))
    return full, spans


def answer_loss(model, inputs, num_items=None):
    """Ошибка только на ответах помощника. Обычный расчёт строит вероятности 152 тысяч слов словаря
    для всех ~1500 позиций диалога (около 2,5 ГБ на диалог); здесь словарь считается только там,
    где модель учится, это десятая часть позиций. Памяти и времени уходит в разы меньше."""
    import torch.nn.functional as F
    causal = model.get_base_model()
    hidden = causal.model(input_ids=inputs["input_ids"], attention_mask=inputs["attention_mask"]).last_hidden_state
    labels = inputs["labels"][:, 1:]
    keep = labels != -100
    logits = causal.lm_head(hidden[:, :-1][keep]).float()
    total = F.cross_entropy(logits, labels[keep], reduction="sum")
    return total / (num_items if num_items else keep.sum().clamp(min=1))


def encode(tokenizer, row, limit):
    text, spans = assistant_spans(tokenizer, row["messages"], row["train_from"])
    if not spans:
        return None
    enc = tokenizer(text, return_offsets_mapping=True, add_special_tokens=False)
    if len(enc["input_ids"]) > limit:
        return None
    labels = [tok if any(a <= start < b for a, b in spans) else -100
              for tok, (start, _) in zip(enc["input_ids"], enc["offset_mapping"])]
    return {"input_ids": enc["input_ids"], "attention_mask": enc["attention_mask"], "labels": labels}


class Command(BaseCommand):
    help = "QLoRA-дообучение Qwen2.5 на диалогах GeoDom; адаптер сохраняется в AI_DIR/llm/geodom-lora"

    def add_arguments(self, parser):
        parser.add_argument("--base", default=BASE)
        parser.add_argument("--epochs", type=float, default=2)
        parser.add_argument("--lr", type=float, default=2e-4)
        parser.add_argument("--rank", type=int, default=32)
        parser.add_argument("--max-len", type=int, default=2048)
        parser.add_argument("--batch", type=int, default=2)
        parser.add_argument("--accum", type=int, default=8)
        parser.add_argument("--limit", type=int, default=0, help="взять первые N диалогов (быстрая проба)")
        parser.add_argument("--resume", action="store_true", help="продолжить с последней контрольной точки (сохраняются каждые 100 шагов)")
        parser.add_argument("--extend", default="", help="дообучить готовый адаптер: виды диалогов через запятую берутся целиком, "
                                                         "из остальных — --replay случайных, чтобы модель не забыла старое")
        parser.add_argument("--replay", type=int, default=900)

    def handle(self, *args, **o):
        import torch
        from datasets import Dataset
        from peft import LoraConfig, get_peft_model
        from transformers import (AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig, DataCollatorForSeq2Seq, Trainer,
                                  TrainingArguments)

        if not torch.cuda.is_available():
            raise CommandError("Нужна видеокарта NVIDIA с CUDA")
        path = settings.AI_DIR / "datasets" / "llm" / "train.jsonl"
        if not path.exists():
            raise CommandError("Сначала manage.py make_llm_dataset")
        rows = [json.loads(line) for line in path.open(encoding="utf-8")]
        if o["limit"]:
            rows = rows[:o["limit"]]
        kinds = {k.strip() for k in o["extend"].split(",") if k.strip()}
        if kinds:
            other = [r for r in rows if r["kind"] not in kinds]
            rows = [r for r in rows if r["kind"] in kinds] + random.Random(2).sample(other, min(o["replay"], len(other)))
        tokenizer = AutoTokenizer.from_pretrained(o["base"])
        encoded = [e for e in (encode(tokenizer, r, o["max_len"]) for r in rows) if e]
        random.Random(1).shuffle(encoded)
        hold = max(50, len(encoded) // 30)
        train, valid = Dataset.from_list(encoded[hold:]), Dataset.from_list(encoded[:hold])
        lengths = [len(e["input_ids"]) for e in encoded]
        self.stdout.write(f"Диалогов {len(rows)}, годных {len(encoded)} (обучение {len(train)}, проверка {len(valid)}); "
                          f"токенов в среднем {sum(lengths) // len(lengths)}, максимум {max(lengths)}")

        quant = BitsAndBytesConfig(load_in_4bit=True, bnb_4bit_quant_type="nf4", bnb_4bit_use_double_quant=True,
                                   bnb_4bit_compute_dtype=torch.bfloat16)
        model = AutoModelForCausalLM.from_pretrained(o["base"], quantization_config=quant, dtype=torch.bfloat16, device_map={"": 0})
        model.gradient_checkpointing_enable(gradient_checkpointing_kwargs={"use_reentrant": False})
        model.enable_input_require_grads()
        out = settings.AI_DIR / "llm"
        if kinds:
            from peft import PeftModel
            model = PeftModel.from_pretrained(model, out / "geodom-lora", is_trainable=True)
        else:
            model = get_peft_model(model, LoraConfig(r=o["rank"], lora_alpha=o["rank"] * 2, lora_dropout=0.05, task_type="CAUSAL_LM",
                                                     target_modules=["q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj"]))
        trainable = sum(p.numel() for p in model.parameters() if p.requires_grad)
        self.stdout.write(f"Учится параметров LoRA: {trainable / 1e6:.1f} млн из {sum(p.numel() for p in model.parameters()) / 1e9:.2f} млрд")

        arguments = TrainingArguments(
            output_dir=str(out / "checkpoints"), num_train_epochs=o["epochs"], learning_rate=o["lr"],
            per_device_train_batch_size=o["batch"], per_device_eval_batch_size=o["batch"], gradient_accumulation_steps=o["accum"],
            lr_scheduler_type="cosine", warmup_steps=0.03, weight_decay=0.0, bf16=True, optim="adamw_torch",  # paged-оптимизатор на Windows роняет драйвер (UVM)
            gradient_checkpointing=True, train_sampling_strategy="group_by_length", logging_steps=10, eval_strategy="steps", eval_steps=100,
            save_strategy="steps", save_steps=100, save_total_limit=2, load_best_model_at_end=True, metric_for_best_model="eval_loss",
            report_to=[], dataloader_num_workers=0, remove_unused_columns=False, prediction_loss_only=True)

        class AnswerTrainer(Trainer):
            def compute_loss(self, model, inputs, return_outputs=False, num_items_in_batch=None):
                loss = answer_loss(model, inputs, num_items_in_batch)
                return (loss, {}) if return_outputs else loss

        trainer = AnswerTrainer(model=model, args=arguments, train_dataset=train, eval_dataset=valid,
                          data_collator=DataCollatorForSeq2Seq(tokenizer, padding=True, label_pad_token_id=-100))
        started = time.time()
        trainer.train(resume_from_checkpoint=o["resume"] or None)
        metrics = trainer.evaluate()
        model.save_pretrained(out / "geodom-lora")
        tokenizer.save_pretrained(out / "geodom-lora")
        report = {"base": o["base"], "dialogs": len(encoded), "epochs": o["epochs"], "rank": o["rank"],
                  "eval_loss": round(metrics["eval_loss"], 4), "minutes": round((time.time() - started) / 60, 1),
                  "log": [h for h in trainer.state.log_history if "loss" in h or "eval_loss" in h]}
        (out / "geodom-lora" / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
        self.stdout.write(f"Готово за {report['minutes']} мин, потеря на проверке {report['eval_loss']}. Адаптер: {out / 'geodom-lora'}")
