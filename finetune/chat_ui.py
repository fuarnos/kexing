# -*- coding: utf-8 -*-
"""可幸 · 本地小模型聊天窗口（可以切换模型/checkpoint）

    python chat_ui.py                 # 打开 http://127.0.0.1:8766/
    python chat_ui.py --port 8766 --no-browser

只监听 127.0.0.1：对话和模型都只在本机，没有外部请求。
模型列表会自动发现：
  * models/Qwen3-4B-Instruct-2507          基座（4-bit 加载）
  * runs/ 下带 adapter_config.json 的目录   QLoRA adapter（含 checkpoint-*）
  * models/ 里其它可加载的完整模型目录
"""
import argparse
import gc
import json
import os
import re
import sys
import threading
import time
import traceback
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
os.environ.setdefault("USE_HUB_KERNELS", "NO")
os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")

RUNS_DIR = os.path.join(HERE, "runs")
MODELS_DIR = os.path.join(HERE, "models")
BASE_DIR = os.path.join(MODELS_DIR, "Qwen3-4B-Instruct-2507")
HIDDEN_PREFIXES = ("smoke", "bm_")
MAX_PROMPT_TOKENS = 4096
DEFAULT_SYSTEM = "你是可幸，正在微信上和对方聊天。按你平时的口吻自然回复，只输出你要发的内容。"


# --------------------------------------------------------------------------- discovery
def _eval_losses(run_name):
    """step -> eval_loss for a run's progress.jsonl."""
    out = {}
    p = os.path.join(RUNS_DIR, run_name, "progress.jsonl")
    if not os.path.isfile(p):
        return out
    try:
        for line in open(p, encoding="utf-8", errors="replace"):
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except Exception:
                continue
            if r.get("kind") == "eval" and r.get("eval_loss") is not None:
                out[r.get("step")] = r.get("eval_loss")
    except Exception:
        pass
    return out


def _adapter_info(path):
    """Build a model descriptor for an adapter directory (or None if hidden/junk)."""
    rel = os.path.relpath(path, RUNS_DIR).replace("\\", "/")
    top = rel.split("/")[0]
    if top.startswith(HIDDEN_PREFIXES):
        return None
    m = re.search(r"(\d+)$", rel.split("/")[-1])
    step = int(m.group(1)) if m else None
    if "/" in rel:
        run_name = rel.split("/")[0]
    else:
        run_name = re.sub(r"[_-]kept[_-].*$", "", rel) or rel
    ev = _eval_losses(run_name).get(step) if step is not None else None

    if "/" in rel and rel.split("/")[-1].startswith("checkpoint-"):
        label = "%s · %d 步" % (rel.split("/")[0], step or 0)
    elif "kept" in rel:
        label = "%s · %d 步（另存）" % (run_name, step or 0)
    else:
        label = rel
    return {
        "id": "adapter:" + rel,
        "label": label,
        "kind": "adapter",
        "step": step,
        "eval_loss": round(ev, 4) if ev is not None else None,
        "path": path,
    }


def discover_models():
    out = []
    if os.path.isfile(os.path.join(BASE_DIR, "config.json")):
        out.append({"id": "base", "label": "基座 · Qwen3-4B-Instruct-2507（未微调）", "kind": "base",
                    "step": None, "eval_loss": None, "path": BASE_DIR})

    adapters = []
    if os.path.isdir(RUNS_DIR):
        for root, dirs, files in os.walk(RUNS_DIR):
            rel = os.path.relpath(root, RUNS_DIR).replace("\\", "/")
            if rel.count("/") >= 3:
                dirs[:] = []
                continue
            if "adapter_config.json" in files:
                info = _adapter_info(root)
                if info:
                    adapters.append(info)
                dirs[:] = []
    adapters.sort(key=lambda x: (x.get("step") or 10**9, x["label"]))
    out.extend(adapters)

    if os.path.isdir(MODELS_DIR):
        for name in sorted(os.listdir(MODELS_DIR)):
            p = os.path.join(MODELS_DIR, name)
            if os.path.abspath(p) == os.path.abspath(BASE_DIR):
                continue
            if os.path.isfile(os.path.join(p, "config.json")) and (
                    os.path.isfile(os.path.join(p, "model.safetensors")) or
                    any(f.endswith(".safetensors") for f in os.listdir(p))):
                out.append({"id": "model:" + name, "label": name, "kind": "merged",
                            "step": None, "eval_loss": None, "path": p})

    # recommended = adapter with the lowest recorded eval_loss (else the base)
    cand = [m for m in out if m["eval_loss"] is not None]
    rec = min(cand, key=lambda m: m["eval_loss"])["id"] if cand else (out[0]["id"] if out else None)
    for m in out:
        m["recommended"] = (m["id"] == rec)
    return out, rec


