# -*- coding: utf-8 -*-
"""Step 1: clean a WeFlow (ChatLab JSONL) export -> chat-format SFT train/val JSONL.

Input : --base folder with WeFlow ChatLab JSONL exports (default ~/Documents/weflow-export)
Output: clean_train.jsonl, clean_val.jsonl, clean_report.md, clean_preview.txt in --out

Design
------
* only the owner's own text (type 0, type 25 reply-part) is a learning target
* other people's messages are context only
* non-text things become placeholders in context ([图片] ...), never targets
* long (>200 chars), URL, system, empty messages are not targets
* a "turn" = consecutive messages from the same side (no time split inside a session)
* a sample = system + preceding turns of the same session (within budget) + one
  assistant turn (one or several bubbles joined by newline)
* exact-duplicate replies are capped at DUP_CAP occurrences (random, seeded)
* last X% by time becomes validation set
"""
import argparse
import hashlib
import json
import os
import random
import re
import sys
import time
from collections import Counter, defaultdict

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
try:
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HERE = os.path.dirname(os.path.abspath(__file__))


def default_base():
    """WeFlow chat export folder (override with --base or WEFLOW_EXPORT)."""
    return os.environ.get("WEFLOW_EXPORT") or os.path.join(os.path.expanduser("~"), "Documents", "weflow-export")

SESSION_GAP = 1800          # seconds; gap larger than this starts a new session
MAX_TARGET_CHARS = 200      # self messages longer than this are not targets
MAX_CONTEXT_TURNS = 20
MAX_CONTEXT_CHARS = 1600
MAX_CTX_MSG_CHARS = 500     # truncate a single long context message
DUP_CAP = 150               # max occurrences of one identical assistant reply
VAL_FRACTION = 0.03
SEED = 20261216

PLACEHOLDER = {
    1: "[图片]", 2: "[语音]", 3: "[视频]", 4: "[文件]", 7: "[链接]", 8: "[位置]",
    20: "[红包]", 21: "[转账]", 22: "[拍一拍]", 23: "[通话]", 24: "[小程序]",
    26: "[聊天记录]", 27: "[名片]",
}
TARGET_TYPES = {0, 25, 5}

SYSTEM_PRIVATE = "你是可幸，正在微信上和对方聊天。按你平时的口吻自然回复，只输出你要发的内容。"
SYSTEM_GROUP = "你是可幸，正在一个微信群里聊天。按你平时的口吻自然回复，只输出你要发的内容。"

SYS_PAT = re.compile(
    r"撤回了一条消息|^你已添加了|^我通过了你的朋友验证|^现在可以开始聊天了|"
    r"^以上是打招呼|^你已添加|^该条消息已过期|^\[系统\]|^系统消息"
)
URL_PAT = re.compile(r"https?://\S+")
PHONE_PAT = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
EMAIL_PAT = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
ID_PAT = re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")


def mask_pii(s):
    n = 0
    s, k = PHONE_PAT.subn("[手机号]", s); n += k
    s, k = EMAIL_PAT.subn("[邮箱]", s); n += k
    s, k = ID_PAT.subn("[证件号]", s); n += k
    return s, n


def norm_ws(s):
    return s.replace("\u2005", " ").replace("\xa0", " ").strip()


def chip(s, n=MAX_CTX_MSG_CHARS):
    s = s.strip()
    return s if len(s) <= n else s[:n] + "…"


class Turn:
    __slots__ = ("is_self", "ts", "parts", "targets")

    def __init__(self, is_self, ts):
        self.is_self = is_self
        self.ts = ts
        self.parts = []     # [(speaker, text)] for non-self; [(None,text)] for self
        self.targets = []   # eligible self text lines only


def load_chat(path):
    meta = {}
    msgs = []
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for ln, line in enumerate(f):
            if not line.strip():
                continue
            try:
                o = json.loads(line)
            except Exception:
                continue
            if o.get("_type") == "header":
                meta = o.get("meta") or {}
            elif o.get("_type") == "message":
                msgs.append(o)
    return meta, msgs


