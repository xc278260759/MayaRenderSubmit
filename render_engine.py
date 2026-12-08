# -*- coding: utf-8 -*-
"""渲染执行核心：命令拼装、进程控制、进度采样

对外只有 Engine：
    engine = Engine(emit)                     # emit 收事件字典，线程安全由调用方保证
    engine.run_queue(tasks, base_dir, exe)    # 后台线程里顺跑队列
    engine.cancel()                           # 杀掉当前任务整棵进程树

事件：
    {"kind": "log",         "text": str}
    {"kind": "task_state",  "index": int, "state": str}
    {"kind": "progress",    "index": int, "done": int, "total": int}
    {"kind": "prefix",      "index": int, "prefix": str}   # 从渲染日志里学到的输出文件名前缀
    {"kind": "queue_done"}
"""

import glob
import os
import re
import subprocess
import threading
import time

CREATE_NO_WINDOW = 0x08000000
RENDERERS = ["arnold", "vray", "sw"]

# 不算渲染产物的扩展名
SKIP_EXTS = {".txt", ".log", ".json", ".mel", ".py", ".xml", ".bat", ".ini", ".ma", ".mb"}


# ---------------------------------------------------------------- 环境探测
def find_render_exes():
    """本机所有 Maya 版本自带的 Render.exe，新版本排前面"""
    patterns = []
    for drive in ("F", "E", "D", "C"):
        patterns.append(os.path.join("%s:\\Program Files\\Autodesk" % drive,
                                     "Maya*", "bin", "Render.exe"))
    found = []
    for pat in patterns:
        found.extend(glob.glob(pat))
    return sorted(set(found), reverse=True)


def maya_version_of(exe_path):
    """从 Render.exe 路径里抠出 Maya 版本号：...\\Maya2026\\bin\\Render.exe -> 2026"""
    for part in (exe_path or "").split(os.sep):
        match = re.search(r"Maya(\d{4}(?:\.\d+)?)", part, re.IGNORECASE)
        if match:
            return match.group(1)
    parent = os.path.basename(os.path.dirname(os.path.dirname(exe_path or "")))
    return parent or "自定义"


def guess_project(maya_file):
    """往上找 workspace.mel，找到就用它父目录当 -proj"""
    folder = os.path.dirname(os.path.abspath(maya_file))
    for _ in range(6):
        if os.path.isfile(os.path.join(folder, "workspace.mel")):
            return folder
        parent = os.path.dirname(folder)
        if parent == folder:
            break
        folder = parent
    return ""


def out_dir_of(task, base_dir):
    sub = (task.get("subdir") or "").strip().replace("\\", "/")
    if sub:
        return os.path.join(base_dir, sub)
    return base_dir


# ---------------------------------------------------------------- 帧文件
def count_files(directory, since=None):
    """目录（含子目录）里的产物文件数；since 给定时只算该时间之后写入的"""
    if not directory or not os.path.isdir(directory):
        return 0
    total = 0
    for root, _dirs, files in os.walk(directory):
        for name in files:
            if os.path.splitext(name)[1].lower() in SKIP_EXTS:
                continue
            path = os.path.join(root, name)
            if since is not None:
                try:
                    if os.path.getmtime(path) < since:
                        continue
                except OSError:
                    continue
            total += 1
    return total


def scan_frames(directory, prefix):
    """按前缀找出已渲染的帧号集合，例：cam09_1_210_1.0142.png -> 142"""
    frames = set()
    prefix = (prefix or "").strip()
    if not prefix or not directory or not os.path.isdir(directory):
        return frames
    pattern = re.compile(re.escape(prefix) + r"[._\-]?(\d{3,6})\.[A-Za-z0-9]+$",
                         re.IGNORECASE)
    for root, _dirs, files in os.walk(directory):
        for name in files:
            match = pattern.search(name)
            if not match:
                continue
            try:
                if os.path.getsize(os.path.join(root, name)) == 0:
                    continue          # 0 字节的是被掐断的半截文件，不算已渲
            except OSError:
                continue
            frames.add(int(match.group(1)))
    return frames


def merge_ranges(frame_list):
    """把 [1,2,3,7,8,20] 合并成 [(1,3),(7,8),(20,20)]"""
    ranges = []
    first = prev = None
    for frame in sorted(frame_list):
        if first is None:
            first = prev = frame
        elif frame == prev + 1:
            prev = frame
        else:
            ranges.append((first, prev))
            first = prev = frame
    if first is not None:
        ranges.append((first, prev))
    return ranges


def describe_ranges(ranges, limit=4):
    if not ranges:
        return "无"
    parts = ["%d-%d" % (a, b) if a != b else str(a) for a, b in ranges[:limit]]
    if len(ranges) > limit:
        parts.append("…共 %d 段" % len(ranges))
    return "、".join(parts)


