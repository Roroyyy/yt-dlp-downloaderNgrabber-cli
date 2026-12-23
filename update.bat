@echo off
setlocal
cd /d "%~dp0"
title Update Link Grabber Downloader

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

echo [1/2] Memperbarui kebutuhan Python (termasuk yt-dlp)...
python -m pip install -U -r requirements.txt
if errorlevel 1 (
    echo [ERROR] Gagal memperbarui kebutuhan Python. Lihat pesan error di atas, cek koneksi internet.
    pause
    exit /b 1
)

echo [2/2] Memperbarui browser Chromium untuk Playwright...
python -m playwright install chromium
if errorlevel 1 (
    echo [ERROR] Gagal memasang Chromium. Mode Sniff tidak akan bisa dipakai.
    echo Coba lagi nanti dengan: python -m playwright install chromium
    pause
    exit /b 1
)

echo.
echo Selesai. Jalankan Start.bat.
pause
