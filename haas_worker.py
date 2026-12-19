"""YT2MP3 の文字起こし係（Haas-ja v1.5）。アプリ本体とは別の Python で動かす。

Haas の環境（torch・NeMo・haas-asr）は大きく、配る YT2MP3 には入れない。
本体（transcriber.py）が、この PC にある Haas の venv の python でこのファイルを起動し、
標準入出力に1行1件の JSON でやり取りする。モデルは1回だけ読み込み、しばらく使わなければ自分で終わる。

  入力（1行）: {"id": "...", "audio": "C:/.../x.mp3", "mode": "intended", "ffmpeg": "C:/.../ffmpeg.exe"}
  出力（1行）: {"event": "stage", "stage": "load" | "accelerate" | "warmup"}（立ち上げの段階）
               {"event": "ready", "seconds": {...}}
               {"event": "done", "id": ..., "segments": [{"start": 0.0, "end": 30.1, "text": "..."}], ...}
               {"event": "error", "id": ..., "message": "..."}
               {"event": "fatal", "message": "..."}   立ち上げに失敗した（この後終わる）
               {"event": "bye", "reason": "idle" | "eof"}

ライブラリの表示は全部 stderr に流し、stdout にはこの JSON だけを書く。
"""
from __future__ import annotations

import argparse
import json
import os
import queue
import subprocess
import sys
import threading
import time
import traceback

# stdout を JSON 専用にする。ライブラリが print や C の層で fd 1 に書いても stderr に行くよう、
# 本物の stdout を複製して取っておき、fd 1 を stderr に向け直す。
_PROTO = os.fdopen(os.dup(1), "w", encoding="utf-8", buffering=1, newline="\n")
os.dup2(2, 1)
sys.stdout = sys.stderr

MODEL_ID = "third-intelligence/Haas-ja-v1.5"
SAMPLE_RATE = 16000
NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0  # CREATE_NO_WINDOW


def emit(event: str, **fields) -> None:
    _PROTO.write(json.dumps({"event": event, **fields}, ensure_ascii=False) + "\n")
    _PROTO.flush()


def log(msg: str) -> None:
    print(f"[haas_worker] {msg}", file=sys.stderr, flush=True)


def read_audio(path: str, ffmpeg: str | None):
    """mono float32 16 kHz。ffmpeg があればそれで（速い・形式を選ばない）、無ければ haas_asr の読み込みで。"""
    import numpy as np

    if ffmpeg and os.path.exists(ffmpeg):
        proc = subprocess.run(
            [ffmpeg, "-nostdin", "-v", "error", "-i", path,
             "-f", "f32le", "-ac", "1", "-ar", str(SAMPLE_RATE), "-"],
            capture_output=True, creationflags=NO_WINDOW,
        )
        if proc.returncode != 0:
            raise RuntimeError("ffmpeg で音声を読めませんでした: "
                               + proc.stderr.decode("utf-8", "replace").strip()[-300:])
        return np.frombuffer(proc.stdout, dtype=np.float32).copy()
    log(f"ffmpeg が見つからないので haas_asr.load_audio で読みます（ffmpeg={ffmpeg!r}）")
    import haas_asr
    return haas_asr.load_audio(path)


def load(engine: str):
    """モデルを読み込み、温めまで済ませる（engine=fast なら間に高速化）。返り値は (model, fast, 秒数)。

    2026-12-19 に 5080 で測った立ち上げ: plain は読み込み28秒＋初回の呼び出し約35秒。
    fast は高速化と初回のコンパイルで2回目の起動でも約1分30秒（初回は2分15秒）。
    29分の音声は plain 3.9秒・fast 0.3秒、誤り率は plain の方が少し低かった（4.1/7.5 と 4.3/7.6）。
    """
    seconds = {}
    emit("stage", stage="load")  # torch・NeMo の import だけで十数秒かかるので、その前に知らせる
    t = time.perf_counter()
    import numpy as np
    import torch
    import haas_asr

    # 手元にモデルがある時、本体は HF_HUB_OFFLINE=1 で起動する（毎回の問い合わせを省く）
    model = haas_asr.load_model(MODEL_ID, device="cuda")
    seconds["load"] = round(time.perf_counter() - t, 1)

    fast = None
    if engine == "fast":
        import haas_asr.fast
        emit("stage", stage="accelerate")
        t = time.perf_counter()
        fast = haas_asr.fast.accelerate(model)
        seconds["accelerate"] = round(time.perf_counter() - t, 1)

    # 最初の呼び出しは下準備（fast はエンコーダのコンパイル）で遅いので、本番の前に済ませる。
    # 30秒の区間3つ分の小さな雑音で回す
    emit("stage", stage="warmup")
    t = time.perf_counter()
    rng = np.random.default_rng(0)
    warm = (rng.standard_normal(SAMPLE_RATE * 90) * 0.01).astype(np.float32)
    transcribe(model, fast, warm, "intended")
    torch.cuda.synchronize()
    seconds["warmup"] = round(time.perf_counter() - t, 1)
    return model, fast, seconds


def transcribe(model, fast, audio, mode: str) -> list[dict]:
    import haas_asr

    bounds = haas_asr.split_at_quiet_points(audio)
    if not bounds:
        return []
    chunks = [audio[s:e] for s, e in bounds]
    if fast is not None:
        texts = fast(chunks, mode=mode)
    else:
        texts = haas_asr.transcribe(model, chunks, batch_size=64, mode=mode)
    return [
        {"start": round(s / SAMPLE_RATE, 3), "end": round(e / SAMPLE_RATE, 3), "text": text.strip()}
        for (s, e), text in zip(bounds, texts)
    ]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--engine", choices=["fast", "plain"], default="plain")
    ap.add_argument("--idle", type=float, default=900.0, help="この秒数だけ頼まれなければ終わる")
    args = ap.parse_args()

    try:
        model, fast, seconds = load(args.engine)
    except Exception as e:
        traceback.print_exc()
        emit("fatal", message=f"{type(e).__name__}: {e}")
        return 1
    emit("ready", engine=args.engine, seconds=seconds)
    log(f"ready {seconds}")

    lines: queue.Queue = queue.Queue()

    def reader():
        for line in sys.stdin:
            lines.put(line)
        lines.put(None)  # 本体が終わった

    threading.Thread(target=reader, daemon=True).start()

    while True:
        try:
            line = lines.get(timeout=args.idle)
        except queue.Empty:
            emit("bye", reason="idle")
            return 0
        if line is None:
            emit("bye", reason="eof")
            return 0
        line = line.strip()
        if not line:
            continue
        job = None
        try:
            req = json.loads(line)
            job = req.get("id")
            mode = req.get("mode") or "intended"
            t = time.perf_counter()
            audio = read_audio(req["audio"], req.get("ffmpeg"))
            t_read = time.perf_counter() - t
            t = time.perf_counter()
            segments = transcribe(model, fast, audio, mode)
            t_asr = time.perf_counter() - t
            emit("done", id=job, mode=mode, segments=segments,
                 audio_sec=round(audio.size / SAMPLE_RATE, 1),
                 seconds={"read": round(t_read, 2), "asr": round(t_asr, 2)})
        except Exception as e:
            traceback.print_exc()
            emit("error", id=job, message=f"{type(e).__name__}: {e}")


if __name__ == "__main__":
    sys.exit(main())
