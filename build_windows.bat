@echo off
chcp 65001 >nul
cd /d "%~dp0"
setlocal
set DENO_VERSION=v2.9.9

echo [1/5] 仮想環境を準備しています...
if not exist .venv (
    rem CI と同じ Python 3.12 を優先する
    py -3.12 -m venv .venv 2>nul || python -m venv .venv
)
call .venv\Scripts\activate.bat

echo [2/5] パッケージをインストールしています...
pip install --upgrade flask yt-dlp yt-dlp-ejs static-ffmpeg pywebview pyinstaller --quiet || goto :fail

echo [3/5] ffmpeg と deno を用意しています...
python -c "import static_ffmpeg.run as sf, shutil; a, b = sf.get_or_fetch_platform_executables_else_raise(); shutil.copy(a, 'ffmpeg.exe'); shutil.copy(b, 'ffprobe.exe')" || goto :fail
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$ErrorActionPreference='Stop'; $base='https://github.com/denoland/deno/releases/download/%DENO_VERSION%';" ^
  "Invoke-WebRequest \"$base/deno-x86_64-pc-windows-msvc.zip\" -OutFile deno.zip;" ^
  "Invoke-WebRequest \"$base/deno-x86_64-pc-windows-msvc.zip.sha256sum\" -OutFile deno.zip.sha256sum;" ^
  "$e=(Select-String -Path deno.zip.sha256sum -Pattern '[0-9A-Fa-f]{64}').Matches[0].Value;" ^
  "$a=(Get-FileHash deno.zip -Algorithm SHA256).Hash;" ^
  "if ($a -ne $e) { throw \"deno.zip のハッシュが合わない: $a\" };" ^
  "Expand-Archive deno.zip -DestinationPath . -Force" || goto :fail

echo [4/5] ビルドしています...
pyinstaller --noconfirm --onedir --noconsole --name YT2MP3 ^
  --add-binary "ffmpeg.exe;." ^
  --add-binary "ffprobe.exe;." ^
  --add-binary "deno.exe;." ^
  --add-data "haas_worker.py;." ^
  --collect-all yt_dlp ^
  --collect-all yt_dlp_ejs ^
  --collect-all webview ^
  --hidden-import flask ^
  --hidden-import engineio.async_drivers.threading ^
  main.py || goto :fail

echo [5/5] インストーラーを作っています...
set ISCC="%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe"
if not exist %ISCC% set ISCC="%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe"
if exist %ISCC% (
    %ISCC% /Q installer.iss || goto :fail
    echo.
    echo  完了: dist\YT2MP3-Setup.exe
) else (
    echo  Inno Setup 6 が無いのでインストーラーは作りませんでした。
    echo  完了: dist\YT2MP3\YT2MP3.exe
)
exit /b 0

:fail
echo.
echo  失敗しました。上のエラーを見てください。
exit /b 1
