#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
video_engine.py —— 本地视频理解后端（给 DSH dsh-video 插件调用）

子命令
------
probe   <video>                                    元信息（json 到 stdout）
asr     <video> --out J [--model DIR] [--device cuda|cpu] [--lang zh]
ocr     <video> --out J [--every SEC] [--band]
frames  <video> --times "60,180" --out DIR
watch   <video> --out DIR [--model DIR] [--device] [--every SEC] [--no-asr] [--no-ocr]
        -> DIR/report.md, DIR/data.json, DIR/keyframes/*.jpg

约定
----
- 大结果一律写文件；stdout 只打一行 `RESULT <json>`，进度走 stderr。
- 所有文本 UTF-8。
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import wave
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _setup_cuda_dlls():
    """让 ctranslate2 找到 pip 安装的 cublas/cudnn DLL（必须在 import 之前）。"""
    try:
        import sysconfig
        sp = Path(sysconfig.get_paths()["purelib"]) / "nvidia"
        for sub in ("cublas", "cudnn", "cuda_nvrtc"):
            d = sp / sub / "bin"
            if d.is_dir():
                if hasattr(os, "add_dll_directory"):
                    try:
                        os.add_dll_directory(str(d))
                    except OSError:
                        pass
                os.environ["PATH"] = str(d) + os.pathsep + os.environ.get("PATH", "")
    except Exception:
        pass


_setup_cuda_dlls()


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def emit(obj):
    print("RESULT " + json.dumps(obj, ensure_ascii=False), flush=True)


def find_bin(name, env_var):
    """定位 ffmpeg / ffprobe：环境变量 → 插件自带 → 常见安装位置 → PATH。"""
    p = os.environ.get(env_var)
    if p and Path(p).is_file():
        return p
    exe = name + (".exe" if os.name == "nt" else "")
    cands = [
        HERE.parent / "node_modules" / "ffmpeg-static" / exe,   # npm 依赖 ffmpeg-static
        HERE.parent / "bin" / exe,
    ]
    for base in (r"C:\ffmpeg\bin", r"C:\Program Files\ffmpeg\bin",
                 os.path.expandvars(r"%LOCALAPPDATA%\ffmpeg\bin"),
                 os.path.expanduser("~/ffmpeg/bin")):
        cands.append(Path(base) / exe)
    for c in cands:
        if c.is_file():
            return str(c)
    return name  # 交给 PATH


FFMPEG = None
FFPROBE = None


# ---------------------------------------------------------------- 网络视频
def is_url(s):
    return isinstance(s, str) and s.lower().startswith(("http://", "https://", "www."))


_YT_CMD = None


def yt_dlp_cmd():
    """yt-dlp 调用前缀。优先当前解释器的模块（版本与依赖可控），其次 PATH 上的可执行文件。"""
    global _YT_CMD
    if _YT_CMD:
        return _YT_CMD
    try:
        r = subprocess.run([sys.executable, "-m", "yt_dlp", "--version"],
                           capture_output=True, text=True, timeout=60)
        if r.returncode == 0:
            _YT_CMD = [sys.executable, "-m", "yt_dlp"]
            log("[url] 使用 yt-dlp %s（当前解释器）" % (r.stdout or "").strip())
            return _YT_CMD
    except Exception:
        pass
    exe = shutil.which("yt-dlp")
    if exe:
        _YT_CMD = [exe]
        return _YT_CMD
    raise SystemExit("找不到 yt-dlp，请先安装：pip install -U yt-dlp")


def url_cache_dir(url):
    import hashlib
    d = Path(cache_root()) / "urls" / hashlib.sha1(url.encode("utf-8")).hexdigest()[:16]
    d.mkdir(parents=True, exist_ok=True)
    return d


def cache_root():
    """缓存根目录：环境变量 DSHVID_CACHE 优先，否则放在插件目录下的 cache/（不占系统盘）。"""
    env = os.environ.get("DSHVID_CACHE")
    base = Path(env) if env else (HERE.parent / "cache")
    base.mkdir(parents=True, exist_ok=True)
    return str(base)


def yt_meta(url):
    r = subprocess.run(yt_dlp_cmd() + ["-J", "--no-warnings", "--no-playlist", url],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        raise SystemExit("yt-dlp 解析失败（该链接可能需要登录/会员，或站点不受支持）：\n"
                         + (r.stderr or r.stdout or "")[-800:])
    return json.loads(r.stdout)


def fetch_url(url, max_height=720, want_subs=True):
    """把网络视频下载到缓存目录。返回 (本地视频路径, 元信息)。已下载则直接复用。"""
    outdir = url_cache_dir(url)
    meta = yt_meta(url)
    title = meta.get("title") or meta.get("id") or "video"
    # 已有成品就复用（touch 一下 mtime，让它排在配额淘汰队列的后面）
    for f in outdir.iterdir():
        if f.suffix.lower() in (".mp4", ".mkv", ".webm") and f.stat().st_size > 1024:
            try:
                os.utime(f, None)
            except OSError:
                pass
            log("[url] 复用已下载：%s" % f.name)
            return str(f), meta

    log("[url] 下载：%s（%s，%s 秒）" % (title, meta.get("id"),
                                     round(meta.get("duration") or 0, 1)))
    cmd = yt_dlp_cmd() + [
        "--no-warnings", "--no-playlist", "--newline",
        "-f", "bv*[height<=%d]+ba/b[height<=%d]/b" % (max_height, max_height),
        "--merge-output-format", "mp4",
        "-o", str(outdir / "%(id)s.%(ext)s"),
    ]
    if FFMPEG:
        cmd += ["--ffmpeg-location", str(Path(FFMPEG).parent)]
    if want_subs:
        cmd += ["--write-subs", "--write-auto-subs",
                "--sub-langs", "zh-CN,zh-Hans,zh,ai-zh,en.*",
                "--sub-format", "srt/vtt/best", "--convert-subs", "srt"]
    cmd.append(url)
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        raise SystemExit("下载失败：\n" + ((r.stderr or "") + (r.stdout or ""))[-1200:])
    for f in sorted(outdir.iterdir(), key=lambda p: -p.stat().st_size):
        if f.suffix.lower() in (".mp4", ".mkv", ".webm") and f.stat().st_size > 1024:
            log("[url] 下载完成：%s（%.1f MB）" % (f.name, f.stat().st_size / 1048576))
            return str(f), meta
    raise SystemExit("下载完成但找不到视频文件：%s" % outdir)


def find_external_subs(video_path):
    """找与视频同目录、同名的外挂字幕（yt-dlp 抓下来的）。"""
    v = Path(video_path)
    out = []
    for ext in (".srt", ".vtt", ".ass"):
        for cand in v.parent.glob(v.stem + "*" + ext):
            out.append(cand)
    # vtt 不算：需要转 srt 才能解析；这里只看 srt
    return [p for p in out if p.suffix.lower() == ".srt"]


# ---------------------------------------------------------------- probe
def probe(video):
    out = subprocess.run(
        [FFPROBE, "-v", "error", "-print_format", "json",
         "-show_format", "-show_streams", video],
        capture_output=True, text=True, encoding="utf-8", errors="replace")
    if out.returncode != 0:
        raise SystemExit("ffprobe 失败: " + (out.stderr or "")[:500])
    info = json.loads(out.stdout)
    fmt = info.get("format", {})
    v = next((s for s in info["streams"] if s.get("codec_type") == "video"), None)
    a = next((s for s in info["streams"] if s.get("codec_type") == "audio"), None)
    subs = [s for s in info["streams"] if s.get("codec_type") == "subtitle"]
    dur = float(fmt.get("duration") or 0)
    return {
        "path": str(Path(video).resolve()),
        "duration": round(dur, 1),
        "duration_hms": hms(dur),
        "size_mb": round(int(fmt.get("size") or 0) / 1048576, 1),
        "bitrate_kbps": round(int(fmt.get("bit_rate") or 0) / 1000),
        "video": None if not v else {
            "codec": v.get("codec_name"),
            "width": v.get("width"),
            "height": v.get("height"),
            "fps": v.get("r_frame_rate"),
        },
        "audio": None if not a else {
            "codec": a.get("codec_name"),
            "channels": a.get("channels"),
            "sample_rate": a.get("sample_rate"),
        },
        "subtitle_streams": [{"index": s.get("index"), "codec": s.get("codec_name"),
                              "language": (s.get("tags") or {}).get("language")} for s in subs],
        "has_audio": a is not None,
        "has_embedded_subtitle": bool(subs),
    }


def hms(sec):
    sec = int(round(sec))
    return "%02d:%02d:%02d" % (sec // 3600, (sec % 3600) // 60, sec % 60)


# ---------------------------------------------------------------- embedded subtitles
def parse_srt(path):
    """把 srt/ass（ffmpeg 已转 srt）解析成 [{start,end,text}]。"""
    import re as _re
    raw = Path(path).read_text(encoding="utf-8", errors="replace")
    segs = []

    def ts(s):
        h, m, rest = s.strip().split(":")
        sec, ms = rest.replace(".", ",").split(",")
        return int(h) * 3600 + int(m) * 60 + int(sec) + int(ms) / 1000.0

    for block in _re.split(r"\n\s*\n", raw.strip()):
        lines = block.splitlines()
        idx = next((i for i, l in enumerate(lines) if "-->" in l), None)
        if idx is None:
            continue
        m = _re.search(r"(\d{1,2}:\d{2}:\d{2}[,.]\d{1,3})\s*-->\s*(\d{1,2}:\d{2}:\d{2}[,.]\d{1,3})",
                       lines[idx])
        if not m:
            continue
        start, end = ts(m.group(1)), ts(m.group(2))
        text = " ".join(lines[idx + 1:]).strip()
        text = _re.sub(r"<[^>]+>", "", text)
        text = _re.sub(r"\{[^}]*\}", "", text)          # ASS 样式标签
        text = text.replace("\\N", " ").strip()
        if text:
            segs.append({"start": round(start, 2), "end": round(end, 2), "text": text})
    return segs


def extract_subtitles(video, outdir):
    """抽出字幕：先看外挂 srt（yt-dlp 抓的），再看内嵌字幕轨。返回 [{stream,language,segments}]。"""
    out = []
    for f in find_external_subs(video):
        segs = parse_srt(f)
        if segs:
            log("[sub] 外挂字幕 %s：%d 条" % (f.name, len(segs)))
            out.append({"stream": -1, "language": f.stem.split(".")[-1] if "." in f.stem else "external",
                        "segments": segs})
    p = probe(video)
    if not p["has_embedded_subtitle"]:
        return out
    for i, st in enumerate(p["subtitle_streams"]):
        srt = Path(outdir) / ("sub_%d.srt" % i)
        r = subprocess.run([FFMPEG, "-v", "error", "-i", video, "-map", "0:s:%d" % i,
                            "-c:s", "srt", str(srt), "-y"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace")
        if r.returncode != 0 or not srt.is_file():
            log("[sub] 字幕轨 %d 提取失败：%s" % (i, (r.stderr or "")[:200]))
            continue
        segs = parse_srt(srt)
        log("[sub] 字幕轨 %d（%s）：%d 条" % (i, st.get("language") or "?", len(segs)))
        out.append({"stream": i, "language": st.get("language"), "segments": segs})
    return out


# ---------------------------------------------------------------- audio -> asr
def extract_audio(video, out_wav, start=None, dur=None):
    cmd = [FFMPEG, "-v", "error"]
    if start is not None:
        cmd += ["-ss", str(start)]
    cmd += ["-i", video]
    if dur is not None:
        cmd += ["-t", str(dur)]
    cmd += ["-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", out_wav, "-y"]
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        raise SystemExit("抽取音频失败: " + (r.stderr or "")[:500])


def read_wav_float(path):
    import numpy as np
    with wave.open(path, "rb") as w:
        assert w.getframerate() == 16000 and w.getnchannels() == 1, "音频格式不符"
        raw = w.readframes(w.getnframes())
    return np.frombuffer(raw, dtype=np.int16).astype("float32") / 32768.0


def load_whisper(model, device):
    from faster_whisper import WhisperModel
    compute = "float16" if device == "cuda" else "int8"
    return WhisperModel(model, device=device, compute_type=compute)


def run_asr(video, model, device, lang, start=None, dur=None, prompt=None):
    """返回 [{start,end,text}]，时间相对视频起点。"""
    tmpdir = tempfile.mkdtemp(prefix="dshvid_", dir=cache_root())
    wav = os.path.join(tmpdir, "a.wav")
    log("[asr] 抽取音频…")
    extract_audio(video, wav, start=start, dur=dur)
    audio = read_wav_float(wav)
    total = len(audio) / 16000.0
    log("[asr] 音频 %.1f 秒，模型 %s @ %s" % (total, Path(model).name if os.path.isdir(str(model)) else model, device))
    m = load_whisper(model, device)
    log("[asr] 开始转写…")
    t0 = __import__("time").time()
    segs, info = m.transcribe(
        audio, language=None if lang in (None, "", "auto") else lang,
        beam_size=5, vad_filter=True,
        vad_parameters=dict(min_silence_duration_ms=500),
        condition_on_previous_text=False,
        initial_prompt=prompt or None,
    )
    out = []
    for s in segs:
        txt = s.text.strip()
        if not txt:
            continue
        out.append({"start": round(s.start + (start or 0), 2),
                    "end": round(s.end + (start or 0), 2), "text": txt})
        if len(out) % 20 == 0:
            log("[asr] 已转写 %d 段 / %.0fs" % (len(out), s.end))
    log("[asr] 完成 %d 段，耗时 %.1fs（%.1fx 实时）" % (
        len(out), __import__("time").time() - t0,
        total / max(0.1, __import__("time").time() - t0)))
    try:
        os.remove(wav)
        os.rmdir(tmpdir)
    except OSError:
        pass
    return out


# ---------------------------------------------------------------- frames + ocr
def extract_frames(video, outdir, every, start=None, dur=None, limit=None):
    os.makedirs(outdir, exist_ok=True)
    cmd = [FFMPEG, "-v", "error"]
    if start is not None:
        cmd += ["-ss", str(start)]
    cmd += ["-i", video]
    if dur is not None:
        cmd += ["-t", str(dur)]
    cmd += ["-vf", "fps=1/%s" % every, "-q:v", "3"]
    if limit:
        cmd += ["-frames:v", str(limit)]
    cmd += [os.path.join(outdir, "f%05d.jpg"), "-y"]
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        raise SystemExit("抽帧失败: " + (r.stderr or "")[:500])
    files = sorted(Path(outdir).glob("f*.jpg"))
    return files


def make_ocr(device):
    os.environ.setdefault("RAPIDOCR_LOG_LEVEL", "ERROR")
    from rapidocr import RapidOCR
    # OCR 与 ASR 的设备偏好互相独立：auto 时优先 DirectML（GPU），失败退回 CPU
    use_dml = device != "cpu" and _dml_available()
    params = {"EngineConfig.onnxruntime.use_dml": bool(use_dml),
              "EngineConfig.onnxruntime.intra_op_num_threads": 6}
    log("[ocr] 引擎 rapidocr，DirectML=%s" % bool(use_dml))
    return RapidOCR(params=params)


def _dml_available():
    try:
        import onnxruntime as ort
        return "DmlExecutionProvider" in ort.get_available_providers()
    except Exception:
        return False


def _is_noise(txt):
    """状态栏数值、坐标、单字符 → 不是内容。"""
    import re as _re
    s = txt.strip()
    if len(s) <= 1:
        return True
    # 纯数字 / 坐标 / 比例 / 时间
    if _re.fullmatch(r"[\d\s.,:;\-+/×xX%()\[\]日甲田Qq中ッ]+", s):
        return True
    # 形如 "-618.266, 820.476" / "0.375758"
    if _re.fullmatch(r"-?\d+(\.\d+)?[\s,]*(-?\d+(\.\d+)?)?", s):
        return True
    return False


def ocr_frames(engine, files, every, start=0, band=None, min_change=0.004):
    """逐帧 OCR，帧差去重。返回 [{t, w, h, texts:[{text,score,y,h}]}]"""
    import cv2
    import numpy as np
    out = []
    prev_small = None
    for i, f in enumerate(files):
        img = cv2.imread(str(f))
        if img is None:
            continue
        h, w = img.shape[:2]
        small = cv2.cvtColor(cv2.resize(img, (48, 27)), cv2.COLOR_BGR2GRAY).astype("float32")
        changed = prev_small is None or float(np.abs(small - prev_small).mean()) > min_change * 255
        prev_small = small
        if not changed:
            continue
        target = img if band in (None, "all") else img[int(h * band):, :]
        y_off = 0 if band in (None, "all") else int(h * band)
        res = engine(target)
        boxes = getattr(res, "boxes", None)
        txts = getattr(res, "txts", None)
        scores = getattr(res, "scores", None)
        texts = []
        if boxes is not None and txts is not None:
            for bi, (box, txt) in enumerate(zip(boxes, txts)):
                score = float(scores[bi]) if scores is not None else 1.0
                if score < 0.5 or not str(txt).strip():
                    continue
                if _is_noise(str(txt)):
                    continue
                ys = [p[1] for p in box]
                texts.append({"text": str(txt).strip(), "score": round(score, 3),
                              "y": int(round(sum(ys) / len(ys))) + y_off,
                              "h": int(round(max(ys) - min(ys)))})
        out.append({"t": round(start + i * every, 1), "w": w, "h": h, "texts": texts})
        if len(out) % 10 == 0:
            log("[ocr] 已处理 %d 个变化帧 / 共 %d 帧" % (len(out), i + 1))
    log("[ocr] 完成：%d 个变化帧有内容" % len(out))
    return out


# ---------------------------------------------------------------- report
def build_report(p, asr, ocr, frames, outdir, opts, subs=None):
    lines = []
    lines.append("# 视频报告：%s" % Path(p["path"]).name)
    lines.append("")
    lines.append("| 项目 | 值 |")
    lines.append("|---|---|")
    if p.get("source_url"):
        lines.append("| 来源 | %s |" % p["source_url"])
    if p.get("title"):
        lines.append("| 标题 | %s |" % p["title"])
    if p.get("uploader"):
        lines.append("| 作者 | %s |" % p["uploader"])
    lines.append("| 时长 | %s (%s 秒) |" % (p["duration_hms"], p["duration"]))
    if p["video"]:
        lines.append("| 画面 | %s %sx%s @ %s |" % (p["video"]["codec"], p["video"]["width"],
                                                   p["video"]["height"], p["video"]["fps"]))
    lines.append("| 音轨 | %s |" % ("无" if not p["audio"] else
                                    "%s %sHz %sch" % (p["audio"]["codec"], p["audio"]["sample_rate"],
                                                      p["audio"]["channels"])))
    lines.append("| 内嵌字幕 | %s |" % ("有" if p["has_embedded_subtitle"] else "无（若画面有字幕则靠 OCR）"))
    lines.append("| 大小 | %s MB |" % p["size_mb"])
    lines.append("")
    lines.append("> 本报告由本地引擎生成：语音=Whisper，画面文字=OCR，关键帧=ffmpeg。")
    lines.append("")

    if subs:
        total = sum(len(s["segments"]) for s in subs)
        lines.append("## 内嵌字幕（%d 条，来自视频自带字幕轨）" % total)
        lines.append("")
        for s in subs:
            if s["stream"] < 0:
                lines.append("### 外挂字幕 · %s" % (s.get("language") or "external"))
            else:
                lines.append("### 字幕轨 %d · 语言 %s" % (s["stream"] + 1, s.get("language") or "?"))
            lines.append("")
            for seg in s["segments"]:
                lines.append("**[%s]** %s" % (hms(seg["start"]), seg["text"]))
            lines.append("")

    if asr:
        lines.append("## 语音转写（按时间轴，%d 段）" % len(asr))
        lines.append("")
        for s in asr:
            lines.append("**[%s]** %s" % (hms(s["start"]), s["text"]))
        lines.append("")

    if ocr:
        lines.append("## 画面文字（OCR，%d 个变化帧）" % len(ocr))
        lines.append("")
        # 固定界面元素（几乎每帧都出现）单独列出，避免时间轴里重复
        from collections import Counter
        cnt = Counter()
        for fr in ocr:
            for t in fr["texts"]:
                cnt[t["text"]] += 1
        thresh = max(2, int(len(ocr) * 0.40))
        static = {k for k, v in cnt.items() if v >= thresh}
        if static:
            shown = sorted(static)[:14]
            lines.append("**固定界面元素**（反复出现，已从下方时间轴剔除）：%s%s" %
                         (" / ".join(shown), " …等 %d 项" % len(static) if len(static) > 14 else ""))
            lines.append("")
        lines.append("### 时间轴")
        lines.append("")
        # 相邻帧相同文字合并
        merged = []
        for fr in ocr:
            kept = [t for t in fr["texts"] if t["text"] not in static]
            key = " / ".join(t["text"] for t in kept)
            if merged and merged[-1]["key"] == key:
                merged[-1]["end"] = fr["t"]
            else:
                merged.append({"start": fr["t"], "end": fr["t"], "key": key,
                               "texts": kept, "h": fr["h"]})
        for m in merged:
            if not m["texts"]:
                continue
            lower = [t["text"] for t in m["texts"] if t["y"] > m["h"] * 0.80]
            body = [t["text"] for t in m["texts"] if t["y"] <= m["h"] * 0.80]
            span = hms(m["start"]) if m["end"] == m["start"] else \
                "%s~%s" % (hms(m["start"]), hms(m["end"]))
            parts = []
            if body:
                parts.append("画面：" + " / ".join(body))
            if lower:
                parts.append("底部：" + " ".join(lower))
            lines.append("- **[%s]** %s" % (span, "　".join(parts)))
        lines.append("")

    if frames:
        lines.append("## 关键帧（时间 → 文件）")
        lines.append("")
        for t, fp in frames:
            lines.append("- %s  `%s`" % (hms(t), fp))
        lines.append("")

    md = "\n".join(lines)
    path = Path(outdir) / "report.md"
    path.write_text(md, encoding="utf-8")
    return str(path)


# ---------------------------------------------------------------- commands
def cmd_probe(a):
    if is_url(a.video):
        m = yt_meta(a.video)
        dur = float(m.get("duration") or 0)
        emit({
            "path": a.video, "source_url": a.video,
            "title": m.get("title"), "uploader": m.get("uploader"),
            "duration": round(dur, 1), "duration_hms": hms(dur),
            "size_mb": round((m.get("filesize_approx") or m.get("filesize") or 0) / 1048576, 1),
            "bitrate_kbps": 0,
            "video": {"codec": m.get("vcodec"), "width": m.get("width"),
                      "height": m.get("height"), "fps": m.get("fps")},
            "audio": None if (m.get("acodec") in (None, "none")) else {"codec": m.get("acodec")},
            "subtitle_streams": [{"index": 0, "codec": "srt", "language": lang}
                                 for lang in (m.get("subtitles") or {})],
            "has_audio": m.get("acodec") not in (None, "none"),
            "has_embedded_subtitle": bool(m.get("subtitles")),
            "has_auto_caption": bool(m.get("automatic_captions")),
            "is_url": True,
        })
        return
    emit(probe(a.video))


def cmd_asr(a):
    segs = run_asr(a.video, a.model, a.device, a.lang, start=a.start, dur=a.dur)
    Path(a.out).write_text(json.dumps(segs, ensure_ascii=False, indent=1), encoding="utf-8")
    emit({"out": str(Path(a.out).resolve()), "segments": len(segs),
          "chars": sum(len(s["text"]) for s in segs)})


def cmd_ocr(a):
    tmp = tempfile.mkdtemp(prefix="dshvid_frames_", dir=cache_root())
    try:
        files = extract_frames(a.video, tmp, a.every, start=a.start, dur=a.dur)
        log("[ocr] 抽出 %d 帧（间隔 %.2fs）" % (len(files), a.every))
        eng = make_ocr(a.device)
        rows = ocr_frames(eng, files, a.every, start=a.start or 0, band=a.band)
        Path(a.out).write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
        emit({"out": str(Path(a.out).resolve()), "frames": len(rows)})
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def cleanup_source(a):
    """
    下载策略（用户 2026-12-08 定）：视频本体保留复用，但 urls/ 总量超过上限时
    按「最久未用」淘汰。默认上限 2048 MB，可用 --max-mb 或 DSHVID_CACHE_MAX_MB 覆盖，0 = 不限。
    本地文件永远不动。
    """
    if not getattr(a, "source_url", None):
        return
    if getattr(a, "no_quota", False):
        return
    enforce_video_quota(getattr(a, "max_mb", None))


DEFAULT_QUOTA_MB = 2048


def _quota_mb(explicit=None):
    v = explicit if explicit is not None else os.environ.get("DSHVID_CACHE_MAX_MB")
    try:
        return int(v)
    except (TypeError, ValueError):
        return DEFAULT_QUOTA_MB


def enforce_video_quota(limit_mb=None, verbose=True):
    """下载的视频本体超过上限时，按文件 mtime 从旧到新删到限额以内。返回被删文件列表。"""
    limit = _quota_mb(limit_mb)
    if limit <= 0:
        return []
    urls = Path(cache_root()) / "urls"
    if not urls.is_dir():
        return []
    files = []
    for d in urls.iterdir():
        if not d.is_dir():
            continue
        for f in d.iterdir():
            if f.is_file() and f.suffix.lower() in (
                    ".mp4", ".mkv", ".webm", ".m4a", ".mp3", ".flv", ".ts",
                    ".srt", ".vtt", ".ass"):
                try:
                    st = f.stat()
                    files.append((st.st_mtime, st.st_size, f))
                except OSError:
                    pass
    total = sum(sz for _, sz, _ in files)
    cap = limit * 1048576
    if total <= cap:
        if verbose:
            log("[quota] 视频缓存 %.1f MB / 上限 %d MB" % (total / 1048576, limit))
        return []
    deleted = []
    for _mt, sz, f in sorted(files, key=lambda x: x[0]):
        if total <= cap:
            break
        try:
            f.unlink()
            total -= sz
            deleted.append(f)
            log("[quota] 淘汰最久未用：%s（%.1f MB）" % (f.name, sz / 1048576))
        except OSError as e:
            log("[quota] 删除失败 %s：%s" % (f.name, e))
    # 清掉空目录
    for d in urls.iterdir():
        if d.is_dir():
            try:
                if not any(d.iterdir()):
                    d.rmdir()
            except OSError:
                pass
    log("[quota] 清理后 %.1f MB / 上限 %d MB" % (total / 1048576, limit))
    return deleted


def cmd_clean(a):
    deleted = enforce_video_quota(getattr(a, "max_mb", None))
    emit({"deleted": [str(f) for f in deleted], "count": len(deleted),
          "limit_mb": _quota_mb(getattr(a, "max_mb", None))})


def cmd_frames(a):
    times = [float(x) for x in str(a.times).split(",") if x.strip()]
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    made = []
    for t in times:
        fp = out / ("t%06.1f.jpg" % t)
        r = subprocess.run([FFMPEG, "-v", "error", "-ss", str(t), "-i", a.video,
                            "-frames:v", "1", "-q:v", "2", str(fp), "-y"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace")
        if r.returncode == 0 and fp.is_file():
            made.append({"t": t, "path": str(fp)})
    cleanup_source(a)
    emit({"frames": made})


def cmd_watch(a):
    # 工具层传来的 Namespace 可能缺少可选参数，这里补默认值
    for k, v in {"out": None, "no_sub": False, "no_asr": False, "no_ocr": False,
                 "every": 2.0, "start": None, "dur": None, "band": None,
                 "model": None, "device": "auto", "lang": "zh", "prompt": None}.items():
        if not hasattr(a, k):
            setattr(a, k, v)
    outdir = Path(a.out)
    outdir.mkdir(parents=True, exist_ok=True)
    kf = outdir / "keyframes"
    kf.mkdir(exist_ok=True)

    p = probe(a.video)
    if getattr(a, "source_url", None):
        p["source_url"] = a.source_url
        p["title"] = (a.url_meta or {}).get("title")
        p["uploader"] = (a.url_meta or {}).get("uploader")
    log("[probe] %s，%s，%sx%s" % (p["duration_hms"],
                                  (p["video"] or {}).get("codec"), (p["video"] or {}).get("width"),
                                  (p["video"] or {}).get("height")))

    subs = []
    if not a.no_sub:
        subs = extract_subtitles(a.video, outdir)

    asr = []
    if not a.no_asr and p["has_audio"]:
        asr = run_asr(a.video, a.model, a.device, a.lang, start=a.start, dur=a.dur,
                      prompt=a.prompt)

    ocr = []
    frame_list = []
    if not a.no_ocr:
        tmp = tempfile.mkdtemp(prefix="dshvid_frames_", dir=cache_root())
        try:
            files = extract_frames(a.video, tmp, a.every, start=a.start, dur=a.dur)
            log("[ocr] 抽出 %d 帧" % len(files))
            eng = make_ocr(a.device)
            ocr = ocr_frames(eng, files, a.every, start=a.start or 0, band=a.band)
            # 挑关键帧：每 60 秒一张 + OCR 文字最多的 6 张
            picks = {}
            for fr in ocr:
                slot = int(fr["t"] // 60) * 60
                picks.setdefault(slot, fr)
            rich = sorted(ocr, key=lambda f: -len(f["texts"]))[:6]
            chosen = {round(f["t"], 1): f for f in list(picks.values()) + rich}
            for t in sorted(chosen):
                src = Path(tmp) / ("f%05d.jpg" % (int(round((t - (a.start or 0)) / a.every)) + 1))
                if src.is_file():
                    dst = kf / ("t%06.1f.jpg" % t)
                    dst.write_bytes(src.read_bytes())
                    frame_list.append((t, str(dst)))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    report = build_report(p, asr, ocr, frame_list, outdir, vars(a), subs)
    data = {"probe": p, "subtitles": subs, "asr": asr, "ocr": ocr,
            "keyframes": [{"t": t, "path": fp} for t, fp in frame_list],
            "report": report}
    (outdir / "data.json").write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    cleanup_source(a)
    emit({"report": report, "data": str((outdir / "data.json").resolve()),
          "subtitles": sum(len(s["segments"]) for s in subs),
          "asr_segments": len(asr), "ocr_frames": len(ocr),
          "keyframes": len(frame_list), "duration": p["duration_hms"]})


def main():
    global FFMPEG, FFPROBE
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["probe", "asr", "ocr", "frames", "watch", "clean"])
    ap.add_argument("video", nargs="?")
    ap.add_argument("--out", default=None)
    ap.add_argument("--model", default=None)
    ap.add_argument("--device", default="auto")
    ap.add_argument("--lang", default="zh")
    ap.add_argument("--every", type=float, default=2.0)
    ap.add_argument("--start", type=float, default=None)
    ap.add_argument("--dur", type=float, default=None)
    ap.add_argument("--band", default=None)
    ap.add_argument("--prompt", default=None, help="给 Whisper 的术语提示，改善专有名词识别")
    ap.add_argument("--times", default="")
    ap.add_argument("--no-asr", action="store_true")
    ap.add_argument("--no-ocr", action="store_true")
    ap.add_argument("--no-sub", action="store_true", help="跳过内嵌字幕轨提取")
    ap.add_argument("--max-mb", type=int, default=None,
                    help="下载视频缓存上限（MB），默认 2048；0 表示不限")
    ap.add_argument("--no-quota", action="store_true", help="本次不触发配额清理")
    ap.add_argument("--ffmpeg", default=None)
    ap.add_argument("--ffprobe", default=None)
    a = ap.parse_args()

    FFMPEG = a.ffmpeg or find_bin("ffmpeg", "DSHVID_FFMPEG")
    FFPROBE = a.ffprobe or find_bin("ffprobe", "DSHVID_FFPROBE")

    a.source_url = None
    a.url_meta = None

    if a.cmd == "clean":
        cmd_clean(a)
        return
    if not a.video:
        raise SystemExit("缺少视频路径或链接")

    if is_url(a.video) and a.cmd != "probe":
        local, meta = fetch_url(a.video)
        a.source_url = a.video
        a.url_meta = meta
        a.video = local

    if not is_url(a.video) and not Path(a.video).is_file():
        raise SystemExit("找不到视频: " + str(a.video))

    if a.device == "auto":
        a.device = "cuda" if _cuda_ok() else ("dml" if _dml_available() else "cpu")
    if a.model is None:
        a.model = str(default_model())

    {"probe": cmd_probe, "asr": cmd_asr, "ocr": cmd_ocr,
     "frames": cmd_frames, "watch": cmd_watch}[a.cmd](a)


def default_model():
    """模型目录候选：环境变量 → 插件内 models → 同级 video-models → 用户目录。"""
    cands = []
    env = os.environ.get("DSHVID_MODELS")
    if env:
        cands.append(Path(env))
    cands += [
        HERE.parent / "models",
        HERE.parent.parent / "video-models",
        Path.home() / ".dsh" / "dsh-video" / "models",
    ]
    for base in cands:
        for name in ("faster-whisper-large-v3", "faster-whisper-turbo",
                     "faster-whisper-medium", "faster-whisper-small"):
            p = base / name
            if (p / "model.bin").is_file():
                return p
    return "small"


def _cuda_ok():
    try:
        import ctranslate2
        return ctranslate2.get_cuda_device_count() > 0
    except Exception:
        return False


if __name__ == "__main__":
    main()
