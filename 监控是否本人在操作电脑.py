"""人脸值守 —— 录入本人的脸，摄像头定期比对，发现不是本人就发警报。

运行方式：双击 启动人脸值守.bat（无窗口后台）或 python 监控是否本人在操作电脑.py（带控制台）。
数据全部留在程序目录的 data 下，不外传人脸图。
"""
import base64
import csv
import ctypes
import datetime
import json
import os
import socket
import sys
import threading
import time
import queue
import tkinter as tk
from tkinter import ttk, messagebox

import cv2
import numpy as np

import input_probe
from face_engine import FaceEngine
from notifier import Notifier

try:
    import pystray
    from PIL import Image, ImageDraw
    HAS_TRAY = True
except Exception:
    HAS_TRAY = False

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(BASE, "data")
SNAPS = os.path.join(DATA, "snapshots")
MODELS = os.path.join(BASE, "models")
PROFILE = os.path.join(DATA, "profile.json")
CFG_PATH = os.path.join(BASE, "config.json")
EVENTS = os.path.join(DATA, "events.csv")
LOCK_PORT = 47531

DEFAULT_CFG = {
    "owner": "",
    "threshold": 0.48,
    "interval_sec": 4.0,
    "unknown_streak_to_alert": 3,
    "idle_skip_sec": 180,
    "cooldown_sec": 300,
    "max_alerts_per_hour": 12,
    "min_face_px": 120,
    "no_face_alert": False,
    "no_face_alert_cycles": 12,
    "lock_on_intruder": True,
    "lock_threshold": 0.30,
    "lock_threshold_anypose": 0.25,
    "lock_streak_anypose": 3,
    "lock_streak": 4,
    "suppress_when_agent": True,
    "agent_quiet_sec": 45,
    "pose_gate": True,
    "cam_width": 1280,
    "cam_height": 720,
    "channels": {"lark": False, "toast": True, "wecom": False,
                 "bark": False, "webhook": False, "mail": False},
    "lark_user_id": "",
    "wecom_userid": "",
    "lark_webhook": "",
    "bark_key": "",
    "smtp_host": "",
    "smtp_port": 465,
    "smtp_user": "",
    "smtp_pass": "",
    "mail_to": "",
}


def load_cfg():
    cfg = json.loads(json.dumps(DEFAULT_CFG))
    if os.path.exists(CFG_PATH):
        try:
            with open(CFG_PATH, "r", encoding="utf-8") as f:
                saved = json.load(f)
            for k, v in saved.items():
                if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                    cfg[k].update(v)
                else:
                    cfg[k] = v
        except Exception:
            pass
    return cfg


def save_cfg(cfg):
    with open(CFG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)


class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]


def idle_seconds():
    li = LASTINPUTINFO()
    li.cbSize = ctypes.sizeof(LASTINPUTINFO)
    if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(li)):
        return 0.0
    return (ctypes.windll.kernel32.GetTickCount() - li.dwTime) / 1000.0


def now_str():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _log_exception(exc_type, exc, tb):
    """pythonw 下没有控制台，异常必须落盘，否则闪退查不到原因。"""
    import traceback
    os.makedirs(os.path.join(BASE, "logs"), exist_ok=True)
    try:
        with open(os.path.join(BASE, "logs", "error.log"), "a", encoding="utf-8") as f:
            f.write(f"\n[{now_str()}] " + "".join(traceback.format_exception(exc_type, exc, tb)))
    except Exception:
        pass
    try:
        print("".join(traceback.format_exception(exc_type, exc, tb)))
    except Exception:
        pass


sys.excepthook = _log_exception


