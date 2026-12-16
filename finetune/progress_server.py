# -*- coding: utf-8 -*-
"""可幸小模型 · 训练进度本地看板

    python progress_server.py                # 自动找最近在写的 run
    python progress_server.py --run runs/lora_v1
    python progress_server.py --port 8765 --no-browser

只用标准库。页面每 2 秒从 /api/progress 拉一次数据。
数据来自 train_lora.py 里的 ProgressCallback 写在 <run>/progress.jsonl。
"""
import argparse
import json
import os
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
RUNS = os.path.join(HERE, "runs")


def read_json(path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def latest_run():
    """Pick the run with the newest progress.jsonl (fallback runs/lora_v1)."""
    best, best_t = None, -1
    if os.path.isdir(RUNS):
        for name in os.listdir(RUNS):
            p = os.path.join(RUNS, name, "progress.jsonl")
            if os.path.isfile(p) and os.path.getmtime(p) > best_t:
                best, best_t = os.path.join(RUNS, name), os.path.getmtime(p)
    return best or os.path.join(RUNS, "lora_v1")


def build_state(run_dir, now=None):
    now = time.time() if now is None else now
    meta = read_json(os.path.join(run_dir, "progress_meta.json"), {}) or {}
    recs = []
    p = os.path.join(run_dir, "progress.jsonl")
    if os.path.isfile(p):
        try:
            with open(p, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        recs.append(json.loads(line))
                    except Exception:
                        pass
        except Exception:
            pass

    logs = [r for r in recs if r.get("kind") == "log" and isinstance(r.get("loss"), (int, float))]
    evals = [r for r in recs if r.get("kind") == "eval" and isinstance(r.get("eval_loss"), (int, float))]
    done = any(r.get("kind") == "done" for r in recs)
    stopped = any(r.get("kind") == "stopped" for r in recs)

    if not meta and not recs:
        status = "not_started"
    elif done:
        status = "done"
    elif stopped:
        status = "stopped"
    elif recs and now - max(r.get("t", 0) for r in recs) < 300:
        status = "running"
    else:
        status = "stalled"

    step = max([r.get("step", 0) for r in recs] or [0])
    total = meta.get("total_steps") or 0
    started = meta.get("started") or (min(r.get("t", now) for r in recs) if recs else None)

    last_log = logs[-1] if logs else {}
    first_log = logs[0] if logs else {}
    speed = None
    # ETA should follow the *recent* pace, not the average since step 1
    recent_window = logs[-21:] if len(logs) > 21 else logs
    if len(recent_window) >= 2 and recent_window[-1].get("t", 0) > recent_window[0].get("t", 0):
        ds = recent_window[-1].get("step", 0) - recent_window[0].get("step", 0)
        dt = recent_window[-1]["t"] - recent_window[0]["t"]
        if ds > 0 and dt > 0:
            speed = ds / dt

    elapsed = 0.0
    if started:
        end_t = last_log.get("t", now) if status == "done" else now
        elapsed = max(0.0, end_t - started)
    eta = None
    if status == "running" and speed and total and step < total:
        eta = (total - step) / speed

    hist = [{"step": r.get("step", 0), "loss": r.get("loss"), "t": r.get("t"),
             "lr": r.get("learning_rate"), "epoch": r.get("epoch")} for r in logs]
    # keep payload small even after very long runs: downsample to <= 900 points
    if len(hist) > 900:
        stride = len(hist) // 900 + 1
        hist = hist[::stride] + [hist[-1]]
    ev = [{"step": r.get("step", 0), "eval_loss": r["eval_loss"], "t": r.get("t")} for r in evals]

    recent = [{"step": r.get("step", 0), "loss": r.get("loss"),
               "lr": r.get("learning_rate"), "epoch": r.get("epoch"),
               "t": r.get("t")} for r in logs[-8:]][::-1]

    return {
        "run": os.path.basename(os.path.normpath(run_dir)),
        "run_dir": run_dir,
        "status": status,
        "meta": {k: meta.get(k) for k in (
            "model", "max_length", "bs", "grad_accum", "lr", "epochs", "train_size",
            "val_size", "lora_r", "lora_alpha", "grad_checkpointing", "total_steps", "started")},
        "step": step, "total_steps": total,
        "percent": round(100.0 * step / total, 2) if total else 0,
        "loss": last_log.get("loss"), "lr": last_log.get("learning_rate"),
        "epoch": last_log.get("epoch"), "num_tokens": last_log.get("num_tokens"),
        "speed": speed, "elapsed": elapsed, "eta": eta,
        "history": hist, "evals": ev,
        "eval_loss": evals[-1]["eval_loss"] if evals else None,
        "recent": recent,
        "updated": now,
    }


HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>可幸 · 小模型训练进度</title>
<style>
:root{
  --bg:#0b0f17; --panel:#121826; --panel2:#0f1521; --line:#1f2a3d;
  --text:#e6edf6; --muted:#8a9ab0; --teal:#5eead4; --amber:#fbbf24; --rose:#fb7185;
  --bar1:#34d399; --bar2:#38bdf8;
}
*{box-sizing:border-box}
html,body{margin:0;padding:0}
body{
  background:
    radial-gradient(1100px 500px at 85% -10%, rgba(56,189,248,.10), transparent 60%),
    radial-gradient(800px 420px at -10% 110%, rgba(52,211,153,.08), transparent 60%),
    var(--bg);
  color:var(--text); font-family:"Segoe UI","Microsoft YaHei UI","PingFang SC",system-ui,sans-serif;
  font-size:14px; line-height:1.5;
}
.wrap{max-width:1080px;margin:0 auto;padding:30px 22px 36px}
header{display:flex;justify-content:space-between;align-items:flex-start;gap:16px;flex-wrap:wrap;margin-bottom:18px}
h1{font-size:24px;margin:0 0 4px;letter-spacing:.3px;font-weight:650}
.sub{color:var(--muted);font-size:13px}
.pill{display:inline-flex;align-items:center;gap:8px;padding:7px 14px;border-radius:999px;font-size:13px;
  border:1px solid var(--line);background:var(--panel);white-space:nowrap}
.dot{width:8px;height:8px;border-radius:50%;background:currentColor;display:inline-block}
.running{color:#34d399;border-color:rgba(52,211,153,.4);background:rgba(52,211,153,.08)}
.running .dot{animation:pulse 1.4s infinite}
.done{color:#60a5fa;border-color:rgba(96,165,250,.4);background:rgba(96,165,250,.08)}
.stalled,.stopped{color:#fbbf24;border-color:rgba(251,191,36,.35);background:rgba(251,191,36,.06)}
.not_started{color:var(--muted)}
@keyframes pulse{0%{opacity:.35}50%{opacity:1}100%{opacity:.35}}
.card{background:linear-gradient(180deg,rgba(22,30,46,.92),rgba(15,21,33,.92));border:1px solid var(--line);
  border-radius:16px;padding:18px 20px;margin-bottom:14px;box-shadow:0 10px 30px rgba(0,0,0,.22)}
.hero{padding-bottom:16px}
.hero-top{display:flex;justify-content:space-between;align-items:baseline;margin-bottom:10px}
.big{font-size:20px;font-weight:650;font-variant-numeric:tabular-nums}
.bar{height:12px;border-radius:999px;background:#1b2537;overflow:hidden;position:relative}
.fill{height:100%;width:0%;border-radius:999px;background:linear-gradient(90deg,var(--bar1),var(--bar2));
  transition:width .6s ease;box-shadow:0 0 18px rgba(56,189,248,.45)}
.hero-sub{display:flex;justify-content:space-between;gap:10px;color:var(--muted);font-size:12.5px;margin-top:9px;flex-wrap:wrap}
.grid{display:grid;grid-template-columns:repeat(6,minmax(0,1fr));gap:12px;margin-bottom:14px}
@media(max-width:900px){.grid{grid-template-columns:repeat(3,minmax(0,1fr))}}
@media(max-width:560px){.grid{grid-template-columns:repeat(2,minmax(0,1fr))}}
.stat{padding:14px 15px;margin:0;border-radius:14px}
.lbl{color:var(--muted);font-size:12px;margin-bottom:5px}
.val{font-size:21px;font-weight:650;font-variant-numeric:tabular-nums;letter-spacing:.2px}
.hint{color:var(--muted);font-size:11.5px;margin-top:3px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
h2{font-size:15px;margin:0;font-weight:600;letter-spacing:.2px}
.charthead{display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;flex-wrap:wrap;gap:8px}
.legend{color:var(--muted);font-size:12px;display:flex;gap:14px;flex-wrap:wrap}
.sw{display:inline-block;width:18px;height:3px;border-radius:2px;vertical-align:middle;margin-right:5px}
canvas{display:block;width:100%;height:300px}
table{width:100%;border-collapse:collapse;margin-top:8px;font-variant-numeric:tabular-nums}
th,td{text-align:right;padding:7px 6px;border-bottom:1px solid rgba(31,42,61,.7);font-size:12.5px}
th{color:var(--muted);font-weight:500}
th:first-child,td:first-child{text-align:left}
tr:last-child td{border-bottom:none}
.empty{padding:26px 10px;text-align:center;color:var(--muted);line-height:1.9}
code{background:#0c1320;border:1px solid var(--line);padding:2px 7px;border-radius:6px;color:#a5d6ff;font-size:12px}
footer{color:var(--muted);font-size:12px;text-align:center;margin-top:14px;line-height:1.9}
.err{color:var(--rose)}
a{color:#7dd3fc}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>可幸 · 本地小模型训练</h1>
      <div class="sub" id="sub">Qwen3-4B-Instruct-2507 · 4-bit QLoRA</div>
    </div>
    <span class="pill not_started" id="pill"><span class="dot"></span><span id="pillText">连接中…</span></span>
  </header>

  <section class="card hero">
    <div class="hero-top"><span class="big" id="stepText">— / — 步</span><span class="big" id="pctText">—</span></div>
    <div class="bar"><div class="fill" id="fill"></div></div>
    <div class="hero-sub"><span id="heroLeft"></span><span id="heroRight"></span></div>
  </section>

  <section class="grid">
    <div class="card stat"><div class="lbl">最新 loss</div><div class="val" id="vLoss">—</div><div class="hint" id="hLoss">—</div></div>
    <div class="card stat"><div class="lbl">学习率</div><div class="val" id="vLr">—</div><div class="hint" id="hLr">—</div></div>
    <div class="card stat"><div class="lbl">Epoch</div><div class="val" id="vEp">—</div><div class="hint" id="hEp">—</div></div>
    <div class="card stat"><div class="lbl">速度</div><div class="val" id="vSp">—</div><div class="hint" id="hSp">—</div></div>
    <div class="card stat"><div class="lbl">已用时间</div><div class="val" id="vEl">—</div><div class="hint" id="hEl">—</div></div>
    <div class="card stat"><div class="lbl">预计剩余</div><div class="val" id="vEta">—</div><div class="hint" id="hEta">—</div></div>
  </section>

  <section class="card">
    <div class="charthead">
      <h2>Loss 曲线</h2>
      <div class="legend">
        <span><span class="sw" style="background:rgba(94,234,212,.3)"></span>每次记录</span>
        <span><span class="sw" style="background:#5eead4"></span>滑动平均</span>
        <span><span class="sw" style="background:#fbbf24"></span>验证集 eval_loss</span>
      </div>
    </div>
    <canvas id="chart"></canvas>
    <div class="empty" id="chartEmpty" style="display:none">还没有 loss 记录。等训练跑到第一条日志，这里就会出曲线。</div>
  </section>

  <section class="card">
    <h2>最近记录</h2>
    <table>
      <thead><tr><th>step</th><th>loss</th><th>learning rate</th><th>epoch</th></tr></thead>
      <tbody id="recent"><tr><td colspan="4" style="text-align:center;color:var(--muted)">暂无</td></tr></tbody>
    </table>
  </section>

  <footer>
    <div id="footRun"></div>
    <div>每 2 秒自动刷新 · 数据来自本地 progress.jsonl · 页面只在 127.0.0.1</div>
  </footer>
</div>

<script>
const $ = (id) => document.getElementById(id);
const FONT = '"Segoe UI","Microsoft YaHei UI",system-ui,sans-serif';

function fmtInt(n){ if(n===null||n===undefined) return '—'; return Math.round(n).toLocaleString('en-US'); }
function fmtLoss(n){ if(n===null||n===undefined) return '—'; return Number(n).toFixed(3); }
function fmtLr(n){ if(n===null||n===undefined) return '—'; return Number(n).toExponential(1); }
function fmtDur(sec){
  if(sec===null||sec===undefined||!isFinite(sec)||sec<0) return '—';
  sec=Math.round(sec);
  if(sec<60) return sec+' 秒';
  const m=Math.floor(sec/60), h=Math.floor(m/60);
  if(h>=1) return h+' 小时 '+(m%60)+' 分';
  return m+' 分 '+(sec%60)+' 秒';
}
function setVal(id, text){ $(id).textContent = text; }

let lastState = null;

function render(s){
  lastState = s;
  const st = s.status;
  const pill = $('pill');
  pill.className = 'pill ' + st;
  const names = {running:'训练中', done:'训练完成', stalled:'没有在跑', not_started:'还没开始', stopped:'已停止'};
  $('pillText').textContent = names[st] || st;

  const m = s.meta || {};
  if(m.model){
    $('sub').textContent = m.model + ' · 4-bit QLoRA r=' + (m.lora_r ?? '—') +
      ' · ctx ' + (m.max_length ?? '—') + ' · 有效 batch ' + ((m.bs||1)*(m.grad_accum||1));
  }

  if(st === 'not_started'){
    $('stepText').textContent = '— / — 步';
    $('pctText').textContent = '0%';
    $('fill').style.width = '0%';
    $('heroLeft').textContent = '还没有进度数据。先跑 train_lora.py，这里会自动亮起来。';
    $('heroRight').textContent = '';
    $('vLoss').textContent='—'; $('hLoss').textContent='—';
    $('vLr').textContent='—'; $('hLr').textContent='—';
    $('vEp').textContent='—'; $('hEp').textContent='—';
    $('vSp').textContent='—'; $('hSp').textContent='—';
    $('vEl').textContent='—'; $('hEl').textContent='—';
    $('vEta').textContent='—'; $('hEta').textContent='—';
    $('chartEmpty').style.display='block'; $('chartEmpty').textContent='还没有 loss 记录。等训练跑到第一条日志，这里就会出曲线。';
    drawChart([], []);
    $('recent').innerHTML = '<tr><td colspan="4" style="text-align:center;color:var(--muted)">暂无</td></tr>';
    $('footRun').textContent = '当前看的 run：' + s.run + '（还没有 progress 数据）';
    return;
  }

  const total = s.total_steps || 0;
  const pct = total ? Math.min(100, 100*s.step/total) : 0;
  $('stepText').textContent = fmtInt(s.step) + ' / ' + (total ? fmtInt(total) : '?') + ' 步';
  $('pctText').textContent = pct.toFixed(1) + '%';
  $('fill').style.width = pct.toFixed(2) + '%';

  $('heroLeft').textContent = total ? ('还剩 ' + fmtInt(Math.max(0,total-s.step)) + ' 步') : '';
  $('heroRight').textContent = '更新于 ' + new Date().toLocaleTimeString('zh-CN',{hour12:false});

  const hist = s.history || [];
  const last = hist.length ? hist[hist.length-1] : null;
  $('vLoss').textContent = fmtLoss(s.loss);
  if(hist.length >= 5){
    const n = Math.min(20, hist.length);
    let sum=0; for(let i=hist.length-n;i<hist.length;i++) sum += hist[i].loss;
    $('hLoss').textContent = n + ' 条均值 ' + (sum/n).toFixed(3);
  } else $('hLoss').textContent = '—';

  $('vLr').textContent = fmtLr(s.lr);
  $('hLr').textContent = s.eval_loss !== null && s.eval_loss !== undefined ? ('最近 eval_loss ' + fmtLoss(s.eval_loss)) : '峰值 ' + fmtLr(m.lr);
  $('vEp').textContent = (s.epoch !== null && s.epoch !== undefined) ? Number(s.epoch).toFixed(3) : '—';
  $('hEp').textContent = '共 ' + (m.epochs ?? '—') + ' epoch';

  if(s.speed){
    $('vSp').textContent = s.speed.toFixed(3) + ' 步/秒';
    $('hSp').textContent = '≈ ' + (1/s.speed).toFixed(1) + ' 秒/步';
  } else { $('vSp').textContent='—'; $('hSp').textContent='—'; }

  $('vEl').textContent = fmtDur(s.elapsed);
  $('hEl').textContent = hist.length ? ('第一条记录 step ' + hist[0].step) : '—';
  $('vEta').textContent = (st === 'done') ? '完成' : fmtDur(s.eta);
  $('hEta').textContent = st === 'running' ? '按当前速度估计' : (st === 'stalled' ? '上次进度超过 5 分钟没更新' : (st === 'stopped' ? '手动停在这里' : ''));

  $('chartEmpty').style.display = hist.length ? 'none' : 'block';
  drawChart(hist, s.evals || []);

  const tb = $('recent');
  if(!s.recent || !s.recent.length){ tb.innerHTML = '<tr><td colspan="4" style="text-align:center;color:var(--muted)">暂无</td></tr>'; }
  else {
    tb.innerHTML = s.recent.map(r => '<tr><td>' + fmtInt(r.step) + '</td><td>' + fmtLoss(r.loss) +
      '</td><td>' + fmtLr(r.lr) + '</td><td>' + (r.epoch ?? '—') + '</td></tr>').join('');
  }
  $('footRun').textContent = '当前看的 run：' + s.run + ' · ' + (s.meta && s.meta.train_size ? (fmtInt(s.meta.train_size) + ' 条训练样本 · ' + fmtInt(s.meta.val_size || 0) + ' 条验证样本') : '');
}

function roundRect(ctx,x,y,w,h,r){ ctx.beginPath(); ctx.moveTo(x+r,y); ctx.arcTo(x+w,y,x+w,y+h,r); ctx.arcTo(x+w,y+h,x,y+h,r); ctx.arcTo(x,y+h,x,y,r); ctx.arcTo(x,y,x+w,y,r); ctx.closePath(); }

function drawChart(hist, evals){
  const cv = $('chart');
  const ctx = cv.getContext('2d');
  const rect = cv.getBoundingClientRect();
  const W = Math.max(320, rect.width), H = rect.height || 300;
  const dpr = window.devicePixelRatio || 1;
  cv.width = Math.round(W*dpr); cv.height = Math.round(H*dpr);
  ctx.setTransform(dpr,0,0,dpr,0,0);
  ctx.clearRect(0,0,W,H);
  const pad = {l:50, r:20, t:16, b:30};
  const pw = W-pad.l-pad.r, ph = H-pad.t-pad.b;

  ctx.font = '11px ' + FONT;
  if(!hist.length){
    ctx.fillStyle = '#8a9ab0'; ctx.textAlign='center'; ctx.textBaseline='middle';
    return;
  }
  const xs = hist.map(h=>h.step), ys = hist.map(h=>h.loss);
  const xmin = xs[0], xmax = Math.max(xs[xs.length-1], xmin+1);
  let ymin = Math.min(...ys), ymax = Math.max(...ys);
  if(evals && evals.length) for(const e of evals){ if(e.eval_loss<ymin) ymin=e.eval_loss; if(e.eval_loss>ymax) ymax=e.eval_loss; }
  const span = ymax-ymin || 1; ymin -= span*0.08; ymax += span*0.08;

  const X = v => pad.l + (v-xmin)/(xmax-xmin)*pw;
  const Y = v => pad.t + (1-(v-ymin)/(ymax-ymin))*ph;

  // grid + y labels
  ctx.strokeStyle = 'rgba(118,145,186,.16)'; ctx.lineWidth = 1;
  ctx.fillStyle = '#7f8ea8'; ctx.textAlign='right'; ctx.textBaseline='middle';
  const nTicks = 4;
  for(let i=0;i<=nTicks;i++){
    const v = ymin + (ymax-ymin)*i/nTicks;
    const y = Y(v);
    ctx.beginPath(); ctx.moveTo(pad.l, y); ctx.lineTo(W-pad.r, y); ctx.stroke();
    ctx.fillText(v.toFixed(2), pad.l-8, y);
  }
  // x labels
  ctx.textAlign='center'; ctx.textBaseline='top';
  for(let i=0;i<=4;i++){
    const v = xmin + (xmax-xmin)*i/4;
    const x = X(v);
    ctx.strokeStyle='rgba(118,145,186,.10)'; ctx.beginPath(); ctx.moveTo(x,pad.t); ctx.lineTo(x,H-pad.b); ctx.stroke();
    const lab = (xmax-xmin) < 10 ? String(Math.round(v*10)/10) : Math.round(v).toLocaleString('en-US');
    ctx.fillStyle='#7f8ea8'; ctx.fillText(lab, x, H-pad.b+7);
  }
  // frame
  ctx.strokeStyle='rgba(118,145,186,.25)'; ctx.strokeRect(pad.l+.5, pad.t+.5, pw-1, ph-1);

  // raw loss, faint thin line
  ctx.strokeStyle='rgba(94,234,212,.25)'; ctx.lineWidth=1; ctx.beginPath();
  hist.forEach((h,i)=>{ const x=X(h.step), y=Y(h.loss); if(i===0) ctx.moveTo(x,y); else ctx.lineTo(x,y); });
  ctx.stroke();

  // EMA
  const alpha = 2/(12+1);
  let ema = null; const E = [];
  for(const h of hist){ ema = ema===null ? h.loss : alpha*h.loss + (1-alpha)*ema; E.push(ema); }
  ctx.strokeStyle='#5eead4'; ctx.lineWidth=2; ctx.lineJoin='round'; ctx.beginPath();
  E.forEach((v,i)=>{ const x=X(hist[i].step), y=Y(v); if(i===0) ctx.moveTo(x,y); else ctx.lineTo(x,y); });
  ctx.stroke();

  // eval points
  if(evals && evals.length){
    ctx.fillStyle='#fbbf24'; ctx.strokeStyle='#0f1521'; ctx.lineWidth=2;
    for(const e of evals){
      const x=X(e.step), y=Y(e.eval_loss);
      ctx.beginPath(); ctx.arc(x,y,4.5,0,Math.PI*2); ctx.fill(); ctx.stroke();
    }
    ctx.fillStyle='#fbbf24'; ctx.textAlign='left'; ctx.textBaseline='bottom';
    const le = evals[evals.length-1];
    ctx.fillText('eval '+le.eval_loss.toFixed(2), Math.min(X(le.step)+8, W-pad.r-70), Math.max(Y(le.eval_loss)-6, pad.t+12));
  }

  // last point
  const lh = hist[hist.length-1];
  ctx.fillStyle='#fff'; ctx.strokeStyle='#34d399'; ctx.lineWidth=2;
  ctx.beginPath(); ctx.arc(X(lh.step), Y(lh.loss), 3.5, 0, Math.PI*2); ctx.fill(); ctx.stroke();
}

async function tick(){
  try{
    const r = await fetch('/api/progress', {cache:'no-store'});
    if(!r.ok) throw new Error('HTTP '+r.status);
    const s = await r.json();
    render(s);
  }catch(e){
    $('pill').className='pill stalled';
    $('pillText').textContent='连接断开';
  }
}
window.addEventListener('resize', ()=>{ if(lastState) drawChart(lastState.history||[], lastState.evals||[]); });
tick();
setInterval(tick, 2000);
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    run_dir = None

    def log_message(self, fmt, *args):
        pass  # keep the console clean

    def _send(self, code, ctype, body):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/api/progress":
            try:
                state = build_state(self.run_dir or latest_run())
                body = json.dumps(state, ensure_ascii=False).encode("utf-8")
                self._send(200, "application/json; charset=utf-8", body)
            except Exception as e:
                self._send(500, "application/json", json.dumps({"error": str(e)}).encode())
        elif path in ("/", "/index.html"):
            self._send(200, "text/html; charset=utf-8", HTML.encode("utf-8"))
        elif path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
        else:
            self._send(404, "text/plain; charset=utf-8", "not found".encode("utf-8"))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--run", default="")
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()

    if args.run:
        run_dir = args.run if os.path.isabs(args.run) else os.path.normpath(os.path.join(HERE, args.run))
    else:
        run_dir = latest_run()

    # with an explicit --run the view is pinned; otherwise follow the newest run each request
    Handler.run_dir = run_dir if args.run else None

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
    print("进度看板: " + url)
    print("看的是:   " + run_dir)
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
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    main()