# --------------------------------------------------------------------------- engine
class Engine:
    def __init__(self):
        self.lock = threading.Lock()
        self.model = None
        self.tokenizer = None
        self.current = None
        self.info = None

    def _unload(self):
        self.model = None
        self.tokenizer = None
        gc.collect()
        try:
            import torch
            torch.cuda.empty_cache()
        except Exception:
            pass

    def _load(self, info):
        import torch
        from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig
        from peft import PeftModel

        tok_src = info["path"] if info["kind"] == "merged" else BASE_DIR
        tok = AutoTokenizer.from_pretrained(tok_src, trust_remote_code=True)
        if tok.pad_token is None:
            tok.pad_token = tok.eos_token

        kwargs = dict(device_map={"": 0}, dtype=torch.bfloat16, attn_implementation="sdpa")
        kwargs["quantization_config"] = BitsAndBytesConfig(
            load_in_4bit=True, bnb_4bit_quant_type="nf4",
            bnb_4bit_use_double_quant=True, bnb_4bit_compute_dtype=torch.bfloat16)
        model = AutoModelForCausalLM.from_pretrained(tok_src, **kwargs)
        if info["kind"] == "adapter":
            model = PeftModel.from_pretrained(model, info["path"])
        model.eval()
        self.model = model
        self.tokenizer = tok
        self.info = info

    def switch(self, model_id):
        with self.lock:
            models, _ = discover_models()
            info = next((m for m in models if m["id"] == model_id), None)
            if info is None:
                return {"ok": False, "error": "找不到这个模型：" + str(model_id)}
            if self.current == model_id and self.model is not None:
                return {"ok": True, "id": model_id, "seconds": 0, "cached": True}
            t0 = time.time()
            self._unload()
            self.current = None
            try:
                self._load(info)
            except Exception as e:
                traceback.print_exc()
                self._unload()
                return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
            self.current = model_id
            secs = round(time.time() - t0, 1)
            print("[switch] %s  (%.1fs)" % (info["label"], secs), flush=True)
            return {"ok": True, "id": model_id, "seconds": secs}

    def chat(self, body):
        with self.lock:
            if self.model is None or self.current is None:
                return {"ok": False, "error": "还没有加载模型"}
            if body.get("id") and body["id"] != self.current:
                return {"ok": False, "error": "当前模型已经换了，请刷新页面重试"}
            import torch

            msgs = body.get("messages") or []
            if not msgs or msgs[0].get("role") != "system":
                msgs = [{"role": "system", "content": DEFAULT_SYSTEM}] + msgs
            clean = [{"role": m.get("role", "user"), "content": str(m.get("content", ""))}
                     for m in msgs if m.get("role") in ("system", "user", "assistant")]
            if not any(m["role"] == "user" for m in clean):
                return {"ok": False, "error": "没有用户消息"}

            tok = self.tokenizer

            def render(mm):
                return tok.apply_chat_template(mm, tokenize=False, add_generation_prompt=True)

            prompt = render(clean)
            ids = tok(prompt, add_special_tokens=False).input_ids
            dropped = 0
            while len(ids) > MAX_PROMPT_TOKENS and len(clean) > 2:
                # drop the oldest message after the system prompt
                del clean[1]
                dropped += 1
                prompt = render(clean)
                ids = tok(prompt, add_special_tokens=False).input_ids
            inp = torch.tensor([ids], device="cuda")
            attn = torch.ones_like(inp)

            temperature = float(body.get("temperature", 0.8) or 0)
            top_p = float(body.get("top_p", 0.9) or 0.9)
            max_new = int(body.get("max_new_tokens", 220) or 220)
            max_new = max(16, min(max_new, 1024))

            t0 = time.time()
            with torch.no_grad():
                out = self.model.generate(
                    input_ids=inp, attention_mask=attn,
                    max_new_tokens=max_new,
                    do_sample=temperature > 0,
                    temperature=max(temperature, 1e-4),
                    top_p=top_p,
                    repetition_penalty=1.05,
                    pad_token_id=tok.pad_token_id,
                )
            new_ids = out[0][inp.shape[1]:]
            text = tok.decode(new_ids, skip_special_tokens=True).strip()
            return {"ok": True, "reply": text, "seconds": round(time.time() - t0, 2),
                    "tokens": int(len(new_ids)), "prompt_tokens": len(ids), "dropped_history": dropped}


