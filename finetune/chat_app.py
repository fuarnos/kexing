# -*- coding: utf-8 -*-
"""可幸 · 本地小模型桌面聊天窗口（Tkinter，独立窗口，不依赖浏览器）

    python chat_app.py

左边点一下就能在 基座 / 各个 LoRA checkpoint 之间切换。
全程只读本机文件、只连本机的模型文件，不联网。
"""
import os
import sys
import threading
import time
import traceback
import tkinter as tk
from tkinter import messagebox

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
os.environ.setdefault("USE_HUB_KERNELS", "NO")
os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")

from chat_ui import Engine, discover_models, DEFAULT_SYSTEM

ENGINE = Engine()

# ---- palette (same family as the progress dashboard) ----
BG = "#0b0f17"
PANEL = "#121826"
PANEL2 = "#0d1420"
LINE = "#223047"
LINE2 = "#1a2536"
TEXT = "#e8eef8"
MUTED = "#8b9bb2"
TEAL = "#5eead4"
AMBER = "#fbbf24"
USER_BG = "#1d7f82"
ASSIST_BG = "#1a2436"
ERR_BG = "#35202a"
ERR_FG = "#fecdd3"

FONT = "Microsoft YaHei UI"


def short_kind(m):
    if m["kind"] == "base":
        return "Qwen3-4B-Instruct-2507 · 未微调"
    if m["kind"] == "merged":
        return "完整模型 · 4-bit"
    return "QLoRA" + (" · %d 步" % m["step"] if m.get("step") else "")


def display_name(m):
    if m["kind"] == "base":
        return "基座（未微调）"
    return m["label"]


