# Dokumentasi Teknis: CLI Link Grabber & Video Downloader

Spesifikasi teknis, arsitektur, dan keputusan desain proyek **Link Grabber & Video Downloader** (Python CLI, Windows utama + Termux di HP). Engine utama **yt-dlp**; fallback native HTTP/HLS dan Playwright sniffer untuk halaman JS/iklan.

Panduan pemula ada di [README.md](README.md). Dokumen ini untuk yang mau mengubah/men-debug kode. Terakhir disinkronkan dengan kode pada 2026-12-23.

---

## 1. Gambaran umum

Satu pintu masuk: `Download.py` (menu interaktif atau one-shot `--url`), diluncurkan di Windows lewat `Start.bat`.

Strategi unduh (`DownloadStrategy`): `auto` (default), `direct`, `sniff`, `native`.

- **AUTO**: yt-dlp di URL halaman → lightweight HTTP → Playwright sniffer → native. Selalu sequential (1 worker) demi keamanan sniffer satu browser; pilihan Cepat 2-worker diabaikan dengan pesan eksplisit. Tanpa Playwright, AUTO turun ke DIRECT dengan pesan.
- **DIRECT**: yt-dlp halaman → lightweight → native, tanpa Playwright. Preset kualitas berlaku di sini.
- **SNIFF**: wajib Playwright sniffer; tanpa Playwright otomatis turun ke DIRECT (`resolve_download_strategy`).
- **NATIVE**: engine native saja (HTTP Range / HLS).

Label menu selalu menyebut strategi sebenarnya (`mode_label_text`): `Auto (yt-dlp dulu, fallback sniff/native)`, `Direct yt-dlp (<preset>)`, `Sniff Playwright`, `Native`. Tombol `m` bergilir AUTO → DIRECT → SNIFF → NATIVE (SNIFF dilewati tanpa Playwright).

Format hasil hanya **MP4 / MP3** (`output_format`, tombol `f`, status card `Format : MP4 (streaming & yt-dlp)`). Tombol `k` (kualitas) hanya tampil di DIRECT + MP4. Format MP3 memaksa preset `audio_mp3` di jalur yt-dlp; MP4 dengan preset audio lama memakai `mp4_best`. CLI `--preset audio_mp3` mengawali format MP3.

## 2. Lingkungan & dependensi

- **Python 3.10+** (sintaks `X | Y`).
- `requirements.txt`: `requests`, `beautifulsoup4`, `playwright`, `cryptography`, `yt-dlp`.
- **ffmpeg** eksternal: wajib untuk konversi hasil HLS ke MP4/MP3 dan konversi file direct ke MP3. Tanpa ffmpeg, konversi gagal jujur (tidak ada fallback `.ts`).
- Chromium Playwright (`python -m playwright install chromium`) untuk mode Sniff di Windows. Di Termux Sniff tidak tersedia; Auto/Direct/Native jalan.
- `Start.bat` mengosongkan `NODE_EXTRA_CA_CERTS` (sisa environment 9router memicu warning Node bawaan Playwright), meneruskan argumen (`%*`) dan exit code.
- `install.bat` / `update.bat` mengecek `errorlevel` tiap langkah dan hanya mencetak "Selesai" saat benar-benar sukses; `update.bat` memperbarui seluruh `requirements.txt` + Chromium.
- Termux: `termux/setup_termux.sh` memasang Python + ffmpeg via `pkg`, `cryptography` via `pkg install python-cryptography` (fallback pip), memverifikasi import, dan membuat `termux-url-opener` dengan path repo absolut. Opener versi salin-manual mencari `Download.py` di `REPO_DIR`, folder di atas script, `~/yt-dlp-downloaderNgrabber-cli`, `~/yt-dlp`, lalu `~`.

### Preflight

Di awal setiap jalan (menu maupun `--url`), `preflight_report()` mencetak baris `[OK]`/`[KURANG]` untuk: Python ≥3.10, yt-dlp, ffmpeg, Playwright + binary Chromium (dicek via `executable_path`, bukan cuma import), requests, cryptography. Saran perbaikan sadar platform (winget/install.bat di Windows, `pkg` di Termux; di Termux Playwright dinyatakan tidak tersedia, bukan disuruh install). Non-fatal: program tetap dibuka, status card menu menunjukkan `Tools : semua OK` atau `N kurang (lihat cek di awal)`. Di mode menu ada pause sebelum layar dibersihkan supaya peringatan sempat dibaca.

`--version` menampilkan versi Python + yt-dlp + ffmpeg (tidak ada konstanta versi program).

## 3. Struktur direktori

