# -*- coding: utf-8 -*-
"""Maya 批量渲染提交器 —— 主界面（Tkinter / 原生控件）

用法：双击 MayaRenderSubmit.pyw 或 python main.py
"""

import json
import gc
import os
import queue as queue_mod
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import render_engine as eng

# ------------------------------------------------------------------
# Tk 不是线程安全的：tkinter 的 Variable 在 __del__ 里会回头调 Tcl。
# 对话框关掉后它的 StringVar/BooleanVar 变成垃圾，若恰好被后台线程的 GC
# 回收，就会在非主线程里调 Tcl —— 主线程正卡在 Thread.start() 等新线程，
# 双方互等，界面永久假死（实测就是这么挂的）。
# 这里让非主线程的 __del__ 直接空转，最多漏掉一个 Tcl 变量名，无副作用。
# ------------------------------------------------------------------
_MAIN_THREAD_ID = threading.main_thread().ident
_ORIG_VARIABLE_DEL = tk.Variable.__del__


def _safe_variable_del(self):
    if threading.current_thread().ident != _MAIN_THREAD_ID:
        return
    try:
        _ORIG_VARIABLE_DEL(self)
    except Exception:
        pass


tk.Variable.__del__ = _safe_variable_del


APP_TITLE = "Maya 批量渲染提交"


