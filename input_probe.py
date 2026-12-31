"""判断"这台电脑此刻是不是被软件（自动化 agent）接管在操作"。

原理：Windows 的低级鼠标/键盘钩子会带上一个标志位——事件是不是由软件
注入的（SendInput / mouse_event 这类 API 发出来的），物理鼠标键盘不会带。
钩子里只读这个标志和发生时间，不记录按键内容、不记录鼠标坐标，
所以它只回答一个问题："最近有没有软件在代替人手操作这台电脑"。

失败即降级：钩子装不上就返回 0，程序照常跑，只是少了这层抑制。
"""
import ctypes
import threading
import time
from ctypes import wintypes

WH_KEYBOARD_LL = 13
WH_MOUSE_LL = 14
WM_KEYDOWN = 0x0100
WM_SYSKEYDOWN = 0x0104
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_RBUTTONDOWN = 0x0204
WM_MOUSEWHEEL = 0x020A
LLKHF_INJECTED = 0x10
LLMHF_INJECTED = 0x01

user32 = ctypes.WinDLL("user32", use_last_error=True)
user32.SetWindowsHookExW.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD]
user32.SetWindowsHookExW.restype = ctypes.c_void_p
user32.CallNextHookEx.argtypes = [ctypes.c_void_p, ctypes.c_int, wintypes.WPARAM, ctypes.c_ssize_t]
user32.CallNextHookEx.restype = ctypes.c_ssize_t

HOOKPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("vkCode", wintypes.DWORD), ("scanCode", wintypes.DWORD),
                ("flags", wintypes.DWORD), ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.c_size_t)]


class MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("pt", wintypes.POINT), ("mouseData", wintypes.DWORD),
                ("flags", wintypes.DWORD), ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.c_size_t)]


class _Probe:
    def __init__(self):
        self.last_injected = 0.0
        self.last_physical = 0.0
        self.ok = False
        self.err = ""
        self._thread = None

    # ---- 钩子回调：只更新时间戳，别的什么都不做 ----
    def _mouse_cb(self, code, wparam, lparam):
        if code >= 0 and wparam in (WM_MOUSEMOVE, WM_LBUTTONDOWN, WM_RBUTTONDOWN, WM_MOUSEWHEEL):
            try:
                info = ctypes.cast(lparam, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
                now = time.time()
                if info.flags & LLMHF_INJECTED:
                    self.last_injected = now
                else:
                    self.last_physical = now
            except Exception:
                pass
        return user32.CallNextHookEx(None, code, wparam, lparam)

    def _kb_cb(self, code, wparam, lparam):
        if code >= 0 and wparam in (WM_KEYDOWN, WM_SYSKEYDOWN):
            try:
                info = ctypes.cast(lparam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                now = time.time()
                if info.flags & LLKHF_INJECTED:
                    self.last_injected = now
                else:
                    self.last_physical = now
            except Exception:
                pass
        return user32.CallNextHookEx(None, code, wparam, lparam)

    def start(self):
        def run():
            try:
                self._mproc = HOOKPROC(self._mouse_cb)
                self._kproc = HOOKPROC(self._kb_cb)
                hm = user32.SetWindowsHookExW(WH_MOUSE_LL, self._mproc, None, 0)
                hk = user32.SetWindowsHookExW(WH_KEYBOARD_LL, self._kproc, None, 0)
                if not hm and not hk:
                    self.err = "SetWindowsHookEx 失败，err=%s" % ctypes.get_last_error()
                    return
                self._hm, self._hk = hm, hk
                self.ok = True
                msg = wintypes.MSG()
                while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) != 0:
                    user32.TranslateMessage(ctypes.byref(msg))
                    user32.DispatchMessageW(ctypes.byref(msg))
            except Exception as e:  # 钩子线程自己出事，绝不影响主程序
                self.err = f"{type(e).__name__}: {e}"

        self._thread = threading.Thread(target=run, daemon=True, name="input_probe")
        self._thread.start()
        for _ in range(30):
            if self.ok or self.err:
                break
            time.sleep(0.05)
        return self.ok

    def agent_active(self, window_sec=45.0):
        """最近 window_sec 秒内出现过"软件注入"的输入，就认为 agent 在接管。"""
        if not self.ok or not self.last_injected:
            return False
        now = time.time()
        return (now - self.last_injected) <= window_sec

    def stats(self):
        now = time.time()
        return {
            "ok": self.ok,
            "err": self.err,
            "injected_ago": round(now - self.last_injected, 1) if self.last_injected else None,
            "physical_ago": round(now - self.last_physical, 1) if self.last_physical else None,
        }


_PROBE = None
_LOCK = threading.Lock()


def get_probe():
    """全局单例，第一次调用时装钩子。"""
    global _PROBE
    with _LOCK:
        if _PROBE is None:
            _PROBE = _Probe()
            _PROBE.start()
        return _PROBE