class App:
    def __init__(self, root, hidden=False):
        self.root = root
        self.hidden = hidden
        os.makedirs(SNAPS, exist_ok=True)
        self.cfg = load_cfg()
        self.engine = FaceEngine(MODELS, PROFILE)
        self.notifier = Notifier(self.cfg)
        # 接管感知：只看"最近有没有软件注入的键鼠事件"，不看按键内容
        self.probe = input_probe.get_probe()
        try:
            os.makedirs(os.path.join(BASE, "logs"), exist_ok=True)
            with open(os.path.join(BASE, "logs", "agent_probe.log"), "a", encoding="utf-8") as f:
                f.write(f"[{now_str()}] " + ("接管感知已启用（低级键鼠钩子）" if self.probe.ok
                                            else "接管感知不可用，降级运行：" + (self.probe.err or "未知原因")) + "\n")
        except Exception:
            pass
        self.last_suppress_note = 0.0
        self._check_channels()
        self.q = queue.Queue()
        self.stop_evt = threading.Event()
        self.thread = None
        self.unknown = 0
        self.unknown_low = 0
        self.unknown_anypose = 0
        self.no_face = 0
        self.cap = None
        self._cap_warmed = False
        self.visible = not hidden   # 隐藏运行时不必把画面编码塞给界面，省 CPU
        self.last_alert = 0.0
        self.last_lock_msg = 0.0
        self.alert_times = []
        self.tray = None
        self._init_events()
        self._build()
        self._poll()
        if self.engine.enrolled_count == 0:
            self.root.after(900, self._enroll)   # 首次启动直接进录入，少一步操作
        elif hidden:
            self.root.after(1200, self.hide_window)
            self.root.after(1500, self._start)   # 隐藏启动即自动开始值守
        self._setup_tray()

    # ---------------- 界面 ----------------
    def _build(self):
        r = self.root
        r.title("人脸值守 · 只看是不是你本人在用电脑")
        r.geometry("760x600")
        r.minsize(760, 600)

        left = ttk.Frame(r, padding=10)
        left.pack(side="left", fill="y")
        self.canvas = tk.Canvas(left, width=360, height=270, bg="#111", highlightthickness=1, highlightbackground="#444")
        self.canvas.pack()
        self.lbl_state = ttk.Label(left, text="状态：未开始", font=("Microsoft YaHei UI", 11, "bold"))
        self.lbl_state.pack(anchor="w", pady=(10, 2))
        self.lbl_detail = ttk.Label(left, text="画面里没人", foreground="#666")
        self.lbl_detail.pack(anchor="w")
        self.lbl_profile = ttk.Label(left, text="", foreground="#666")
        self.lbl_profile.pack(anchor="w", pady=(6, 0))

        box = ttk.Frame(left)
        box.pack(fill="x", pady=12)
        self.btn_enroll = ttk.Button(box, text="① 录入我的脸", command=self._enroll)
        self.btn_enroll.pack(fill="x", pady=2)
        self.btn_start = ttk.Button(box, text="② 开始值守", command=self._start)
        self.btn_start.pack(fill="x", pady=2)
        self.btn_stop = ttk.Button(box, text="停止值守", command=self._stop, state="disabled")
        self.btn_stop.pack(fill="x", pady=2)
        ttk.Separator(left).pack(fill="x", pady=8)
        self.btn_test = ttk.Button(left, text="发一条测试警报（验证手机能收到）", command=self._test_alert)
        self.btn_test.pack(fill="x", pady=2)
        ttk.Button(left, text="打开数据目录", command=lambda: os.startfile(DATA)).pack(fill="x", pady=2)
        ttk.Button(left, text="测试锁屏（会立刻锁住屏幕）", command=self._test_lock).pack(fill="x", pady=2)
        ttk.Button(left, text="隐藏到托盘（继续值守）", command=self.hide_window).pack(fill="x", pady=2)
        ttk.Button(left, text="退出程序", command=self.quit_app).pack(fill="x", pady=(10, 2))

        right = ttk.Frame(r, padding=(0, 10, 10, 10))
        right.pack(side="left", fill="both", expand=True)

        setg = ttk.LabelFrame(right, text="参数", padding=8)
        setg.pack(fill="x")
        self.var_thr = tk.DoubleVar(value=self.cfg["threshold"])
        self.var_int = tk.DoubleVar(value=self.cfg["interval_sec"])
        self.var_cool = tk.IntVar(value=self.cfg["cooldown_sec"])
        self.var_streak = tk.IntVar(value=self.cfg["unknown_streak_to_alert"])
        self.var_lark = tk.BooleanVar(value=self.cfg["channels"]["lark"])
        self.var_toast = tk.BooleanVar(value=self.cfg["channels"]["toast"])

        rows = [
            ("判定阈值（越大越严，0=用录入时自动标定值）", self.var_thr, 0.30, 0.85, 0.01),
            ("比对间隔（秒）", self.var_int, 2.0, 30.0, 1.0),
            ("连续几次不像才报警", self.var_streak, 1, 10, 1),
            ("报警冷却（秒）", self.var_cool, 60, 3600, 30),
        ]
        for i, (txt, var, lo, hi, step) in enumerate(rows):
            ttk.Label(setg, text=txt).grid(row=i, column=0, sticky="w", pady=3)
            ttk.Spinbox(setg, from_=lo, to=hi, increment=step, textvariable=var, width=8).grid(row=i, column=1, sticky="w", padx=6)
        ttk.Checkbutton(setg, text="飞书（手机）", variable=self.var_lark).grid(row=4, column=0, sticky="w")
        ttk.Checkbutton(setg, text="本机右下角弹窗", variable=self.var_toast).grid(row=4, column=1, sticky="w")
        ttk.Button(setg, text="保存参数", command=self._save_params).grid(row=4, column=2, sticky="e")
        self.var_lock = tk.BooleanVar(value=self.cfg.get("lock_on_intruder", True))
        ttk.Checkbutton(setg, text="认得出明显不是本人时，自动锁屏（角度正面时相似度 < 0.30 连续 4 次；角度差时 < 0.25 连续 3 次）",
                        variable=self.var_lock).grid(row=5, column=0, columnspan=3, sticky="w", pady=(4, 0))

        evg = ttk.LabelFrame(right, text="告警记录", padding=6)
        evg.pack(fill="both", expand=True, pady=(10, 0))
        cols = ("时间", "相似度", "送达")
        self.tree = ttk.Treeview(evg, columns=cols, show="headings", height=10)
        for c, w in zip(cols, (150, 90, 300)):
            self.tree.heading(c, text=c)
            self.tree.column(c, width=w, anchor="w")
        self.tree.pack(fill="both", expand=True)

        self._refresh_profile_label()
        self._load_events()

    def _refresh_profile_label(self):
        p = self.engine.profile
        if p and self.engine.enrolled_count:
            thr = self.cfg["threshold"] or p.get("threshold", 0.4)
            self.lbl_profile.config(
                text=f"已录入：{p.get('name','')}　样本 {self.engine.enrolled_count} 张　阈值 {thr:.2f}　录入于 {p.get('created','')}"
            )
        else:
            self.lbl_profile.config(text="尚未录入人脸 —— 点“① 录入我的脸”")

    # ---------------- 托盘与窗口显隐 ----------------
    @staticmethod
    def _tray_image():
        img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.ellipse((4, 4, 60, 60), fill=(20, 110, 190, 255))
        d.ellipse((14, 24, 50, 40), fill=(255, 255, 255, 255))
        d.ellipse((27, 26, 37, 38), fill=(20, 20, 20, 255))
        return img

    def _setup_tray(self):
        if not HAS_TRAY:
            return
        try:
            menu = pystray.Menu(
                pystray.MenuItem("显示面板", lambda: self.q.put(("show",)), default=True),
                pystray.MenuItem("打开数据目录", lambda: os.startfile(DATA)),
                pystray.MenuItem("退出程序", lambda: self.q.put(("quit",))),
            )
            self.tray = pystray.Icon("FaceGuard", self._tray_image(), "人脸值守 · 运行中", menu)
            threading.Thread(target=self.tray.run, daemon=True).start()
        except Exception:
            self.tray = None

    def show_window(self):
        self.visible = True
        self.root.deiconify()
        try:
            self.root.state("normal")
        except Exception:
            pass
        self.root.lift()
        self.root.attributes("-topmost", True)
        self.root.after(400, lambda: self.root.attributes("-topmost", False))

    def hide_window(self):
        self.visible = False
        self.root.withdraw()

    # ---------------- 锁屏 ----------------
    @staticmethod
    def _lock_workstation():
        # 测试开关：FACEGUARD_DRY_LOCK=1 时只走流程不真锁，用来验证触发链
        if os.environ.get("FACEGUARD_DRY_LOCK") == "1":
            return True
        try:
            return bool(ctypes.windll.user32.LockWorkStation())
        except Exception:
            return False

    # ---------------- 事件 ----------------
    def _init_events(self):
        if not os.path.exists(EVENTS):
            with open(EVENTS, "w", newline="", encoding="utf-8-sig") as f:
                csv.writer(f).writerow(["时间", "相似度", "阈值", "通道结果", "快照"])

    def _load_events(self):
        for row in self.tree.get_children():
            self.tree.delete(row)
        try:
            with open(EVENTS, "r", encoding="utf-8-sig") as f:
                rows = list(csv.reader(f))[1:][-30:]
            for r in reversed(rows):
                if len(r) >= 5:
                    self.tree.insert("", "end", values=(r[0], r[1], r[3][:40]))
        except Exception:
            pass

    def _log_event(self, ts, sim, thr, res, path):
        parts = []
        for k, v in res.items():
            if k in ("锁屏", "接管中"):
                parts.append(f"{k}:{v[1]}")
            elif v[0]:
                parts.append(f"{k}:通")
            else:
                why = str(v[1]).replace("\n", " ")[:20] if len(v) > 1 and v[1] else ""
                parts.append(f"{k}:失败{('(' + why + ')') if why else ''}")
        detail = " ".join(parts)
        with open(EVENTS, "a", newline="", encoding="utf-8-sig") as f:
            csv.writer(f).writerow([ts, f"{sim:.3f}", f"{thr:.3f}", detail, path])
        self.tree.insert("", "end", values=(ts, f"{sim:.3f}", detail))

    # ---------------- 摄像头 ----------------
    def _open_cap(self):
        """打开摄像头。开着 720p MJPEG；不支持的分辨率会自动退回最近的可用档。"""
        cap = cv2.VideoCapture(0, cv2.CAP_DSHOW)
        if not cap.isOpened():
            return None
        cw = int(self.cfg.get("cam_width", 1280))
        ch = int(self.cfg.get("cam_height", 720))
        try:
            cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, cw)
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, ch)
            cap.set(cv2.CAP_PROP_FPS, float(self.cfg.get("cam_fps", 5)))   # 关小帧率：30fps 常开光解码就吃掉 10% CPU
            cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
            cap.set(cv2.CAP_PROP_BRIGHTNESS, 150)     # 默认 128，略提亮，逆光/背光时脸不至于死黑
            cap.set(cv2.CAP_PROP_CONTRAST, 140)       # 默认 128，边缘更清楚，利于检测
        except Exception:
            pass
        self._cap_warmed = False
        return cap

    def _close_cap(self):
        try:
            if self.cap is not None:
                self.cap.release()
        except Exception:
            pass
        self.cap = None

    def _grab(self):
        """取一帧。摄像头在值守期间保持打开：每次开关一次 DSHOW 流要 1.3 秒 CPU，
        4 秒一轮地开开关关等于白烧 15% 的 CPU，也拖慢判定；键盘鼠标静止到休眠时再关。
        720p 是为了同一个距离下人脸像素约是 640x480 的 2 倍，检测更灵敏、比对更稳。"""
        if self.cap is None:
            self.cap = self._open_cap()
            if self.cap is None:
                return None
        frame = None
        # 刚打开时前几帧是自动曝光/白平衡爬坡，多丢几帧；之后连读，帧就是新鲜的
        n = 6 if not getattr(self, "_cap_warmed", False) else 2
        for _ in range(n):
            ok, f = self.cap.read()
            if ok and f is not None:
                frame = f
            elif not ok:
                break
        if frame is None:
            self._close_cap()
            return None
        self._cap_warmed = True
        return frame

    def _agent_busy(self):
        """软件（豆包 agent）正在代替人手操作这台电脑吗？"""
        if not self.cfg.get("suppress_when_agent", True):
            return False
        try:
            return self.probe.agent_active(float(self.cfg.get("agent_quiet_sec", 45)))
        except Exception:
            return False

    def _draw(self, frame, face, label):
        if not getattr(self, "visible", True):
            return   # 隐藏运行时：不做缩放/PNG 编码，省下每轮的 CPU
        f = frame.copy()
        if face is not None:
            x, y, w, h = [int(v) for v in face[:4]]
            cv2.rectangle(f, (x, y), (x + w, y + h), (0, 210, 90), 2)
        f = cv2.resize(f, (360, 270))
        ok, buf = cv2.imencode(".png", f)
        if not ok:
            return
        img = tk.PhotoImage(data=base64.b64encode(buf.tobytes()).decode())
        self.canvas.delete("all")
        self.canvas.create_image(0, 0, anchor="nw", image=img)
        self.canvas.image = img
        if label:
            self.lbl_detail.config(text=label)

    # ---------------- 值守 ----------------
    def _start(self):
        if self.engine.enrolled_count == 0:
            messagebox.showwarning("还差一步", "先点“① 录入我的脸”，录入完成后再开始值守。")
            return
        if self.thread and self.thread.is_alive():
            return
        self.cfg = load_cfg()
        ch = dict(self.cfg.get("channels", {}))
        ch.update({"lark": bool(self.var_lark.get()), "toast": bool(self.var_toast.get())})
        self.cfg.update({
            "threshold": float(self.var_thr.get()),
            "interval_sec": float(self.var_int.get()),
            "unknown_streak_to_alert": int(self.var_streak.get()),
            "cooldown_sec": int(self.var_cool.get()),
            "lock_on_intruder": bool(self.var_lock.get()),
            "channels": ch,
        })
        save_cfg(self.cfg)
        self.notifier.cfg = self.cfg
        self.stop_evt.clear()
        self.unknown = 0
        self.unknown_low = 0
        self.unknown_anypose = 0
        self.no_face = 0
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()
        self.btn_start.config(state="disabled")
        self.btn_stop.config(state="normal")
        self.lbl_state.config(text="状态：值守中")

    def _stop(self):
        self.stop_evt.set()
        self._close_cap()
        self.btn_start.config(state="normal")
        self.btn_stop.config(state="disabled")
        self.lbl_state.config(text="状态：已停止")

    def _thr(self):
        return float(self.cfg["threshold"] or (self.engine.profile or {}).get("threshold", 0.40))

    def _loop(self):
        cfg = self.cfg
        while not self.stop_evt.is_set():
            try:
                # 心跳：证明后台线程真的在跑（隐藏模式下只能靠这个验证）
                try:
                    with open(os.path.join(DATA, "heartbeat.json"), "w", encoding="utf-8") as f:
                        json.dump({"ts": now_str(), "unknown": self.unknown,
                                   "unknown_low": self.unknown_low, "no_face": self.no_face,
                                   "agent_busy": self._agent_busy(),
                                   "probe": self.probe.stats()}, f, ensure_ascii=False)
                except Exception:
                    pass
                if idle_seconds() > cfg["idle_skip_sec"] and os.environ.get("FACEGUARD_IGNORE_IDLE") != "1":
                    self._close_cap()   # 人不在就别占着摄像头，灯灭
                    self.q.put(("state", "休眠中（键盘鼠标静止，省电省隐私）"))
                    self.stop_evt.wait(3)
                    continue
                frame = self._grab()
                if frame is None:
                    self.q.put(("state", "摄像头取不到画面（可能被别的程序占着，如视频会议；稍后自动重试）"))
                    # 摄像头是独占设备：别的程序在用时本程序让路，别每 6 秒抢一次
                    self._log_err("取不到画面：摄像头可能被其他程序占用，暂停 25 秒后重试")
                    self.stop_evt.wait(25)
                    continue
                face = self.engine.detect(frame)
                agent_busy = self._agent_busy()
                if face is None:
                    self.unknown = 0
                    self.unknown_low = 0
                    self.no_face += 1
                    # 【第1条】低头、侧头、脸转开都会让检测暂时丢脸，这是人之常情，不报警。
                    # 只有显式打开 no_face_alert 且确实该盯"摄像头被挡住"时才会走到告警分支。
                    self.q.put(("frame", frame, None,
                                f"画面里没看到人脸（连续 {self.no_face} 次，不告警）"))
                    self.q.put(("state", "值守中 · 无人脸（低头/离开，不告警）"))
                    if (bool(cfg.get("no_face_alert")) and not agent_busy
                            and self.no_face >= int(cfg.get("no_face_alert_cycles", 12))):
                        self._fire_alert(0.0, frame, self._thr(), kind="noface")
                        self.no_face = 0
                else:
                    self.no_face = 0
                    w = float(face[2])
                    emb = self.engine.embed(frame, face)
                    sim = self.engine.similarity(emb)
                    _force = os.environ.get("FACEGUARD_FORCE_SIM")   # 测试开关：强制相似度
                    if _force:
                        sim = float(_force)
                    thr = self._thr()
                    pose = self.engine.frontality(face)
                    pose_gate = bool(cfg.get("pose_gate", True)) and os.environ.get("FACEGUARD_POSE_GATE", "1") != "0"
                    if w < cfg["min_face_px"]:
                        # 脸太小（离得远/刚侧身）不算证据，两个计数都清掉，避免"远距离残影"攒够次数
                        self.unknown = 0
                        self.unknown_low = 0
                        self.q.put(("frame", frame, face, f"脸太远（{int(w)}px），先不判"))
                        self.q.put(("state", "值守中 · 脸太远"))
                    elif sim >= thr:
                        self.unknown = 0
                        self.unknown_low = 0
                        self.q.put(("frame", frame, face, f"本人 · 相似度 {sim:.2f} ≥ {thr:.2f}"))
                        self.q.put(("state", "值守中 · 本人"))
                    elif agent_busy:
                        # 【第2条】豆包正在接管操作（有软件注入的键鼠），画面里的人像不作数，
                        # 不锁屏也不推送；计数清空，接管结束后重新从 0 开始攒。
                        self.unknown = 0
                        self.unknown_low = 0
                        self.q.put(("frame", frame, face,
                                    f"豆包接管中 · 相似度 {sim:.2f} 暂不判（不锁屏、不推送）"))
                        self.q.put(("state", "值守中 · 豆包接管中，静默"))
                    elif pose_gate and not pose["ok"]:
                        # 【第1条】低头/侧脸：脸是有的，但角度让相似度不可信，不报警、不锁屏。
                        # 但"明显不是人"这种极端值仍保留一道闸：连续几次都低到 anypose 阈值以下，
                        # 说明不是角度问题，而是真换了人 —— 这种情况照样锁屏。
                        self.unknown = 0
                        self.unknown_low = 0
                        anypose_thr = float(cfg.get("lock_threshold_anypose", 0.25))
                        if sim < anypose_thr and cfg.get("lock_on_intruder"):
                            self.unknown_anypose += 1
                        else:
                            self.unknown_anypose = 0
                        if self.unknown_anypose >= int(cfg.get("lock_streak_anypose", 3)):
                            self._fire_alert(sim, frame, thr, kind="lock")
                            self.unknown_anypose = 0
                            self.q.put(("frame", frame, face,
                                        f"{pose['why']} 且相似度 {sim:.2f} 极低 · 已按陌生人处理"))
                            self.q.put(("state", "值守中 · 角度差但明显不是本人"))
                        else:
                            self.q.put(("frame", frame, face,
                                        f"{pose['why']} · 相似度 {sim:.2f} 不作证据（不告警）"))
                            self.q.put(("state", "值守中 · 低头/侧脸，暂不判定"))
                    else:
                        # 【第3条】有人在前 + 脸够大 + 角度可用 + 不像本人 —— 唯一会锁屏+推送的组合
                        self.unknown += 1
                        lock_thr = float(cfg.get("lock_threshold", 0.30))
                        if sim < lock_thr:
                            self.unknown_low += 1
                        else:
                            self.unknown_low = 0
                        self.q.put(("frame", frame, face, f"不像本人 · 相似度 {sim:.2f} < {thr:.2f} · 连续 {self.unknown}"))
                        self.q.put(("state", f"值守中 · 疑似他人（连续 {self.unknown} 次）"))
                        if cfg.get("lock_on_intruder") and self.unknown_low >= int(cfg.get("lock_streak", 4)):
                            self._fire_alert(sim, frame, thr, kind="lock")
                            self.unknown = 0
                            self.unknown_low = 0
                        elif self.unknown >= cfg["unknown_streak_to_alert"]:
                            self._fire_alert(sim, frame, thr)
                            self.unknown = 0
                self.stop_evt.wait(cfg["interval_sec"])
            except Exception as e:
                self.q.put(("state", f"出错：{type(e).__name__}: {e}"))
                self.stop_evt.wait(5)

    def _fire_alert(self, sim, frame, thr, kind="face"):
        now = time.time()
        try:
            # 兜底闸：豆包正在接管操作时，一律不锁屏、不推送（第一道闸在 _loop 里，
            # 这一道保证即使将来别处调用 _fire_alert 也不会误锁、误推）
            if self._agent_busy():
                self.q.put(("event", now_str(), sim, thr, {"接管中": (True, "豆包接管，跳过")}, ""))
                if now - self.last_suppress_note > 300:
                    self.last_suppress_note = now
                    self._log_err(f"_fire_alert({kind}) 被接管抑制（sim={sim:.2f}）")
                return
            # 锁屏是"动作"，优先级高于任何通知节流：先锁，再谈发不发消息
            locked = self._lock_workstation() if kind == "lock" else None
            if kind == "lock":
                allow = (now - self.last_lock_msg) >= 120
                if allow:
                    self.last_lock_msg = now
            else:
                recent = [t for t in self.alert_times if now - t < 3600]
                allow = (now - self.last_alert) >= self.cfg["cooldown_sec"] and len(recent) < self.cfg["max_alerts_per_hour"]
            if not allow:
                if kind == "lock":
                    # 已锁屏但按节流不发消息，本机留痕
                    self.q.put(("event", now_str(), sim, thr, {"本机": (True, "已锁屏，消息节流中")}, ""))
                return
            self.last_alert = now
            self.alert_times.append(now)
            ts = now_str()
            path = os.path.join(SNAPS, f"{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}.jpg")
            try:
                cv2.imwrite(path, frame)
            except Exception:
                path = ""
            host = os.environ.get("COMPUTERNAME", "这台电脑")
            if kind == "noface":
                text = (f"{ts} {host} 上有人在操作电脑（键盘鼠标有动作），但连续看不到人脸——"
                        f"摄像头可能被挡住、被关掉，或人不在镜头正前方。请确认是不是你本人。")
            elif kind == "lock":
                dry = os.environ.get("FACEGUARD_DRY_LOCK") == "1"
                text = (f"{ts} {host} 上检测到明显不是本人的人在操作（相似度 {sim:.2f}，低于阈值 {thr:.2f}），"
                        f"已{'自动锁屏' if locked else '尝试锁屏但失败'}"
                        f"{'（测试模式：未真正锁屏）' if dry else ''}。请立刻确认。")
            else:
                text = (f"{ts} {host} 上有人在操作电脑，但人脸比对不像本人"
                        f"（相似度 {sim:.2f}，阈值 {thr:.2f}）。如果这会儿不是你本人在用，请立刻检查。")
            res = self.notifier.send("人脸值守告警", text, path)
            if kind == "lock":
                # 明确记下"锁屏动作到底执行没有"，别让锁屏和通知混在一行里看不清
                res = {"锁屏": (bool(locked), "已执行" if locked else "锁屏失败"), **res}
            self.q.put(("event", ts, sim, thr, res, path))
        except Exception as e:
            # 出事了却没有记录是这套程序最致命的失败模式：任何异常都必须落盘
            self._log_err(f"_fire_alert({kind}) 异常：{type(e).__name__}: {e}")
            try:
                self.q.put(("event", now_str(), sim, thr,
                            {"异常": (False, f"{type(e).__name__}: {e}")}, ""))
            except Exception:
                pass

    @staticmethod
    def _log_err(msg):
        try:
            os.makedirs(os.path.join(BASE, "logs"), exist_ok=True)
            with open(os.path.join(BASE, "logs", "error.log"), "a", encoding="utf-8") as f:
                f.write(f"[{now_str()}] {msg}\n")
        except Exception:
            pass

    def _check_channels(self):
        """启动时确认至少有一条"能到手机"的远程通道，并写进日志。
        这条线断过一次（bark 开关被参数保存整段覆盖掉），所以每次启动都留痕。"""
        cfg, ch = self.cfg, self.cfg.get("channels", {})
        ok = []
        if ch.get("bark") and (cfg.get("bark_key") or "").strip():
            ok.append("bark")
        if ch.get("webhook") and (cfg.get("lark_webhook") or "").startswith("https://"):
            ok.append("webhook")
        if ch.get("mail") and all(cfg.get(k) for k in ("smtp_host", "smtp_user", "smtp_pass", "mail_to")):
            ok.append("mail")
        if ch.get("wecom") and cfg.get("wecom_userid"):
            ok.append("wecom")
        msg = ("远程通道可用：" + "、".join(ok)) if ok else "警告：没有任何可到手机的远程通道，告警只能本机弹窗！"
        try:
            os.makedirs(os.path.join(BASE, "logs"), exist_ok=True)
            with open(os.path.join(BASE, "logs", "channel_check.log"), "a", encoding="utf-8") as f:
                f.write(f"[{now_str()}] {msg}\n")
        except Exception:
            pass
        if not ok:
            try:
                self.notifier.send_toast("人脸值守", msg)
            except Exception:
                pass
        return ok

    # ---------------- 录入 ----------------
    def _enroll(self):
        dlg = tk.Toplevel(self.root)
        dlg.title("录入我的脸")
        dlg.geometry("520x500")
        dlg.transient(self.root)
        dlg.grab_set()
        ttk.Label(dlg, text="请坐正、面向摄像头，光线在脸上（不要背光）。按提示做，共 16 张。",
                  wraplength=480).pack(pady=8)
        cv = tk.Canvas(dlg, width=480, height=300, bg="#111")
        cv.pack()
        lbl = ttk.Label(dlg, text="准备中…", font=("Microsoft YaHei UI", 10, "bold"))
        lbl.pack(pady=6)
        pb = ttk.Progressbar(dlg, maximum=16, length=460)
        pb.pack(pady=4)

        state = {"stop": False, "embs": [], "shot": 0}
        prompts = ["正视镜头"] * 4 + ["稍微低头"] * 3 + ["稍微抬头"] * 3 + ["脸向左偏一点"] * 3 + ["脸向右偏一点"] * 3

        def _cancel():
            state["stop"] = True
            try:
                dlg.destroy()
            except Exception:
                pass

        dlg.protocol("WM_DELETE_WINDOW", _cancel)
        dlg.bind("<Destroy>", lambda e: state.update(stop=True) if e.widget is dlg else None)

        ttk.Button(dlg, text="取消", command=_cancel).pack(pady=8)

        def show(fr, face, n):
            f = fr.copy()
            if face is not None:
                x, y, w, h = [int(v) for v in face[:4]]
                cv2.rectangle(f, (x, y), (x + w, y + h), (0, 210, 90), 2)
            f = cv2.resize(f, (480, 300))
            ok, buf = cv2.imencode(".png", f)
            if ok:
                img = tk.PhotoImage(data=base64.b64encode(buf.tobytes()).decode())
                cv.delete("all")
                cv.create_image(0, 0, anchor="nw", image=img)
                cv.image = img

        def worker():
            last = 0.0
            try:
                while not state["stop"]:
                    n = state["shot"]
                    if n >= 16:
                        thr, stats = FaceEngine.calibrate(state["embs"])
                        self.engine.save(state["embs"], self.cfg.get("owner", "本人"), thr, stats)
                        self.q.put(("enroll_done", thr, stats, len(state["embs"])))
                        return
                    lbl.config(text=f"{prompts[n]}　（{n}/16）")
                    frame = self._grab()
                    if frame is None:
                        time.sleep(0.5)
                        continue
                    face = self.engine.detect(frame)
                    if face is not None and float(face[2]) >= 120 and time.time() - last > 0.45:
                        emb = self.engine.embed(frame, face)
                        state["embs"].append(emb)
                        state["shot"] += 1
                        last = time.time()
                        pb["value"] = state["shot"]
                    show(frame, face, n)
                    time.sleep(0.2)
            except Exception:
                pass   # 窗口被关掉时控件已销毁，静默退出即可

        threading.Thread(target=worker, daemon=True).start()

    # ---------------- 参数与测试 ----------------
    def _save_params(self):
        ch = dict(self.cfg.get("channels", {}))
        ch.update({"lark": bool(self.var_lark.get()), "toast": bool(self.var_toast.get())})
        self.cfg.update({
            "threshold": float(self.var_thr.get()),
            "interval_sec": float(self.var_int.get()),
            "unknown_streak_to_alert": int(self.var_streak.get()),
            "cooldown_sec": int(self.var_cool.get()),
            "lock_on_intruder": bool(self.var_lock.get()),
            "channels": ch,
        })
        save_cfg(self.cfg)
        self.notifier.cfg = self.cfg
        self._refresh_profile_label()
        messagebox.showinfo("已保存", "参数已保存，下次开始值守生效。")

    def _test_lock(self):
        if not messagebox.askyesno("测试锁屏", "现在会立刻锁住屏幕。\n\n当前账户没有密码时，锁屏后按一下回车就能进来——那样锁屏等于没锁。\n\n确定要试吗？"):
            return
        ok = self._lock_workstation()
        messagebox.showinfo("锁屏测试", "锁屏指令已执行成功。" if ok else "锁屏指令执行失败，可能被系统策略拦住。")

    def _test_alert(self):
        ts = now_str()
        text = f"{ts} 这是一条测试警报：人脸值守通道正常，收到说明手机能提醒你。"
        res = self.notifier.send("人脸值守（测试）", text, None)
        detail = "；".join(f"{k}：{'通' if v[0] else '失败→' + str(v[1])[:80]}" for k, v in res.items())
        self._log_event(ts, -1, self._thr(), res, "")
        messagebox.showinfo("测试结果", detail)

    # ---------------- 队列轮询 ----------------
    def _poll(self):
        try:
            while True:
                item = self.q.get_nowait()
                kind = item[0]
                if kind == "frame":
                    _, frame, face, label = item
                    self._draw(frame, face, label)
                elif kind == "state":
                    if not self.stop_evt.is_set():
                        self.lbl_state.config(text="状态：" + item[1])
                elif kind == "event":
                    _, ts, sim, thr, res, path = item
                    self._log_event(ts, sim, thr, res, path)
                    self.lbl_detail.config(text=f"⚠ 已发警报 {ts}　相似度 {sim:.2f}")
                elif kind == "show":
                    self.show_window()
                elif kind == "quit":
                    self.quit_app()
                    return
                elif kind == "enroll_done":
                    _, thr, stats, n = item
                    self._refresh_profile_label()
                    messagebox.showinfo(
                        "录入完成",
                        f"已录入 {n} 张样本，自动标定阈值 {thr:.2f}\n"
                        f"样本间相似度：最低 {stats.get('min')}｜10分位 {stats.get('p10')}｜中位 {stats.get('median')}｜最高 {stats.get('max')}\n\n"
                        "接下来点“② 开始值守”。如果之后频繁误报（把你认成别人），把阈值往下调 0.03~0.05。",
                    )
        except queue.Empty:
            pass
        try:
            self.root.after(120, self._poll)
        except Exception:
            pass

    def quit_app(self):
        self.stop_evt.set()
        self._close_cap()   # 退出时一定把摄像头放开，别让灯一直亮着
        if self.tray is not None:
            try:
                self.tray.stop()
            except Exception:
                pass
        try:
            self.root.destroy()
        except Exception:
            pass

    def on_close(self):
        """点窗口右上角 ×：有托盘就缩进托盘继续值守，没有托盘才真退出。"""
        if self.tray is not None:
            self.hide_window()
        else:
            self.quit_app()


def main():
    hidden = "--hidden" in sys.argv
    sock = socket.socket()
    try:
        sock.bind(("127.0.0.1", LOCK_PORT))
        sock.listen(5)
    except OSError:
        # 已经有一个实例在跑：叫它把面板显示出来，本进程退出
        try:
            c = socket.create_connection(("127.0.0.1", LOCK_PORT), timeout=3)
            c.sendall(b"SHOW\n")
            c.close()
        except Exception:
            pass
        return

    root = tk.Tk()
    app = App(root, hidden=hidden)
    root.protocol("WM_DELETE_WINDOW", app.on_close)

    def listener():
        while True:
            try:
                conn, _ = sock.accept()
                data = conn.recv(64)
                if b"SHOW" in data:
                    app.q.put(("show",))
                conn.close()
            except Exception:
                return

    threading.Thread(target=listener, daemon=True).start()

    root.mainloop()
    try:
        sock.close()
    except Exception:
        pass


if __name__ == "__main__":
    main()