def _app_dir():
    """打包成 exe 后取 exe 所在目录（config/日志要写在 exe 旁边），源码运行时取 py 目录"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def _res_dir():
    """只读资源（图标）目录：PyInstaller 解包到 _MEIPASS"""
    return getattr(sys, "_MEIPASS", _app_dir())


HERE = _app_dir()
CFG_PATH = os.path.join(HERE, "config.json")

FONT = ("Microsoft YaHei UI", 9)
FONT_BOLD = ("Microsoft YaHei UI", 9, "bold")
FONT_MONO = ("Consolas", 9)

STATUS_COLOR = {
    "等待": "#7a7a7a",
    "已停用": "#8e6b1f",
    "启动中": "#1a6fd0",
    "渲染中": "#1a6fd0",
    "完成": "#1e8e3e",
    "完成(缺帧)": "#b8860b",
    "失败(许可)": "#c0392b",
    "跳过": "#7a7a7a",
    "已取消": "#c26a00",
    "失败": "#c0392b",
    "未执行": "#7a7a7a",
}

RENDERER_LABELS = ["arnold", "vray", "sw"]
DEVICE_LABELS = ["CPU", "GPU", "跟随场景"]


# ---------------------------------------------------------------- 配置
def load_config():
    data = {
        "out_dir": "",
        "renderer": "arnold",
        "skip": True,
        "default_start": 1,
        "default_end": 100,
        "window": "1020x700",
        "tasks": [],
    }
    try:
        with open(CFG_PATH, "r", encoding="utf-8") as fh:
            loaded = json.load(fh)
        if isinstance(loaded, dict):
            data.update(loaded)
    except Exception:
        pass
    return data


def save_config(data):
    try:
        with open(CFG_PATH, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
    except Exception:
        pass


def fmt_duration(seconds):
    seconds = int(max(0, seconds))
    if seconds < 60:
        return "%d 秒" % seconds
    minutes, sec = divmod(seconds, 60)
    if minutes < 60:
        return "%d:%02d" % (minutes, sec)
    hours, minutes = divmod(minutes, 60)
    return "%d:%02d:%02d" % (hours, minutes, sec)


# ---------------------------------------------------------------- 添加任务对话框
class AddDialog(tk.Toplevel):
    """多选文件后逐行设帧范围与输出子目录"""

    def __init__(self, master, files, cfg):
        super().__init__(master)
        self.title("添加渲染任务")
        self.transient(master)
        self.grab_set()
        self.resizable(False, False)
        self.result = None

        self.files = list(files)
        self.rows = []
        self.cfg = cfg

        outer = tk.Frame(self, padx=14, pady=12)
        outer.pack(fill="both", expand=True)

        tk.Label(outer, text="已选 %d 个 Maya 文件" % len(self.files),
                 font=FONT, anchor="w").pack(fill="x")

        # 表头
        head = tk.Frame(outer)
        head.pack(fill="x", pady=(8, 2))
        tk.Label(head, text="", width=3).pack(side="left")
        tk.Label(head, text="文件", width=26, anchor="w").pack(side="left")
        tk.Label(head, text="起始", width=7, anchor="w").pack(side="left")
        tk.Label(head, text="结束", width=7, anchor="w").pack(side="left")
        tk.Label(head, text="输出子目录（可留空）", width=16, anchor="w").pack(side="left")
        tk.Label(head, text="文件名前缀（可留空）", anchor="w").pack(side="left")

        # 可滚动行区
        wrap = tk.Frame(outer, bd=1, relief="solid", height=190)
        wrap.pack(fill="both", expand=True)
        wrap.pack_propagate(False)
        canvas = tk.Canvas(wrap, highlightthickness=0)
        bar = ttk.Scrollbar(wrap, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        inner = tk.Frame(canvas)
        canvas.create_window((0, 0), window=inner, anchor="nw")
        inner.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))

        for path in self.files:
            row = tk.Frame(inner, pady=3)
            row.pack(fill="x")
            var = tk.BooleanVar(value=True)
            tk.Checkbutton(row, variable=var).pack(side="left")
            tk.Label(row, text=os.path.basename(path), width=26,
                     anchor="w").pack(side="left")
            e_start = tk.Entry(row, width=7, justify="right", font=FONT)
            e_start.insert(0, str(cfg.get("default_start", 1)))
            e_start.pack(side="left", padx=(0, 4))
            e_end = tk.Entry(row, width=7, justify="right", font=FONT)
            e_end.insert(0, str(cfg.get("default_end", 100)))
            e_end.pack(side="left", padx=(0, 10))
            e_sub = tk.Entry(row, width=16, font=FONT)
            e_sub.pack(side="left", padx=(0, 8))
            e_pfx = tk.Entry(row, width=18, font=FONT)
            e_pfx.pack(side="left")
            self.rows.append({"file": path, "var": var, "start": e_start,
                              "end": e_end, "sub": e_sub, "prefix": e_pfx})

        # 批量填充
        fill = tk.Frame(outer, pady=8)
        fill.pack(fill="x")
        tk.Label(fill, text="批量填充", font=FONT).pack(side="left")
        tk.Label(fill, text="起始").pack(side="left", padx=(12, 2))
        self.batch_start = tk.Entry(fill, width=7, justify="right", font=FONT)
        self.batch_start.insert(0, str(cfg.get("default_start", 1)))
        self.batch_start.pack(side="left")
        tk.Label(fill, text="结束").pack(side="left", padx=(8, 2))
        self.batch_end = tk.Entry(fill, width=7, justify="right", font=FONT)
        self.batch_end.insert(0, str(cfg.get("default_end", 100)))
        self.batch_end.pack(side="left")
        tk.Button(fill, text="应用到全部", font=FONT,
                  command=self._apply_batch).pack(side="left", padx=10)

        # 输出目录
        line1 = tk.Frame(outer)
        line1.pack(fill="x", pady=(4, 2))
        tk.Label(line1, text="输出目录", width=9, anchor="w", font=FONT).pack(side="left")
        self.out_var = tk.StringVar(value=cfg.get("out_dir", ""))
        tk.Entry(line1, textvariable=self.out_var, font=FONT).pack(
            side="left", fill="x", expand=True)
        tk.Button(line1, text="选择…", font=FONT,
                  command=self._choose_out).pack(side="left", padx=(6, 0))

        line2 = tk.Frame(outer)
        line2.pack(fill="x", pady=(2, 0))
        tk.Label(line2, text="渲染器", width=9, anchor="w", font=FONT).pack(side="left")
        self.renderer = ttk.Combobox(line2, values=RENDERER_LABELS, width=12, font=FONT)
        self.renderer.set(cfg.get("renderer", "arnold"))
        self.renderer.pack(side="left")
        self.skip_var = tk.BooleanVar(value=bool(cfg.get("skip", True)))
        tk.Checkbutton(line2, text="跳过已存在帧", variable=self.skip_var,
                       font=FONT).pack(side="left", padx=(24, 0))

        # 底部按钮
        foot = tk.Frame(outer)
        foot.pack(fill="x", pady=(12, 0))
        tk.Button(foot, text="加入队列", font=FONT, width=12,
                  bg="#2f7de1", fg="white", relief="flat",
                  command=self._on_add).pack(side="right")
        tk.Button(foot, text="取消", font=FONT, width=8,
                  command=self._on_cancel).pack(side="right", padx=(0, 8))

        self.update_idletasks()
        x = master.winfo_rootx() + (master.winfo_width() - self.winfo_width()) // 2
        y = master.winfo_rooty() + (master.winfo_height() - self.winfo_height()) // 3
        self.geometry("+%d+%d" % (max(0, x), max(0, y)))
        self.protocol("WM_DELETE_WINDOW", self._on_cancel)

    def _apply_batch(self):
        try:
            start = int(self.batch_start.get())
            end = int(self.batch_end.get())
        except ValueError:
            messagebox.showwarning("参数不对", "批量填充的起止必须是整数", parent=self)
            return
        for row in self.rows:
            row["start"].delete(0, "end")
            row["start"].insert(0, str(start))
            row["end"].delete(0, "end")
            row["end"].insert(0, str(end))

    def _choose_out(self):
        path = filedialog.askdirectory(parent=self, title="选择输出目录")
        if path:
            self.out_var.set(path)

    def _on_cancel(self):
        self.result = None
        self.destroy()

    def _on_add(self):
        out_dir = self.out_var.get().strip()
        if not out_dir:
            messagebox.showwarning("缺输出目录", "请先指定输出目录", parent=self)
            return
        tasks = []
        for row in self.rows:
            if not row["var"].get():
                continue
            try:
                start = int(row["start"].get())
                end = int(row["end"].get())
            except ValueError:
                messagebox.showwarning("帧范围不对",
                                       "%s 的起止必须是整数" % os.path.basename(row["file"]),
                                       parent=self)
                return
            if start > end:
                messagebox.showwarning("帧范围不对",
                                       "%s 起始大于结束" % os.path.basename(row["file"]),
                                       parent=self)
                return
            tasks.append({
                "file": row["file"],
                "start": start,
                "end": end,
                "subdir": row["sub"].get().strip(),
                "frame_prefix": row["prefix"].get().strip(),
                "renderer": (self.renderer.get() or "arnold").strip(),
                "skip": bool(self.skip_var.get()),
            })
        if not tasks:
            messagebox.showwarning("没有勾选", "至少勾选一个文件", parent=self)
            return
        self.result = {"out_dir": out_dir, "tasks": tasks}
        self.destroy()


# ---------------------------------------------------------------- 主界面
class App(object):
    def __init__(self, root):
        self.root = root
        self.cfg = load_config()
        self.tasks = []
        self.rows = []
        self.selected = None
        self.events = queue_mod.Queue()
        self._lock = threading.RLock()
        self.engine = eng.Engine(self.events.put)
        self.worker = None
        self.running = False
        self.canceling = False

        self.cur_index = -1
        self.cur_done = 0
        self.cur_total = 0
        self.run_started_at = 0.0
        self.finished_count = 0
        self.log_path = self._open_run_log()

        self._build()
        self._restore_tasks()
        self.log_path_label.configure(text=self.log_path or "")
        self._log("[启动] 工具就绪，日志：%s" % (self.log_path or "（未启用）"))
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(120, self._drain)
        self.root.after(1000, self._tick)
        self.root.after(300, self._restore_sash)

    def _restore_sash(self):
        sash = self.cfg.get("sash")
        if isinstance(sash, int) and sash > 80:
            try:
                self.panes.sashpos(0, sash)
            except Exception:
                pass

    # ---------------- 界面
    def _build(self):
        self.root.title(APP_TITLE)
        self.root.geometry(self.cfg.get("window", "1020x700"))
        self.root.minsize(900, 600)
        try:
            self.root.option_add("*Font", FONT)
        except Exception:
            pass

        body = tk.Frame(self.root, padx=12, pady=10)
        body.pack(fill="both", expand=True)

        # ---- 顶部
        top = tk.Frame(body)
        top.pack(fill="x")

        tk.Label(top, text="输出目录", width=8, anchor="w").grid(row=0, column=0, sticky="w")
        self.out_var = tk.StringVar(value=self.cfg.get("out_dir", ""))
        tk.Entry(top, textvariable=self.out_var).grid(
            row=0, column=1, sticky="ew", padx=(0, 6))
        tk.Button(top, text="选择…", width=7, command=self._choose_out).grid(
            row=0, column=2, padx=(0, 16))
        tk.Label(top, text="渲染器", anchor="w").grid(row=0, column=3, sticky="w")
        self.renderer_box = ttk.Combobox(top, values=RENDERER_LABELS, width=10)
        self.renderer_box.set(self.cfg.get("renderer", "arnold"))
        self.renderer_box.grid(row=0, column=4, sticky="w")
        tk.Label(top, text="设备", anchor="w").grid(row=0, column=5, sticky="w", padx=(14, 0))
        self.device_box = ttk.Combobox(top, values=DEVICE_LABELS, width=9,
                                       state="readonly")
        dev = self.cfg.get("device", "CPU")
        self.device_box.set(dev if dev in DEVICE_LABELS else "CPU")
        self.device_box.grid(row=0, column=6, sticky="w")

        self.skip_var = tk.BooleanVar(value=bool(self.cfg.get("skip", True)))
        tk.Checkbutton(top, text="跳过已存在帧", variable=self.skip_var).grid(
            row=1, column=0, columnspan=2, sticky="w", pady=(8, 0))

        # Maya 版本：下拉选一个已探测到的，或「浏览…」指一个自定义 Render.exe
        tk.Label(top, text="Maya 版本", anchor="w").grid(row=1, column=2, sticky="w",
                                                         padx=(8, 6), pady=(8, 0))
        self.exe_map = self._load_versions()
        self.ver_box = ttk.Combobox(top, values=sorted(self.exe_map, reverse=True),
                                    width=10, state="readonly")
        current = self.cfg.get("maya_ver")
        if current not in self.exe_map:
            current = next(iter(sorted(self.exe_map, reverse=True)), "")
        self.ver_box.set(current)
        self.ver_box.grid(row=1, column=3, sticky="w", pady=(8, 0))
        tk.Button(top, text="浏览…", width=7, command=self._browse_exe).grid(
            row=1, column=4, sticky="w", padx=(6, 0), pady=(8, 0))

        self.add_btn = tk.Button(top, text="＋ 添加任务…", width=14,
                                 bg="#2f7de1", fg="white", relief="flat",
                                 command=self._add_files)
        self.add_btn.grid(row=1, column=5, columnspan=2, sticky="e", pady=(8, 0))
        top.columnconfigure(1, weight=1)

        # ---- 队列区 + 日志区（可拖动分隔）
        self.panes = ttk.PanedWindow(body, orient="vertical")
        self.panes.pack(fill="both", expand=True, pady=(10, 0))

        queue_pane = tk.Frame(self.panes)
        qhead = tk.Frame(queue_pane)
        qhead.pack(fill="x", pady=(0, 4))
        self.qcount = tk.Label(qhead, text="队列 (0)", anchor="w")
        self.qcount.pack(side="left")
        self.clear_btn = tk.Button(qhead, text="清空", width=6, command=self._clear)
        self.clear_btn.pack(side="right")
        self.remove_btn = tk.Button(qhead, text="移除", width=6, command=self._remove)
        self.remove_btn.pack(side="right", padx=(0, 6))

        queue_wrap = tk.Frame(queue_pane, bd=1, relief="solid")
        queue_wrap.pack(fill="both", expand=True)
        self.qcanvas = tk.Canvas(queue_wrap, highlightthickness=0)
        qbar = ttk.Scrollbar(queue_wrap, orient="vertical", command=self.qcanvas.yview)
        self.qcanvas.configure(yscrollcommand=qbar.set)
        qbar.pack(side="right", fill="y")
        self.qcanvas.pack(side="left", fill="both", expand=True)
        self.qinner = tk.Frame(self.qcanvas)
        self.qcanvas.create_window((0, 0), window=self.qinner, anchor="nw")
        self.qinner.bind("<Configure>",
                         lambda e: self.qcanvas.configure(scrollregion=self.qcanvas.bbox("all")))
        for widget in (self.qcanvas, self.qinner):
            widget.bind("<MouseWheel>", self._on_wheel)

        log_pane = tk.Frame(self.panes)
        loghead = tk.Frame(log_pane)
        loghead.pack(fill="x", pady=(6, 4))
        tk.Label(loghead, text="日志", anchor="w").pack(side="left")
        self.log_path_label = tk.Label(loghead, text="", anchor="e", fg="#888")
        self.log_path_label.pack(side="right")

        log_wrap = tk.Frame(log_pane)
        log_wrap.pack(fill="both", expand=True)
        self.log_text = tk.Text(log_wrap, height=8, font=FONT_MONO, wrap="none",
                                bg="#f7f7f7", relief="solid", bd=1)
        log_bar = ttk.Scrollbar(log_wrap, orient="vertical",
                                command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=log_bar.set)
        log_bar.pack(side="right", fill="y")
        self.log_text.pack(side="left", fill="both", expand=True)

        self.panes.add(queue_pane, weight=3)
        self.panes.add(log_pane, weight=2)

        # ---- 反馈区
        self.total_bar = ttk.Progressbar(body, maximum=100, value=0)
        self.total_bar.pack(fill="x", pady=(8, 0))
        line = tk.Frame(body)
        line.pack(fill="x", pady=(6, 0))
        self.summary = tk.Label(line, text="0/0 个任务 · 准备就绪", anchor="w")
        self.summary.pack(side="left")
        self.pct_label = tk.Label(line, text="0%", anchor="e")
        self.pct_label.pack(side="right")

        det = tk.Frame(body)
        det.pack(fill="x", pady=(2, 0))
        self.detail = tk.Label(det, text="—", anchor="w", fg="#666")
        self.detail.pack(side="left")

    def _on_wheel(self, event):
        self.qcanvas.yview_scroll(-1 * (event.delta // 120), "units")

    # ---------------- 队列行
    def _restore_tasks(self):
        for task in self.cfg.get("tasks", []):
            if not isinstance(task, dict) or "file" not in task:
                continue
            task.setdefault("start", 1)
            task.setdefault("end", 100)
            task.setdefault("subdir", "")
            task.setdefault("frame_prefix", "")
            task["enabled"] = False          # 开着工具不自动开渲，一切等按「开始」
            task["_state"] = "未开始"
            task.setdefault("renderer", "arnold")
            task.setdefault("skip", True)
            self.tasks.append(task)
        self._rebuild_rows()
        pending = sum(1 for task in self.tasks if self._is_pending(task))
        if pending:
            self.detail.configure(
                text="队列待命 · %d 个已勾选的任务，动一下开关就开跑" % pending)

    def _rebuild_rows(self):
        for child in self.qinner.winfo_children():
            child.destroy()
        self.rows = []
        for index, task in enumerate(self.tasks):
            self._make_row(index, task)
        self._update_count()
        self.selected = None
        self._refresh_buttons()

    def _make_row(self, index, task):
        row = tk.Frame(self.qinner, pady=3, padx=6, bg="white")
        row.pack(fill="x")

        idx = tk.Label(row, text=str(index + 1), width=3, anchor="w", bg="white")
        idx.pack(side="left")
        name = tk.Label(row, text=os.path.basename(task["file"]), width=32,
                        anchor="w", bg="white")
        name.pack(side="left")
        rng = tk.Label(row, text="%d-%d" % (int(task["start"]), int(task["end"])),
                       width=9, anchor="w", bg="white")
        rng.pack(side="left")

        bar = tk.Canvas(row, width=160, height=12, highlightthickness=0, bg="white")
        bar.create_rectangle(0, 0, 159, 11, fill="#e8e8e8", outline="#d5d5d5")
        fill = bar.create_rectangle(0, 0, 0, 11, fill="#2f7de1", outline="")
        bar.pack(side="left", padx=(4, 8))

        pct = tk.Label(row, text="0%", width=5, anchor="e", bg="white")
        pct.pack(side="left")
        status = tk.Label(row, text=task.get("_state", "等待"), width=9, anchor="w",
                          bg="white", fg=STATUS_COLOR.get(task.get("_state", "等待"), "#333"))
        status.pack(side="left")
        ver = tk.Label(row, text=self._task_ver(task), width=6, anchor="e",
                       bg="white", fg="#8a8a8a")
        ver.pack(side="left")

        start_btn = tk.Button(row, text="开始", width=6, relief="flat", bg="#eef4ff",
                              activebackground="#dceaff", font=FONT,
                              command=lambda i=index: self._start_one(i))
        start_btn.pack(side="left", padx=(10, 4))
        pause_btn = tk.Button(row, text="暂停", width=6, relief="flat", bg="white",
                              activebackground="#f0f0f0", font=FONT,
                              command=lambda i=index: self._pause_one(i))
        pause_btn.pack(side="left")

        widgets = {"frame": row, "bar": bar, "fill": fill, "pct": pct,
                   "status": status, "ver": ver, "start_btn": start_btn,
                   "pause_btn": pause_btn, "task": task, "index": index}
        for widget in (row, idx, name, rng, pct, status, ver):
            widget.bind("<Button-1>", lambda e, i=index: self._select(i))
        self.rows.append(widgets)
        self._sync_buttons(widgets)

    def _select(self, index):
        self.selected = index
        for i, widgets in enumerate(self.rows):
            color = "#e8f2ff" if i == index else "white"
            widgets["frame"].configure(bg=color)
            for key in ("bar",):
                widgets[key].configure(bg=color)
            for key in ("pct", "status", "ver"):
                widgets[key].configure(bg=color)
        self._refresh_buttons()

    def _set_row(self, index, state=None, done=None, total=None):
        if index < 0 or index >= len(self.rows):
            return
        widgets = self.rows[index]
        if state:
            widgets["status"].configure(text=state,
                                        fg=STATUS_COLOR.get(state, "#333"))
        if done is not None and total:
            frac = max(0.0, min(1.0, float(done) / float(total)))
            widgets["bar"].coords(widgets["fill"], 0, 0, int(159 * frac), 11)
            widgets["pct"].configure(text="%d%%" % int(frac * 100))

    def _update_count(self):
        pending = sum(1 for t in self.tasks if self._is_pending(t))
        self.qcount.configure(text="队列 (%d) · 待渲 %d" % (len(self.tasks), pending))

    # ---------------- 按钮逻辑
    def _refresh_buttons(self):
        has_sel = self.selected is not None and 0 <= self.selected < len(self.rows)
        current = self._current_index()
        removable = has_sel and self.selected != current
        self.add_btn.configure(state="normal")
        self.remove_btn.configure(state="normal" if removable else "disabled")
        self.clear_btn.configure(state="normal" if self.tasks else "disabled")
        for widgets in self.rows:
            self._sync_buttons(widgets)
        self._update_count()

    @staticmethod
    def _done_states():
        return ("完成", "完成(缺帧)", "跳过", "失败", "失败(许可)", "已取消")

    def _is_pending(self, task):
        return bool(task.get("enabled")) and \
            task.get("_state") not in self._done_states() and \
            task.get("_state") not in ("启动中", "渲染中")

    def _current_index(self):
        for index, task in enumerate(self.tasks):
            if task.get("_state") in ("启动中", "渲染中"):
                return index
        return None

    def _sync_buttons(self, widgets):
        task = widgets["task"]
        state = task.get("_state")
        running = state in ("启动中", "渲染中")
        done = state in self._done_states()
        queued = bool(task.get("enabled"))

        if running:
            start_text, start_state = "开始", "disabled"
        elif queued:
            start_text, start_state = "已排队", "disabled"
        else:
            start_text = "重渲" if done else "开始"
            start_state = "normal"
        widgets["start_btn"].configure(text=start_text, state=start_state)
        widgets["pause_btn"].configure(
            state="normal" if (running or queued) else "disabled")

    # ---------- 单条：开始 / 暂停
    def _start_one(self, index):
        if not (0 <= index < len(self.tasks)):
            return
        task = self.tasks[index]
        if task.get("_state") in ("启动中", "渲染中"):
            return
        total = max(1, int(task["end"]) - int(task["start"]) + 1)
        exe = self._exe_for()
        if not exe or not os.path.isfile(exe):
            self._log("[错误] 没指定可用的 Render.exe，先在顶部选一个 Maya 版本")
            messagebox.showwarning("没指定 Maya 版本",
                                   "顶部「Maya 版本」里选一个，或用「浏览…」指一个 Render.exe。")
            return
        task["render_exe"] = exe          # 版本在「开始」这一刻钉住，之后改下拉不影响这条
        if task.get("_state") in self._done_states():
            self._set_row(index, state="排队中", done=0, total=total)
        else:
            self._set_row(index, state="排队中")
        task["_state"] = "排队中"
        task["enabled"] = True
        self.rows[index]["ver"].configure(text=eng.maya_version_of(exe))
        self._log("[队列] 开始 %s（Maya %s）"
                  % (os.path.basename(task["file"]), eng.maya_version_of(exe)))
        self._sync_buttons(self.rows[index])
        self._refresh_buttons()
        self._save()
        self._maybe_run()

    def _pause_one(self, index):
        if not (0 <= index < len(self.tasks)):
            return
        task = self.tasks[index]
        name = os.path.basename(task["file"])
        if task.get("_state") in ("启动中", "渲染中"):
            task["enabled"] = False
            task["_state"] = "已暂停"
            self._set_row(index, state="已暂停")
            self._log("[暂停] %s 正在渲，掐掉当前这一段；再按「开始」按已渲帧续上" % name)
            self.engine.stop_current(reason="已暂停")
        elif task.get("enabled"):
            task["enabled"] = False
            task["_state"] = "已暂停"
            self._set_row(index, state="已暂停")
            self._log("[暂停] %s 已取消排队" % name)
        else:
            return
        self._sync_buttons(self.rows[index])
        self._refresh_buttons()
        self._save()

    def _next_task(self):
        """工作线程来要下一个任务；返回 (index, task副本) 或 None 表示没活可干"""
        with self._lock:
            for index, task in enumerate(self.tasks):
                if task.get("_state") in ("启动中", "渲染中"):
                    continue
                if not task.get("enabled"):
                    continue
                if task.get("_state") in self._done_states():
                    continue
                task["_state"] = "启动中"
                return index, dict(task)
        return None

    # ---------------- 事件
    def _choose_out(self):
        path = filedialog.askdirectory(title="选择输出目录")
        if path:
            self.out_var.set(path)

    def _add_files(self):
        files = filedialog.askopenfilenames(
            title="选择 Maya 文件",
            filetypes=[("Maya 文件", "*.mb *.ma"), ("所有文件", "*.*")])
        if not files:
            return
        cfg_like = {
            "default_start": self.cfg.get("default_start", 1),
            "default_end": self.cfg.get("default_end", 100),
            "out_dir": self.out_var.get().strip(),
            "renderer": self.renderer_box.get(),
            "skip": self.skip_var.get(),
        }
        dialog = AddDialog(self.root, files, cfg_like)
        self.root.wait_window(dialog)
        if not dialog.result:
            return
        if dialog.result["out_dir"]:
            self.out_var.set(dialog.result["out_dir"])
        dialog_tasks = dialog.result["tasks"]
        self.tasks.extend(dialog_tasks)
        # 对话框里的 StringVar/BooleanVar 在这里主动清干净，别留给后台线程的 GC
        dialog.rows = []
        dialog.result = None
        dialog = None
        gc.collect()
        for task in self.tasks[-len(dialog_tasks):]:
            task["enabled"] = False
            task["_state"] = "未开始"
        self._rebuild_rows()
        self._save()

    def _remove(self):
        if self.selected is None or not (0 <= self.selected < len(self.tasks)):
            return
        index = self.selected
        if index == self._current_index():
            messagebox.showinfo("正在渲染", "这一条正在渲，先按「暂停」再删。")
            return
        del self.tasks[index]
        self.selected = None
        self._rebuild_rows()
        self._log("[队列] 已移除第 %d 条" % (index + 1))
        self._save()

    def _clear(self):
        if not self.tasks:
            return
        current = self._current_index()
        if current is not None:
            keep = [t for t in self.tasks if t.get("_state") in ("启动中", "渲染中")]
            if not messagebox.askyesno("清空队列",
                                       "正在渲的那条会保留，其余 %d 条清掉？"
                                       % (len(self.tasks) - len(keep))):
                return
            self.tasks = keep
        else:
            if not messagebox.askyesno("清空队列", "确定清空全部 %d 个任务？" % len(self.tasks)):
                return
            self.tasks = []
        self.selected = None
        self._rebuild_rows()
        self._save()

    # ---------------- 运行
    def _load_versions(self):
        """探测到的 Maya 版本 + config 里记过的自定义路径"""
        exe_map = {}
        for path in eng.find_render_exes():
            exe_map[eng.maya_version_of(path)] = path
        for label, path in (self.cfg.get("custom_exes") or {}).items():
            if os.path.isfile(path):
                exe_map[label] = path
        return exe_map

    def _browse_exe(self):
        path = filedialog.askopenfilename(
            title="选择某个 Maya 版本里的 Render.exe（或 mayabatch.exe）",
            filetypes=[("Render.exe", "Render.exe"), ("可执行文件", "*.exe"),
                       ("所有文件", "*.*")])
        if not path:
            return
        label = eng.maya_version_of(path)
        base = os.path.basename(path).lower()
        if base not in ("render.exe", "mayabatch.exe"):
            messagebox.showwarning("不是渲染程序",
                                   "请选 Maya 的 bin 目录下的 Render.exe。")
            return
        self.exe_map[label] = path
        custom = dict(self.cfg.get("custom_exes") or {})
        custom[label] = path
        self.cfg["custom_exes"] = custom
        self.ver_box.configure(values=sorted(self.exe_map, reverse=True))
        self.ver_box.set(label)
        self._log("[Maya] %s -> %s" % (label, path))
        self._save()

    def _task_ver(self, task):
        path = task.get("render_exe") or ""
        if path:
            return eng.maya_version_of(path)
        return self.ver_box.get().strip() or "-"

    def _exe_for(self, task=None):
        if task:
            path = task.get("render_exe")
            if path and os.path.isfile(path):
                return path
        label = self.ver_box.get().strip()
        return self.exe_map.get(label, "")

    def _device_value(self):
        """CPU / GPU / 空（空 = 跟随场景里存的设置）"""
        text = self.device_box.get().strip()
        if text == "CPU":
            return "cpu"
        if text == "GPU":
            return "gpu"
        return ""

    def _renderer_value(self):
        return (self.renderer_box.get() or "arnold").strip()

    def _maybe_run(self):
        """有「开着」的任务且队列没在跑，就把工作线程拉起来"""
        if self.running or self.canceling:
            return
        if not any(self._is_pending(task) for task in self.tasks):
            self.detail.configure(text="队列空闲（没有开启的任务）")
            self._refresh_buttons()
            return
        out_dir = self.out_var.get().strip()
        if not out_dir:
            self.detail.configure(text="还没设输出目录")
            self._log("[提示] 没设输出目录，先填一个再开任务")
            return
        if not os.path.isdir(out_dir):
            try:
                os.makedirs(out_dir)
            except Exception as exc:
                self._log("[错误] 无法创建输出目录：%s" % exc)
                self.detail.configure(text="输出目录不可用")
                return

        exe = self._exe_for()
        if not exe or not os.path.isfile(exe):
            self._log("[错误] 没指定可用的 Render.exe，先在顶部选一个 Maya 版本")
            self.detail.configure(text="没指定 Maya 版本")
            return

        device = self._device_value()
        for index, task in enumerate(self.tasks):
            if not task.get("renderer"):
                task["renderer"] = self._renderer_value()
            task["skip"] = bool(self.skip_var.get())
            task["device"] = device
            if not task.get("render_exe"):
                task["render_exe"] = exe

        self._save()
        self.running = True
        self.canceling = False
        self.finished_count = 0
        self.cur_index = -1
        self.cur_done = 0
        self.cur_total = 0
        self.run_started_at = time.time()
        self.engine.reset()
        self._refresh_buttons()

        pending = sum(1 for task in self.tasks if self._is_pending(task))
        self._log("[队列] 开始跑，待渲 %d 个，默认 Maya %s（%s）"
                  % (pending, self.ver_box.get(), exe))
        self.detail.configure(text="正在拉起 Render.exe…（大场景加载可能要几分钟，别急着关）")
        # 先把主线程上残留的垃圾回收干净，再起线程，避免 Tk 对象在后台线程里析构
        gc.collect()
        try:
            self.worker = threading.Thread(
                target=self.engine.run_queue,
                args=(self._next_task, out_dir, exe),
                daemon=True)
            self.worker.start()
        except Exception as exc:
            self.running = False
            self._log("[错误] 启动工作线程失败：%s" % exc)
            self.detail.configure(text="启动失败，见日志")
            self._refresh_buttons()

    def _drain(self):
        handled = False
        logs = []
        while True:
            try:
                event = self.events.get_nowait()
            except queue_mod.Empty:
                break
            handled = True
            kind = event.get("kind")
            if kind == "log":
                logs.append(event.get("text", ""))
            elif kind == "task_state":
                index = event.get("index", -1)
                state = event.get("state", "")
                with self._lock:
                    if 0 <= index < len(self.tasks):
                        self.tasks[index]["_state"] = state
                        if state in self._done_states() or state in ("已暂停", "已取消"):
                            self.tasks[index]["enabled"] = False
                self._set_row(index, state=state)
                if 0 <= index < len(self.rows):
                    self._sync_buttons(self.rows[index])
                if state in ("完成", "完成(缺帧)", "跳过", "失败", "失败(许可)",
                             "已取消", "未执行"):
                    self.finished_count += 1
            elif kind == "prefix":
                index = event.get("index", -1)
                prefix = event.get("prefix") or ""
                if 0 <= index < len(self.tasks) and prefix and not self.tasks[index].get("frame_prefix"):
                    self.tasks[index]["frame_prefix"] = prefix
                    self._log("[记录] 输出文件名前缀 = %s，下次这个任务能自动跳过已渲帧" % prefix)
                    self._save()
            elif kind == "progress":
                index = event.get("index", -1)
                self.cur_index = index
                self.cur_done = event.get("done", 0)
                self.cur_total = event.get("total", 0)
                self._set_row(index, done=self.cur_done, total=self.cur_total)
            elif kind == "queue_done":
                self._finish()
        if logs:
            self._log_batch(logs)
            self._update_overall()
        if handled:
            self._refresh_buttons()
        self.root.after(120, self._drain)

    def _update_overall(self):
        total = len(self.tasks) or 1
        done_units = self.finished_count
        if 0 <= self.cur_index < len(self.rows) and self.cur_total:
            done_units += min(1.0, float(self.cur_done) / float(self.cur_total))
        pct = min(100.0, 100.0 * done_units / total)
        self.total_bar.configure(value=pct)
        self.pct_label.configure(text="%d%%" % int(pct))
        current = ""
        if self.cur_total:
            current = " · 当前 %d/%d" % (self.cur_done, self.cur_total)
        self.summary.configure(text="%d/%d 个任务%s"
                                    % (min(self.finished_count, total), total, current))

    def _tick(self):
        if self.running and self.cur_total:
            elapsed = time.time() - self.run_started_at
            done = max(1, self.cur_done)
            per_frame = elapsed / done
            remain = per_frame * max(0, self.cur_total - self.cur_done)
            self.detail.configure(
                text="第 %d 帧 / 共 %d 帧 · 已用 %s · 剩余约 %s"
                     % (self.cur_done, self.cur_total,
                        fmt_duration(elapsed), fmt_duration(remain)))
        self.root.after(1000, self._tick)

    def _finish(self):
        self.running = False
        self.canceling = False
        self.total_bar.configure(value=100 if self.finished_count >= len(self.tasks) else
                                 self.total_bar["value"])
        self.detail.configure(text="队列结束 · 总用时 %s"
                                   % fmt_duration(time.time() - self.run_started_at))
        self._log("[结束] 队列跑完")
        self._refresh_buttons()
        self._save()
        # 队列刚跑完又冒出新任务（比如刚点的开关），接着跑
        if any(self._is_pending(task) for task in self.tasks):
            self.root.after(80, self._maybe_run)

    # ---------------- 日志
    def _open_run_log(self):
        try:
            log_dir = os.path.join(HERE, "logs")
            if not os.path.isdir(log_dir):
                os.makedirs(log_dir)
            return os.path.join(log_dir, "run_%s.log" % time.strftime("%Y%m%d_%H%M%S"))
        except Exception:
            return None

    def _log(self, text):
        self._log_batch([text])

    def _log_batch(self, lines):
        if not lines:
            return
        # 洪流保护：单次最多显示 100 行，中间折叠，避免界面被刷死
        show = lines
        if len(lines) > 100:
            show = lines[:20] + ["… 省略 %d 行 …" % (len(lines) - 40)] + lines[-20:]
        stamp = time.strftime("[%H:%M:%S] ")
        self.log_text.insert("end", "\n".join(stamp + line for line in show) + "\n")
        self.log_text.see("end")
        if int(self.log_text.index("end-1c").split(".")[0]) > 800:
            self.log_text.delete("1.0", "300.0")
        # 同时落盘，界面假死时还能查
        if self.log_path:
            try:
                with open(self.log_path, "a", encoding="utf-8") as fh:
                    for line in lines:
                        fh.write(stamp + line + "\n")
            except Exception:
                self.log_path = None


    # ---------------- 保存 / 关闭
    def _save(self):
        self.cfg["out_dir"] = self.out_var.get().strip()
        self.cfg["renderer"] = self.renderer_box.get()
        self.cfg["device"] = self.device_box.get().strip() or "CPU"
        self.cfg["maya_ver"] = self.ver_box.get().strip()
        self.cfg["skip"] = bool(self.skip_var.get())
        self.cfg["tasks"] = [{k: v for k, v in task.items() if not k.startswith("_")}
                             for task in self.tasks]
        try:
            self.cfg["window"] = "%dx%d" % (self.root.winfo_width(),
                                            self.root.winfo_height())
            self.cfg["sash"] = self.panes.sashpos(0)
        except Exception:
            pass
        save_config(self.cfg)

    def _on_close(self):
        if self.running:
            if not messagebox.askyesno("正在渲染",
                                       "队列还在跑，关闭会终止当前渲染。确定关闭？"):
                return
            self.engine.cancel()
        self._save()
        self.root.destroy()


def _set_icon(root):
    """窗口图标 + 任务栏分组（让任务栏认自己的图标，而不是 pythonw 的）"""
    for here in (_res_dir(), _app_dir()):
        ico = os.path.join(here, "icon.ico")
        try:
            root.iconbitmap(default=ico)
            break
        except Exception:
            continue
    try:
        png = os.path.join(_res_dir(), "icon.png")
        if os.path.isfile(png):
            img = tk.PhotoImage(file=png)
            root.iconphoto(True, img)
            root._icon_ref = img          # 别让 Tk 回收掉
    except Exception:
        pass
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
            "XC.MayaRenderSubmit.1")
    except Exception:
        pass


def main():
    root = tk.Tk()
    _set_icon(root)
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
