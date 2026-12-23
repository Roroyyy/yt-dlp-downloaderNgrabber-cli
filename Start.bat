@echo off
title Link Grabber Downloader
set NODE_EXTRA_CA_CERTS=
cd /d "%~dp0"

where python >nul 2>nul
if errorlevel 1 (
    echo [ERROR] Python tidak ditemukan. Install Python 3.10+ dari python.org dan centang "Add Python to PATH".
    pause
    exit /b 1
)

python -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>nul
if errorlevel 1 (
    echo [ERROR] Versi Python terlalu lama. Program ini butuh Python 3.10 atau lebih baru.
    python --version
    pause
    exit /b 1
)

yt-dlp --version >nul 2>nul
if errorlevel 1 python -m yt_dlp --version >nul 2>nul
if errorlevel 1 (
    echo [ERROR] yt-dlp tidak ditemukan.
    echo Jalankan install.bat atau: python -m pip install -U yt-dlp
    pause
    exit /b 1
)

ffmpeg -version >nul 2>nul
if errorlevel 1 (
    echo [PERINGATAN] ffmpeg tidak ditemukan di PATH.
    echo Konversi MP4/MP3 hasil streaming akan gagal. Install via: winget install Gyan.FFmpeg
    echo Aplikasi tetap jalan, tetapi fitur itu mungkin gagal.
)

python -c "import playwright" >nul 2>nul
if errorlevel 1 (
    echo [PERINGATAN] Playwright tidak terpasang.
    echo Mode Sniff tidak bisa dipakai. Jalankan install.bat untuk memasangnya.
) else (
    python -c "import os,sys; from playwright.sync_api import sync_playwright; p=sync_playwright().start(); ok=os.path.exists(p.chromium.executable_path); p.stop(); sys.exit(0 if ok else 1)" >nul 2>nul
    if errorlevel 1 (
        echo [PERINGATAN] Browser Chromium untuk Playwright belum terpasang.
        echo Mode Sniff tidak bisa dipakai. Jalankan: python -m playwright install chromium
    )
)

python Download.py %*
set RC=%errorlevel%
if not "%RC%"=="0" pause
exit /b %RC%
