import os
import re
import uuid
import tempfile
from pathlib import Path
import io
from flask import Flask, request, jsonify, send_file, render_template_string
import yt_dlp
from yt_dlp.version import __version__ as YTDLP_VERSION

from transcriber import TRANSCRIBER, MODE_LABELS

app = Flask(__name__)

TMP_DIR = Path(tempfile.gettempdir()) / "yt-mp3"
TMP_DIR.mkdir(exist_ok=True)

TITLES: dict[str, str] = {}  # token → title（ローカル用インメモリ）
MAX_ATTEMPTS = 5  # YouTube の 403 に当たったときの取り直し回数（初回を含む）


def get_ffmpeg_dir() -> str | None:
    import sys, platform
    log_path = Path(tempfile.gettempdir()) / "yt-mp3-ffmpeg-debug.txt"
    lines = []
    if getattr(sys, 'frozen', False):
        base = Path(sys._MEIPASS)
        lines.append(f"frozen=True, _MEIPASS={base}")
        try:
            entries = list(base.rglob('ffmpeg*'))
            lines.append(f"ffmpeg* files in _MEIPASS: {entries}")
        except Exception as e:
            lines.append(f"rglob error: {e}")
        ffmpeg = base / ('ffmpeg.exe' if platform.system() == 'Windows' else 'ffmpeg')
        lines.append(f"looking for: {ffmpeg}, exists={ffmpeg.exists()}")
        log_path.write_text('\n'.join(lines))
        if ffmpeg.exists():
            return str(base)
        # rglob フォールバック
        ffmpeg_name  = 'ffmpeg.exe'  if platform.system() == 'Windows' else 'ffmpeg'
        ffprobe_name = 'ffprobe.exe' if platform.system() == 'Windows' else 'ffprobe'
        for f in base.rglob(ffmpeg_name):
            if (f.parent / ffprobe_name).exists():
                lines.append(f"found via rglob: {f.parent}")
                log_path.write_text('\n'.join(lines))
                return str(f.parent)
        lines.append("not found in bundle")
        log_path.write_text('\n'.join(lines))
        return None
    try:
        import static_ffmpeg.run as sf
        ffmpeg, _ = sf.get_or_fetch_platform_executables_else_raise()
        return str(Path(ffmpeg).parent)
    except Exception:
        return None


def get_js_runtimes() -> dict:
    """YouTube の JS チャレンジを解く実行環境（yt-dlp の EJS 用）を返す。

    yt-dlp は JS 実行環境なしの YouTube 取得を非推奨にしていて、無いと使える形式が減る。
    同梱の deno → PATH 上の deno → PATH 上の node の順で使う。
    """
    import sys, platform, shutil
    exe = 'deno.exe' if platform.system() == 'Windows' else 'deno'
    candidates = []
    if getattr(sys, 'frozen', False):
        candidates += [Path(sys._MEIPASS) / exe, Path(sys.executable).parent / exe]
    candidates.append(Path(__file__).resolve().parent / exe)  # 開発時: リポジトリ直下

    runtimes: dict = {}
    bundled = next((c for c in candidates if c.exists()), None)
    if bundled:
        runtimes['deno'] = {'path': str(bundled)}
    elif shutil.which('deno'):
        runtimes['deno'] = {}
    if shutil.which('node'):
        runtimes['node'] = {}
    return runtimes


class _YdlLogger:
    """yt-dlp の警告を握りつぶさず、失敗時の説明に使うために集める。"""

    def __init__(self):
        self.warnings: list[str] = []

    def debug(self, msg):
        pass

    def info(self, msg):
        pass

    def warning(self, msg):
        self.warnings.append(msg)

    def error(self, msg):
        pass


def explain_error(e: Exception, runtimes: dict) -> str:
    """yt-dlp の英語のエラーを、次に何をすればいいか分かる日本語にする。"""
    msg = re.sub(r'^ERROR:\s*', '', str(e))
    if '403' in msg and not runtimes:
        return ('YouTube に取得を断られました（403）。暗号を解く部品（Deno）が見つかりません。'
                'アプリを入れ直すか、Deno か Node.js を入れてください。（' + msg + '）')
    if '403' in msg:
        return (f'YouTube に {MAX_ATTEMPTS} 回続けて取得を断られました（403）。'
                'アプリを最新版に更新するか、時間をおいて試してください。（' + msg + '）')
    if 'Sign in' in msg or 'confirm you' in msg:
        return 'YouTube にログインを求められました。年齢制限・限定公開の動画は取得できません。（' + msg + '）'
    if 'Video unavailable' in msg or 'Private video' in msg:
        return 'この動画は見られない状態です（削除・非公開など）。（' + msg + '）'
    return msg