```text
Download.py            # Entry point CLI & menu interaktif, preflight
Start.bat              # Launcher Windows (cek Python/ffmpeg/Chromium, %*)
install.bat            # Install jujur (errorlevel tiap langkah)
update.bat             # Update requirements + Chromium, jujur
requirements.txt
core/
  config.py            # Konstanta, pola iklan/folder, dataclass konfigurasi, preset
  models.py            # StreamInfo, SniffResult, DownloadResult, ProgressSnapshot
  storage.py           # I/O .txt atomic, sanitasi nama file, log done/failed
  cookies.py           # Parser/store cookies.txt: matching, merge+cleanup, backup, status, seed
  playlist.py          # Deteksi URL playlist/channel + daftar isi via yt-dlp --flat-playlist
  urls.py              # Pengaman SSRF ringan: blokir alamat internal/privat
  grabber.py           # Scraper HTML & recursive folder grabber
  sniffer.py           # Playwright SnifferEngine + lightweight HTTP
  downloader.py        # Engine yt-dlp + native HTTP Range/HLS, konversi ffmpeg
  ui.py                # Rendering menu/progres, single-key input, pause_for_menu
termux/
  setup_termux.sh      # Installer Termux + opener
  termux-url-opener    # Handler Share -> Termux
downloaded.txt         # Log URL selesai ([SKIP] otomatis)
failed.txt             # Log URL gagal (untuk retry menu [4])
links/                 # Hasil grab (.txt per sub-folder)
downloads/             # Output (manual/, retry/, per daftar)
cookies.txt            # Satu file gabungan milik user, gitignored — jangan commit
cookies.txt.bak        # Backup satu versi terakhir, gitignored — jangan commit
```

## 4. Aturan penting

### A. Link Grabber (`core/grabber.py`)

- `clean_target_url()` membuang ekor ` <Nama>` dari paste dan memastikan skema `https://`.
- Hanya mengambil `<a href>` dan `<video>/<source src>` http(s); mengabaikan `<img>`, `#`, `javascript:`, `mailto:`, dan link diri sendiri. Ekstraksi juga mengenali `data-src`/`srcset`/JSON m3u8 (B3).
- Folder (`FOLDER_PATTERNS` = `/f/`, `/folder/`) diekspansi BFS anti-siklus, `max_depth=3`, `max_pages=2000`, hasil per sub-folder ke `links\<nama_list>\<sub_folder>.txt` format `URL <Nama>`, penulisan atomic. Pagination (`?p=`, `?page=`) diikuti pada kedalaman/nama yang sama tanpa disimpan; tombol navigasi diabaikan.
- **Batas situs sama**: folder/pagination hanya diikuti bila host sama dengan URL awal (`www.` dan bare dianggap sama; subdomain lain = situs lain). Link video eksternal tetap dicatat. Batasan: redirect ke host lain tidak diikuti.
- Menu memanggil grab dengan `delay_sec=0.5`, `max_retries=2`. Kegagalan per halaman diisolasi: grab lanjut, `GrabResult.failed_pages` diringkas di akhir (maks. 10 ditampilkan + hitungan sisanya). Kegagalan halaman root tetap error. `KeyboardInterrupt` diteruskan.

### B. Sniffer (`core/sniffer.py`)

- Satu Chromium persistent, `BrowserContext` terisolasi per URL, popup dinetralkan (`window.open = () => null`, handler popup), `--disable-blink-features=AutomationControlled`, `navigator.webdriver` di-override, klik player + `video.play()` di semua frame.
- **Verifikasi kandidat**: kandidat stream hanya dikunci setelah server menjawab **200/206** (403 dilewati, sniffing lanjut). URL iklan diabaikan; `video/*` generik hanya fallback. Jalur lightweight memverifikasi kandidat dengan ranged GET `Range: bytes=0-0` (bukan HEAD; CDN sering 405) sebelum percaya, body tidak diunduh.
- Exception sniff dibungkus di semua jalur (AUTO maupun SNIFF) menjadi kegagalan per item, tidak membunuh batch.
- Filter iklan: `AD_HOST_PATTERNS` (host saja) + `AD_TOKEN_RE` berbatas token, agar `/uploads/`/`/downloads/` tidak ikut terblokir.
- Lightweight HTTP memeriksa `og:video`, `<video>/<source>`, pola `.mp4`/`.m3u8`/`/s/.../i/...`, dan iframe embed 1 tingkat.

