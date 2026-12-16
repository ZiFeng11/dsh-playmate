"""ear.py —— 陪玩的「耳朵」：常驻听麦，说完一句就把文字交给宿主。

两种模式：
  always  一直听：能量 VAD 判断"有人在说"，说完（静音 0.7 秒）就识别、发送
  ptt     按住说：宿主写一个控制文件（start/stop），stop 时识别刚录的那段

为什么不用全局热键：宿主沙箱里的进程读不到键盘（GetAsyncKeyState 恒为 0、
SetWindowsHookEx 直接失败、keyboard 库也收不到）——热键这条路在这里走不通。
所以 ptt 模式的"按住"由界面上的按钮驱动，控制文件是它的信号通道。

用法（由插件拉起，也可手动调试）：
  python ear.py --mode always --host http://127.0.0.1:3080
  python ear.py --mode ptt --ctl D:/path/ptt.ctl --host http://127.0.0.1:3080
"""
import argparse
import http.cookiejar
import json
import os
import pathlib
import re
import sys
import time
import urllib.error
import urllib.request
import wave

os.environ.setdefault("PYTHONUTF8", "1")
# 模型缓存目录：不写死，由宿主用环境变量传进来。
# 为什么必须可配：默认缓存目录在用户主目录下，有些机器（包括这台）写不进去，
# 那时 funasr 会解析不到模型，报 "model 'iic/SenseVoiceSmall' is not registered"。
_ms_cache = os.environ.get("PLAY_MODELSCOPE_CACHE", "").strip()
if _ms_cache:
    os.environ["MODELSCOPE_CACHE"] = _ms_cache
# 模型缓存/临时目录都用系统默认。要换位置请在外部设 MODELSCOPE_CACHE / TMPDIR，
# 不要写死机器相关的路径 —— 这个文件是要发出去的。


import numpy as np  # noqa: E402
import sounddevice as sd  # noqa: E402

# DSH 0.3 起 /api 插件路由要浏览器登录态（cookie）。启动日志里那行
#   dsh web: http://127.0.0.1:3080/?token=xxx
# 的 token 能换一个 cookie —— 拿到之后，ear.py 的 /api/playmate/heard 才不再 401。
# 2026-12-16：之前一直是 401（主人说"麦克风收不进去"），根因就是这个。
_WEB_TOKEN_LOG = os.environ.get(
    "PLAY_WEB_TOKEN_LOG",
    os.path.join(os.environ.get("APPDATA", ""), "dsh-tauri", "logs", "desktop.log"),
)
_WEB_OPENER = None


def _token_from_log():
    try:
        with open(_WEB_TOKEN_LOG, "r", encoding="utf-8", errors="ignore") as f:
            lines = f.readlines()[-4000:]
        for line in reversed(lines):
            m = re.search(r"dsh web:\s*(http\S+?)\?token=([\w-]+)", line)
            if m:
                return m.group(1), m.group(2)
    except Exception:
        pass
    return "", ""


def web_opener(host):
    """带 cookie 的 opener：用启动日志里的 token 换一张登录态。"""
    global _WEB_OPENER
    if _WEB_OPENER is not None:
        return _WEB_OPENER
    base, token = _token_from_log()
    if not base or not token:
        return None
    jar = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    try:
        op.open(base.rstrip("/") + "/?token=" + token, timeout=5).read()
    except Exception:
        pass
    if len(jar) == 0:
        return None
    _WEB_OPENER = op
    return op

SR = 16000
BLOCK = 0.1
# 声音输出那边正在播放时留下的标记文件（自己的 TTS 适配器写它，耳朵看到就不收音）
# 路径可以 PLAY_SPEAKING_FLAG 环境变量改，默认在系统临时目录下。
SPEAKING_FLAG = os.environ.get(
    "PLAY_SPEAKING_FLAG", os.path.join(tempfile.gettempdir(), "playmate-speaking.flag")
)
TAG_RE = re.compile(r"<\|[^|]+\|>")

