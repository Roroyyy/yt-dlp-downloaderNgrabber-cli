# Link Grabber & Video Downloader

A small CLI tool that grabs video links from a page or folder listing, then downloads them one by one. Runs on Windows (full features) and Android via Termux (no Sniff mode).

It is built on [yt-dlp](https://github.com/yt-dlp/yt-dlp) and tries it first. If that fails, it falls back automatically: direct page check, browser sniffing to capture the real stream URL, then a built-in native downloader. Output is MP4 or MP3.
<img width="3408" height="2240" alt="yt-dlp-but-simple" src="https://github.com/user-attachments/assets/72ec156d-c74c-4841-8278-2adfdb49c862" />


## Features

- Recursive link grabbing from folder pages and pagination, saved as `.txt` lists per subfolder
- Download a single URL, a `.txt` list, or a whole folder of lists
- Four strategies: Auto, Direct (yt-dlp), Sniff (Playwright), Native (HTTP/HLS)
- MP4/MP3 output, HLS streams converted with ffmpeg, AES-128 support
- Resume interrupted downloads, skip already-downloaded URLs, retry failures
- Built-in cookies menu: import from Chrome/Brave/Firefox, clipboard, or file

## Why not just yt-dlp?

This tool is built on [yt-dlp](https://github.com/yt-dlp/yt-dlp) and depends on it. It does not replace it. If a site breaks in yt-dlp, it breaks here too until yt-dlp is updated (`update.bat`).

What this tool adds is a layer on top:

- A one-key menu instead of memorizing flags. Downloading a playlist as MP3 with cookies is `yt-dlp -x --audio-format mp3 --cookies cookies.txt <url>` there; here it is paste the link, press `f`, done.
- Automatic fallback when yt-dlp cannot handle a page: direct page check, browser sniffing, then a built-in downloader.
- Link grabbing from folder pages and pagination, saved as editable `.txt` lists.
- A cookies menu (browser import, clipboard, file) with merging and cleanup.
- Resume, skip-downloaded, and retry-failed bookkeeping.

If you are comfortable with the yt-dlp command line, use yt-dlp directly. This tool is for getting the same results without the flags, on Windows and on Android via Termux.

## Supported sites

Downloading works on the sites [yt-dlp supports](https://github.com/yt-dlp/yt-dlp/blob/master/supportedsites.md), including playlists and channels where yt-dlp supports them (for example YouTube, SoundCloud, Bandcamp, Bilibili, and Vimeo). Sites yt-dlp does not support fall back to the built-in Native/Sniff strategies, which handle direct files and HLS streams.

The link grabber (menu `1`) reads plain HTML only and does not run JavaScript, so links that only appear after JavaScript runs will not be grabbed. Playlist and channel URLs are the exception: for those, the grabber uses yt-dlp to list the contents and saves them as a `.txt` link list, ready for menu `3`. Pasting a playlist URL into menu `2` also works; the program asks whether to download everything or just one item.

## Requirements

- Python 3.10+
- ffmpeg (required for MP4/MP3 conversion of streams)
- yt-dlp, requests, cryptography (installed by the setup scripts)
- Playwright + Chromium (Windows only, for Sniff mode)

## Installation

### Windows

```powershell
git clone https://github.com/Roroyyy/yt-dlp-downloaderNgrabber-cli.git
cd yt-dlp-downloaderNgrabber-cli
winget install Gyan.FFmpeg
```

Then double-click `install.bat`, and `Start.bat` to run. Use `update.bat` to update yt-dlp and dependencies. Python 3.10+ must be installed first, with "Add Python to PATH" checked.

### Android (Termux)

```bash
git clone https://github.com/Roroyyy/yt-dlp-downloaderNgrabber-cli.git
cd yt-dlp-downloaderNgrabber-cli
bash termux/setup_termux.sh
python Download.py
```

Sniff mode is not available on Termux. The setup also installs a Share → Termux handler, so links shared to Termux download as MP4.

The program checks its own requirements on startup and tells you what is missing and how to fix it.

## Usage

Menu keys work without pressing Enter.

| Key | Action |
| --- | --- |
| `1` | Grab video links from a URL (recursive, same-site folders and pagination) |
| `2` | Download directly: paste a URL, a `.txt` path, or a folder |
| `3` | Download from a grabbed list |
| `4` | Retry failed downloads from `failed.txt` |
| `m` | Switch strategy: Auto → Direct → Sniff → Native |
| `f` | Switch output format: MP4 / MP3 |
| `c` | Cookies menu |
| `k` | Quality (Direct mode, MP4 only) |
| `0` | Exit |

Downloads go to `downloads\`, grabbed lists to `links\`. Finished URLs are recorded in `downloaded.txt` and skipped next time; failures land in `failed.txt`. Interrupted downloads leave a `.part` file and resume when you download the same URL again.

### Without the menu

```powershell
python Download.py --url "<URL>"
python Download.py --url "<URL>" --strategy direct --preset mp4_720
python Download.py --url "<URL>" --preset audio_mp3
python Download.py --version
```

| Option | Description |
| --- | --- |
| `--url` | Download a URL or `.txt` list directly |
| `--strategy` | `auto`, `direct`, `sniff`, or `native` |
| `--direct` | Shortcut for Direct mode |
| `--preset` | `auto`, `mp4_best`, `mp4_720`, `mp4_480`, `audio_mp3` |
| `--playlist` / `--no-playlist` | Allow or block playlist extraction (default: block) |
| `--out` | Output folder |
| `--version` | Show Python, yt-dlp, and ffmpeg versions |

## Cookies

If a site requires login, open the `c` Cookies menu. On Windows you can import cookies directly from Chrome, Brave, or Firefox, paste them from the clipboard, paste manually, or load a `cookies.txt` file. On Termux, load the file from your Download folder, use the clipboard (requires Termux:API), or paste a Cookie header. A short tutorial is built into the menu.

Cookies are stored as one merged `cookies.txt` in the program folder and used by every download strategy. New imports merge with existing cookies, expired and duplicate entries are cleaned up, and one backup (`cookies.txt.bak`) is kept. Both files are gitignored. Never share them; they are as sensitive as your login password.

## Troubleshooting

- **`[KURANG]` on startup**: follow the hint on that line. Usually ffmpeg or Chromium is missing.
- **Download fails / 403**: try another strategy with `m`, update yt-dlp with `update.bat`, or add cookies if the site needs login.
- **Unsupported stream message** (`EXT-X-BYTERANGE`, separate audio, changing `EXT-X-MAP`): a Native-mode limitation. Use Auto or Direct.
- **MP4/MP3 conversion fails**: ffmpeg is missing or not on PATH.
- **Sniff unavailable on Termux**: expected. Use Auto, Direct, or Native.

## Notes

Download only content you have the right to access. This tool does not bypass DRM, paid paywalls, or other people's logins, and downloaded files are never executed automatically.

Technical documentation (Indonesian): [dokumentasi-proyek-link-grabber-downloader.md](dokumentasi-proyek-link-grabber-downloader.md)

## License

[PolyForm Noncommercial 1.0.0](LICENSE). Free for noncommercial use; selling this software or using it commercially is not permitted.
