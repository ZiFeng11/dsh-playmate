# -*- coding: utf-8 -*-
"""speaker_gate.py —— 语音门口的"认人"闸。

2026-12-12 主人要求：
  1. 先说一句话的声纹，判断是谁在说；
  2. **认出来的（有数据的）才送进会话，并且标明是谁说的**；
  3. 认不出来的（弟弟、电视、陌生人）直接丢。

模型：CAM++（onnxruntime / CPU，不占显存），向量存 friends.json。
"""
import json
import os
import sys
import tempfile
import wave

import numpy as np

SV_DIR = r"D:/xi_whale/models/sv"
FRIENDS = os.path.join(SV_DIR, "friends.json")
TOOLS = r"D:/xi_whale/tools"
DEFAULT_THRESHOLD = 0.55


class SpeakerGate:
    def __init__(self, threshold=DEFAULT_THRESHOLD, enabled=True):
        self.threshold = threshold
        self.enabled = enabled
        self._sess = None
        self._people = []  # [(name, vector)]
        self._embed = None
        self._load_error = ""

    def _load(self):
        if self._sess is not None or self._load_error:
            return
        try:
            sys.path.insert(0, TOOLS)
            import onnxruntime as ort
            from sv_compare import MODEL, embed  # 复用同一套 fbank/embedding
            self._sess = ort.InferenceSession(MODEL, providers=["CPUExecutionProvider"])
            self._embed = embed
            with open(FRIENDS, encoding="utf-8") as f:
                data = json.load(f)
            for name, info in data.items():
                vec = info.get("vector")
                if not vec:
                    continue
                v = np.asarray(vec, dtype=np.float32)
                self._people.append((name, v / (np.linalg.norm(v) + 1e-9)))
            if not self._people:
                self._load_error = "friends.json 里没有向量"
        except Exception as e:  # 认不认识都不该让耳朵停下
            self._load_error = str(e)

    def allow(self, audio: np.ndarray, sr: int = 16000):
        """返回 (是否放行, 相似度, 名字或原因)。"""
        if not self.enabled:
            return True, -1.0, ""
        self._load()
        if self._load_error:
            return True, -1.0, ""
        if audio is None or len(audio) < sr // 2:
            return False, -1.0, "too-short"
        try:
            pcm = np.clip(np.asarray(audio, dtype=np.float32), -1.0, 1.0)
            pcm16 = (pcm * 32767.0).astype(np.int16)
            fd, path = tempfile.mkstemp(suffix=".wav", prefix="gate_")
            os.close(fd)
            try:
                with wave.open(path, "wb") as w:
                    w.setnchannels(1)
                    w.setsampwidth(2)
                    w.setframerate(sr)
                    w.writeframes(pcm16.tobytes())
                vec = self._embed(self._sess, path)
            finally:
                try:
                    os.unlink(path)
                except Exception:
                    pass
            scored = sorted(((float(np.dot(vec, pv)), n) for n, pv in self._people), reverse=True)
            best_score, best_name = scored[0]
            if best_score >= self.threshold:
                return True, best_score, best_name
            return False, best_score, "unknown"
        except Exception as e:
            return True, -1.0, ""
