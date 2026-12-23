@echo off
setlocal
cd /d "%~dp0"
title Install Link Grabber Downloader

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

echo [1/4] Memasang kebutuhan Python...
python -m pip install --upgrade pip
if errorlevel 1 (
    echo [ERROR] Gagal memperbarui pip. Cek koneksi internet, lalu jalankan install.bat lagi.
    pause
    exit /b 1
)
python -m pip install -r requirements.txt
if errorlevel 1 (
    echo [ERROR] Gagal memasang kebutuhan dari requirements.txt. Lihat pesan error di atas.
    pause
    exit /b 1
)

echo [2/4] Memasang browser Chromium untuk Playwright...
python -m playwright install chromium
if errorlevel 1 (
    echo [ERROR] Gagal memasang Chromium. Mode Sniff tidak akan bisa dipakai.
    echo Coba lagi nanti dengan: python -m playwright install chromium
    pause
    exit /b 1
)

echo [3/4] Mengecek yt-dlp...
yt-dlp --version >nul 2>nul
if errorlevel 1 python -m yt_dlp --version >nul 2>nul
if errorlevel 1 (
    echo [ERROR] yt-dlp tidak tersedia. Jalankan: python -m pip install -U yt-dlp
    pause
    exit /b 1
)
echo yt-dlp OK.

echo [4/4] Mengecek ffmpeg...
ffmpeg -version >nul 2>nul
if errorlevel 1 (
    echo [PERINGATAN] ffmpeg tidak ditemukan di PATH.
    echo Konversi MP4/MP3 hasil streaming butuh ffmpeg. Install dengan: winget install Gyan.FFmpeg
    echo Setelah itu tutup dan buka lagi terminal ini supaya PATH terbarui.
) else (
    echo ffmpeg OK.
)

echo.
echo Selesai. Jalankan Start.bat untuk membuka aplikasi.
pause