class ChatApp:
    def __init__(self, root):
        self.root = root
        self.root.title("可幸 · 本地小模型")
        self.root.geometry("1080x760")
        self.root.minsize(880, 560)
        self.root.configure(bg=BG)

        self.models = []
        self.current = None
        self.chats = {}
        self.busy = False
        self.pending = False
        self.bubbles = []          # Labels we re-wrap on resize
        self.system_prompt = DEFAULT_SYSTEM
        self.params = {"temperature": 0.8, "top_p": 0.9, "max_new_tokens": 220}

        self._build_ui()
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.root.after(150, self.load_models)

    # ------------------------------------------------------------------ layout
    def _build_ui(self):
        head = tk.Frame(self.root, bg=BG)
        head.pack(fill="x", padx=20, pady=(14, 8))

        logo = tk.Label(head, text="可幸", bg="#12303a", fg=TEAL,
                        font=(FONT, 15, "bold"), padx=10, pady=3)
        logo.pack(side="left")
        tbox = tk.Frame(head, bg=BG)
        tbox.pack(side="left", padx=(10, 0))
        tk.Label(tbox, text="本地小模型", bg=BG, fg=TEXT,
                 font=(FONT, 16, "bold")).pack(anchor="w")
        tk.Label(tbox, text="Qwen3-4B-Instruct-2507 · 4-bit QLoRA · 只在本机",
                 bg=BG, fg=MUTED, font=(FONT, 9)).pack(anchor="w")

        self.status_lbl = tk.Label(head, text="连接中…", bg=PANEL, fg=MUTED,
                                   font=(FONT, 9), padx=12, pady=5,
                                   highlightthickness=1, highlightbackground=LINE)
        self.status_lbl.pack(side="right")

        body = tk.Frame(self.root, bg=BG)
        body.pack(fill="both", expand=True, padx=20, pady=(0, 14))

        # ---- left: model list ----
        side = tk.Frame(body, bg=BG, width=292)
        side.pack(side="left", fill="y")
        side.pack_propagate(False)

        tk.Label(side, text="模型 · 点一下切换", bg=BG, fg=MUTED,
                 font=(FONT, 9)).pack(anchor="w", pady=(0, 4))
        self.models_frame = tk.Frame(side, bg=BG)
        self.models_frame.pack(fill="x")

        tk.Label(side,
                 text="切换时卸掉旧模型、把新的 4-bit 装进显存，\n通常 7–20 秒。每个模型各自留一份对话。",
                 bg=BG, fg=MUTED, font=(FONT, 8), justify="left").pack(anchor="w", pady=(4, 6))

        btnrow = tk.Frame(side, bg=BG)
        btnrow.pack(fill="x", pady=(2, 0))
        self.settings_btn = tk.Button(btnrow, text="设置…", command=self.open_settings,
                                      bg=PANEL, fg=TEXT, activebackground="#1e2a3d",
                                      activeforeground=TEXT, relief="flat", bd=0,
                                      font=(FONT, 9), padx=10, pady=4, cursor="hand2")
        self.settings_btn.pack(side="left")
        self.reset_btn = tk.Button(btnrow, text="清空对话", command=self.clear_chat,
                                   bg=PANEL, fg=MUTED, activebackground="#1e2a3d",
                                   activeforeground=TEXT, relief="flat", bd=0,
                                   font=(FONT, 9), padx=10, pady=4, cursor="hand2")
        self.reset_btn.pack(side="left", padx=(6, 0))

        # ---- right: chat panel ----
        panel = tk.Frame(body, bg=PANEL, highlightthickness=1, highlightbackground=LINE)
        panel.pack(side="left", fill="both", expand=True, padx=(14, 0))
        self.panel = panel

        top = tk.Frame(panel, bg=PANEL)
        top.pack(fill="x", padx=16, pady=(10, 4))
        tk.Label(top, text="对话", bg=PANEL, fg=TEXT, font=(FONT, 11, "bold")).pack(side="left")
        self.chat_title = tk.Label(top, text="", bg=PANEL, fg=TEAL, font=(FONT, 9))
        self.chat_title.pack(side="left", padx=(10, 0))

        mwrap = tk.Frame(panel, bg=PANEL)
        mwrap.pack(fill="both", expand=True, padx=(4, 0), pady=(0, 0))

        self.canvas = tk.Canvas(mwrap, bg=PANEL, highlightthickness=0, bd=0)
        self.scroll = tk.Scrollbar(mwrap, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=self.scroll.set)
        self.scroll.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)

        self.msgframe = tk.Frame(self.canvas, bg=PANEL)
        self.canvas_win = self.canvas.create_window((0, 0), window=self.msgframe, anchor="nw")
        self.msgframe.bind("<Configure>", self._on_msgframe_configure)
        self.canvas.bind("<Configure>", self._on_canvas_configure)
        self.canvas.bind("<MouseWheel>", self._on_wheel)

        # ---- composer ----
        comp = tk.Frame(panel, bg=PANEL)
        comp.pack(fill="x", padx=14, pady=(6, 0))
        self.input = tk.Text(comp, height=2, bg=PANEL2, fg=TEXT, insertbackground=TEXT,
                             font=(FONT, 11), wrap="word", relief="flat", bd=0,
                             highlightthickness=1, highlightbackground=LINE,
                             highlightcolor="#3c6d8c", padx=9, pady=7)
        self.input.bind("<Return>", self._on_return)
        self.send_btn = tk.Button(comp, text="发送", command=self.send_message,
                                  bg="#0f9488", fg="white", activebackground="#0e857c",
                                  activeforeground="white", relief="flat", bd=0,
                                  font=(FONT, 10, "bold"), padx=18, pady=10, cursor="hand2")
        # pack the button first: otherwise the expanding Text would take the whole row
        self.send_btn.pack(side="right", padx=(8, 0))
        self.input.pack(side="left", fill="both", expand=True)

        tk.Label(panel, text="Enter 发送 · Shift+Enter 换行 · 生成时请稍等",
                 bg=PANEL, fg=MUTED, font=(FONT, 8)).pack(anchor="w", padx=16, pady=(4, 8))

    # ------------------------------------------------------------ model list UI
    def render_models(self):
        for w in self.models_frame.winfo_children():
            w.destroy()
        for m in self.models:
            selected = m["id"] == self.current
            bg = "#0f2a2d" if selected else "#121a28"
            border = "#3fae9e" if selected else LINE2
            card = tk.Frame(self.models_frame, bg=bg, highlightthickness=1,
                            highlightbackground=border)
            card.pack(fill="x", pady=3)
            top = tk.Frame(card, bg=bg)
            top.pack(fill="x", padx=10, pady=(6, 0))
            nm = tk.Label(top, text=display_name(m),
                          bg=bg, fg=TEAL if m.get("recommended") else TEXT,
                          font=(FONT, 10, "bold"), anchor="w",
                          justify="left")
            nm.pack(side="left")
            if m.get("eval_loss") is not None:
                tk.Label(top, text="eval %.3f" % m["eval_loss"], bg=bg, fg=AMBER,
                         font=(FONT, 8)).pack(side="right")
            sub = tk.Label(card, text=short_kind(m) + (" · 推荐" if m.get("recommended") else ""),
                           bg=bg, fg=MUTED,
                           font=(FONT, 8), anchor="w")
            sub.pack(fill="x", padx=10, pady=(0, 6))
            for w in (card, top, nm, sub):
                w.bind("<Button-1>", lambda e, mid=m["id"]: self.click_model(mid))
                try:
                    w.configure(cursor="hand2")
                except Exception:
                    pass

    def click_model(self, mid):
        if self.busy:
            return
        if mid == self.current:
            return
        self.switch_model(mid)

    def switch_model(self, mid):
        m = next((x for x in self.models if x["id"] == mid), None)
        if not m:
            return
        prev = self.current
        self.current = mid
        self.busy = True
        self.render_models()
        self.set_status("正在加载模型…", "busy")
        self.update_controls()
        self.show_loading(display_name(m))

        def worker():
            try:
                r = ENGINE.switch(mid)
            except Exception as e:
                traceback.print_exc()
                r = {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
            self.root.after(0, lambda: self.switch_done(mid, prev, r))

        threading.Thread(target=worker, daemon=True).start()

    def switch_done(self, mid, prev, r):
        self.busy = False
        if r.get("ok"):
            self.current = mid
            self.chats.setdefault(mid, [])
            self.show_chat()
        else:
            self.current = prev
            messagebox.showerror("加载失败", r.get("error", "未知错误"))
            self.show_chat()
        self.render_models()
        self.update_status()
        self.update_controls()

    # ------------------------------------------------------------ messages view
    def wrap_width(self):
        w = self.canvas.winfo_width()
        if w <= 10:
            w = 700
        return max(240, min(int(w * 0.68), 660))

    def _on_msgframe_configure(self, _event=None):
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))

    def _on_canvas_configure(self, event):
        self.canvas.itemconfigure(self.canvas_win, width=event.width)
        w = self.wrap_width()
        for lbl in self.bubbles:
            try:
                lbl.configure(wraplength=w)
            except Exception:
                pass

    def _on_wheel(self, event):
        self.canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")

    def clear_widgets(self):
        for w in self.msgframe.winfo_children():
            w.destroy()
        self.bubbles = []
        self.canvas.configure(scrollregion=(0, 0, 0, 0))

    def add_bubble(self, text, role, err=False):
        row = tk.Frame(self.msgframe, bg=PANEL)
        row.pack(fill="x", padx=18, pady=5)
        if role == "user":
            bg, fg = USER_BG, "#f4fffc"
        elif err:
            bg, fg = ERR_BG, ERR_FG
        else:
            bg, fg = ASSIST_BG, TEXT
        lbl = tk.Label(row, text=text, bg=bg, fg=fg, font=(FONT, 11), justify="left",
                       wraplength=self.wrap_width(), padx=12, pady=8,
                       highlightthickness=1, highlightbackground=bg)
        if role == "user":
            lbl.pack(side="right")
        else:
            lbl.pack(side="left")
        self.bubbles.append(lbl)
        return lbl

    def add_centered(self, title, sub=""):
        box = tk.Frame(self.msgframe, bg=PANEL)
        box.pack(expand=True, pady=(110 if not sub else 90, 0))
        tk.Label(box, text=title, bg=PANEL, fg=TEXT, font=(FONT, 15, "bold")).pack()
        if sub:
            tk.Label(box, text=sub, bg=PANEL, fg=MUTED, font=(FONT, 9)).pack(pady=(5, 0))

    def show_loading(self, label):
        self.clear_widgets()
        self.add_centered("正在把模型装进显存…", label + " · 通常 7–20 秒")
        self.chat_title.configure(text=label)

    def show_chat(self):
        self.clear_widgets()
        if not self.current:
            return
        lst = self.chats.get(self.current, [])
        self.chat_title.configure(text=display_name(next(m for m in self.models if m["id"] == self.current)))
        if not lst and not self.pending:
            self.add_centered("说句话试试", "当前：%s\n左边可以点「基座（未微调）」看看没微调前是什么样。" % display_name(
                next(m for m in self.models if m["id"] == self.current)))
        else:
            for msg in lst:
                self.add_bubble(msg["content"], msg["role"], msg.get("err", False))
            if self.pending:
                self.add_bubble("…", "assistant")
        self.canvas.update_idletasks()
        self.canvas.yview_moveto(1.0)

    # ---------------------------------------------------------------- status/ctl
    def set_status(self, text, kind="idle"):
        colors = {"ok": ("#34d399", "#0f2a25"), "busy": (AMBER, "#2a2312"), "idle": (MUTED, PANEL)}
        fg, bg = colors.get(kind, colors["idle"])
        self.status_lbl.configure(text=text, fg=fg, bg=bg)

    def update_status(self):
        if self.busy:
            return  # set by caller
        if self.current:
            m = next((x for x in self.models if x["id"] == self.current), None)
            self.set_status("已加载 · " + (display_name(m) if m else self.current), "ok")
        else:
            self.set_status("未加载", "idle")

    def update_controls(self):
        state = "disabled" if (self.busy or not self.current) else "normal"
        try:
            self.send_btn.configure(state=state)
        except Exception:
            pass

    # ------------------------------------------------------------------- events
    def _on_return(self, event):
        if event.state & 0x1:          # Shift → normal newline
            return None
        self.send_message()
        return "break"

    def clear_chat(self):
        if self.busy or not self.current:
            return
        self.chats[self.current] = []
        self.show_chat()

    def send_message(self):
        if self.busy or not self.current:
            return
        text = self.input.get("1.0", "end").strip()
        if not text:
            return
        self.input.delete("1.0", "end")
        self.chats.setdefault(self.current, []).append({"role": "user", "content": text})
        self.busy = True
        self.pending = True
        self.set_status("生成中…", "busy")
        self.update_controls()
        self.show_chat()

        body = {
            "id": self.current,
            "messages": [{"role": "system", "content": self.system_prompt}] + self.chats[self.current],
            "temperature": self.params["temperature"],
            "top_p": self.params["top_p"],
            "max_new_tokens": self.params["max_new_tokens"],
        }

        def worker():
            try:
                r = ENGINE.chat(body)
            except Exception as e:
                traceback.print_exc()
                r = {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
            self.root.after(0, lambda: self.chat_done(r))

        threading.Thread(target=worker, daemon=True).start()

    def chat_done(self, r):
        self.busy = False
        self.pending = False
        lst = self.chats.setdefault(self.current, [])
        if r.get("ok"):
            lst.append({"role": "assistant", "content": r.get("reply") or "（空）"})
        else:
            lst.append({"role": "assistant", "content": "（出错了：%s）" % r.get("error", "?"), "err": True})
        self.show_chat()
        self.update_status()
        self.update_controls()
        self.input.focus_set()

    # ------------------------------------------------------------------- models
    def load_models(self):
        try:
            models, default = discover_models()
        except Exception as e:
            traceback.print_exc()
            messagebox.showerror("发现模型失败", str(e))
            return
        self.models = models
        if not models:
            self.add_centered("没有找到模型", "models/ 和 runs/ 下都没有可加载的模型")
            self.set_status("没有模型", "idle")
            return
        self.render_models()
        self.set_status("准备加载…", "busy")
        self.switch_model(default or models[0]["id"])

    # ----------------------------------------------------------------- settings
    def open_settings(self):
        w = tk.Toplevel(self.root)
        w.title("设置")
        w.configure(bg=BG)
        w.resizable(False, False)
        w.transient(self.root)
        try:
            w.grab_set()
        except Exception:
            pass

        tk.Label(w, text="系统提示词", bg=BG, fg=MUTED, font=(FONT, 9)).pack(anchor="w", padx=16, pady=(12, 2))
        sysbox = tk.Text(w, width=62, height=4, bg=PANEL2, fg=TEXT, insertbackground=TEXT,
                         font=(FONT, 10), wrap="word", relief="flat", padx=6, pady=6,
                         highlightthickness=1, highlightbackground=LINE)
        sysbox.insert("1.0", self.system_prompt)
        sysbox.pack(padx=16)

        row = tk.Frame(w, bg=BG); row.pack(fill="x", padx=16, pady=(10, 2))
        vtemp = tk.StringVar(value=str(self.params["temperature"]))
        vtop = tk.StringVar(value=str(self.params["top_p"]))
        vmax = tk.StringVar(value=str(self.params["max_new_tokens"]))
        for label, var, width in (("温度", vtemp, 6), ("top_p", vtop, 6), ("最多 token", vmax, 7)):
            col = tk.Frame(row, bg=BG); col.pack(side="left", padx=(0, 14))
            tk.Label(col, text=label, bg=BG, fg=MUTED, font=(FONT, 9)).pack(anchor="w")
            tk.Entry(col, textvariable=var, width=width, bg=PANEL2, fg=TEXT, insertbackground=TEXT,
                     relief="flat", highlightthickness=1, highlightbackground=LINE,
                     font=(FONT, 10)).pack(anchor="w")

        def save():
            try:
                t = float(vtemp.get()); p = float(vtop.get()); mx = int(vmax.get())
                if not (0 <= t <= 2 and 0 < p <= 1 and 16 <= mx <= 1024):
                    raise ValueError("超出范围")
            except Exception:
                messagebox.showerror("参数不对", "温度 0~2，top_p 0~1，最多 token 16~1024", parent=w)
                return
            self.params = {"temperature": t, "top_p": p, "max_new_tokens": mx}
            self.system_prompt = sysbox.get("1.0", "end").strip() or DEFAULT_SYSTEM
            w.destroy()

        btns = tk.Frame(w, bg=BG); btns.pack(pady=12, padx=16, anchor="e")
        tk.Button(btns, text="取消", command=w.destroy, bg=PANEL, fg=MUTED, relief="flat",
                  font=(FONT, 9), padx=12, pady=4).pack(side="left", padx=(0, 8))
        tk.Button(btns, text="保存", command=save, bg="#0f9488", fg="white", relief="flat",
                  font=(FONT, 9, "bold"), padx=14, pady=4).pack(side="left")

        w.update_idletasks()
        x = self.root.winfo_rootx() + (self.root.winfo_width() - w.winfo_width()) // 2
        y = self.root.winfo_rooty() + (self.root.winfo_height() - w.winfo_height()) // 3
        w.geometry("+%d+%d" % (max(x, 0), max(y, 0)))

    def on_close(self):
        try:
            self.root.destroy()
        except Exception:
            pass


def main():
    # crisp text on high-DPI screens
    try:
        import ctypes
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass
    root = tk.Tk()
    ChatApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