def parse_output_template(line, current_frame):
    """从 'Starting Rendering D:/x/cam09_1_210_1.0142.png' 反推出前缀"""
    if "starting rendering" not in line.lower():
        return None
    tokens = line.split()
    candidate = ""
    for token in tokens[3:]:
        if "/" in token or "\\" in token:
            candidate = token
    if not candidate and tokens:
        candidate = tokens[-1]
    base = os.path.basename(candidate.strip().strip('"'))
    for match in re.finditer(r"\d{3,6}", base):
        if int(match.group()) == current_frame:
            prefix = base[:match.start()].rstrip("._- ")
            return prefix or None
    return None


# ---------------------------------------------------------------- 命令
def build_command(exe, task, out_dir, start=None, end=None):
    cmd = [
        exe,
        "-s", str(int(start if start is not None else task["start"])),
        "-e", str(int(end if end is not None else task["end"])),
        "-rd", out_dir,
        "-r", task.get("renderer") or "arnold",
    ]
    # Arnold 的渲染设备：场景里勾了 GPU 但本机缺 OptiX 时会直接中止，所以可强制 CPU
    renderer = (task.get("renderer") or "arnold").lower()
    device = (task.get("device") or "").lower()
    if renderer == "arnold" and device in ("cpu", "gpu"):
        cmd += ["-ai:device", "0" if device == "cpu" else "1"]
    project = guess_project(task["file"])
    if project:
        cmd += ["-proj", project]
    cmd.append(task["file"])
    return cmd


def _decode(raw):
    for enc in ("utf-8", "gbk"):
        try:
            return raw.decode(enc)
        except Exception:
            continue
    return raw.decode("utf-8", "replace")


def _quote(cmd):
    return " ".join('"%s"' % c if " " in c else c for c in cmd)


