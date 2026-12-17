# -*- coding: utf-8 -*-
"""可幸小模型 · 本地命令行聊天（不联网、不上传）

    # base + LoRA adapter (4-bit)
    python chat_local.py --adapter runs/lora_v1

    # merged model (bf16 weights, loaded 4-bit by default)
    python chat_local.py --model models/kexing-v1-merged

    # one-shot, no interactive loop
    python chat_local.py --adapter runs/lora_v1 --once "在吗"

Commands inside chat: /new  (清空上下文), /exit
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
from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig
from peft import PeftModel

DEFAULT_SYSTEM = "你是可幸，正在微信上和对方聊天。按你平时的口吻自然回复，只输出你要发的内容。"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default=os.path.join(HERE, "models", "Qwen3-4B-Instruct-2507"))
    ap.add_argument("--adapter", default="", help="LoRA adapter folder (empty = none, e.g. already merged)")
    ap.add_argument("--no-4bit", action="store_true", help="load full bf16 weights instead of 4-bit")
    ap.add_argument("--temperature", type=float, default=0.8)
    ap.add_argument("--top-p", type=float, default=0.9)
    ap.add_argument("--max-new-tokens", type=int, default=200)
    ap.add_argument("--system", default=DEFAULT_SYSTEM)
    ap.add_argument("--once", default="", help="send one message, print reply, exit")
    ap.add_argument("--seed", type=int, default=20261216)
    ap.add_argument("--device", default="cuda:0")
    args = ap.parse_args()

    torch.manual_seed(args.seed)

    t0 = time.time()
    print("加载模型…", flush=True)
    tokenizer = AutoTokenizer.from_pretrained(args.adapter if args.adapter else args.model, trust_remote_code=True)
    kwargs = dict(device_map={"": args.device}, dtype=torch.bfloat16, attn_implementation="sdpa")
    if not args.no_4bit:
        kwargs["quantization_config"] = BitsAndBytesConfig(
            load_in_4bit=True, bnb_4bit_quant_type="nf4",
            bnb_4bit_use_double_quant=True, bnb_4bit_compute_dtype=torch.bfloat16)
    model = AutoModelForCausalLM.from_pretrained(args.model, **kwargs)
    if args.adapter:
        model = PeftModel.from_pretrained(model, args.adapter)
    model.eval()
    print("就绪 %.0fs  显存 %.2fGB" % (time.time() - t0, torch.cuda.memory_allocated() / 1e9), flush=True)

    messages = [{"role": "system", "content": args.system}]

    def respond():
        prompt = tokenizer.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
        inputs = tokenizer(prompt, return_tensors="pt").to(model.device)
        with torch.no_grad():
            out = model.generate(
                **inputs,
                max_new_tokens=args.max_new_tokens,
                do_sample=args.temperature > 0,
                temperature=max(args.temperature, 1e-5),
                top_p=args.top_p,
                pad_token_id=tokenizer.pad_token_id if tokenizer.pad_token_id is not None else tokenizer.eos_token_id,
            )
        text = tokenizer.decode(out[0][inputs["input_ids"].shape[1]:], skip_special_tokens=True).strip()
        return text

    if args.once:
        messages.append({"role": "user", "content": args.once})
        print(time.strftime("%H:%M:%S"), "你>", args.once)
        print("可幸>", respond())
        return

    print("输入消息回车发送；/new 清空上下文，/exit 退出。")
    while True:
        try:
            user = input("\n你> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not user:
            continue
        if user in ("/exit", "/quit", "exit", "quit"):
            break
        if user == "/new":
            messages = [{"role": "system", "content": args.system}]
            print("(新对话)")
            continue
        messages.append({"role": "user", "content": user})
        reply = respond()
        print("可幸> " + reply.replace("\n", "\n       "))
        messages.append({"role": "assistant", "content": reply})


if __name__ == "__main__":
    main()
