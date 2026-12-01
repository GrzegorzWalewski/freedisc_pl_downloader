# freedisc.pl downloader

Downloads videos from [freedisc.pl](https://freedisc.pl) directories, recreating
the site's folder structure inside a `downloads/` folder created next to the
script.

## Install

Python 3.8+ (developed on 3.10):

```
pip install -r requirements.txt
```

Optional (automatic captcha OCR — self-contained, no extra engine needed):

```
pip install ddddocr
```

Alternative OCR (also needs the [Tesseract engine](https://github.com/UB-Mannheim/tesseract/wiki) installed):

```
pip install pytesseract Pillow
```

## Use

```
python freedisc_downloader.py "https://freedisc.pl/Aga19941628,d-2288731,scooby-doo"
```

That scans the directory and all its subdirectories, then downloads every
video file into:

```
downloads\
  scooby-doo\               ← the directory from the URL
    13 duchów Scooby-Doo\   ← real folder names from the site
      Odc 1.avi
      ...
```

Options:

| option | meaning |
|---|---|
| `--limit N` | download only the first N files |
| `--all` | download every file, not just videos |
| `--force` | re-download files that are already complete |
| `--recrawl` | rescan the tree, ignoring the saved directory cache |
| `--no-ocr` | skip OCR and always type the captcha manually |
| `--captcha XXXXX` | pass a captcha answer (for non-interactive runs); comma-separate several guesses, e.g. `--captcha AB12C,AB12Z` — they are tried in order without refreshing the image |
| `--import-cookies FILE` | seed the session from a curl/Netscape cookie jar |
| `--delay SEC` | pause between page loads and downloads (default 1.5 s) |
| `--connections N` | number of parallel downloads (default: 3); each single connection is throttled by the server after ~50 MiB, so several parallel streams plus the script's automatic reconnects keep the speed up |

## Notes

- **Captcha** — the site asks for a 5-character captcha; for anonymous
  sessions the gate re-opens roughly every 6–7 directory pages, so expect a
  few prompts on larger trees (file downloads go through a different host and
  never trigger it). The script reads the code with OCR when possible —
  install `ddddocr` for that — otherwise saves it to `downloads\captcha.png`,
  opens it, and asks you to type the code. The session is cached in
  `downloads\.fd_session.json`, so restarting within 2 hours won't ask again.
  The User-Agent must stay constant for a session — don't change
  `--user-agent` between runs that share the cache.
- **Pacing** — the site re-opens the captcha gate after rapid page requests;
  keep `--delay` at or above its default. When a gate appears mid-run you are
  simply asked for another code (or OCR handles it) and the run continues.
- **Speed** — the stream server throttles non-premium connections: a fresh
  connection downloads at full speed (~3 MB/s) for roughly the first 50 MiB
  and is then clamped to ~300 KB/s for the rest of that connection. The
  script auto-reconnects every 36 MiB — each new request gets a fresh
  full-speed window — and runs `--connections` downloads in parallel.
  Parallel connections are verified to scale: two connections measured
  ≈ 5.5 MB/s combined, so 3–6 connections are recommended.
- **Resume** — interrupted downloads continue where they stopped on the next
  run; files that are already complete are skipped automatically. The walked
  directory tree is cached too (`downloads\.crawl_<name>.json`), so a crawl
  interrupted by a captcha resumes where it stopped instead of starting over;
  pass `--recrawl` to rescan the tree.
- **.avi files** — freedisc.pl serves `.avi` files as a remuxed MP4 stream
  (identical content and size, different container). Files keep their
  original names; every common player handles this fine.
- **Scope** — by default only video files are downloaded; other files in the
  same directories are ignored (use `--all` to take everything).

## License

[MIT](LICENSE) — free to use, modify and redistribute for any purpose. If you
fork or build on this, a link back to the
[original repo](https://github.com/GrzegorzWalewski/freedisc_pl_downloader)
is appreciated.