# ---------------------------------------------------------------- 执行
class Engine(object):
    def __init__(self, emit):
        self.emit = emit
        self._proc = None
        self._cancel = threading.Event()      # 整个队列都停（关窗口用）
        self._stop_one = threading.Event()    # 只停当前这一条，其余继续
        self._stop_reason = "已取消"           # 这一条停下来时对外报的状态

    def cancel(self):
        self._cancel.set()
        proc = self._proc
        if proc is not None and proc.poll() is None:
            self._kill(proc)

    def stop_current(self, reason="已取消"):
        """只掐当前这一条，队列接着往下跑。reason 决定这条最后显示什么状态"""
        self._stop_reason = reason
        self._stop_one.set()
        proc = self._proc
        if proc is not None and proc.poll() is None:
            self._kill(proc)

    def reset(self):
        self._cancel.clear()
        self._stop_one.clear()
        self._stop_reason = "已取消"
        self._proc = None

    # ---------- 队列 ----------
    def run_queue(self, next_task, base_dir, exe):
        """next_task(): 主线程提供的取任务函数，返回 (index, task) 或 None
        —— 每轮都重新取，所以运行中追加的任务也能被捡到。"""
        try:
            while not self._cancel.is_set():
                item = next_task()
                if item is None:
                    break
                index, task = item
                if self._cancel.is_set():
                    self.emit({"kind": "task_state", "index": index, "state": "未执行"})
                    break
                self._run_one(index, task, base_dir, exe)
        finally:
            self._proc = None
            self.emit({"kind": "queue_done"})

    # ---------- 单个任务 ----------
    def _run_one(self, index, task, base_dir, exe):
        out_dir = out_dir_of(task, base_dir)
        start = int(task["start"])
        end = int(task["end"])
        total = max(1, end - start + 1)
        prefix = (task.get("frame_prefix") or "").strip()

        try:
            if out_dir and not os.path.isdir(out_dir):
                os.makedirs(out_dir)
        except Exception as exc:
            self.emit({"kind": "log", "text": "创建输出目录失败：%s" % exc})
            self.emit({"kind": "task_state", "index": index, "state": "失败"})
            return

        existing = 0
        ranges = [(start, end)]
        if task.get("skip"):
            if not prefix:
                self.emit({"kind": "log",
                           "text": "[提示] 没填输出文件名前缀，判断不了哪些帧已渲，这次整段渲"})
            else:
                have = scan_frames(out_dir, prefix)
                existing = sum(1 for f in have if start <= f <= end)
                if existing >= total:
                    self.emit({"kind": "log",
                               "text": "[跳过] %s 区间 %d 帧已经齐了（前缀 %s）"
                                       % (describe_ranges([(start, end)]), total, prefix)})
                    self.emit({"kind": "task_state", "index": index, "state": "跳过"})
                    self.emit({"kind": "progress", "index": index,
                               "done": total, "total": total})
                    return
                missing = [f for f in range(start, end + 1) if f not in have]
                ranges = merge_ranges(missing)
                self.emit({"kind": "log",
                           "text": "[续渲] 已有 %d / %d 帧，本次只渲 %s"
                                   % (existing, total, describe_ranges(ranges))})

        self.emit({"kind": "progress", "index": index, "done": existing, "total": total})

        finished = existing
        license_hit = False
        for range_start, range_end in ranges:
            if self._cancel.is_set() or self._stop_one.is_set():
                self.emit({"kind": "task_state", "index": index, "state": "已取消"})
                return
            result = self._run_range(index, task, out_dir, exe,
                                     range_start, range_end, finished, total)
            if result["cancel"]:
                if self._stop_one.is_set():
                    self._stop_one.clear()
                    reason = self._stop_reason
                    self._stop_reason = "已取消"
                    self.emit({"kind": "task_state", "index": index, "state": reason})
                    return
                self.emit({"kind": "task_state", "index": index, "state": "已取消"})
                return
            if result["license"]:
                license_hit = True
                break
            if result["code"] != 0:
                self.emit({"kind": "log", "text": "[失败] 退出码 %s" % result["code"]})
                self.emit({"kind": "task_state", "index": index, "state": "失败"})
                return
            finished = min(total, finished + (range_end - range_start + 1))

        if license_hit:
            self.emit({"kind": "task_state", "index": index, "state": "失败(许可)"})
            return
        if finished >= total:
            self.emit({"kind": "task_state", "index": index, "state": "完成"})
        else:
            self.emit({"kind": "log",
                       "text": "[警告] 退出码 0，但只完成 %d / %d 帧" % (finished, total)})
            self.emit({"kind": "task_state", "index": index, "state": "完成(缺帧)"})

    # ---------- 单段渲染 ----------
    def _run_range(self, index, task, out_dir, exe, range_start, range_end,
                   base_done, total):
        cmd = build_command(exe, task, out_dir, range_start, range_end)

        self.emit({"kind": "log", "text": "[执行] " + _quote(cmd)})
        self.emit({"kind": "log",
                   "text": "[启动中] 正在拉起 Render.exe，大场景加载可能要几分钟…"})
        self.emit({"kind": "task_state", "index": index, "state": "启动中"})

        stamp = time.time() - 2
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                creationflags=CREATE_NO_WINDOW,
                cwd=os.path.dirname(task["file"]) or None,
            )
        except Exception as exc:
            self.emit({"kind": "log", "text": "启动渲染进程失败：%s" % exc})
            return {"code": -1, "cancel": False, "license": False}
        self._proc = proc

        state = {"license": False, "why": "", "rendering": False, "lic_fail": 0}

        def reader():
            try:
                for raw in iter(proc.stdout.readline, b""):
                    text = _decode(raw).rstrip()
                    if not text:
                        continue
                    low = text.lower()
                    if ("aborting render" in low or "could not checkout a license" in low
                            or "failed authorization" in low):
                        state["license"] = True
                        state["lic_fail"] += 1
                        if not state["why"] and "license" in low:
                            state["why"] = text.strip()[:140]
                    if not state["rendering"] and ("rendering current frame" in low
                                                   or "starting rendering" in low
                                                   or "percent done" in low):
                        state["rendering"] = True
                        self.emit({"kind": "task_state", "index": index,
                                   "state": "渲染中"})
                    learned = parse_output_template(text, range_start)
                    if learned and not task.get("frame_prefix"):
                        task["frame_prefix"] = learned
                        self.emit({"kind": "prefix", "index": index, "prefix": learned})
                    self.emit({"kind": "log", "text": text})
            except Exception:
                pass

        thread = threading.Thread(target=reader, name="render-reader", daemon=True)
        thread.start()

        last = -1
        warned = False
        while proc.poll() is None:
            if self._cancel.is_set() or self._stop_one.is_set():
                self._kill(proc)
                break
            time.sleep(0.7)
            produced = count_files(out_dir, since=stamp)
            # 授权拿不到时 mtoa 会一帧一帧地重试导出，永远不出图，直接判死
            if state["lic_fail"] >= 8 and produced == 0:
                self.emit({"kind": "log",
                           "text": "[中止] 连续 %d 次拿不到 Arnold 许可且零产出，判定授权不可用，"
                                   "终止该任务以免空转" % state["lic_fail"]})
                state["license"] = True
                self._kill(proc)
                break
            if not warned and produced == 0 and time.time() - stamp > 900:
                warned = True
                self.emit({"kind": "log",
                           "text": "[提示] 已跑 15 分钟还没产出帧，可能卡在场景加载或导出，"
                                   "看下方日志再决定要不要停"})
            done = min(total, base_done + produced)
            if done != last:
                last = done
                self.emit({"kind": "progress", "index": index,
                           "done": done, "total": total})

        thread.join(timeout=1.5)
        code = proc.poll()
        self._proc = None
        if state["license"]:
            self.emit({"kind": "log",
                       "text": "[许可失败] 渲染因授权问题中止：%s"
                               % (state["why"] or "许可证不可用")})
        return {"code": code if code is not None else -1,
                "cancel": self._cancel.is_set() or self._stop_one.is_set(),
                "license": state["license"]}

    @staticmethod
    def _kill(proc):
        try:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                           stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL,
                           creationflags=CREATE_NO_WINDOW)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
