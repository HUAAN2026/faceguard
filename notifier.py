"""通知层：多通道分发 + 本机弹窗兜底。

设计原则：
1. 只发文字，不发人脸截图——警报走公网通道时不把生物特征带出去，快照只留在本机。
2. 每条通道单独记结果，任一通道成功即算送达，全部失败则交给界面弹窗。
"""
import glob
import json
import os
import shutil
import subprocess
import tempfile
import urllib.request


def _find_lark_cli():
    p = shutil.which("lark-cli")
    if p:
        return p
    roots = [
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Doubao", "User Data", "Default", "sandbox_envs_dir"),
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Doubao", "User Data", "Default", "connector_runtime", "artifacts"),
    ]
    for r in roots:
        for hit in glob.glob(os.path.join(r, "**", "lark-cli.exe"), recursive=True):
            return hit
    return None


TOAST_PS1 = r"""
param([string]$Title, [string]$Body)
try {
  [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
  [Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom, ContentType = WindowsRuntime] | Out-Null
  $tpl = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02)
  $texts = $tpl.GetElementsByTagName('text')
  $texts.Item(0).AppendChild($tpl.CreateTextNode($Title)) | Out-Null
  $texts.Item(1).AppendChild($tpl.CreateTextNode($Body)) | Out-Null
  $toast = [Windows.UI.Notifications.ToastNotification]::new($tpl)
  [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('Microsoft.PowerShell').Show($toast)
  exit 0
} catch { exit 1 }
"""