ENGINE = Engine()


# --------------------------------------------------------------------------- HTTP
HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>可幸 · 本地小模型</title>
<style>
:root{
  --bg:#0b0f17; --panel:#121826; --line:#223047; --line2:#1a2536;
  --text:#e8eef8; --muted:#8b9bb2; --teal:#5eead4; --blue:#60a5fa; --amber:#fbbf24; --rose:#fb7185;
}
*{box-sizing:border-box}
html,body{margin:0;height:100%}
body{
  background:
   radial-gradient(1000px 480px at 90% -10%,rgba(56,189,248,.10),transparent 60%),
   radial-gradient(800px 500px at -10% 110%,rgba(52,211,153,.07),transparent 60%),
   var(--bg);
  color:var(--text);font-family:"Segoe UI","Microsoft YaHei UI","PingFang SC",system-ui,sans-serif;
  font-size:14px;line-height:1.55;display:flex;flex-direction:column;
}
header{display:flex;justify-content:space-between;align-items:center;padding:16px 24px 10px;max-width:1240px;width:100%;margin:0 auto}
.brand{display:flex;align-items:center;gap:12px}
.logo{width:40px;height:40px;border-radius:12px;display:flex;align-items:center;justify-content:center;
  background:linear-gradient(135deg,rgba(94,234,212,.18),rgba(96,165,250,.18));border:1px solid var(--line);
  font-weight:700;color:var(--teal);font-size:16px;letter-spacing:1px}
h1{font-size:19px;margin:0;font-weight:650;letter-spacing:.3px}
.sub{color:var(--muted);font-size:12px}
.pill{display:inline-flex;align-items:center;gap:8px;padding:6px 12px;border-radius:999px;font-size:12.5px;
  border:1px solid var(--line);background:var(--panel);color:var(--muted);white-space:nowrap}
