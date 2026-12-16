#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Drop samples longer than max_length Qwen tokens BEFORE training.

Right-side truncation would cut off the assistant reply, so we simply leave
over-long samples out instead (about 0.4% of the train split in our data).

Reads  clean_train.jsonl / clean_val.jsonl
Writes train_fit.jsonl / val_fit.jsonl (messages only) + token_len_report.json
"""
import argparse
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from transformers import AutoTokenizer


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default=os.path.join(HERE, "models", "Qwen3-4B-Instruct-2507"))
    ap.add_argument("--max-len", type=int, default=1024)
    ap.add_argument("--out", default=HERE)
    args = ap.parse_args()

    tok = AutoTokenizer.from_pretrained(args.model)
    t0 = time.time()
    report = {}
    for split in ("train", "val"):
        src = os.path.join(args.out, f"clean_{split}.jsonl")
        dst = os.path.join(args.out, f"{split}_fit.jsonl")
        lens = []
        kept = dropped = 0
        with open(src, encoding="utf-8") as f, open(dst, "w", encoding="utf-8") as g:
            for line in f:
                if not line.strip():
                    continue
                ex = json.loads(line)
                ids = tok.apply_chat_template(
                    ex["messages"], tokenize=True, add_generation_prompt=False, return_dict=True
                )["input_ids"]
                lens.append(len(ids))
                if len(ids) <= args.max_len:
                    g.write(json.dumps({"messages": ex["messages"]}, ensure_ascii=False) + "\n")
                    kept += 1
                else:
                    dropped += 1
        lens.sort()
        report[split] = {
            "total": kept + dropped, "kept": kept, "dropped_over_max": dropped,
            "p50": lens[len(lens) // 2], "p90": lens[int(len(lens) * .9)],
            "p99": lens[int(len(lens) * .99)], "max": lens[-1],
            "mean": round(sum(lens) / len(lens), 1),
        }
        print(split, report[split], "elapsed %.0fs" % (time.time() - t0), flush=True)

    with open(os.path.join(args.out, "token_len_report.json"), "w", encoding="utf-8") as f:
        json.dump({"max_len": args.max_len, **report}, f, ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