# 认人闸：只让主人说的话进来（2026-12-12 加）
try:
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
    from speaker_gate import SpeakerGate
    SPEAKER = SpeakerGate()
except Exception as _e:  # 没有模型也要能听
    SPEAKER = None
    print(f"[gate] 声纹模块没起来：{_e}", flush=True)

import tempfile

# ---- 长句分段识别 ------------------------------------------------------
# 为什么：SenseVoiceSmall 训练以短句为主，一段话越长，解码时注意力越摊薄，
# 漏字/错字越多（实测 16 s 内一个错都没有，32/48/64 s 开始零星漏）。
# 切短了识别更稳，而且错误不累积。
MAX_CHUNK_SEC = 20.0      # 超过这个长度就切
CUT_SEARCH_FROM = 0.55    # 切点只在「后 45%」里找，保证每段别太短
CUT_WIN_SEC = 0.15        # 判定"这里是不是停顿"的窗口


def split_audio(audio, max_sec=MAX_CHUNK_SEC):
    """把长音频切成若干段，切点优先落在能量最低的地方（相当于找停顿）。"""
    max_len = int(max_sec * SR)
    if audio is None or len(audio) <= max_len:
        return [audio] if audio is not None else []

    win = int(CUT_WIN_SEC * SR)
    hop = int(0.05 * SR)
    chunks = []
    start = 0
    while start < len(audio):
        end = min(start + max_len, len(audio))
        if end < len(audio) and end - start > win * 2:
            lo = start + int((end - start) * CUT_SEARCH_FROM)
            best_pos, best_e = end, None
            for p in range(lo, end - win, hop):
                seg = audio[p:p + win]
                e = float(np.sqrt(np.mean(np.square(seg))) + 1e-9)
                if best_e is None or e < best_e:
                    best_e, best_pos = e, p + win // 2
            end = best_pos
        chunks.append(audio[start:end])
        start = end
    return [c for c in chunks if len(c) > 0]


_LOG_DIR = pathlib.Path(tempfile.gettempdir()) / "dsh-playmate"
LOG_PATH = pathlib.Path(os.environ.get("PLAY_EAR_LOG", str(_LOG_DIR / "ear.log")))


# 心跳：每 5 秒写一次时间戳。宿主靠它判断"引擎还活着吗"，
# 而不是靠 child 句柄或 pid 文件 —— 那两个在 Windows 上都会骗人
# （进程还在但已经卡死、pid 被复用、child 在重启后变 null）。
HB_PATH = pathlib.Path(os.environ.get("PLAY_EAR_HEARTBEAT", str(_LOG_DIR / "ear.heartbeat")))
# 模式文件：ptt / always。改了它，引擎**不用重启**就能换模式
# （重启一次要重新加载模型，25 秒；换文件是毫秒级）
MODE_FILE = pathlib.Path(os.environ.get("PLAY_EAR_MODE_FILE", str(_LOG_DIR / "ear.mode")))


def desired_mode(fallback):
    try:
        if MODE_FILE.exists():
            v = MODE_FILE.read_text(encoding="utf-8").strip().lower()
            if v in ("always", "ptt"):
                return v
    except Exception:
        pass
    return fallback


def beat():
    try:
        HB_PATH.parent.mkdir(parents=True, exist_ok=True)
        HB_PATH.write_text(f"{os.getpid()} {time.time():.1f}", encoding="utf-8")
    except Exception:
        pass


def heartbeat_loop():
    """后台线程：从进程一起来就每 5 秒打一次心跳。
    为什么必须独立线程：模型加载要 20–30 秒，那段里主线程还没进循环，
    宿主如果只看主循环的心跳，会以为引擎卡死，于是不断重启（今晚就是这么翻车的）。"""
    while True:
        beat()
        time.sleep(5)


def log(msg):
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%H:%M:%S')} {msg}\n")
    except Exception:
        pass