.pill .dot{width:8px;height:8px;border-radius:50%;background:currentColor}
.pill.ok{color:#34d399;border-color:rgba(52,211,153,.35);background:rgba(52,211,153,.07)}
.pill.busy{color:var(--amber);border-color:rgba(251,191,36,.35);background:rgba(251,191,36,.06)}
main{display:flex;gap:16px;padding:8px 24px 16px;max-width:1240px;width:100%;margin:0 auto;flex:1;min-height:0}
.side{width:285px;flex:0 0 285px;display:flex;flex-direction:column;min-height:0}
.side-title{font-size:13px;color:var(--muted);margin:2px 2px 9px;display:flex;justify-content:space-between}
.side-title .tiny{font-size:11px}
#modelList{overflow:auto;padding-right:4px;flex:0 1 auto;min-height:0}
.model{border:1px solid var(--line2);background:rgba(18,24,38,.7);border-radius:12px;padding:10px 12px;margin-bottom:8px;cursor:pointer;transition:.15s;position:relative}
.model:hover{border-color:#36526f;background:rgba(24,34,54,.9)}
.model.sel{border-color:rgba(94,234,212,.6);background:rgba(94,234,212,.08);box-shadow:0 0 0 1px rgba(94,234,212,.12)}
.model.disabled{opacity:.55;cursor:default}
.mline1{display:flex;justify-content:space-between;align-items:center;gap:8px}
.mname{font-weight:600;font-size:13.5px}
.ev{font-size:11px;color:var(--amber);font-variant-numeric:tabular-nums;white-space:nowrap}
.msub{font-size:11.5px;color:var(--muted);margin-top:3px}
.rec{color:var(--teal);font-size:11px;margin-left:6px}
.side-foot{font-size:11.5px;color:var(--muted);margin-top:6px;line-height:1.7}
details summary{cursor:pointer;color:var(--muted);font-size:12px;outline:none}
.sysbox{margin-top:8px;border-top:1px solid var(--line2);padding-top:8px}
.sysbox textarea{width:100%;margin-top:6px;background:#0d1420;color:var(--text);border:1px solid var(--line);
  border-radius:8px;padding:8px;font:12px/1.5 inherit;resize:vertical}
.tiny{font-size:11px;color:var(--muted)}
.chatpanel{flex:1;min-width:0;display:flex;flex-direction:column;background:linear-gradient(180deg,rgba(22,30,46,.9),rgba(15,21,33,.9));
  border:1px solid var(--line);border-radius:18px;overflow:hidden;box-shadow:0 10px 30px rgba(0,0,0,.2)}
.chathead{display:flex;justify-content:space-between;align-items:center;padding:12px 18px;border-bottom:1px solid var(--line2);gap:10px}
#chatTitle{font-weight:600}
.chatmodel{color:var(--teal);font-size:12.5px;margin-left:10px}
.chatactions{display:flex;align-items:center;gap:10px}
button{font:inherit;color:var(--text);background:#1b2740;border:1px solid var(--line);border-radius:10px;padding:7px 14px;cursor:pointer}
button:hover{border-color:#3c5f84}
button:disabled{opacity:.45;cursor:default}
button.ghost{background:transparent;color:var(--muted);font-size:12.5px;padding:6px 10px}
.params summary{font-size:12.5px}
.params[open]{background:#0e1624;border:1px solid var(--line);border-radius:10px;padding:8px 10px;position:absolute;right:22px;z-index:20;margin-top:4px;width:260px}
.pgrid{display:grid;gap:8px;margin-top:8px;font-size:12px;color:var(--muted)}
.pgrid label{display:flex;justify-content:space-between;align-items:center;gap:10px}
.pgrid input{width:100px;background:#0b1220;border:1px solid var(--line);border-radius:6px;color:var(--text);padding:4px 6px}
.messages{flex:1;overflow-y:auto;padding:20px 22px;display:flex;flex-direction:column;gap:12px;min-height:0}
.row{display:flex}
.row.user{justify-content:flex-end}
.bubble{max-width:82%;border-radius:16px;padding:9px 14px;white-space:pre-wrap;word-break:break-word;font-size:14px;line-height:1.6}
.row.user .bubble{background:linear-gradient(135deg,#2ea8a1,#3b82c4);color:#f4fffc;border-bottom-right-radius:4px}
.row.assistant .bubble{background:#1a2436;border:1px solid var(--line2);border-bottom-left-radius:4px}
.row.assistant .bubble.err{background:rgba(251,113,133,.08);border-color:rgba(251,113,133,.35);color:#fecdd3}
.thinking{display:inline-flex;gap:5px;align-items:center;padding:13px 16px}
.thinking span{width:6px;height:6px;border-radius:50%;background:var(--teal);animation:blink 1.2s infinite}
.thinking span:nth-child(2){animation-delay:.2s}.thinking span:nth-child(3){animation-delay:.4s}
@keyframes blink{0%,80%,100%{opacity:.25}40%{opacity:1}}
.empty{margin:auto;text-align:center;color:var(--muted);padding:30px}
.empty .ew{font-size:19px;color:var(--text);margin-bottom:6px}
.empty .es{margin-top:8px;font-size:12.5px}
.meta-line{font-size:11px;color:var(--muted);margin-top:4px;text-align:right}
.composer{display:flex;gap:10px;padding:12px 16px 4px;border-top:1px solid var(--line2);align-items:flex-end}
.composer textarea{flex:1;resize:none;max-height:160px;background:#0d1420;color:var(--text);border:1px solid var(--line);
  border-radius:12px;padding:10px 12px;font:14px/1.5 inherit;outline:none;overflow-y:hidden}
.composer textarea:focus{border-color:#3c6d8c}
button.send{background:linear-gradient(135deg,#14b8a6,#3b82f6);border:none;font-weight:600;padding:10px 20px;border-radius:12px}
.hintline{font-size:11.5px;color:var(--muted);padding:0 18px 10px}
.overlay{position:fixed;inset:0;background:rgba(5,9,16,.6);display:flex;align-items:center;justify-content:center;z-index:50}
.hidden{display:none !important}
.overcontent{background:var(--panel);border:1px solid var(--line);border-radius:16px;padding:24px 28px;text-align:center;min-width:280px}
.spinner{width:26px;height:26px;border-radius:50%;border:3px solid #23324a;border-top-color:var(--teal);margin:0 auto 12px;animation:spin 1s linear infinite}
@keyframes spin{to{transform:rotate(360deg)}}
.oversub{font-size:12px;color:var(--muted);margin-top:5px}
@media(max-width:900px){
  main{flex-direction:column;padding:6px 12px 12px;overflow:auto}
  .side{width:100%;flex:none}
  #modelList{display:flex;gap:8px;overflow-x:auto;padding-bottom:4px}
  .model{margin-bottom:0;min-width:180px}
  .chatpanel{min-height:62vh}
}
</style>
</head>
<body>
<header>
  <div class="brand">
    <div class="logo">可幸</div>
    <div>
      <h1>本地小模型</h1>
      <div class="sub">Qwen3-4B-Instruct-2507 · 4-bit QLoRA · 只在本机</div>
    </div>
  </div>
  <span class="pill" id="statusPill"><span class="dot"></span><span id="statusText">连接中…</span></span>
</header>

<main>
  <aside class="side">
    <div class="side-title"><span>模型</span><span class="tiny">点一下切换</span></div>
    <div id="modelList"></div>
    <div class="side-foot">切换时会把旧的卸掉、新的装进显存，通常 10–20 秒。每个模型有自己的对话。</div>
    <details class="sysbox">
      <summary>系统提示词</summary>
      <textarea id="sysPrompt" rows="4"></textarea>
      <div class="tiny">训练时用的就是这段。</div>
    </details>
  </aside>

  <section class="chatpanel">
    <div class="chathead">
      <div><span id="chatTitle">对话</span><span class="chatmodel" id="chatModel"></span></div>
      <div class="chatactions">
        <details class="params">
          <summary>参数</summary>
          <div class="pgrid">
            <label>温度 <input id="pTemp" type="number" min="0" max="2" step="0.1" value="0.8"></label>
            <label>top_p <input id="pTop" type="number" min="0" max="1" step="0.05" value="0.9"></label>
            <label>最多 token <input id="pMax" type="number" min="16" max="1024" step="16" value="220"></label>
          </div>
        </details>
        <button id="btnReset" class="ghost">清空对话</button>
      </div>
    </div>
    <div id="messages" class="messages"></div>
    <div class="composer">
      <textarea id="input" rows="1" placeholder="说点什么…"></textarea>
      <button id="sendBtn" class="send" disabled>发送</button>
    </div>
    <div class="hintline">Enter 发送 · Shift+Enter 换行 · 生成时请稍等</div>
  </section>
</main>

<div id="overlay" class="overlay hidden">
  <div class="overcontent">
    <div class="spinner"></div>
    <div id="overlayText">正在加载模型…</div>
    <div class="oversub" id="overlaySub"></div>
  </div>
</div>

<script>
const $ = (id) => document.getElementById(id);
const DEFAULT_SYSTEM = "你是可幸，正在微信上和对方聊天。按你平时的口吻自然回复，只输出你要发的内容。";
let models = [];
let current = null;
let phase = 'init';            // init | idle | switching | generating
let chats = {};                 // id -> [{role, content, err?}]
let pending = false;            // waiting for an assistant reply
let systemPrompt = DEFAULT_SYSTEM;

function esc(s){return String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));}
function curModel(){return models.find(m=>m.id===current) || null;}

async function api(path, body){
  const opt = body===undefined ? {} : {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)};
  const r = await fetch(path, opt);
  const j = await r.json();
  if(!r.ok) throw new Error(j.error || ('HTTP '+r.status));
  return j;
}

function updateStatus(){
  const pill=$('statusPill'), t=$('statusText');
  let txt, cls='';
  if(phase==='init') {txt='连接中…';}
  else if(phase==='switching'){txt='正在加载模型…';cls='busy';}
  else if(phase==='generating'){txt='生成中…';cls='busy';}
  else if(current){txt='已加载 · '+(curModel()?.label||current);cls='ok';}
  else {txt='未加载';}
  t.textContent=txt;
  pill.className='pill '+cls;
  $('chatModel').textContent = current ? (curModel()?.label||'') : '';
  const blocking = phase!=='idle';
  $('sendBtn').disabled = blocking || !current;
  $('input').disabled = blocking || !current;
  $('btnReset').disabled = blocking || !current;
  $('modelList').style.pointerEvents = blocking ? 'none' : 'auto';
  document.querySelectorAll('.model').forEach(el=>el.classList.toggle('disabled', blocking));
}

function renderModels(){
  $('modelList').innerHTML = models.map(m=>{
    const ev = m.eval_loss===null||m.eval_loss===undefined ? '' : '<span class="ev">eval '+Number(m.eval_loss).toFixed(3)+'</span>';
    const kind = m.kind==='base' ? '基座 · 未微调' : (m.kind==='merged' ? '合并模型' : ('QLoRA' + (m.step ? ' · '+m.step+' 步' : '')));
    const rec = m.recommended ? '<span class="rec">推荐</span>' : '';
    return '<div class="model '+(m.id===current?'sel':'')+'" data-id="'+esc(m.id)+'">'
      + '<div class="mline1"><span class="mname">'+esc(m.label)+rec+'</span>'+ev+'</div>'
      + '<div class="msub">'+esc(kind)+'</div></div>';
  }).join('');
  document.querySelectorAll('.model').forEach(el=>el.addEventListener('click',()=>selectModel(el.dataset.id)));
}

async function selectModel(id){
  if(phase!=='idle' && phase!=='init') return;
  if(id===current && phase==='idle') return;
  const m=models.find(x=>x.id===id); if(!m) return;
  const prev=current;
  current=id; renderModels(); renderChat();
  phase='switching'; updateStatus();
  $('overlaySub').textContent=m.label;
  $('overlay').classList.remove('hidden');
  try{
    const r=await api('/api/switch',{id});
    if(!r.ok) throw new Error(r.error||'加载失败');
    if(!chats[id]) chats[id]=[];
  }catch(e){
    current=prev; renderModels();
    alert('加载失败：'+e.message);
  }finally{
    phase='idle';
    $('overlay').classList.add('hidden');
    updateStatus(); renderChat();
  }
}

function renderChat(){
  const box=$('messages');
  const list = current ? (chats[current]||[]) : [];
  if(phase==='switching' || phase==='init'){
    box.innerHTML='<div class="empty"><div class="ew">正在准备模型…</div><div class="es">第一次加载要 10–20 秒</div></div>';
    return;
  }
  let html='';
  if(!list.length && !pending){
    const m=curModel();
    html = '<div class="empty"><div class="ew">说句话试试</div>'
      + '<div>当前：'+esc(m?(m.label):'')+'</div>'
      + '<div class="es">左边可以点「基座」看看没微调前是什么样。</div></div>';
  }else{
    for(const msg of list){
      const cls = msg.role==='user' ? 'user' : 'assistant';
      const err = msg.err ? ' err' : '';
      html += '<div class="row '+cls+'"><div class="bubble'+err+'">'+esc(msg.content)+'</div></div>';
    }
    if(pending){
      html += '<div class="row assistant"><div class="bubble thinking"><span></span><span></span><span></span></div></div>';
    }
  }
  box.innerHTML=html;
  box.scrollTop=box.scrollHeight;
}

async function sendMessage(){
  if(phase!=='idle' || !current) return;
  const text=$('input').value.trim();
  if(!text) return;
  if(!chats[current]) chats[current]=[];
  chats[current].push({role:'user',content:text});
  $('input').value=''; autosize();
  pending=true; phase='generating'; updateStatus(); renderChat();
  try{
    const r=await api('/api/chat',{
      id:current,
      messages:[{role:'system',content:systemPrompt}].concat(chats[current]),
      temperature:Number($('pTemp').value),
      top_p:Number($('pTop').value),
      max_new_tokens:Number($('pMax').value)
    });
    if(!r.ok) throw new Error(r.error||'生成失败');
    chats[current].push({role:'assistant',content:r.reply||'（空）'});
  }catch(e){
    chats[current].push({role:'assistant',content:'（出错了：'+e.message+'）',err:true});
  }finally{
    pending=false; phase='idle'; updateStatus(); renderChat(); $('input').focus();
  }
}

function autosize(){
  const t=$('input'); t.style.height='auto';
  const h=Math.min(t.scrollHeight+2,160);
  t.style.height=h+'px';
  t.style.overflowY=t.scrollHeight>160?'auto':'hidden';
}

$('sendBtn').addEventListener('click', sendMessage);
$('input').addEventListener('input', autosize);
$('input').addEventListener('keydown', e=>{
  if(e.key==='Enter' && !e.shiftKey && !e.isComposing){ e.preventDefault(); sendMessage(); }
});
$('sysPrompt').addEventListener('input', e=>{ systemPrompt = e.target.value || DEFAULT_SYSTEM; });
$('btnReset').addEventListener('click', ()=>{
  if(phase!=='idle'||!current) return;
  chats[current]=[]; renderChat();
});

(async function init(){
  $('sysPrompt').value = systemPrompt;
  try{
    const data=await api('/api/models');
    models=data.models||[];
    renderModels();
    if(!models.length){ $('messages').innerHTML='<div class="empty">没有找到模型目录</div>'; return; }
    const def=data.default || (models.find(m=>m.recommended)||models[0]).id;
    phase='idle'; updateStatus();
    await selectModel(def);
  }catch(e){
    $('messages').innerHTML='<div class="empty">连不上本地服务：'+esc(e.message)+'</div>';
    phase='idle'; updateStatus();
  }
})();
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send(self, code, ctype, body):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, "application/json; charset=utf-8", json.dumps(obj, ensure_ascii=False))

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            self._send(200, "text/html; charset=utf-8", HTML)
        elif path == "/api/models":
            models, default = discover_models()
            # don't expose absolute paths to the page
            pub = [{k: v for k, v in m.items() if k != "path"} for m in models]
            self._json({"models": pub, "default": default})
        elif path == "/api/state":
            self._json({"current": ENGINE.current, "loaded": ENGINE.model is not None})
        elif path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
        else:
            self._send(404, "text/plain; charset=utf-8", "not found")

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        try:
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
        except Exception as e:
            self._json({"ok": False, "error": "bad json: %s" % e}, 400)
            return
        if path == "/api/switch":
            try:
                r = ENGINE.switch(body.get("id", ""))
            except Exception as e:
                traceback.print_exc()
                r = {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
            self._json(r)
        elif path == "/api/chat":
            try:
                r = ENGINE.chat(body)
            except Exception as e:
                traceback.print_exc()
                r = {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
            self._json(r)
        else:
            self._send(404, "text/plain; charset=utf-8", "not found")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8766)
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()

    httpd = None
    port = args.port
    for i in range(20):
        try:
            httpd = ThreadingHTTPServer((args.host, port + i), Handler)
            break
        except OSError:
            continue
    if httpd is None:
        raise SystemExit("no free port")

    url = "http://%s:%d/" % (args.host, httpd.server_address[1])
    models, default = discover_models()
    print("聊天窗口: " + url)
    print("发现 %d 个模型，默认: %s" % (len(models), default))
    for m in models:
        print("  -", m["label"], ("(eval %.4f)" % m["eval_loss"]) if m["eval_loss"] is not None else "")
    print("Ctrl+C 关闭")

    if not args.no_browser:
        threading.Timer(0.7, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