HTML = """<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>YouTube → MP3</title>
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@300;400;500;600;700&display=swap" rel="stylesheet">
<style>
  :root {
    --gold: #c9a84c;
    --gold-light: #e8c97a;
    --gold-dark: #a07830;
    --gold-subtle: #f5ead6;
    --text: #1a1a1a;
    --text-sub: #6b6b6b;
    --border: #e8e0d0;
    --bg: #fafaf8;
    --white: #ffffff;
    --error-bg: #fff5f5;
    --error-border: #f5c6c6;
    --error-text: #c0392b;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    font-family: 'Inter', 'Segoe UI', system-ui, sans-serif;
    background: var(--bg);
    color: var(--text);
    min-height: 100vh;
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    padding: 24px;
  }
  .top-bar {
    width: 100%;
    max-width: 580px;
    display: flex;
    align-items: center;
    gap: 8px;
    margin-bottom: 28px;
  }
  .logo-mark {
    width: 36px;
    height: 36px;
    background: linear-gradient(135deg, var(--gold), var(--gold-light));
    border-radius: 10px;
    display: flex;
    align-items: center;
    justify-content: center;
    font-size: 1rem;
    box-shadow: 0 2px 8px rgba(201,168,76,0.35);
  }
  .logo-text {
    font-size: 1rem;
    font-weight: 700;
    letter-spacing: 0.04em;
    color: var(--text);
  }
  .logo-text span { color: var(--gold); }
  .card {
    background: var(--white);
    border: 1px solid var(--border);
    border-radius: 20px;
    padding: 40px 44px;
    width: 100%;
    max-width: 580px;
    box-shadow:
      0 1px 3px rgba(0,0,0,0.04),
      0 8px 32px rgba(0,0,0,0.06),
      0 0 0 1px rgba(201,168,76,0.08);
  }
  .card-header { margin-bottom: 32px; }
  h1 {
    font-size: 1.5rem;
    font-weight: 700;
    letter-spacing: -0.02em;
    color: var(--text);
    margin-bottom: 6px;
  }
  h1 .accent { color: var(--gold); }
  .subtitle {
    color: var(--text-sub);
    font-size: 0.88rem;
    font-weight: 400;
  }
  .divider {
    height: 1px;
    background: linear-gradient(90deg, var(--gold-subtle), transparent);
    margin-bottom: 28px;
  }
  .input-label {
    font-size: 0.78rem;
    font-weight: 600;
    letter-spacing: 0.07em;
    text-transform: uppercase;
    color: var(--gold-dark);
    margin-bottom: 8px;
  }
  .input-row {
    display: flex;
    gap: 8px;
    margin-bottom: 20px;
  }
  input[type="text"] {
    flex: 1;
    background: var(--bg);
    border: 1.5px solid var(--border);
    border-radius: 11px;
    padding: 13px 16px;
    color: var(--text);
    font-family: inherit;
    font-size: 0.9rem;
    outline: none;
    transition: border-color 0.2s, box-shadow 0.2s;
  }
  input[type="text"]::placeholder { color: #bbb; }
  input[type="text"]:focus {
    border-color: var(--gold);
    box-shadow: 0 0 0 3px rgba(201,168,76,0.15);
  }
  button.primary {
    background: linear-gradient(135deg, var(--gold), var(--gold-light));
    color: var(--white);
    border: none;
    border-radius: 11px;
    padding: 13px 24px;
    font-family: inherit;
    font-size: 0.9rem;
    font-weight: 700;
    letter-spacing: 0.02em;
    cursor: pointer;
    transition: opacity 0.2s, transform 0.1s, box-shadow 0.2s;
    white-space: nowrap;
    box-shadow: 0 3px 12px rgba(201,168,76,0.4);
  }
  button.primary:hover { opacity: 0.88; box-shadow: 0 5px 18px rgba(201,168,76,0.5); }
  button.primary:active { transform: scale(0.97); }
  button.primary:disabled {
    background: #e0e0e0;
    color: #aaa;
    box-shadow: none;
    cursor: not-allowed;
    transform: none;
    opacity: 1;
  }
  .options { margin-bottom: 24px; }
  .option-group label {
    font-size: 0.78rem;
    font-weight: 600;
    letter-spacing: 0.07em;
    text-transform: uppercase;
    color: var(--gold-dark);
    display: block;
    margin-bottom: 8px;
  }
  .quality-pills { display: flex; gap: 8px; flex-wrap: wrap; }
  .quality-pills input[type="radio"] { display: none; }
  .quality-pills label.pill {
    display: inline-block;
    padding: 6px 16px;
    border: 1.5px solid var(--border);
    border-radius: 99px;
    font-size: 0.83rem;
    font-weight: 500;
    color: var(--text-sub);
    cursor: pointer;
    transition: all 0.15s;
    letter-spacing: 0;
    text-transform: none;
    margin-bottom: 0;
  }
  .quality-pills input[type="radio"]:checked + label.pill {
    background: linear-gradient(135deg, var(--gold), var(--gold-light));
    border-color: transparent;
    color: white;
    font-weight: 700;
    box-shadow: 0 2px 8px rgba(201,168,76,0.35);
  }
  .quality-pills label.pill:hover { border-color: var(--gold); color: var(--gold-dark); }

  /* Progress */
  .progress-area { display: none; margin-bottom: 20px; }
  .progress-top {
    display: flex;
    justify-content: space-between;
    align-items: center;
    margin-bottom: 8px;
  }
  .progress-label { font-size: 0.83rem; font-weight: 500; color: var(--text-sub); }
  .progress-pct { font-size: 0.8rem; font-weight: 700; color: var(--gold); }
  .progress-bar-bg {
    background: var(--gold-subtle);
    border-radius: 99px;
    height: 5px;
    overflow: hidden;
  }
  .progress-bar {
    background: linear-gradient(90deg, var(--gold-dark), var(--gold-light));
    height: 100%;
    width: 0%;
    border-radius: 99px;
    transition: width 0.6s cubic-bezier(0.4,0,0.2,1);
  }
  /* slow fill animation while waiting */
  .progress-bar.loading {
    animation: slowfill 55s cubic-bezier(0.1,0,0.3,1) forwards;
  }
  @keyframes slowfill { from { width: 4% } to { width: 88% } }

  /* Result */
  .result {
    display: none;
    background: var(--gold-subtle);
    border: 1.5px solid var(--border);
    border-radius: 14px;
    padding: 20px 22px;
    margin-top: 8px;
  }
  .result-inner {
    display: flex;
    align-items: center;
    gap: 14px;
    margin-bottom: 16px;
  }
  .result-icon {
    width: 40px; height: 40px;
    background: linear-gradient(135deg, var(--gold), var(--gold-light));
    border-radius: 10px;
    display: flex; align-items: center; justify-content: center;
    font-size: 1.1rem; flex-shrink: 0;
    box-shadow: 0 2px 8px rgba(201,168,76,0.3);
  }
  .result-info { min-width: 0; }
  .result-title {
    font-size: 0.93rem; font-weight: 600; color: var(--text);
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }
  .result-meta { font-size: 0.8rem; color: var(--text-sub); margin-top: 2px; }
  .download-btn {
    width: 100%;
    background: var(--text);
    color: var(--white);
    font-family: inherit;
    font-size: 0.93rem; font-weight: 700;
    padding: 14px; border: none; border-radius: 11px;
    cursor: pointer; letter-spacing: 0.03em;
    transition: background 0.2s, transform 0.1s;
    box-shadow: 0 2px 8px rgba(0,0,0,0.15);
  }
  .download-btn:hover { background: #333; }
  .download-btn:active { transform: scale(0.98); }

  /* Error */
  .error {
    display: none;
    background: var(--error-bg);
    border: 1.5px solid var(--error-border);
    border-radius: 11px;
    padding: 13px 16px;
    color: var(--error-text);
    font-size: 0.87rem; font-weight: 500;
    margin-top: 8px;
  }

  /* Spinner */
  .spinner {
    display: inline-block;
    width: 13px; height: 13px;
    border: 2px solid rgba(255,255,255,0.4);
    border-top-color: white;
    border-radius: 50%;
    animation: spin 0.7s linear infinite;
    vertical-align: middle;
    margin-right: 6px;
  }
  @keyframes spin { to { transform: rotate(360deg); } }

  /* 文字起こし（Haas の環境がある PC だけに出る） */
  .ts { margin-top: 18px; padding-top: 18px; border-top: 1px solid var(--border); }
  .ts[hidden], .ts [hidden] { display: none !important; }
  .ts-row { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; }
  .ts-row .quality-pills { flex: 1; }
  .ts-start {
    display: inline-flex; align-items: center; gap: 8px;
    background: var(--white); color: var(--text);
    border: 1.5px solid var(--text); border-radius: 11px;
    padding: 10px 18px;
    font-family: inherit; font-size: 0.88rem; font-weight: 700;
    cursor: pointer; transition: background 0.15s;
  }
  .ts-start:hover { background: var(--bg); }
  .ts-start:disabled { border-color: #c8c8c8; color: #7a7a7a; cursor: not-allowed; background: var(--white); }
  .ts-start .spinner { border-color: rgba(26,26,26,0.2); border-top-color: var(--text); margin-right: 0; }
  .ts svg { width: 16px; height: 16px; flex-shrink: 0; fill: none; stroke: currentColor; stroke-width: 1; stroke-linecap: round; stroke-linejoin: round; }
  /* 金色の地（--gold-subtle）の上の小さい字は --text-sub だと 4.47:1 で足りないので、この欄だけ少し濃く（5.8:1） */
  .ts-hint, .ts-meta, .ts-wait, .ts-stages li { color: #595959; }
  .ts-hint { font-size: 0.8rem; margin-top: 8px; word-break: keep-all; overflow-wrap: anywhere; }
  .ts-stages { list-style: none; display: flex; gap: 20px; flex-wrap: wrap; margin-top: 16px; }
  .ts-stages li { display: flex; align-items: center; gap: 7px; font-size: 0.83rem; }
  .ts-stages .mark {
    width: 14px; height: 14px; border-radius: 50%; flex-shrink: 0;
    border: 1.5px solid var(--text-sub);
    display: flex; align-items: center; justify-content: center;
  }
  .ts-stages li.now { color: var(--text); font-weight: 700; }
  .ts-stages li.now .mark { border: none; background: var(--gold); animation: tsPulse 1.2s ease-in-out infinite; }
  .ts-stages li.done .mark { border: none; color: var(--gold-dark); }
  .ts-stages li.done .mark svg { width: 14px; height: 14px; stroke-width: 1.6; }
  @keyframes tsPulse { 50% { opacity: 0.35; } }
  @media (prefers-reduced-motion: reduce) { .ts-stages li.now .mark { animation: none; } }
  .ts-wait { font-size: 0.8rem; margin-top: 8px; }
  .ts .error { margin-top: 12px; }
  .ts-out { margin-top: 16px; }
  .ts-meta { font-size: 0.8rem; margin-bottom: 8px; }
  .ts-text {
    background: var(--white); border: 1.5px solid var(--border); border-radius: 11px;
    padding: 14px 16px; max-height: 260px; overflow-y: auto;
    font-size: 0.9rem; line-height: 1.85; color: var(--text);
    white-space: pre-wrap; line-break: strict; overflow-wrap: anywhere;
  }
  .ts-text:focus { outline: 2px solid var(--gold); outline-offset: 1px; }
  .ts-actions { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 10px; }
  .ts-act {
    flex: 1 1 auto; display: inline-flex; align-items: center; justify-content: center; gap: 7px;
    background: var(--white); color: var(--text);
    border: 1.5px solid var(--border); border-radius: 11px;
    padding: 11px 12px; white-space: nowrap;
    font-family: inherit; font-size: 0.83rem; font-weight: 600;
    cursor: pointer; transition: border-color 0.15s;
  }
  .ts-act:hover { border-color: var(--gold); }
  .ts-act svg { color: var(--text-sub); }

  /* Footer */
  .footer {
    margin-top: 24px;
    font-size: 0.76rem; color: #bbb;
    text-align: center; letter-spacing: 0.03em;
  }
</style>
</head>
<body>

<div class="top-bar">
  <div class="logo-mark">♪</div>
  <div class="logo-text">YT<span>2</span>MP3</div>
</div>

<div class="card">
  <div class="card-header">
    <h1>YouTube を <span class="accent">MP3</span> に変換</h1>
    <p class="subtitle">URLを貼り付けるだけ — 高音質で即ダウンロード</p>
  </div>
  <div class="divider"></div>

  <div class="input-label">YouTube URL</div>
  <div class="input-row">
    <input type="text" id="url" placeholder="https://www.youtube.com/watch?v=..." />
    <button class="primary" id="convertBtn" onclick="convert()">変換</button>
  </div>

  <div class="options">
    <div class="option-group">
      <label>音質</label>
      <div class="quality-pills">
        <input type="radio" name="quality" id="q320" value="320">
        <label class="pill" for="q320">320 kbps</label>
        <input type="radio" name="quality" id="q192" value="192" checked>
        <label class="pill" for="q192">192 kbps</label>
        <input type="radio" name="quality" id="q128" value="128">
        <label class="pill" for="q128">128 kbps</label>
        <input type="radio" name="quality" id="q96" value="96">
        <label class="pill" for="q96">96 kbps</label>
      </div>
    </div>
  </div>

  <div class="progress-area" id="progressArea">
    <div class="progress-top">
      <span class="progress-label" id="progressLabel">処理中...</span>
      <span class="progress-pct" id="progressPct"></span>
    </div>
    <div class="progress-bar-bg">
      <div class="progress-bar" id="progressBar"></div>
    </div>
  </div>

  <div class="error" id="errorBox"></div>

  <div class="result" id="resultBox">
    <div class="result-inner">
      <div class="result-icon">🎵</div>
      <div class="result-info">
        <div class="result-title" id="resultTitle"></div>
        <div class="result-meta" id="resultMeta"></div>
      </div>
    </div>
    <button class="download-btn" id="dlBtn">ダウンロード</button>

    <div class="ts" id="tsBox" hidden>
      <div class="input-label">文字起こし</div>
      <div class="ts-row">
        <div class="quality-pills" role="radiogroup" aria-label="文字起こしの書き方">
          <input type="radio" name="tsmode" id="tsVerbatim" value="verbatim">
          <label class="pill" for="tsVerbatim">そのまま</label>
          <input type="radio" name="tsmode" id="tsIntended" value="intended" checked>
          <label class="pill" for="tsIntended">読みやすく</label>
        </div>
        <button class="ts-start" id="tsBtn" type="button">
          <svg viewBox="0 0 16 16" aria-hidden="true"><rect x="5.5" y="1.5" width="5" height="8" rx="2.5"/><path d="M3 7.5a5 5 0 0 0 10 0M8 12.5v2M5.5 14.5h5"/></svg>
          <span class="ts-label">文字起こし</span>
        </button>
      </div>
      <p class="ts-hint" id="tsHint"></p>
      <ol class="ts-stages" id="tsStages" hidden></ol>
      <p class="ts-wait" id="tsWait" hidden></p>
      <div class="error" id="tsError"></div>
      <div class="ts-out" id="tsOut" hidden>
        <div class="ts-meta" id="tsMeta"></div>
        <div class="ts-text" id="tsText" tabindex="0"></div>
        <div class="ts-actions" id="tsActions">
          <button class="ts-act" id="tsCopy" type="button">
            <svg viewBox="0 0 16 16" aria-hidden="true"><rect x="5.5" y="5.5" width="8" height="9" rx="1.5"/><path d="M10.5 5.5V3A1.5 1.5 0 0 0 9 1.5H4A1.5 1.5 0 0 0 2.5 3v6.5A1.5 1.5 0 0 0 4 11h1.5"/></svg>
            <span>コピー</span>
          </button>
          <button class="ts-act" id="tsSaveTxt" type="button">
            <svg viewBox="0 0 16 16" aria-hidden="true"><path d="M9.5 1.5H4A1.5 1.5 0 0 0 2.5 3v10A1.5 1.5 0 0 0 4 14.5h8a1.5 1.5 0 0 0 1.5-1.5V5.5z"/><path d="M9.5 1.5v4h4M5.5 8.5h5M5.5 11h5"/></svg>
            <span>テキストで保存</span>
          </button>
          <button class="ts-act" id="tsSaveSrt" type="button">
            <svg viewBox="0 0 16 16" aria-hidden="true"><rect x="1.5" y="3.5" width="13" height="9" rx="1.5"/><path d="M4.5 7.5h4M10 7.5h1.5M4.5 10h2M8 10h3.5"/></svg>
            <span>字幕（SRT）で保存</span>
          </button>
        </div>
        <p class="ts-hint">字幕の時刻は目安です（約30秒の区切りを、文字数で割り振っています）</p>
      </div>
    </div>
  </div>
</div>

<div class="footer">個人利用のみ · 著作権に配慮してご利用ください</div>

<script>
async function convert() {
  const url = document.getElementById('url').value.trim();
  if (!url) return;

  const quality = document.querySelector('input[name="quality"]:checked').value;
  const btn = document.getElementById('convertBtn');
  const errorBox = document.getElementById('errorBox');
  const resultBox = document.getElementById('resultBox');
  const progressArea = document.getElementById('progressArea');
  const bar = document.getElementById('progressBar');
  const label = document.getElementById('progressLabel');

  btn.disabled = true;
  btn.innerHTML = '<span class="spinner"></span>変換中';
  errorBox.style.display = 'none';
  resultBox.style.display = 'none';
  tsReset(null);
  progressArea.style.display = 'block';
  label.textContent = 'ダウンロード・変換中...';

  // CSSアニメーションで擬似進捗
  bar.classList.remove('loading');
  void bar.offsetWidth; // reflow
  bar.style.width = '0%';
  bar.style.transition = 'none';
  void bar.offsetWidth;
  bar.classList.add('loading');

  try {
    const res = await fetch('/api/convert', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({url, quality})
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || '変換失敗');
    if (data.attempts > 1) console.warn(`YouTube の 403 で ${data.attempts - 1} 回取り直しました`);

    // 完了アニメーション
    bar.classList.remove('loading');
    bar.style.transition = 'width 0.4s cubic-bezier(0.4,0,0.2,1)';
    bar.style.width = '100%';
    label.textContent = '完了!';
    await new Promise(r => setTimeout(r, 400));

    progressArea.style.display = 'none';
    document.getElementById('resultTitle').textContent = data.title;
    document.getElementById('resultMeta').textContent = `${data.duration} • ${data.filesize}`;
    document.getElementById('dlBtn').onclick = async () => {
      // pywebview GUI モードでは JS API 経由でPython側がファイルを保存
      if (window.pywebview) {
        const result = await window.pywebview.api.save_file(data.token);
        if (result && result.error) {
          errorBox.textContent = '⚠ ' + result.error;
          errorBox.style.display = 'block';
        }
      } else {
        // ブラウザモード（開発時）は従来通り
        window.location.href = `/api/download/${data.token}`;
      }
    };
    tsReset(data.token);
    resultBox.style.display = 'block';
  } catch(e) {
    bar.classList.remove('loading');
    progressArea.style.display = 'none';
    errorBox.textContent = '⚠ ' + e.message;
    errorBox.style.display = 'block';
  } finally {
    btn.disabled = false;
    btn.textContent = '変換';
  }
}

// ---- 文字起こし（Haas の環境がある PC だけ） ----
const TS_HINTS = {
  verbatim: 'そのまま：「えー」「あの」も含めて、話したとおりに書きます',
  intended: '読みやすく：「えー」などの言いよどみを除き、句読点を整えます',
};
const TS_CHECK = '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M3 8.5l3 3 7-7"/></svg>';
const ts = {available: false, token: null, job: null, timer: null, text: ''};
const $ = id => document.getElementById(id);

function tsMode() { return document.querySelector('input[name="tsmode"]:checked').value; }
function tsShowHint() { $('tsHint').textContent = TS_HINTS[tsMode()]; }

function tsSetBusy(busy) {
  const btn = $('tsBtn');
  btn.disabled = busy;
  btn.querySelector('.ts-label').textContent = busy ? '文字起こし中' : '文字起こし';
  const icon = btn.querySelector('svg, .spinner');
  if (busy && icon.tagName.toLowerCase() === 'svg') {
    ts.icon = icon;
    const sp = document.createElement('span');
    sp.className = 'spinner';
    icon.replaceWith(sp);
  } else if (!busy && ts.icon && icon.classList.contains('spinner')) {
    icon.replaceWith(ts.icon);
  }
}

function tsReset(token) {
  clearInterval(ts.timer);
  ts.job = null;
  ts.token = token;
  $('tsStages').hidden = true;
  $('tsWait').hidden = true;
  $('tsOut').hidden = true;
  $('tsError').style.display = 'none';
  tsSetBusy(false);
  $('tsBox').hidden = !(ts.available && token);
}

function tsFail(message) {
  clearInterval(ts.timer);
  $('tsStages').hidden = true;
  $('tsWait').hidden = true;
  $('tsError').textContent = '⚠ ' + message;
  $('tsError').style.display = 'block';
  tsSetBusy(false);
}

async function tsStart() {
  if (!ts.token) return;
  tsSetBusy(true);
  $('tsError').style.display = 'none';
  $('tsOut').hidden = true;
  try {
    const res = await fetch('/api/transcribe', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({token: ts.token, mode: tsMode()}),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || '文字起こしを始められませんでした');
    ts.job = data.job;
    clearInterval(ts.timer);
    ts.timer = setInterval(tsPoll, 500);
    tsPoll();
  } catch (e) {
    tsFail(e.message);
  }
}

async function tsPoll() {
  const job = ts.job;
  if (!job) return;
  let v;
  try {
    const res = await fetch(`/api/transcribe/${job}`);
    v = await res.json();
    if (!res.ok) throw new Error(v.error || '文字起こしの状態を取れませんでした');
  } catch (e) {
    tsFail(e.message);
    return;
  }
  if (job !== ts.job) return;  // 途中で別の変換が始まった
  if (v.state === 'queued') {
    const at = v.stages.findIndex(s => s.key === v.stage);
    $('tsStages').innerHTML = v.stages.map((s, i) => {
      const cls = at < 0 ? '' : i < at ? 'done' : i === at ? 'now' : '';
      return `<li class="${cls}"><span class="mark">${cls === 'done' ? TS_CHECK : ''}</span>${s.label}</li>`;
    }).join('');
    $('tsStages').hidden = false;
    $('tsWait').textContent = `経過 ${Math.round(v.elapsed)}秒 · 立ち上げの目安は約${v.expected}秒`;
    $('tsWait').hidden = false;
  } else if (v.state === 'running') {
    $('tsStages').hidden = true;
    $('tsWait').textContent = '音声を読んで文字にしています';
    $('tsWait').hidden = false;
  } else if (v.state === 'done') {
    clearInterval(ts.timer);
    $('tsStages').hidden = true;
    $('tsWait').hidden = true;
    ts.text = v.text;
    const empty = !v.text;
    $('tsText').textContent = empty ? '話し声が見つかりませんでした' : v.text;
    const sec = (v.seconds.read + v.seconds.asr).toFixed(1);
    $('tsMeta').textContent = `${v.chars.toLocaleString()}字 · ${v.modeLabel} · ${sec}秒`;
    $('tsActions').hidden = empty;
    $('tsOut').hidden = false;
    tsSetBusy(false);
    $('tsOut').scrollIntoView({behavior: 'smooth', block: 'nearest'});
  } else if (v.state === 'error') {
    tsFail(v.message);
  }
}

async function tsCopy() {
  const label = $('tsCopy').querySelector('span');
  try {
    await navigator.clipboard.writeText(ts.text);
  } catch (e) {
    console.warn('クリップボードの API が使えないので execCommand で写します', e);
    const ta = document.createElement('textarea');
    ta.value = ts.text;
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand('copy');
    ta.remove();
    if (!ok) {
      tsFail('コピーできませんでした。本文を選んで Ctrl+C で写してください');
      return;
    }
  }
  label.textContent = 'コピーしました';
  setTimeout(() => { label.textContent = 'コピー'; }, 1500);
}

async function tsSave(kind) {
  if (!ts.job) return;
  if (window.pywebview) {
    const r = await window.pywebview.api.save_transcript(ts.job, kind);
    if (r && r.error) tsFail(r.error);
  } else {
    window.location.href = `/api/transcribe/${ts.job}/file?kind=${kind}`;
  }
}

async function tsInit() {
  document.querySelectorAll('input[name="tsmode"]').forEach(r => r.addEventListener('change', tsShowHint));
  tsShowHint();
  $('tsBtn').addEventListener('click', tsStart);
  $('tsCopy').addEventListener('click', tsCopy);
  $('tsSaveTxt').addEventListener('click', () => tsSave('txt'));
  $('tsSaveSrt').addEventListener('click', () => tsSave('srt'));
  try {
    const res = await fetch('/api/transcribe/status');
    ts.available = !!(await res.json()).available;
  } catch (e) {
    console.warn('文字起こしの環境を確かめられませんでした', e);
  }
  if (ts.token) tsReset(ts.token);
}
tsInit();

document.getElementById('url').addEventListener('keydown', e => {
  if (e.key === 'Enter') convert();
});
</script>
</body>
</html>
"""