def msg_to_text(m):
    """Return (display_text or None, target_text or None, reason_if_dropped)."""
    t = m.get("type")
    c = m.get("content")
    if t == 0:
        s = norm_ws(c if isinstance(c, str) else "")
        if not s:
            return None, None, "empty"
        if SYS_PAT.search(s):
            return s, None, "system-ish"
        if URL_PAT.search(s):
            return s, None, "url"
        if len(s) > MAX_TARGET_CHARS:
            return s, None, "too_long"
        return s, s, None
    if t == 25:
        raw = c if isinstance(c, str) else ""
        if "\n引用：" in raw:
            reply, quoted = raw.split("\n引用：", 1)
        else:
            reply, quoted = raw, ""
        s = norm_ws(reply)
        if not s:
            return None, None, "empty_quote"
        if SYS_PAT.search(s):
            return s, None, "system-ish"
        if URL_PAT.search(s):
            return s, None, "url"
        if len(s) > MAX_TARGET_CHARS:
            return s, None, "too_long"
        return s, s, None
    if t == 5:
        s = norm_ws(c if isinstance(c, str) and c.strip() else "[动画表情]")
        return s, s, None
    if t in PLACEHOLDER:
        return PLACEHOLDER[t], None, None
    # 80/99/unknown -> not part of conversation stream
    return None, None, f"type_{t}"


def build_turns(msgs, chat_type, report, self_ids):
    """Returns list of sessions; each session is list of Turn."""
    # sort stable by timestamp
    msgs = sorted(enumerate(msgs), key=lambda iv: (iv[1].get("timestamp") or 0, iv[0]))
    msgs = [m for _, m in msgs]

    sessions = []
    cur = []
    last_ts = None
    turn = None
    for m in msgs:
        ts = m.get("timestamp") or 0
        is_self = m.get("sender") in self_ids
        disp, tgt, why = msg_to_text(m)
        if why:
            report["dropped_self_reason" if is_self else "dropped_other_reason"][why] += 1
            # continue: dropped messages do not split a turn
            continue
        if disp is None:
            continue
        if last_ts is not None and ts - last_ts > SESSION_GAP:
            if cur:
                sessions.append(cur)
            cur = []
            turn = None
        if turn is None or turn.is_self != is_self:
            turn = Turn(is_self, ts)
            cur.append(turn)
        speaker = None
        if not is_self:
            speaker = (m.get("accountName") or "对方").strip() or "对方"
            speaker = speaker[:24]
        turn.parts.append((speaker, chip(disp)))
        if tgt is not None and is_self:
            turn.targets.append(tgt)
        last_ts = ts
    if cur:
        sessions.append(cur)
    return sessions


def turn_user_text(turn, chat_type):
    if chat_type == "group":
        return "\n".join(f"{sp}：{tx}" for sp, tx in turn.parts)
    return "\n".join(tx for _, tx in turn.parts)


def render_context(turns, chat_type):
    """messages for context turns (before the final assistant)."""
    out = []
    for t in turns:
        if t.is_self:
            out.append({"role": "assistant", "content": "\n".join(tx for _, tx in t.parts)})
        else:
            out.append({"role": "user", "content": turn_user_text(t, chat_type)})
    return out