- URL playlist/channel (pola `list=`, `/playlist/`, `/sets/`, `/album/`, `/channel/`, `/user/`) tidak di-grab dari HTML: menu `[1]` mengambil daftar isinya lewat yt-dlp `--flat-playlist` (`core/playlist.py`, cookies ikut diteruskan) dan menyimpannya ke `links/<host>-playlist.txt` untuk menu `[3]`. Menu `[2]` download langsung mengenali URL yang sama dan bertanya unduh semua isi atau satu saja. Bekerja hanya di situs yang playlist-nya didukung yt-dlp.

### C. Cookies (`core/cookies.py`, menu `[c]` di `Download.py`)

- Satu file gabungan `cookies.txt` (Netscape, termasuk `#HttpOnly_`) di folder program; `COOKIES_FILE` di `core/config.py` terkunci absolut ke `BASE_DIR`, bukan folder tempat program dijalankan. Dipakai di **semua** jalur: yt-dlp selalu (sendiri, atau digabung dengan cookie sniff), native session, grabber session, lightweight, dan context Playwright (di-seed sebelum `goto`).
- Menu `[c] Cookies` menyesuaikan perangkat. Windows: ambil langsung dari Chrome/Brave/Firefox (yt-dlp `--cookies-from-browser` profil default ke file temp, lalu digabung; browser terbuka bisa mengunci cookies, kegagalan dilaporkan jujur dan cookies lama tidak ditimpa), tempel dari clipboard, tempel manual, dari file, status, bersihkan, hapus, tutorial singkat. Termux: dari file hybrid (cari otomatis `cookies*.txt` paling baru di folder Download HP atau lokasi manual), tempel dari clipboard (perlu Termux:API), tempel manual, tempel header Cookie + domain, status, bersihkan, hapus, tutorial singkat; pilihan browser tidak ditampilkan karena tidak bisa di Android.
- Tempel dari clipboard membaca clipboard OS langsung (Windows: PowerShell `Get-Clipboard -Raw`, jalan di terminal apa pun; Termux: `termux-clipboard-get`; Linux: `wl-paste`/`xclip`/`xsel`), bukan tempelan terminal yang terbukti memotong teks cookies panjang. Tempel manual tetap ada sebagai cadangan, diakhiri baris kosong.
- Input baru **menggabung** (`merge_and_save_cookies`): cookie sama (domain+path+nama) diambil yang paling baru, pembersihan otomatis membuang kedaluwarsa/duplikat/baris rusak dengan laporan hitungan, simpan atomik dengan satu backup `cookies.txt.bak`. Menu Bersihkan (`clean_and_save_cookies`) melakukan pembersihan yang sama manual. Hapus menghapus file + backup. Status (`cookies_status`) hanya jumlah/kedaluwarsa/domain, tidak pernah nilai cookie.
- Matching domain/path/secure per URL; cookie kedaluwarsa dilewati, session cookie (expiry 0) dipertahankan; cache berdasarkan mtime+size.
- **Cookie sniff menang** atas cookie file untuk nama+domain yang sama (`merge_cookie_records`).
- Cookie sniff diteruskan ke yt-dlp lewat file temp Netscape (`mkstemp`, `0600` di POSIX, dihapus di `finally`), domain = hostname tanpa port, tab/newline disanitasi. Tidak ada `--add-header "Cookie: ..."` dan tidak ada header `Range: bytes=0-` lagi.
- Nilai cookie tidak pernah dicetak/di-log. `cookies.txt` dan `cookies.txt.bak` gitignored. 

### D. Downloader (`core/downloader.py`)