@app.route("/")
def index():
    return render_template_string(HTML)


@app.route("/api/convert", methods=["POST"])
def api_convert():
    data = request.get_json()
    url = (data or {}).get("url", "").strip()
    quality = (data or {}).get("quality", "192")

    if not url or not re.search(r"(youtube\.com|youtu\.be)", url):
        return jsonify({"error": "YouTubeのURLを入力してください"}), 400

    if quality not in ("96", "128", "192", "320"):
        quality = "192"

    token = str(uuid.uuid4())[:8]
    output_path = TMP_DIR / f"{token}.mp3"

    ydl_opts = {
        "format": "bestaudio/best",
        "outtmpl": str(TMP_DIR / f"{token}.%(ext)s"),
        "postprocessors": [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": quality,
        }],
        "quiet": True,
        "noprogress": True,
    }

    ffmpeg_dir = get_ffmpeg_dir()
    if ffmpeg_dir:
        ydl_opts["ffmpeg_location"] = ffmpeg_dir

    runtimes = get_js_runtimes()
    if runtimes:
        ydl_opts["js_runtimes"] = runtimes
    logger = _YdlLogger()
    ydl_opts["logger"] = logger

    # YouTube は同じ条件でも数回に1回、音声の取得を 403 で断る（2026-12-19 実測で約 3 割）。
    # 取り直すと新しい URL が発行されて通るので、403 のときだけ最大 MAX_ATTEMPTS 回やり直す。
    attempt_errors: list[str] = []
    try:
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    info = ydl.extract_info(url, download=True)
                break
            except yt_dlp.utils.DownloadError as e:
                attempt_errors.append(f"{attempt}回目: {e}")
                if "403" not in str(e) or attempt == MAX_ATTEMPTS:
                    raise
                for leftover in TMP_DIR.glob(f"{token}.*"):
                    leftover.unlink(missing_ok=True)
                print(f"[yt-mp3] 403 のため取り直します（{attempt}/{MAX_ATTEMPTS}）", flush=True)

        title = info.get("title", "audio")
        duration_sec = info.get("duration", 0) or 0
        m, s = divmod(int(duration_sec), 60)
        duration_str = f"{m}:{s:02d}"

        size = output_path.stat().st_size
        size_str = f"{size / 1024 / 1024:.1f} MB" if size >= 1024 * 1024 else f"{size // 1024} KB"

        TITLES[token] = title

        return jsonify({
            "token": token,
            "title": title,
            "duration": duration_str,
            "filesize": size_str,
            "attempts": len(attempt_errors) + 1,
        })

    except Exception as e:
        log_path = Path(tempfile.gettempdir()) / "yt-mp3-error.txt"
        log_path.write_text(
            f"url={url}\nruntimes={runtimes}\nyt-dlp={YTDLP_VERSION}\n"
            f"error={e}\nattempts:\n" + "\n".join(attempt_errors) +
            "\nwarnings:\n" + "\n".join(logger.warnings),
            encoding="utf-8",
        )
        return jsonify({"error": explain_error(e, runtimes)}), 500