class Notifier:
    def __init__(self, cfg):
        self.cfg = cfg
        self.lark_cli = _find_lark_cli()
        self.toast_script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "toast.ps1")
        if not os.path.exists(self.toast_script):
            with open(self.toast_script, "w", encoding="utf-8-sig") as f:
                f.write(TOAST_PS1)

    # ---------- Bark（iPhone 推送，装个 App 就能收，不过期） ----------
    def send_bark(self, title, text):
        key = (self.cfg.get("bark_key") or "").strip()
        if not self.cfg.get("channels", {}).get("bark"):
            return False, "未启用"
        if not key:
            return False, "未配置 Bark key"
        try:
            payload = json.dumps({"device_key": key, "title": title, "body": text,
                                  "group": "人脸值守", "level": "timeSensitive"}, ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request("https://api.day.app/push", data=payload,
                                         headers={"Content-Type": "application/json; charset=utf-8"})
            with urllib.request.urlopen(req, timeout=20) as r:
                body = r.read().decode("utf-8", "replace")
            ok = '"code":200' in body.replace(" ", "") or '"code": 200' in body
            return ok, body[:160]
        except Exception as e:
            return False, f"{type(e).__name__}: {e}"

    # ---------- 邮件（SMTP，最通用，不过期） ----------
    def send_mail(self, title, text):
        if not self.cfg.get("channels", {}).get("mail"):
            return False, "未启用"
        host = self.cfg.get("smtp_host", "")
        user = self.cfg.get("smtp_user", "")
        pwd = self.cfg.get("smtp_pass", "")
        to = self.cfg.get("mail_to", "")
        if not all([host, user, pwd, to]):
            return False, "SMTP 参数不全"
        try:
            import smtplib
            from email.message import EmailMessage
            msg = EmailMessage()
            msg["Subject"] = title
            msg["From"] = user
            msg["To"] = to
            msg.set_content(text)
            port = int(self.cfg.get("smtp_port", 465))
            with smtplib.SMTP_SSL(host, port, timeout=25) as s:
                s.login(user, pwd)
                s.send_message(msg)
            return True, "已投递"
        except Exception as e:
            return False, f"{type(e).__name__}: {e}"

    # ---------- 飞书群机器人 Webhook（URL 自带凭据，永不过期） ----------
    def send_webhook(self, text):
        url = (self.cfg.get("lark_webhook") or "").strip()
        if not self.cfg.get("channels", {}).get("webhook"):
            return False, "未启用"
        if not url.startswith("https://"):
            return False, "未配置 webhook 地址"
        try:
            payload = json.dumps({"msg_type": "text", "content": {"text": text}}, ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(
                url, data=payload,
                headers={"Content-Type": "application/json; charset=utf-8"},
            )
            with urllib.request.urlopen(req, timeout=20) as r:
                body = r.read().decode("utf-8", "replace")
            try:
                js = json.loads(body) if body.strip().startswith("{") else {}
            except Exception:
                js = {}
            code = js.get("code", js.get("StatusCode", 0))
            return (code == 0), (body or "空返回")[:200]
        except Exception as e:
            return False, f"{type(e).__name__}: {e}"

    # ---------- 飞书 CLI（仅当 agent 会话令牌有效时可用，会过期） ----------
    def send_lark(self, text):
        if not self.cfg.get("channels", {}).get("lark"):
            return False, "未启用"
        uid = self.cfg.get("lark_user_id", "")
        if not self.lark_cli or not uid:
            return False, "lark-cli 或 open_id 缺失"
        try:
            r = subprocess.run(
                [self.lark_cli, "im", "+messages-send", "--user-id", uid, "--text", text],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=40,
                creationflags=0x08000000,
            )
            out = (r.stdout or "").strip()
            if '"ok": true' in out or '"ok":true' in out:
                try:
                    mid = json.loads(out)["data"]["message_id"]
                except Exception:
                    mid = ""
                return True, mid
            # 把错误 JSON 压成一句人话：type: message
            try:
                js = json.loads(out)
                err = js.get("error") or {}
                detail = f"{err.get('type','?')}: {err.get('message','')}"[:160]
            except Exception:
                detail = (out or r.stderr or "空返回")[:160]
            return False, detail
        except Exception as e:
            return False, f"{type(e).__name__}: {e}"

    # ---------- 本机弹窗 ----------
    def send_toast(self, title, body):
        if not self.cfg.get("channels", {}).get("toast"):
            return False, "未启用"
        try:
            ps = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
            r = subprocess.run(
                [ps, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", self.toast_script, "-Title", title, "-Body", body],
                capture_output=True, text=True, timeout=20, creationflags=0x08000000,
            )
            return (r.returncode == 0), ("" if r.returncode == 0 else (r.stderr or "toast 退出码 %d" % r.returncode)[:200])
        except Exception as e:
            return False, f"{type(e).__name__}: {e}"

    # ---------- 企业微信（备用，需先 wecom-cli auth init 扫码） ----------
    def send_wecom(self, text):
        if not self.cfg.get("channels", {}).get("wecom"):
            return False, "未启用"
        wid = self.cfg.get("wecom_userid", "")
        cli = shutil.which("wecom-cli")
        if not cli or not wid:
            return False, "wecom-cli 或 userid 缺失"
        try:
            r = subprocess.run(
                [cli, "message", "send", "--chat-id", wid, "--msg-type", "text",
                 "--text", json.dumps({"content": text}, ensure_ascii=False)],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=40,
                creationflags=0x08000000,
            )
            ok = (r.returncode == 0 and "errmsg" not in (r.stdout or "").lower())
            return ok, (r.stdout or r.stderr or "")[:200]
        except Exception as e:
            return False, f"{type(e).__name__}: {e}"

    # ---------- 统一入口 ----------
    def send(self, title, text, snapshot_path=None):
        """返回 {channel: (ok, detail)}。按稳定性排序，任一通道成功即视为送达。"""
        body = text if not snapshot_path else f"{text}\n快照（仅存本机）：{snapshot_path}"
        results = {}
        # ① Bark：iPhone 原生推送，最省事且不过期
        results["bark"] = self.send_bark(title, body)
        # ② 飞书群机器人 webhook：URL 自带凭据，不过期
        if not any(v[0] for v in results.values()):
            results["webhook"] = self.send_webhook(f"{title}\n{body}")
        # ③ 邮件：最通用
        if not any(v[0] for v in results.values()):
            results["mail"] = self.send_mail(title, body)
        # ④ 飞书 CLI：只在 agent 会话令牌未过期时有效
        if not any(v[0] for v in results.values()):
            results["lark"] = self.send_lark(f"{title}\n{body}")
        # ⑤ 企业微信：需扫码授权后启用
        if not any(v[0] for v in results.values()):
            results["wecom"] = self.send_wecom(f"{title}\n{body}")
        # ⑥ 本机弹窗兜底，总是发
        results["toast"] = self.send_toast(title, text)
        return results