def detect_self_id(files):
    """Pick the sender that appears in the most distinct chats as 'me'."""
    cover = defaultdict(set)
    for path in files:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    o = json.loads(line)
                except Exception:
                    continue
                if o.get("_type") != "message":
                    continue
                s = o.get("sender") or ""
                if s and s not in ("SYSTEM", "unknown"):
                    cover[s].add(path)
    if not cover:
        raise SystemExit("no message senders found - is --base a WeFlow export folder?")
    best = max(cover, key=lambda s: len(cover[s]))
    return best, len(cover[best]), len(files)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default=default_base())
    ap.add_argument("--out", default=HERE)
    ap.add_argument("--self-id", nargs="+", default=None,
                    help="sender id(s) that count as 'me'. Auto-detected from chat coverage if omitted.")
    args = ap.parse_args()

    rng = random.Random(SEED)
    report = {
        "dropped_self_reason": Counter(), "dropped_other_reason": Counter(),
        "chats": 0, "chats_private": 0, "chats_group": 0,
        "raw_messages": 0, "self_messages": 0, "other_messages": 0,
        "sessions": 0, "turns": 0, "self_turns_with_target": 0,
        "self_turns_total": 0,
        "candidates_no_context": 0, "candidates_after_len_budget": 0,
        "pii_masked_msgs": 0,
    }
    pii_hits = 0

    files = []
    for root, _dirs, fns in os.walk(args.base):
        for fn in fns:
            if fn.lower().endswith(".jsonl") and not fn.lower().endswith(".manifest.json"):
                files.append(os.path.join(root, fn))
    files.sort()
    print("jsonl files:", len(files))

    if args.self_id:
        self_ids = set(args.self_id)
    else:
        auto_id, ncover, nfiles = detect_self_id(files)
        self_ids = {auto_id}
        print("[self] auto-detected a sender in %d/%d chats (override with --self-id)" % (ncover, nfiles))

    all_examples = []   # dicts: messages, ts, chat, chat_type, reply, is_self...

    for fi, path in enumerate(files):
        meta, msgs = load_chat(path)
        chat_type = meta.get("type") or "private"
        chat_name = (meta.get("name") or os.path.basename(os.path.dirname(path)) or "?").strip()
        report["chats"] += 1
        report["chats_private" if chat_type == "private" else "chats_group"] += 1
        report["raw_messages"] += len(msgs)
        for m in msgs:
            if m.get("sender") in self_ids:
                report["self_messages"] += 1
            else:
                report["other_messages"] += 1
        sessions = build_turns(msgs, chat_type, report, self_ids)
        report["sessions"] += len(sessions)
        for sess in sessions:
            report["turns"] += len(sess)
            for ti, turn in enumerate(sess):
                if not turn.is_self:
                    continue
                report["self_turns_total"] += 1
                if not turn.targets:
                    continue
                report["self_turns_with_target"] += 1
                if ti == 0:
                    report["candidates_no_context"] += 1
                    continue
                # context: walk back, whole turns, within limits
                ctx = sess[:ti]
                ctx = ctx[-MAX_CONTEXT_TURNS:]
                while ctx and sum(len(tx) for t in ctx for _, tx in t.parts) > MAX_CONTEXT_CHARS:
                    # crude char count via rendered content
                    ctx = ctx[1:]
                if not ctx:
                    report["candidates_after_len_budget"] += 1
                    continue
                ctx_msgs = render_context(ctx, chat_type)
                # PII mask on context + reply
                for mm in ctx_msgs:
                    new, k = mask_pii(mm["content"])
                    if k:
                        pii_hits += k
                        mm["content"] = new
                reply, k = mask_pii("\n".join(turn.targets))
                pii_hits += k
                msgs_out = [{"role": "system", "content": SYSTEM_GROUP if chat_type == "group" else SYSTEM_PRIVATE}]
                msgs_out.extend(ctx_msgs)
                msgs_out.append({"role": "assistant", "content": reply})
                all_examples.append({
                    "messages": msgs_out, "ts": int(turn.ts), "chat": chat_name,
                    "chat_type": chat_type, "reply": reply,
                })
        if (fi + 1) % 100 == 0:
            print(f"  {fi + 1}/{len(files)} examples so far {len(all_examples)}", flush=True)

    report["pii_masked_msgs"] = pii_hits
    print("candidates:", len(all_examples))

    # ---- duplicate cap on exact assistant reply ----
    by_reply = defaultdict(list)
    for i, ex in enumerate(all_examples):
        by_reply[ex["reply"]].append(i)
    keep = []
    capped = 0
    for reply, idxs in by_reply.items():
        if len(idxs) > DUP_CAP:
            capped += 1
            idxs = rng.sample(idxs, DUP_CAP)
        keep.extend(idxs)
    keep.sort()
    dropped_dup = len(all_examples) - len(keep)
    examples = [all_examples[i] for i in keep]
    report["dup_capped_types"] = capped
    report["dropped_by_dup_cap"] = dropped_dup

    # ---- chronological train/val split ----
    examples.sort(key=lambda e: e["ts"])
    n_val = max(1, int(len(examples) * VAL_FRACTION))
    val = examples[-n_val:]
    train = examples[:-n_val]
    cutoff = val[0]["ts"]

    def write_jsonl(path, rows):
        with open(path, "w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")

    write_jsonl(os.path.join(args.out, "clean_train.jsonl"), train)
    write_jsonl(os.path.join(args.out, "clean_val.jsonl"), val)

    # ---- stats for the report ----
    def stat(rows):
        n = len(rows)
        chars = sum(len(e["reply"]) for e in rows)
        lens = sorted(len(e["reply"]) for e in rows)
        toks = sum(len(m["content"]) for e in rows for m in e["messages"])
        return {
            "n": n, "reply_chars": chars,
            "median_reply": lens[n // 2] if n else 0,
            "mean_ctx_msgs": round(sum(len(e["messages"]) - 2 for e in rows) / n, 1) if n else 0,
            "total_chars": toks,
            "group_share": round(sum(1 for e in rows if e["chat_type"] == "group") / n, 3) if n else 0,
        }

    train_stat = stat(train)
    val_stat = stat(val)

    # ---- preview: deterministic spread of examples ----
    picks = [train[i] for i in [0, len(train)//7, len(train)//4, len(train)//2, 3*len(train)//4, len(train)-1] if train]
    picks += [val[0], val[-1]] if val else []
    with open(os.path.join(args.out, "clean_preview.txt"), "w", encoding="utf-8") as f:
        for i, ex in enumerate(picks):
            f.write(f"\n===== [{i}] chat={ex['chat']} type={ex['chat_type']} ts={time.strftime('%Y-%m-%d %H:%M', time.localtime(ex['ts']))} =====\n")
            for m in ex["messages"]:
                f.write(f"[{m['role']}]\n{m['content']}\n")
            f.write("\n")

    # ---- report ----
    lines = []
    lines.append("# 清洗报告（第一步）\n")
    lines.append(f"生成时间：{time.strftime('%Y-%m-%d %H:%M:%S')}\n")
    lines.append("## 原始\n")
    lines.append(f"- 会话文件：{report['chats']}（私聊 {report['chats_private']} / 群聊 {report['chats_group']}）")
    lines.append(f"- 消息：{report['raw_messages']}（本人 {report['self_messages']} / 对方 {report['other_messages']}）")
    lines.append(f"- 时间段：{time.strftime('%Y-%m-%d', time.localtime(examples[0]['ts']))} → {time.strftime('%Y-%m-%d', time.localtime(examples[-1]['ts']))}\n")
    lines.append("## 不是训练目标的消息（本人侧）\n")
    for k, v in report["dropped_self_reason"].most_common():
        lines.append(f"- {k}: {v}")
    lines.append("\n（其他类型不是文本，改为上下文占位符，不作为学习目标）\n")
    lines.append("## 配对结果\n")
    lines.append(f"- 会话段（30 分钟无消息就切开）：{report['sessions']}")
    lines.append(f"- 轮次：{report['turns']}，其中本人轮 {report['self_turns_total']}，有可用文本的 {report['self_turns_with_target']}")
    lines.append(f"- 因位于段首没有上下文而跳过：{report['candidates_no_context']}")
    lines.append(f"- 因上下文超限被清空：{report['candidates_after_len_budget']}")
    lines.append(f"- 候选样本：{len(all_examples)}")
    lines.append(f"- 完全相同的回复封顶 {DUP_CAP} 次：移除 {dropped_dup} 条，涉及 {capped} 种回复")
    lines.append(f"- 最终样本：{len(examples)}（train {len(train)} / val {len(val)}）")
    lines.append(f"- 按时间切分：val 起点 {time.strftime('%Y-%m-%d %H:%M', time.localtime(cutoff))}")
    lines.append(f"- 打码命中：{pii_hits} 处（手机号/邮箱/身份证）")
    lines.append("\n## 分布\n")
    lines.append(f"- train: {train_stat}")
    lines.append(f"- val:   {val_stat}")
    lines.append("\n## 保留得最多的回复（封顶后）\n")
    top = Counter(e["reply"] for e in examples).most_common(25)
    for r, c in top:
        lines.append(f"- {c:4d}  {r[:50]!r}")
    lines.append("\n## 没进训练目标的旧长文（抽查）\n")
    lines.append("见 inspect 输出；长文/URL/系统句不进目标。")
    with open(os.path.join(args.out, "clean_report.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")

    print("train", len(train), "val", len(val))
    print("train stat", train_stat)
    print("val stat", val_stat)
    print("cutoff", time.strftime("%Y-%m-%d %H:%M", time.localtime(cutoff)))
    print("dropped by dup cap:", dropped_dup, "capped types:", capped)
    print("pii hits:", pii_hits)
    print("self drop reasons:", report["dropped_self_reason"].most_common())
    print("other drop reasons:", report["dropped_other_reason"].most_common())


if __name__ == "__main__":
    main()