def rms(x):
    return float(np.sqrt(np.mean(np.square(x))) + 1e-9)


class Ear:
    def __init__(self, mode, host, ctl, threshold, silence_ms, max_sec, model="iic/SenseVoiceSmall"):
        self.model_name = model
        self.base_threshold = float(threshold) if threshold else 0.012
        self.mode = mode
        self.host = host.rstrip("/")
        self.ctl = pathlib.Path(ctl) if ctl else None
        self.threshold = threshold
        self.silence_blocks = max(1, int(silence_ms / 1000 / BLOCK))
        self.max_blocks = int(max_sec / BLOCK)
        self.model = None

    def load(self):
        from funasr import AutoModel

        # 优先用本地已下载的模型目录：写 repo id 会让它每次启动都去远端核对 20 个文件
        # （实测多花 27 秒，网络差的时候更久）。本地目录存在就直接用。
        # 用 repo id 让 funasr 走它自己的缓存解析（直接用本地目录会缺 configuration.json
        # 之类的东西，实测会报 "No module named 'funasr.models.decoder'"）。
        # 想强制换模型就用 PLAY_ASR_MODEL。
        target = self.model_name or os.environ.get("PLAY_ASR_MODEL", "") or "iic/SenseVoiceSmall"
        # 推理设备：cuda（默认）/ cpu。cpu 不占显存，适合和游戏抢显卡的机器；
        # SenseVoiceSmall 是非自回归模型，CPU 上也能跑，只是慢一些。
        device = (os.environ.get("PLAY_ASR_DEVICE", "") or "cuda").strip().lower() or "cuda"
        t0 = time.time()
        self.model = AutoModel(model=target, disable_update=True, device=device)
        log(f"模型来源：{target}（device={device}）")
        log(f"识别模型就绪（{time.time() - t0:.1f}s；模式={self.mode}；阈值={self.threshold}）")

    def asr(self, audio):
        import tempfile
        # 留一份最后一段录音，方便查"为什么只认出尾巴"
        try:
            keep = pathlib.Path(os.environ.get("PLAY_EAR_SAMPLE", str(_LOG_DIR / "last_ptt.wav")))
            keep.parent.mkdir(parents=True, exist_ok=True)
            with wave.open(str(keep), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(SR)
                w.writeframes((np.clip(audio, -1, 1) * 32767).astype(np.int16).tobytes())
            seg = 10
            per = max(1, len(audio) // seg)
            levels = [float(np.sqrt(np.mean(np.square(audio[i:i+per])))) for i in range(0, len(audio)-per+1, per)]
            log("分段电平: " + " ".join(f"{x:.3f}" for x in levels[:12]))
        except Exception as e:
            log(f"存样本失败：{e}")

        tmp = pathlib.Path(tempfile.gettempdir()) / f"ear-{int(time.time() * 1000)}.wav"
        with wave.open(str(tmp), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(SR)
            w.writeframes((np.clip(audio, -1, 1) * 32767).astype(np.int16).tobytes())
        t = time.time()
        try:
            r = self.model.generate(input=str(tmp), language="zh", use_itn=True)
            text = TAG_RE.sub("", (r[0]["text"] if r else "")).strip()
        finally:
            try:
                tmp.unlink()
            except Exception:
                pass
        log(f"识别 {time.time() - t:.2f}s -> {text!r}")
        return text

    def send(self, text):
        if not text:
            return
        global _WEB_OPENER
        body = json.dumps({"text": text}, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(self.host + "/api/playmate/heard", data=body,
                                     headers={"Content-Type": "application/json; charset=utf-8"})
        for attempt in (1, 2):
            try:
                op = web_opener(self.host)
                if op is not None:
                    with op.open(req, timeout=10) as r:
                        log(f"发送 -> {r.read().decode('utf-8', 'ignore')[:120]}")
                else:
                    with urllib.request.urlopen(req, timeout=10) as r:
                        log(f"发送 -> {r.read().decode('utf-8', 'ignore')[:120]}")
                return
            except urllib.error.HTTPError as e:
                if e.code == 401 and attempt == 1:
                    # 换了 token（DSH 重启过）——丢掉旧 cookie 再换一次
                    _WEB_OPENER = None
                    continue
                log(f"发送失败：{e}")
                return
            except Exception as e:
                log(f"发送失败：{e}")
                return

    @staticmethod
    def meaningful(text):
        """太短的结果不算话。

        原来只滤「纯标点 / 空白」——一声杂音常被识别成「。」。但单字的误识别率
        同样高：环境音常被认成「嗯」「好」，然后整条投递出去，等于凭空多了一轮
        没人说过的对话。

        改成要求至少两个实字（汉字 / 字母 / 数字）。代价是真正只说一个字时也会
        被丢掉——「嗯」「好」这类一字回应听不到了；更想要那种极短回应的话，把
        下面的 2 改回 1 即可。
        """
        core = re.findall(r"[0-9A-Za-z一-鿿]", text or "")
        return len(core) >= 2

    def transcribe_and_send(self, buf):
        if len(buf) * BLOCK < 0.45:
            log(f"太短（{len(buf) * BLOCK:.2f}s），丢掉")
            return
        # 自己在说话的时候不收音（防回声：音箱里的声音被当成主人说的再注入一遍）
        if os.path.exists(SPEAKING_FLAG):
            log("自己在说话，这段忽略")
            return
        audio = np.concatenate(buf) if buf else np.zeros(0)

        # 采样存档（2026-12-12：拿主人自己的麦上声音重新注册声纹用）
        save_dir = os.environ.get("PLAY_SAVE_DIR", "")
        if save_dir:
            try:
                os.makedirs(save_dir, exist_ok=True)
                p = os.path.join(save_dir, time.strftime("u_%Y%m%d_%H%M%S.wav"))
                with wave.open(p, "wb") as w:
                    w.setnchannels(1)
                    w.setsampwidth(2)
                    w.setframerate(SR)
                    w.writeframes((np.clip(audio, -1, 1) * 32767.0).astype(np.int16).tobytes())
                log(f"存档 {p}")
            except Exception as e:
                log(f"存档失败：{e}")
        # 先认人：只放号里有数据的人进来，并在文字前面标明是谁说的
        try:
            ok, score, who = SPEAKER.allow(audio, SR) if SPEAKER is not None else (True, -1.0, "")
        except Exception as e:
            ok, score, who = True, -1.0, f"gate-exc:{e}"
        if not ok:
            log(f"没认出来（最像 {who}，相似度 {score:.3f}），丢掉")
            return
        # 长句切段识别（PR#6），切点落在能量最低处
        chunks = split_audio(audio)
        if len(chunks) > 1:
            log(f"分段识别：{len(audio) / SR:.1f}s → {len(chunks)} 段")
        parts = []
        for ch in chunks:
            t = self.asr(ch)
            if t:
                parts.append(t)
        text = "".join(parts).strip()

        if not self.meaningful(text):
            log(f"没有实际内容（{text!r}），不发送")
            return
        if who:
            log(f"认出来了：{who}（{score:.3f}）")
            text = f"【{who}说的】{text}"
        self.send(text)

    # ---- 常驻听 ----
    def run_always(self):
        log("=== 开始常听（说完自动发送） ===")
        # 2026-12-16 抄 dsh-realtime-voice 的两段式 VAD：
        #   - 静音 0.2s 先「提前识别」一次（early）：结果像问句就把收尾的等待压短
        #   - 普通句子等满 silenceMs 才收尾
        buf, speaking, quiet, voiced = [], False, 0, 0
        early_done, early_question = False, False
        early_blocks = max(1, int(round(0.2 / BLOCK)))
        question_blocks = max(early_blocks + 1, int(round(0.3 / BLOCK)))
        question_re = re.compile(r"([？?]|吗|呢|么)\s*$")
        peak, last_report = 0.0, time.time()
        with sd.InputStream(samplerate=SR, channels=1, dtype="float32", blocksize=int(SR * BLOCK)) as stream:
            # 先量 1.5 秒环境底噪，自动定阈值。
            # 固定阈值在不同麦克风上差别太大 —— 这台机器上 0.012 高到听不见人说话。
            floor = []
            for _ in range(15):
                blk, _ = stream.read(int(SR * BLOCK))
                floor.append(rms(blk[:, 0]))
            # 用 20 分位而不是中位数：中位数容易被"校准那两秒正好在说话/有风扇"带高，
            # 阈值一高，人说话都过不去（实测踩过：底噪量成 0.0185 → 阈值 0.048，
            # 而说话峰值只有 0.0436，永远触发不了）。
            noise = float(np.percentile(floor, 20)) if floor else 0.0
            threshold = max(max(0.012, self.base_threshold), min(0.05, noise * 1.8))
            self.threshold = threshold
            log(f"底噪 {noise:.4f} → 自动阈值 {threshold:.4f}")

            while True:
                beat()
                if desired_mode("always") != "always":
                    log("模式切走了（always → 别的），本条循环退出")
                    return
                block, _ = stream.read(int(SR * BLOCK))
                mono = block[:, 0].copy()
                level = rms(mono)
                peak = max(peak, level)
                if time.time() - last_report > 10:
                    log(f"电平峰值 {peak:.4f}（阈值 {threshold:.4f}）")
                    peak, last_report = 0.0, time.time()

                loud = level >= threshold
                if not speaking:
                    # 连续两拍够响才算"开口"：单拍也可能是咔哒声
                    if loud:
                        voiced += 1
                        if voiced >= 2:
                            speaking, buf, quiet = True, [mono], 0
                            early_done, early_question = False, False
                            log(f"听到说话（{level:.3f}）")
                    else:
                        voiced = 0
                    continue
                # 已经在说话：攒帧，静音够了就收尾
                buf.append(mono)
                quiet = 0 if loud else quiet + 1
                if loud:
                    # 又开口了：上一回的提前识别作废
                    early_done, early_question = False, False
                elif not early_done and quiet >= early_blocks:
                    # 提前识别一次：只为判断"是不是问句"
                    early_done = True
                    try:
                        snap = np.concatenate(buf)
                        probe = self.asr(snap)
                        early_question = bool(question_re.search(probe or ""))
                        log(f"提前识别（静音 {quiet * BLOCK:.1f}s）-> {probe!r}  问句={early_question}")
                    except Exception as e:
                        early_question = False
                        log(f"提前识别失败：{e}")
                limit = question_blocks if early_question else self.silence_blocks
                if quiet >= limit or len(buf) >= self.max_blocks:
                    log(f"一句结束（{len(buf) * BLOCK:.1f}s）")
                    self.transcribe_and_send(buf)
                    speaking, buf, quiet, voiced = False, [], 0, 0
                    early_done, early_question = False, False

    # ---- 按住说 ----
    def run_ptt(self):
        """热键模式：**只在录音时打开麦克风**，说完立刻关掉。

        为什么要这样：常听模式可以一直占着麦克风，但热键模式绝大多数时间是闲着的，
        一直占着会让系统的"麦克风正在使用"图标一直亮、也让用户不放心。
        打开/关闭 InputStream 的代价约 100–300 毫秒，可以接受。
        """
        log(f"=== 热键模式：按一下开始，说完安静约 1 秒自动发送（空闲时不占麦克风） ===")
        # 启动时先读一次当前内容：上次残留的 start 令牌不该让程序一进来就录。
        # 但"刚按下不久的"（30 秒内）要接上 —— 引擎加载那几秒里按的那一下
        # 本来会被当成残留丢掉，表现就是"热键没反应"（2026-11-04 的现象）。
        try:
            cur = (
                self.ctl.read_text(encoding="utf-8").strip().lstrip("\ufeff").strip()
                if (self.ctl and self.ctl.exists())
                else ""
            )
            last = ""
            if cur.startswith("start:"):
                try:
                    ts = int(cur.split(":", 1)[1]) / 1000.0
                    last = "" if (time.time() - ts) < 30 else cur
                except Exception:
                    last = cur
            else:
                last = cur
        except Exception:
            last = ""
        while True:
            if desired_mode("ptt") != "ptt":
                log("模式切走了（ptt → 别的），本条循环退出")
                return
            cmd = ""
            try:
                if self.ctl and self.ctl.exists():
                    cmd = self.ctl.read_text(encoding="utf-8").strip().lstrip("﻿").strip()
            except Exception:
                cmd = ""
            beat()
            if cmd == last or not cmd.startswith("start"):
                time.sleep(0.5)
                continue
            last = cmd
            log("按下：打开麦克风开始录")
            buf, speech_seen, quiet = [], False, 0
            threshold = 0.02
            done = False
            try:
                with sd.InputStream(samplerate=SR, channels=1, dtype="float32", blocksize=int(SR * BLOCK)) as stream:
                    # 量 1 秒底噪再定门槛（原来只量 0.5 秒，正好有人在动/说话就量高了，
                    # 门槛冲到 0.034，人说话峰值 0.03 都过不去 —— 2026-11-04 的坑）
                    floor = []
                    for _ in range(10):
                        blk, _ = stream.read(int(SR * BLOCK))
                        floor.append(rms(blk[:, 0]))
                    noise = float(np.percentile(floor, 20)) if floor else 0.0
                    # 上限压到 0.025：这台机器说话峰值常在 0.03 左右，门槛再高就永远不触发
                    threshold = max(max(0.010, self.base_threshold), min(0.025, noise * 1.5))
                    log(f"底噪 {noise:.4f} → 讲话门槛 {threshold:.4f}")
                    while not done:
                        blk, _ = stream.read(int(SR * BLOCK))
                        mono = blk[:, 0].copy()
                        buf.append(mono)
                        level = rms(mono)
                        if level >= threshold * 1.4:
                            speech_seen = True
                            quiet = 0
                        elif speech_seen:
                            quiet += 1
                            if quiet >= int(1.0 / BLOCK):
                                done = True
                        # 手写 stop 也立刻收尾
                        try:
                            if self.ctl.exists() and self.ctl.read_text(encoding="utf-8").strip().lstrip("﻿").strip() == "stop":
                                done = True
                        except Exception:
                            pass
                        if len(buf) >= self.max_blocks:
                            done = True
                    # 收尾缓冲：别切掉最后一个字（必须在 with 里面，麦克风还没关）
                    for _ in range(3):
                        try:
                            tail, _ = stream.read(int(SR * BLOCK))
                            buf.append(tail[:, 0].copy())
                        except Exception:
                            break
            except Exception as e:
                log(f"录音出错：{e}")
                continue
            # 不管这一条有没有成功，都把 ctl 写回 stop：
            # 浮窗那边是以控制文件为准的，不写回它就一直以为还在录，
            # 下一次按下会写 stop 而不是新令牌 —— 热键就"没反应"了（2026-11-04 的坑）。
            def _release_ctl():
                try:
                    if self.ctl:
                        self.ctl.write_text("stop", encoding="utf-8")
                except Exception:
                    pass

            if not speech_seen:
                log("只录到底噪，没有讲话，丢掉")
                _release_ctl()
                continue
            log(f"结束：{len(buf) * BLOCK:.1f}s，开始识别")
            self.transcribe_and_send(buf)
            _release_ctl()


def _host_addr(host):
    """把 --host 拆成 (hostname, port)，容忍不带 scheme 的写法。"""
    from urllib.parse import urlparse

    s = (host or "").strip()
    if "://" not in s:
        s = "http://" + s
    u = urlparse(s)
    return (u.hostname or "127.0.0.1"), (u.port or (443 if u.scheme == "https" else 80))


def host_watchdog(host, every=5.0, misses=3):
    """宿主没了，本进程就跟着走。

    Windows 不会级联杀子进程：DSH 一关，这里 spawn 出来的引擎就成了孤儿 ——
    麦克风被占着，本机还多出一个找不到来路的 python 进程。更麻烦的是它锁着
    claim_port 那个端口，下次 DSH 起来时新引擎抢不到就直接退出，表现成"一直
    听没反应"，而日志里什么异常都没有。

    multiprocessing 的父子链在 spawn 之后也断了，按 pid 追并不可靠，所以改成
    问端口：宿主还听不听得到，比 pid 实在。连续 misses 次连不上就认定它走了。
    """
    import socket
    import subprocess as _sp

    h, p = _host_addr(host)
    bad = 0
    while True:
        time.sleep(every)
        try:
            with socket.create_connection((h, p), timeout=2.0):
                bad = 0
                continue
        except OSError:
            bad += 1
        log(f"宿主没响应（{bad}/{misses}）")
        if bad < misses:
            continue
        log("宿主已退出，引擎跟着退")
        _bye()
        # taskkill 只有 Windows 有：/T 连子进程树一起收。其他平台这一步会静默
        # 跳过，只靠下面的 os._exit 收掉自己。
        try:
            _sp.run(["taskkill", "/PID", str(os.getpid()), "/T", "/F"], capture_output=True)
        except Exception:
            pass
        os._exit(0)


def claim_port(port=7872):
    """单实例：抢一个本地端口。抢不到说明已经有引擎在跑，本进程直接退出。
    插件可能被两个 profile 各加载一次（注册两遍），多个引擎同时开同一个麦克风，
    谁都收不全 —— 表现就是"一直听没反应"。"""
    import socket

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", port))
        sock.listen(1)
        return sock
    except OSError:
        log(f"端口 {port} 已被占用 —— 已有引擎在跑，本进程退出")
        return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["always", "ptt"], default="always")
    ap.add_argument("--host", default="http://127.0.0.1:3080")
    ap.add_argument("--ctl", default="")
    ap.add_argument("--threshold", type=float, default=0.012)
    ap.add_argument("--silence-ms", type=int, default=700)
    # 录音缓冲的硬上限，只在"一直有声音"时才起作用（正常说完静音 700 ms 就收尾）。
    # 它必须大于 MAX_CHUNK_SEC，否则永远攒不满一段、分段识别一次都跑不到。
    ap.add_argument("--max-sec", type=float, default=60)
    ap.add_argument("--model", default=os.environ.get("PLAY_ASR_MODEL", "iic/SenseVoiceSmall"))
    a = ap.parse_args()
    beat()
    import threading

    threading.Thread(target=heartbeat_loop, daemon=True).start()
    threading.Thread(target=host_watchdog, args=(a.host,), daemon=True).start()
    holder = claim_port()
    if holder is None:
        return
    ear = Ear(a.mode, a.host, a.ctl, a.threshold, a.silence_ms, a.max_sec, a.model)
    log(f"启动 mode={a.mode} host={a.host} th={a.threshold}")
    ear.load()
    # 模型只加载一次；之后靠模式文件热切换（改文件 = 毫秒级，不用重启）
    mode = desired_mode(a.mode)
    while True:
        if mode == "ptt":
            ear.run_ptt()
        else:
            ear.run_always()
        new_mode = desired_mode(mode)
        if new_mode == mode:
            break
        log(f"切换模式：{mode} → {new_mode}（不重启、不重新加载模型）")
        mode = new_mode


def _bye():
    try:
        HB_PATH.unlink(missing_ok=True)
    except Exception:
        pass


if __name__ == "__main__":
    import atexit

    atexit.register(_bye)
    main()