@app.route("/api/download/<token>")
def api_download(token: str):
    if not re.match(r'^[a-f0-9]{8}$', token):
        return jsonify({"error": "Invalid token"}), 400

    filepath = TMP_DIR / f"{token}.mp3"
    if not filepath.exists():
        return jsonify({"error": "ファイルが見つかりません（期限切れの可能性があります）"}), 404

    raw_title = TITLES.get(token, "audio")
    safe_name = re.sub(r'[\\/:*?"<>|]', '_', raw_title).strip()[:200] or "audio"

    return send_file(
        filepath,
        as_attachment=True,
        download_name=safe_name + ".mp3",
        mimetype="audio/mpeg",
    )


@app.route("/api/transcribe/status")
def api_transcribe_status():
    return jsonify(TRANSCRIBER.status())


@app.route("/api/transcribe", methods=["POST"])
def api_transcribe():
    data = request.get_json(silent=True) or {}
    token = data.get("token", "")
    mode = data.get("mode", "intended")
    if not re.match(r'^[a-f0-9]{8}$', token):
        return jsonify({"error": "Invalid token"}), 400
    if mode not in MODE_LABELS:
        mode = "intended"
    if not TRANSCRIBER.available():
        return jsonify({"error": "この PC には文字起こしの環境（Haas）がありません"}), 404
    audio = TMP_DIR / f"{token}.mp3"
    if not audio.exists():
        return jsonify({"error": "ファイルが見つかりません（期限切れの可能性があります）"}), 404
    ffmpeg_dir = get_ffmpeg_dir()
    ffmpeg = str(Path(ffmpeg_dir) / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")) if ffmpeg_dir else None
    job = TRANSCRIBER.submit(audio, mode, TITLES.get(token, "audio"), ffmpeg)
    return jsonify({"job": job})


@app.route("/api/transcribe/<job_id>")
def api_transcribe_job(job_id: str):
    if not re.match(r'^[a-f0-9]{12}$', job_id):
        return jsonify({"error": "Invalid job"}), 400
    view = TRANSCRIBER.view(job_id)
    if view is None:
        return jsonify({"error": "文字起こしの記録が見つかりません（アプリを開き直しましたか？）"}), 404
    return jsonify(view)


@app.route("/api/transcribe/<job_id>/file")
def api_transcribe_file(job_id: str):
    kind = request.args.get("kind", "txt")
    if not re.match(r'^[a-f0-9]{12}$', job_id) or kind not in ("txt", "srt"):
        return jsonify({"error": "Invalid request"}), 400
    got = TRANSCRIBER.export(job_id, kind)
    if got is None:
        return jsonify({"error": "文字起こしの結果が見つかりません"}), 404
    stem, content = got
    return send_file(
        io.BytesIO(content.encode("utf-8")),
        as_attachment=True,
        download_name=f"{stem}.{kind}",
        mimetype="text/plain" if kind == "txt" else "application/x-subrip",  # text/* には Flask が charset=utf-8 を付ける
    )


if __name__ == "__main__":
    import threading, webbrowser
    threading.Timer(1.2, lambda: webbrowser.open("http://localhost:5000")).start()
    app.run(host="127.0.0.1", port=5000, debug=False)
