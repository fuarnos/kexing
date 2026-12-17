# -*- coding: utf-8 -*-
"""Merge a QLoRA adapter back into the full base model and save a standalone model.

    python merge_lora.py --adapter runs/lora_v1 --out models/kexing-v1-merged

The adapter's weights are small (LoRA only); the merged model is ~8GB bf16 and is
saved locally. It can then be loaded by chat_local.py (with --no-adapter) or
converted to GGUF separately.
"""
import argparse
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
os.environ.setdefault("USE_HUB_KERNELS", "NO")
os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")

import torch
from peft import PeftModel
from transformers import AutoModelForCausalLM, AutoTokenizer


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default=os.path.join(HERE, "models", "Qwen3-4B-Instruct-2507"))
    ap.add_argument("--adapter", default=os.path.join(HERE, "runs", "lora_v1"))
    ap.add_argument("--out", default=os.path.join(HERE, "models", "kexing-v1-merged"))
    ap.add_argument("--device", default="cuda:0")
    args = ap.parse_args()

    t0 = time.time()
    print("[1/3] load base tokenizer + model ...", flush=True)
    tokenizer = AutoTokenizer.from_pretrained(args.base, trust_remote_code=True)
    model = AutoModelForCausalLM.from_pretrained(
        args.base,
        dtype=torch.bfloat16,
        device_map={"": args.device},
        attn_implementation="sdpa",
    )
    print("  base loaded %.1fs, vram %.1fGB" % (time.time() - t0, torch.cuda.memory_allocated() / 1e9), flush=True)

    print("[2/3] load adapter + merge ...", flush=True)
    if not os.path.isfile(os.path.join(args.adapter, "adapter_config.json")):
        raise SystemExit("adapter_config.json not found in " + args.adapter + " (is it a finished run?)")
    peft_model = PeftModel.from_pretrained(model, args.adapter)
    merged = peft_model.merge_and_unload()
    print("  merged %.1fs" % (time.time() - t0), flush=True)

    print("[3/3] save ->", args.out, flush=True)
    os.makedirs(args.out, exist_ok=True)
    merged.save_pretrained(args.out, safe_serialization=True)
    tokenizer.save_pretrained(args.out)
    print("[done] %.1f min, saved %s" % ((time.time() - t0) / 60, args.out), flush=True)


if __name__ == "__main__":
    main()
