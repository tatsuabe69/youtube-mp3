"""文字起こし（Haas-ja v1.5）の本体側。

この PC に Haas の venv があれば、その python で haas_worker.py を1つだけ立ち上げ、
変換済みの MP3 を渡して区間ごとの文字を受け取る。venv が無い PC では available() が False になり、
画面に文字起こしの欄を出さない（配る YT2MP3 に GPU のライブラリは入れない）。

置き場の指定: 環境変数 YT2MP3_HAAS_PYTHON（無ければ持ち主の PC の D:\\llm\\haas-venv）。
使う GPU: 環境変数 YT2MP3_HAAS_GPU（PCI の並びの番号・既定 0）。
係の記録: %TEMP%\\yt-mp3-transcribe.log
"""
from __future__ import annotations

import collections
import ctypes
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

DEFAULT_HAAS_PYTHON = r"D:\llm\haas-venv\Scripts\python.exe"
MODEL_DIR = "models--third-intelligence--Haas-ja-v1.5"
LOG_PATH = Path(tempfile.gettempdir()) / "yt-mp3-transcribe.log"
ENGINE = "plain"  # 立ち上げが短く精度も少し上（理由と実測は haas_worker.load の説明）
IDLE_SECONDS = 900  # 15分使わなければ係が終わり、GPU のメモリ（約3.5GB）を返す
NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0  # CREATE_NO_WINDOW

# 立ち上げの段階（係が順に知らせてくる）と、画面に出す名前
STAGES = {
    "fast": ["load", "accelerate", "warmup"],
    "plain": ["load", "warmup"],
}
EXPECTED_START_SECONDS = {"fast": 90, "plain": 50}  # 5080 で測った立ち上げの目安（12/19）
STAGE_LABELS = {"load": "モデルの読み込み", "accelerate": "高速化", "warmup": "初回の下準備"}
MODE_LABELS = {"verbatim": "そのまま", "intended": "読みやすく"}


def haas_python() -> Path | None:
    raw = os.environ.get("YT2MP3_HAAS_PYTHON") or (DEFAULT_HAAS_PYTHON if sys.platform == "win32" else "")
    if not raw:
        return None
    py = Path(raw)
    if not py.is_file():
        return None
    root = py.parent.parent
    has_pkg = (root / "Lib" / "site-packages" / "haas_asr").is_dir() or any(
        root.glob("lib/python3*/site-packages/haas_asr")
    )
    return py if has_pkg else None


def worker_script() -> Path:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    return base / "haas_worker.py"


def model_cached() -> bool:
    home = os.environ.get("HF_HOME") or str(Path.home() / ".cache" / "huggingface")
    return any((Path(home) / "hub" / MODEL_DIR / "snapshots").glob("*/*.nemo"))


def safe_filename(raw: str) -> str:
    return re.sub(r'[\\/:*?"<>|]', "_", raw or "").strip()[:200] or "audio"


# ---- 本文と字幕 ----

_SENT_END = re.compile(r"(?<=[。！？!?])")
MAX_CUE_CHARS = 40


def sentences(text: str) -> list[str]:
    return [s for s in (p.strip() for p in _SENT_END.split(text)) if s]


def to_text(segments: list[dict]) -> str:
    """区間の文をつなげ、1文1行にする（区間の切れ目で文が割れないよう、先につなぐ）。"""
    return "\n".join(sentences("".join(seg["text"] for seg in segments)))


def _split_long(s: str) -> list[str]:
    if len(s) <= MAX_CUE_CHARS:
        return [s]
    cuts = [i + 1 for i, ch in enumerate(s) if ch in "、，," and 8 <= i + 1 <= len(s) - 8]
    cut = min(cuts, key=lambda c: abs(c - len(s) / 2)) if cuts else len(s) // 2
    return _split_long(s[:cut]) + _split_long(s[cut:])


def _stamp(t: float) -> str:
    ms = int(round(t * 1000))
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def to_srt(segments: list[dict]) -> str:
    """字幕。時刻は目安: 約30秒の区間の長さを、その中の文の文字数で割り振る。"""
    cues = []
    for seg in segments:
        pieces = [p for s in sentences(seg["text"]) for p in _split_long(s)]
        total = sum(len(p) for p in pieces)
        if not total:
            continue
        t, span = seg["start"], seg["end"] - seg["start"]
        for p in pieces:
            d = span * len(p) / total
            cues.append((t, t + d, p))
            t += d
    return "".join(
        f"{i}\n{_stamp(a)} --> {_stamp(b)}\n{text}\n\n" for i, (a, b, text) in enumerate(cues, 1)
    )


