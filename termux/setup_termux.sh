#!/data/data/com.termux/files/usr/bin/bash
set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

echo "=== Setup Link Grabber & yt-dlp untuk Termux ==="
pkg update -y
pkg install -y python ffmpeg

# cryptography lewat pkg (build pip di Termux sering gagal); fallback ke pip.
pkg install -y python-cryptography || pip install --upgrade cryptography

pip install --upgrade requests beautifulsoup4 yt-dlp

python -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" || {
  echo "[ERROR] Versi Python terlalu lama. Jalankan: pkg upgrade python"
  exit 1
}
python -c "import requests, bs4, cryptography, yt_dlp" || {
  echo "[ERROR] Ada kebutuhan Python yang belum terpasang (lihat pesan di atas)."
  echo "Coba lagi: bash termux/setup_termux.sh"
  exit 1
}

if ! command -v ffmpeg >/dev/null 2>&1; then
  echo "[PERINGATAN] ffmpeg belum tersedia. Install: pkg install ffmpeg"
  echo "Tanpa ffmpeg, konversi MP4/MP3 hasil streaming akan gagal."
fi
if ! command -v yt-dlp >/dev/null 2>&1; then
  echo "[PERINGATAN] yt-dlp belum tersedia. Install: pip install -U yt-dlp"
fi

if [ ! -d "$HOME/storage/downloads" ]; then
  echo "Meminta izin akses penyimpanan Android (tekan Izinkan/Allow jika muncul popup)..."
  termux-setup-storage || true
fi

OUT_DIR="$HOME/storage/downloads/yt-dlp-downloader"
if [ ! -d "$HOME/storage/downloads" ]; then
  OUT_DIR="$HOME/Download/yt-dlp-downloader"
fi

mkdir -p "$HOME/bin"
cat > "$HOME/bin/termux-url-opener" <<EOF
#!/data/data/com.termux/files/usr/bin/bash
exec python "$REPO_DIR/Download.py" --direct --preset mp4_best --url "\$1" --out "$OUT_DIR"
EOF
chmod +x "$HOME/bin/termux-url-opener"

echo
echo "Selesai! Sekarang kamu bisa:"
echo "1) Share link dari YouTube/TikTok/IG/Chrome -> pilih Termux untuk download langsung."
echo "2) Atau jalankan manual: cd \"$REPO_DIR\" && python Download.py"
echo "Catatan: mode Sniff (Playwright) tidak tersedia di Termux; mode Auto/Direct/Native tetap jalan."
