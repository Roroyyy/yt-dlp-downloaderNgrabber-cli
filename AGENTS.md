# Aturan Proyek — Link Grabber & Downloader

Proyek Python untuk mengambil (grab) link dan mengunduh file/video, memakai yt-dlp (`yt-dlp.exe`, `Download.py`, `Start.bat`).

## Cara berkomunikasi
- Jawab dalam bahasa Indonesia kasual, singkat dan jelas. Istilah teknis boleh bahasa Inggris.
- Pengguna vibe coding: jelaskan langkah dengan sederhana, jangan asumsikan paham istilah rumit.
- Sebelum mengubah file, jelaskan rencananya singkat (file apa, diubah jadi apa, kenapa).
- Setelah mengubah kode, sebutkan file yang diubah dan cara mengetesnya (perintah persisnya).

## Aturan mengubah kode
- Baca file yang relevan dulu sebelum mengedit; jangan menebak isi file.
- Ubah sesedikit mungkin untuk menyelesaikan tugas; jangan refactor besar tanpa diminta.
- Jangan menghapus file, folder, atau baris konfigurasi tanpa izin eksplisit.
- Jangan mengubah `yt-dlp.exe` (binary), `downloaded.txt` (arsip unduhan), dan isi folder `downloads/` kecuali diminta.
- Kalau menambah library baru, tambahkan ke `requirements.txt` dan beri tahu pengguna.
- Pertahankan gaya kode yang sudah ada (penamaan, struktur folder core/links/termux).

## Keamanan & batasan
- Jangan menulis API key, password, token, atau cookie ke dalam kode. Pakai file konfigurasi terpisah yang masuk `.gitignore`.
- Jangan membantu melewati DRM, paywall berbayar, atau login orang lain. Unduh hanya konten yang pengguna berhak akses.
- Hati-hati dengan link hasil grab: validasi URL sebelum diunduh, jangan jalankan file hasil unduhan secara otomatis.
## Kalau error
- Tunjukkan pesan error aslinya dan penyebab paling mungkin, jangan asal coba-coba berulang.
- Satu perbaikan dalam satu waktu, lalu tes. Kalau gagal 2 kali dengan cara sama, berhenti dan jelaskan opsi lain.
- Jangan mengklaim berhasil sebelum benar-benar dites (jalankan `Download.py` / `Start.bat`).

## Terminal Windows
- Terminal Windows pengguna adalah PowerShell, bukan bash.
- Untuk menjalankan bash/Git Bash, pakai operator `&`, satu perintah per panggilan:
  `& 'C:\Program Files\Git\bin\bash.exe' -n termux/setup_termux.sh`
- Jangan gabung perintah ala bash (titik koma, `echo $?`, `&&`) di dalam PowerShell.
- Kalau satu perintah gagal, berhenti dan laporkan errornya. Jangan coba variasi berulang tanpa izin.
- Output terminal jangan panjang-panjang; ringkas hasil pentingnya saja.