# ---- 係の管理 ----

class Transcriber:
    def __init__(self):
        self.lock = threading.Lock()
        self.proc: subprocess.Popen | None = None
        self.state = "stopped"  # stopped | starting | ready | stopping（係が終わると知らせた後）
        self.stage: str | None = None
        self.stage_since = 0.0
        self.started_at = 0.0
        self.ready_seconds: dict | None = None
        self.jobs: dict[str, dict] = {}
        self.pending: list[str] = []
        self.stderr_tail: collections.deque[str] = collections.deque(maxlen=40)

    def available(self) -> bool:
        return haas_python() is not None and worker_script().is_file()

    def status(self) -> dict:
        with self.lock:
            return {"available": self.available(), "state": self.state, "engine": ENGINE}

    # 頼む
    def submit(self, audio: Path, mode: str, title: str, ffmpeg: str | None) -> str:
        job_id = uuid.uuid4().hex[:12]
        job = {"id": job_id, "state": "queued", "mode": mode, "title": title,
               "audio": str(audio), "ffmpeg": ffmpeg, "created": time.time()}
        with self.lock:
            self.jobs[job_id] = job
            if self.proc is None or self.proc.poll() is not None or self.state == "stopping":
                self._spawn()
            if self.state == "ready":
                self._send(job)
            else:
                self.pending.append(job_id)
        return job_id

    def view(self, job_id: str) -> dict | None:
        with self.lock:
            job = self.jobs.get(job_id)
            if job is None:
                return None
            now = time.time()
            v = {"state": job["state"], "mode": job["mode"], "modeLabel": MODE_LABELS.get(job["mode"], job["mode"])}
            if job["state"] == "queued":
                stages = STAGES[ENGINE]
                v["stages"] = [{"key": k, "label": STAGE_LABELS[k]} for k in stages]
                v["stage"] = self.stage
                v["elapsed"] = round(now - self.started_at, 1) if self.started_at else 0
                v["expected"] = EXPECTED_START_SECONDS[ENGINE]
            elif job["state"] == "done":
                v["text"] = job["text"]
                v["chars"] = job["chars"]
                v["seconds"] = job["seconds"]
                v["audioSec"] = job["audio_sec"]
            elif job["state"] == "error":
                v["message"] = job["message"]
            return v

    def result(self, job_id: str) -> dict | None:
        with self.lock:
            job = self.jobs.get(job_id)
            return job if job and job["state"] == "done" else None

    def export(self, job_id: str, kind: str) -> tuple[str, str] | None:
        """保存用の (拡張子なしのファイル名, 中身)。kind は txt か srt。"""
        job = self.result(job_id)
        if job is None:
            return None
        stem = safe_filename(job["title"])
        if job["mode"] == "verbatim":
            stem += "（そのまま）"
        content = job["text"] + "\n" if kind == "txt" else to_srt(job["segments"])
        return stem, content

    # 中の手順（self.lock を持った状態で呼ぶ）
    def _spawn(self) -> None:
        py = haas_python()
        env = {k: v for k, v in os.environ.items() if not k.startswith(("_PYI", "_MEIPASS"))}
        env.update({
            "CUDA_DEVICE_ORDER": "PCI_BUS_ID",
            "CUDA_VISIBLE_DEVICES": os.environ.get("YT2MP3_HAAS_GPU", "0"),
            "HF_HUB_DISABLE_TELEMETRY": "1",
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
        })
        if model_cached():
            env["HF_HUB_OFFLINE"] = "1"
        cmd = [str(py), "-u", str(worker_script()), "--engine", ENGINE, "--idle", str(IDLE_SECONDS)]
        self._log(f"--- 起動 {time.strftime('%Y-%m-%d %H:%M:%S')} {cmd}")
        with _plain_dll_search():
            self.proc = subprocess.Popen(
                cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env=env, creationflags=NO_WINDOW, encoding="utf-8", errors="replace", bufsize=1,
            )
        self.state = "starting"
        self.stage = None
        self.started_at = self.stage_since = time.time()
        self.stderr_tail.clear()
        threading.Thread(target=self._read_stdout, args=(self.proc,), daemon=True).start()
        threading.Thread(target=self._read_stderr, args=(self.proc,), daemon=True).start()

    def _send(self, job: dict) -> None:
        req = {"id": job["id"], "audio": job["audio"], "mode": job["mode"], "ffmpeg": job["ffmpeg"]}
        try:
            self.proc.stdin.write(json.dumps(req, ensure_ascii=False) + "\n")
            self.proc.stdin.flush()
            job["state"] = "running"
        except (OSError, ValueError) as e:
            self._fail(job, f"文字起こし係に渡せませんでした: {e}")

    def _fail(self, job: dict, message: str) -> None:
        job["state"] = "error"
        job["message"] = message
        self._log(f"job {job['id']} error: {message}")

    def _read_stdout(self, proc: subprocess.Popen) -> None:
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                self._log(f"stdout(非JSON): {line[:300]}")
                continue
            with self.lock:
                self._on_event(ev)
        proc.wait()
        with self.lock:
            if self.proc is not proc:
                return
            tail = " / ".join(list(self.stderr_tail)[-3:])
            reason = f"文字起こし係が止まりました（終了コード {proc.returncode}）"
            for job in self.jobs.values():
                if job["state"] in ("queued", "running"):
                    self._fail(job, f"{reason}。{tail}"[:600] + f"　記録: {LOG_PATH}")
            self.pending.clear()
            self.proc = None
            self.state = "stopped"
            self.stage = None
            self._log(f"--- 終了 code={proc.returncode}")

    def _on_event(self, ev: dict) -> None:
        kind = ev.get("event")
        if kind == "stage":
            self.stage = ev.get("stage")
            self.stage_since = time.time()
        elif kind == "ready":
            self.state = "ready"
            self.stage = None
            self.ready_seconds = ev.get("seconds")
            self._log(f"ready {ev.get('seconds')}（起動から {time.time() - self.started_at:.1f}秒）")
            for job_id in self.pending:
                self._send(self.jobs[job_id])
            self.pending.clear()
        elif kind == "fatal":
            msg = f"文字起こしの準備に失敗しました: {ev.get('message')}　記録: {LOG_PATH}"
            for job_id in self.pending:
                self._fail(self.jobs[job_id], msg)
            self.pending.clear()
        elif kind == "done":
            job = self.jobs.get(ev.get("id"))
            if job is None:
                return
            job["segments"] = ev["segments"]
            job["text"] = to_text(ev["segments"])
            job["chars"] = len(job["text"].replace("\n", ""))
            job["seconds"] = ev.get("seconds")
            job["audio_sec"] = ev.get("audio_sec")
            job["state"] = "done"
            self._log(f"job {job['id']} done {job['chars']}字 {ev.get('seconds')} audio={ev.get('audio_sec')}s")
        elif kind == "error":
            job = self.jobs.get(ev.get("id"))
            if job is not None:
                self._fail(job, f"文字起こしに失敗しました: {ev.get('message')}")
        elif kind == "bye":
            self.state = "stopping"  # 次に頼まれたら新しく立ち上げる（終わりかけの係に渡さない）
            self._log(f"係が終わります: {ev.get('reason')}")

    def _read_stderr(self, proc: subprocess.Popen) -> None:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            for line in proc.stderr:
                f.write(line)
                f.flush()
                s = line.strip()
                if s and "Warning" not in s and not s.startswith("[NeMo W"):
                    self.stderr_tail.append(s[:300])

    def _log(self, msg: str) -> None:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(f"[yt-mp3] {msg}\n")


class _plain_dll_search:
    """PyInstaller で固めた本体は DLL の探し先を _internal に向けていて、子のプロセスに引き継がれる。
    Haas の python が本体の DLL を掴まないよう、起動の間だけ元に戻す。"""

    def __enter__(self):
        self.prev = None
        if sys.platform == "win32" and getattr(sys, "frozen", False):
            k32 = ctypes.windll.kernel32
            buf = ctypes.create_unicode_buffer(32768)
            n = k32.GetDllDirectoryW(len(buf), buf)
            self.prev = buf.value if n else ""
            k32.SetDllDirectoryW(None)
        return self

    def __exit__(self, *exc):
        if self.prev:
            ctypes.windll.kernel32.SetDllDirectoryW(self.prev)
        return False


TRANSCRIBER = Transcriber()