- URL folder (`FOLDER_PATTERNS`) dilewati.
- Nama output: `<Nama>` dari `.txt`/paste (kecuali `"Tanpa Nama"`) → judul halaman sniff → template `%(title)s.%(ext)s` yt-dlp. Disanitasi (karakter ilegal + reserved names Windows), tidak menimpa file selesai (`--no-overwrites`, suffix `(1)`, `(2)`).
- Keamanan argumen yt-dlp: `--` sebelum URL (URL berawalan `-` tidak bisa jadi opsi), `%` pada stem di-escape `%%` di template `-o` (judul literal; stem yang dikembalikan tetap literal untuk pencocokan file hasil).
- **Resume direct**: `.part` + sidecar identitas `.part.json` (URL sumber, total bytes, ETag/Last-Modified). Resume memverifikasi `Content-Range` start == ukuran `.part` dan total konsisten; identitas beda/offset salah → restart bersih, tidak mencampur potongan. `downloaded > total` = gagal, `.part` korup dibuang. `.part` legacy tanpa sidecar tetap boleh resume setelah verifikasi range, lalu sidecar ditulis. Sidecar dihapus saat finalize sukses, dipertahankan saat cancel/gagal.
- **HLS native**: master playlist → varian bandwidth tertinggi; total bytes/ETA dari probe segment; segment paralel; AES-128 per **epoch** `#EXT-X-KEY` (tiap kemunculan baris KEY = epoch baru walau URI/IV sama, jadi rotasi kunci di URI sama tertangkap), kunci wajib tepat 16 bytes, `KEYFORMAT` selain kosong/`identity` ditolak, `METHOD=NONE` = plaintext.
- **Penolakan HLS jujur** (pesan Indonesia, menyarankan Auto/Direct): `EXT-X-BYTERANGE` (termasuk atribut MAP), audio terpisah `EXT-X-MEDIA TYPE=AUDIO` yang dirujuk varian terpilih, `EXT-X-MAP` berubah URI setelah segment mulai.
- **Output HLS selalu MP4/MP3**: hasil gabungan dikonversi ffmpeg (MP4 = `-c copy`, MP3 = `-vn -codec:a libmp3lame -q:a 2`). Pengecualian fMP4 (`EXT-X-MAP`) + MP4 sudah MP4 asli, langsung rename. ffmpeg tidak ada/gagal → `DownloadResult` gagal dengan pesan jelas, tidak ada `.ts` yang ditinggalkan sebagai sukses/salvage. File direct native + MP3 dikonversi via ffmpeg (asli dihapus setelah sukses; gagal = file asli tetap ada dan disebut di pesan); file direct + MP4 mempertahankan container asli.
- Keterbatasan diketahui: cancel di tengah konversi ffmpeg belum dihormati (dibatasi timeout 600 detik yang sudah ada).

### E. UI / menu (`core/ui.py`, `Download.py`)

- Menu satu tombol tanpa Enter (`msvcrt.getwch()` di Windows, fallback `input()` non-TTY). Pilihan menu instan; pause Enter hanya **setelah** aksi selesai supaya hasil sempat dibaca. `Ctrl+C`/EOF di menu keluar bersih, di sub-prompt kembali ke menu. Typo pada prompt retry/worker ditanyakan ulang, tidak ditebak.
- Menu: `[1]` grab, `[2]` download langsung, `[3]` download dari daftar (semua / pilih satu-satu / konfirmasi tiap video; browser daftar `n`/`p`/`f <kata>`/`a`), `[4]` retry `failed.txt`, `[m]` ganti mode, `[f]` ganti format MP4/MP3, `[k]` kualitas (DIRECT+MP4 saja), `[c]` cookies (input/status/bersihkan/hapus/tutorial, pilihan menyesuaikan Windows/Termux), `[0]` keluar.
- Status card: Target, Mode (label jujur), Format, Tools (hasil preflight), Output (+ status cookies singkat), jumlah Gagal.
- Progres aman lebar terminal; `Ctrl+C` menyimpan `.part` untuk resume.

### F. Flag CLI

| Flag | Fungsi |
| --- | --- |
| `--url` | One-shot: unduh URL/file `.txt` tanpa menu |
| `--strategy auto\|direct\|sniff\|native` | Strategi unduh |
| `--direct` | Pintasan DIRECT tanpa Playwright |
| `--preset auto\|mp4_best\|mp4_720\|mp4_480\|audio_mp3` | Preset kualitas yt-dlp (`audio_mp3` = format MP3) |
| `--playlist` / `--no-playlist` | Izinkan/jangan ekspor playlist (default jangan) |
| `--out` | Folder output |
| `--version` | Versi Python + yt-dlp + ffmpeg |

## 5. Keamanan & legal

Pengaman SSRF ringan (`core/urls.py`): URL http/https dengan host IP literal privat/loopback/link-local/reserved/multicast, `localhost`, atau `*.local` ditolak di semua jalur (grab target + link temuan tidak dicatat/di-crawl, kandidat sniff tidak diverifikasi/ditangkap, URL yt-dlp/native/HLS + varian/segmen/key/init turunan playlist, dan hasil redirect dicek ulang). IP publik dan hostname biasa tetap jalan. Keterbatasan: tanpa resolusi DNS, jadi hostname publik yang resolve ke alamat privat (DNS rebinding) tidak tertangkap. Flag `allow_private_urls` default mati dan menu tidak pernah menyalakannya. Tidak ada cookie/token/API key di kode; `cookies.txt` + `cookies.txt.bak` gitignored dan nilainya tidak di-log. Unduh hanya konten yang berhak diakses; jangan bantu melewati DRM, paywall berbayar, atau login orang lain. File hasil unduhan tidak dijalankan otomatis.
