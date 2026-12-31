"""人脸识别内核：YuNet 检测 + SFace 特征比对。

注意：模型文件必须放在纯英文路径下（OpenCV 的 C++ 层读不了中文路径，会报
"Can't read ONNX file" 或直接崩溃），所以程序装在 C:\\FaceGuard。
"""
import json
import os
import numpy as np
import cv2


class FaceEngine:
    def __init__(self, models_dir, profile_path):
        self.models_dir = models_dir
        self.profile_path = profile_path
        # 检测分数阈值 0.7→0.6：宁可多检出几个候选框（后面还有相似度和连续次数兜底），
        # 也不要在低头/侧脸这种真实场景里因为检出分数不够而丢脸。
        self.det = cv2.FaceDetectorYN.create(
            os.path.join(models_dir, "yunet.onnx"), "", (640, 480), 0.6, 0.3, 500
        )
        self.rec = cv2.FaceRecognizerSF.create(
            os.path.join(models_dir, "sface.onnx"), ""
        )
        self.profile = None
        self.load()

    # ---------- 档案 ----------
    def load(self):
        if self.profile_path and os.path.exists(self.profile_path):
            try:
                with open(self.profile_path, "r", encoding="utf-8") as f:
                    self.profile = json.load(f)
            except Exception:
                self.profile = None
        return self.profile

    def save(self, embeddings, name, threshold, stats):
        os.makedirs(os.path.dirname(self.profile_path), exist_ok=True)
        self.profile = {
            "name": name,
            "created": __import__("datetime").datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "model": "sface_2021dec",
            "threshold": round(float(threshold), 3),
            "intra_stats": stats,
            "embeddings": [list(map(float, e)) for e in embeddings],
        }
        with open(self.profile_path, "w", encoding="utf-8") as f:
            json.dump(self.profile, f, ensure_ascii=False)
        return self.profile

    @property
    def enrolled_count(self):
        return 0 if not self.profile else len(self.profile.get("embeddings") or [])

    # ---------- 检测与特征 ----------
    def detect(self, frame):
        h, w = frame.shape[:2]
        self.det.setInputSize((w, h))
        _, faces = self.det.detect(frame)
        if faces is None or len(faces) == 0:
            return None
        return max(faces, key=lambda f: float(f[2]) * float(f[3]))

    def count_faces(self, frame):
        h, w = frame.shape[:2]
        self.det.setInputSize((w, h))
        _, faces = self.det.detect(frame)
        return 0 if faces is None else len(faces)

    def embed(self, frame, face):
        aligned = self.rec.alignCrop(frame, face)
        feat = self.rec.feature(aligned).flatten().astype(np.float32)
        n = float(np.linalg.norm(feat))
        return feat / n if n > 0 else feat

    def similarity(self, emb):
        embs = (self.profile or {}).get("embeddings") or []
        if not embs:
            return -1.0
        return max(float(np.dot(emb, np.asarray(e, dtype=np.float32))) for e in embs)

    @staticmethod
    def frontality(face):
        """用 YuNet 的 5 个关键点判断"这个角度能不能拿相似度当证据"。

        低头、侧脸会让 SFace 的相似度整体塌下来（实测：正面 0.69~0.81、抬头前倾
        0.16~0.30），这时把人判成"陌生人"就是纯粹的误报。三个几何量：
          h_over_w   人脸框高/宽 —— 低头时脸被透视压扁，值变小
          nose_mouth 鼻到嘴的竖直距离/脸高 —— 低头时明显变小
          yaw        鼻子相对双眼中心线的水平偏移/眼距 —— 侧脸时变大

        阈值来自本机 2026-12-30/31 实拍 15 帧的实测分布：
          正面可用帧：高宽 1.13~1.43、鼻嘴 0.115~0.164、偏航 0.01~0.29
          低头/仰头帧：高宽 0.88~1.11、鼻嘴 0.034~0.133、偏航 0.02~0.11
        因此：高宽 < 1.12 判低头；鼻嘴 < 0.10 判低头；偏航 > 0.32 判明显侧脸。
        原来的偏航阈 0.10 过紧（正面实测就有 0.26），会把正面的人误判成"角度不佳"，
        反而放过真正的陌生人 —— 2026-12-31 一并放宽。
        """
        x, y, w, h = [float(v) for v in face[:4]]
        if w <= 0 or h <= 0:
            return {"ok": False, "why": "框无效"}
        re, le = face[4:6], face[6:8]
        no = face[8:10]
        rm, lm = face[10:12], face[12:14]
        eye_dist = float(np.linalg.norm(le - re))
        if eye_dist <= 1:
            return {"ok": False, "why": "关键点异常"}
        h_over_w = h / w
        nose_mouth = ((float(rm[1]) + float(lm[1])) / 2 - float(no[1])) / h
        yaw = abs(float(no[0]) - (float(re[0]) + float(le[0])) / 2) / eye_dist
        bad = []
        if h_over_w < 1.12:
            bad.append(f"低头(高宽{h_over_w:.2f})")
        if nose_mouth < 0.10:
            bad.append(f"低头(鼻嘴{nose_mouth:.2f})")
        if yaw > 0.32:
            bad.append(f"侧脸(偏航{yaw:.2f})")
        ok = not bad
        why = "" if ok else "角度不佳(" + "/".join(bad) + ")"
        return {"ok": ok, "why": why, "h_over_w": h_over_w,
                "nose_mouth": nose_mouth, "yaw": yaw}

    # ---------- 阈值标定 ----------
    @staticmethod
    def calibrate(embs):
        """用录入样本两两相似度定阈值：取样本内较低的 10 分位再降 0.08 做安全边距。"""
        sims = []
        for i in range(len(embs)):
            for j in range(i + 1, len(embs)):
                sims.append(float(np.dot(np.asarray(embs[i]), np.asarray(embs[j]))))
        if not sims:
            return 0.40, {}
        sims.sort()
        p10 = sims[max(0, int(len(sims) * 0.10))]
        p50 = sims[len(sims) // 2]
        # 上限 0.55、下限 0.36（SFace 官方同人阈值 0.363）：
        # 样本姿势越单一，p10 越高，阈值被压到 0.55 封顶，避免把自己挡在外面。
        thr = max(0.36, min(0.55, p10 - 0.10))
        stats = {
            "pairs": len(sims),
            "min": round(sims[0], 3),
            "p10": round(p10, 3),
            "median": round(p50, 3),
            "max": round(sims[-1], 3),
        }
        return thr, stats
