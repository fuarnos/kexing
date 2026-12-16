# -*- coding: utf-8 -*-
"""QLoRA fine-tune Qwen3-4B-Instruct-2507 on the cleaned WeChat dialogues.

Usage examples
  # smoke test
  python train_lora.py --out runs/smoke --limit-train 200 --limit-val 32 --max-steps 4 --eval-steps 4 --save-steps 4
  # real run
  python train_lora.py --out runs/lora_v1
"""
import argparse, json, math, os, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
os.environ.setdefault("USE_HUB_KERNELS", "NO")       # no triton on Windows
os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")

import torch
from datasets import load_dataset
from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig, TrainerCallback
from peft import LoraConfig
from trl import SFTConfig, SFTTrainer


class ProgressCallback(TrainerCallback):
    """Append numeric progress to <out>/progress.jsonl for progress_server.py."""

    def __init__(self, out_dir, meta):
        self.path = os.path.join(out_dir, "progress.jsonl")
        self.meta_path = os.path.join(out_dir, "progress_meta.json")
        self.meta = meta

    def _write(self, rec):
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def on_train_begin(self, args, state, control, **kwargs):
        t = time.time()
        meta = dict(self.meta)
        meta.update({"total_steps": state.max_steps, "started": t})
        with open(self.meta_path, "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False)
        if state.global_step == 0:
            open(self.path, "w", encoding="utf-8").close()
        self._write({"kind": "start", "t": t, "step": state.global_step})

    def on_log(self, args, state, control, logs=None, **kwargs):
        if not logs:
            return
        rec = {"kind": "eval" if "eval_loss" in logs else "log",
               "t": time.time(), "step": state.global_step}
        for k, v in logs.items():
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                rec[k] = v
        self._write(rec)

    def on_train_end(self, args, state, control, **kwargs):
        self._write({"kind": "done", "t": time.time(), "step": state.global_step})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default=os.path.join(HERE, "models", "Qwen3-4B-Instruct-2507"))
    ap.add_argument("--train", default=os.path.join(HERE, "train_fit.jsonl"))
    ap.add_argument("--val", default=os.path.join(HERE, "val_fit.jsonl"))
    ap.add_argument("--out", default=os.path.join(HERE, "runs", "lora_v1"))
    ap.add_argument("--max-length", type=int, default=1024)
    ap.add_argument("--epochs", type=float, default=1.0)
    ap.add_argument("--max-steps", type=int, default=-1)
    ap.add_argument("--bs", type=int, default=1)
    ap.add_argument("--grad-accum", type=int, default=16)
    ap.add_argument("--lr", type=float, default=1e-4)
    ap.add_argument("--lora-r", type=int, default=16)
    ap.add_argument("--lora-alpha", type=int, default=32)
    ap.add_argument("--lora-dropout", type=float, default=0.05)
    ap.add_argument("--save-steps", type=int, default=250)
    ap.add_argument("--eval-steps", type=int, default=250)
    ap.add_argument("--logging-steps", type=int, default=5)
    ap.add_argument("--limit-train", type=int, default=0)
    ap.add_argument("--limit-val", type=int, default=0)
    ap.add_argument("--seed", type=int, default=20261216)
    ap.add_argument("--resume", default="")
    ap.add_argument("--save-total-limit", type=int, default=3)
    ap.add_argument("--optim", default="adamw_torch")
    ap.add_argument("--eval-on-start", action="store_true")
    ap.add_argument("--no-eval", action="store_true")
    ap.add_argument("--packing", action="store_true")
    ap.add_argument("--packing-strategy", default="bfd")
    ap.add_argument("--no-grad-ckpt", action="store_true")
    args = ap.parse_args()

    os.makedirs(args.out, exist_ok=True)
    t0 = time.time()

    print("[load] tokenizer", flush=True)
    tokenizer = AutoTokenizer.from_pretrained(args.model, trust_remote_code=True)
    tokenizer.padding_side = "right"
    if tokenizer.pad_token is None:
        tokenizer.pad_token = tokenizer.eos_token

    print("[data] loading jsonl", flush=True)
    ds = load_dataset("json", data_files={"train": args.train, "val": args.val})
    train_ds = ds["train"]
    val_ds = ds["val"]
    if args.limit_train:
        train_ds = train_ds.select(range(args.limit_train))
    if args.limit_val:
        val_ds = val_ds.select(range(args.limit_val))
    print("  train", len(train_ds), "val", len(val_ds), flush=True)

    print("[model] loading 4-bit ...", flush=True)
    bnb = BitsAndBytesConfig(
        load_in_4bit=True,
        bnb_4bit_quant_type="nf4",
        bnb_4bit_use_double_quant=True,
        bnb_4bit_compute_dtype=torch.bfloat16,
    )
    model = AutoModelForCausalLM.from_pretrained(
        args.model,
        quantization_config=bnb,
        device_map={"": 0},
        dtype=torch.bfloat16,
        attn_implementation="sdpa",
    )
    model.config.use_cache = False
    nparams = sum(p.numel() for p in model.parameters())
    print("  loaded %.2fB params, %.1fs, vram %.1f GB" % (
        nparams / 1e9, time.time() - t0, torch.cuda.memory_allocated() / 1e9), flush=True)

    peft_cfg = LoraConfig(
        r=args.lora_r,
        lora_alpha=args.lora_alpha,
        lora_dropout=args.lora_dropout,
        bias="none",
        task_type="CAUSAL_LM",
        target_modules=["q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj"],
    )

    total_steps = args.max_steps if args.max_steps > 0 else math.ceil(
        len(train_ds) * args.epochs / (args.bs * args.grad_accum))
    warmup_steps = int(total_steps * 0.03) if args.max_steps <= 0 else 0

    sft_args = SFTConfig(
        output_dir=args.out,
        per_device_train_batch_size=args.bs,
        per_device_eval_batch_size=2,
        gradient_accumulation_steps=args.grad_accum,
        num_train_epochs=args.epochs,
        max_steps=args.max_steps,
        learning_rate=args.lr,
        lr_scheduler_type="cosine",
        warmup_steps=warmup_steps,
        optim=args.optim,
        weight_decay=0.0,
        max_grad_norm=1.0,
        bf16=True,
        gradient_checkpointing=not args.no_grad_ckpt,
        gradient_checkpointing_kwargs={"use_reentrant": False},
        max_length=args.max_length,
        packing=args.packing,
        packing_strategy=args.packing_strategy,
        assistant_only_loss=True,
        logging_steps=args.logging_steps,
        logging_first_step=True,
        save_strategy="steps",
        save_steps=args.save_steps,
        save_total_limit=args.save_total_limit,
        eval_strategy="steps" if (len(val_ds) and not args.no_eval) else "no",
        eval_steps=args.eval_steps,
        eval_on_start=args.eval_on_start,
        report_to="none",
        seed=args.seed,
        data_seed=args.seed,
        dataloader_num_workers=0,
        remove_unused_columns=True,
        do_train=True,
        disable_tqdm=False,
    )

    trainer = SFTTrainer(
        model=model,
        args=sft_args,
        train_dataset=train_ds,
        eval_dataset=val_ds if len(val_ds) else None,
        processing_class=tokenizer,
        peft_config=peft_cfg,
        callbacks=[ProgressCallback(args.out, {
            "model": os.path.basename(args.model.rstrip("\\/")),
            "max_length": args.max_length, "bs": args.bs, "grad_accum": args.grad_accum,
            "lr": args.lr, "epochs": args.epochs, "train_size": len(train_ds),
            "val_size": len(val_ds), "lora_r": args.lora_r, "lora_alpha": args.lora_alpha,
            "grad_checkpointing": not args.no_grad_ckpt,
        })],
    )

    trainable = sum(p.numel() for p in trainer.model.parameters() if p.requires_grad)
    print("[train] total_steps=%d warmup=%d trainable=%.2fM vram_after_setup=%.1fGB" % (
        total_steps, warmup_steps, trainable / 1e6, torch.cuda.memory_allocated() / 1e9), flush=True)

    trainer.train(resume_from_checkpoint=(args.resume or None))
    print("[mem] max_allocated=%.2fGB max_reserved=%.2fGB" % (
        torch.cuda.max_memory_allocated() / 1e9, torch.cuda.max_memory_reserved() / 1e9), flush=True)
    trainer.save_model(args.out)
    tokenizer.save_pretrained(args.out)
    print("[done] saved to", args.out, "elapsed %.1f min" % ((time.time() - t0) / 60), flush=True)
    if trainer.state.log_history:
        with open(os.path.join(args.out, "log_history.json"), "w", encoding="utf-8") as f:
            json.dump(trainer.state.log_history, f, ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
