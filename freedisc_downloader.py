#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Freedisc.pl downloader — download videos from freedisc.pl directories.

Recursively walks one or more freedisc.pl directory URLs and downloads every
video file found, recreating the site's folder structure inside a ``downloads``
folder created next to this script.

Example:
    python freedisc_downloader.py "https://freedisc.pl/Aga19941628,d-2288731,scooby-doo"

The site shows a 5-character captcha — for anonymous sessions roughly every
6-7 directory pages. The script tries OCR first (install ``ddddocr``, or
``pytesseract`` + Pillow) and otherwise saves the image to
``downloads/captcha.png``, opens it, and asks you to type the code. The session
cookie is cached in ``downloads/.fd_session.json`` (valid ~2 h) and the walked
directory tree in ``downloads/.crawl_<name>.json``, so interrupted runs resume
where they stopped (--recrawl forces a fresh scan).

Interrupted downloads resume automatically on the next run; files that are
already complete are skipped.

Downloads reconnect every ~36 MiB to dodge the server's per-connection
throttle, and run several downloads in parallel (``--connections``).
"""

from __future__ import annotations

import argparse
import html as html_lib
import io
import json
import os
import random
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

try:
    import requests
except ImportError:  # pragma: no cover
    sys.stderr.write("This script needs the `requests` package:  pip install requests\n")
    sys.exit(1)

PRINT_LOCK = threading.Lock()   # keeps console output whole across download threads

BASE = "https://freedisc.pl"
STREAM_BASE = "https://stream.freedisc.pl/video"
DEFAULT_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
SESSION_COOKIE = "cookie4_freedisc_sessions4"
SESSION_TTL = 7000            # server sessions last 7200 s — keep a margin
CHUNK = 256 * 1024            # download chunk size
FAST_WINDOW = 36 * 1024 * 1024  # server throttles each connection after ~50 MiB; reconnect before that

SCRIPT_DIR = Path(__file__).resolve().parent
DOWNLOAD_DIR = SCRIPT_DIR / "downloads"
CAPTCHA_FILE = DOWNLOAD_DIR / "captcha.png"
SESSION_CACHE = DOWNLOAD_DIR / ".fd_session.json"

VIDEO_EXTS = {".avi", ".mp4", ".mkv", ".mpg", ".mpeg", ".wmv", ".flv", ".mov",
              ".m4v", ".webm", ".divx", ".3gp", ".ogv", ".mp4v", ".ts"}

TAG_RE = re.compile(r"<[^>]+>")
DIR_ITEM_SPLIT_RE = re.compile(r'<div\s+class="dir-item">')
ANCHOR_RE = re.compile(r'<a\b[^>]*href="([^"]*,([df])-(\d+),[^"]*)"[^>]*>(.*?)</a>',
                       re.S)
COUNTS_RE = re.compile(r"Katalogów:\s*(\d+)\s*/\s*plików:\s*(\d+)")
FILE_ID_RE = re.compile(r"id=[\"']f-(\d+)")
SIZE_RE = re.compile(r"Rozmiar\s*:\s*([^<]+?)\s*</")
THUMB_RE = re.compile(r'img\.freedisc\.pl/photo/(\d+)/7/2/([^"/\s]+?)\.png')
HREF_SLUG_RE = re.compile(r",f-\d+,([^,/=?\"]+)")


class CaptchaNeeded(Exception):
    """A captcha must be solved but no answer is available (no OCR, no human)."""


@dataclass
class DirEntry:
    href: str                 # e.g. /Aga19941628,d-2291630,13-duchw-scooby-doo
    name: str                 # display name, e.g. "13 duchów Scooby-Doo"
    n_dirs: int = -1          # announced subdirectory count (from the info line)
    n_files: int = -1         # announced file count


@dataclass
class FileEntry:
    href: str                 # e.g. /Aga19941628,f-8149680,odc-1-avi
    name: str                 # display name with extension, e.g. "Odc 1.avi"
    file_id: str
    size_text: str = ""       # e.g. "116.9 MB"
    thumb_slug: str = ""      # slug base from the thumbnail URL, e.g. "odc-1"


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------

def log(msg: str) -> None:
    with PRINT_LOCK:
        print(msg, flush=True)


def text_of(fragment: str) -> str:
    """Strip tags, unescape entities and collapse whitespace."""
    txt = html_lib.unescape(TAG_RE.sub(" ", fragment))
    return re.sub(r"\s+", " ", txt).strip()


def sanitize(name: str) -> str:
    """Make a safe Windows/NTFS file or directory name."""
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)
    name = re.sub(r"\s+", " ", name).strip(" .")
    return name[:150] or "_"


def human(n: float) -> str:
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


UNITS = {"": 1, "K": 1024, "M": 1024 ** 2, "G": 1024 ** 3}


def size_hint_bytes(text: str):
    """Parse a listing size like '116.9 MB' into an approximate byte count."""
    m = re.match(r"([0-9.,]+)\s*([KMG]?)", (text or "").strip())
    if not m:
        return None
    try:
        return int(float(m.group(1).replace(",", ".")) * UNITS[m.group(2).upper()])
    except (ValueError, KeyError):
        return None


def slugify(text: str) -> str:
    """Mimic the site's URL slugs: lowercase ASCII; parentheses and non-ASCII
    letters are dropped entirely (duchów → duchw, wściekli → wciekli);
    spaces become dashes; dots (extension separators) are kept."""
    text = re.sub(r"[()\[\]{}]", "", text.lower())
    out = []
    for ch in text:
        if ch in "abcdefghijklmnopqrstuvwxyz0123456789.-":
            out.append(ch)
        elif ch.isspace():
            out.append("-")
    return re.sub(r"-{2,}", "-", "".join(out)).strip("-")


# --------------------------------------------------------------------------
# directory page parsing
# --------------------------------------------------------------------------

def parse_dir(html_text: str):
    """Extract (subdirectories, files) from a directory listing page.

    Only ``<div class="dir-item">`` blocks are inspected — that excludes the
    breadcrumb, the sidebar trees and the embedded Handlebars templates.
    """
    dirs: list[DirEntry] = []
    files: list[FileEntry] = []
    for chunk in DIR_ITEM_SPLIT_RE.split(html_text)[1:]:
        cut = chunk.find("<script")       # never trust what trails the listing
        if cut != -1:
            chunk = chunk[:cut]
        a = ANCHOR_RE.search(chunk)
        if not a:
            continue
        href = a.group(1).strip().rstrip(",= ")
        kind, ident = a.group(2), a.group(3)
        name = text_of(a.group(4))
        if not name:
            continue
        if kind == "d":
            cm = COUNTS_RE.search(chunk)
            dirs.append(DirEntry(href, name,
                                 int(cm.group(1)) if cm else -1,
                                 int(cm.group(2)) if cm else -1))
        else:
            im = FILE_ID_RE.search(chunk)
            sm = SIZE_RE.search(chunk)
            tm = THUMB_RE.search(chunk)
            files.append(FileEntry(
                href=href,
                name=name,
                file_id=im.group(1) if im else ident,
                size_text=sm.group(1).strip() if sm else "",
                thumb_slug=tm.group(2) if tm else ""))
    return dirs, files


# --------------------------------------------------------------------------
# HTTP client with captcha-gate handling
# --------------------------------------------------------------------------

class Freedisc:
    def __init__(self, args):
        self.args = args
        self.http = requests.Session()
        self.http.headers["User-Agent"] = args.user_agent
        self.http.headers["Accept-Language"] = "pl-PL,pl;q=0.9,en;q=0.8"
        self._dddd = None          # lazy ddddocr engine (False = unavailable)
        self.ocr_candidates = []   # runner-up OCR reads of the current image
        self._load_session()

    # ---- session cookie cache ------------------------------------------

    def _load_session(self):
        try:
            data = json.loads(SESSION_CACHE.read_text(encoding="utf-8"))
            age = time.time() - float(data.get("ts", 0))
            if 0 <= age < SESSION_TTL:
                for k, v in data.get("cookies", {}).items():
                    self.http.cookies.set(k, v, domain=".freedisc.pl", path="/")
                log(f"* restored saved session ({int(age // 60)} min old)")
        except Exception:
            pass

    def save_session(self):
        jar = {c.name: c.value for c in self.http.cookies}
        if SESSION_COOKIE not in jar:
            return
        try:
            SESSION_CACHE.write_text(
                json.dumps({"ts": time.time(), "cookies": jar}), encoding="utf-8")
        except OSError:
            pass

    # ---- captcha gate ---------------------------------------------------

    @staticmethod
    def is_gate(resp) -> bool:
        return resp.status_code == 404 and 'name="captcha"' in resp.text

    def get_page(self, url: str) -> str:
        """GET a page, transparently solving the captcha gate when it appears."""
        r = self.http.get(url, timeout=(10, 30))
        r.encoding = "utf-8"
        if self.is_gate(r):
            log("* captcha gate detected — solving…")
            page = self._solve_gate(url)
            if page is None:
                raise CaptchaNeeded(url)
            return page              # the captcha POST response is the page
        if r.status_code == 200:
            return r.text
        raise RuntimeError(f"HTTP {r.status_code} for {url}")

    def _solve_gate(self, url: str):
        """Solve the gate; return the validated page text, or None on failure."""
        self.ocr_candidates = []    # reads of any earlier image are void here
        for _ in range(5):
            if self.args.captcha:
                # answer provided up-front: POST it without fetching a new
                # image — a fresh image would invalidate the given code.
                # comma-separated extra guesses ride the candidate queue
                provided = [c.strip() for c in self.args.captcha.split(",")
                            if c.strip()]
                self.args.captcha = None
                code = provided[0]
                self.ocr_candidates = provided[1:] + self.ocr_candidates
                log(f"* using provided captcha code: {code}"
                    + (f" (+{len(provided) - 1} more)" if len(provided) > 1 else ""))
            elif self.ocr_candidates:
                # the current image produced several plausible reads — try
                # the runner-up before burning a fresh image
                code = self.ocr_candidates.pop(0)
                log(f"* retrying next candidate: {code}")
            else:
                r = self.http.get(f"{BASE}/streaming/captcha.png",
                                  params={"_": int(time.time() * 1000)},
                                  headers={"Referer": url}, timeout=(10, 30))
                if r.status_code != 200 or not r.content:
                    log("! could not fetch the captcha image")
                    return None
                CAPTCHA_FILE.write_bytes(r.content)
                self.save_session()      # the code belongs to this session
                code = None
                if not self.args.no_ocr:
                    code = self._ocr(r.content)
                if not code:
                    code = self._ask_human()
                    if not code:
                        continue    # no console — try a fresh image/OCR pass
            pr = self.http.post(url, data={"captcha": code.strip().upper()},
                                timeout=(10, 30))
            pr.encoding = "utf-8"
            if not self.is_gate(pr):
                log("* captcha accepted")
                self.save_session()
                return pr.text           # POST response is the real page
            log(f"! captcha '{code}' rejected")
        return None

    def _captcha_variants(self, png: bytes):
        """Prepare OCR-friendly variants of the captcha image.

        The raw picture is 300x200 with five characters drawn in the
        middle; fed to an OCR engine as-is the empty margins win and
        the read fails.  Cropping to the ink bounding box fixes it.
        Returns a list of (tag, png-bytes); falls back to the raw
        image when PIL/numpy are unavailable.
        """
        try:
            import numpy as np
            from PIL import Image
        except ImportError:
            return [("raw", png)]
        try:
            im = Image.open(io.BytesIO(png))
            g = np.asarray(im.convert("L"), dtype=np.uint8)
            h, w = g.shape
            box = None
            for t in (170, 200, 150, 220):
                ink = g < t
                n = int(ink.sum())
                if 0 < n < (h * w) // 4:        # some ink, not a flood
                    ys, xs = np.where(ink)
                    box = (int(xs.min()), int(ys.min()),
                           int(xs.max()) + 1, int(ys.max()) + 1)
                    break
            if box is None:
                return [("raw", png)]
            out = []
            for pad in (4, 6, 2):   # several paddings — an ambiguous glyph
                band = im.crop((max(0, box[0] - pad), max(0, box[1] - pad),
                                min(w, box[2] + pad), min(h, box[3] + pad)))
                for scale in (1, 2, 3):
                    img = band if scale == 1 else band.resize(
                        (band.width * scale, band.height * scale))
                    buf = io.BytesIO()
                    img.save(buf, "PNG")
                    out.append((f"p{pad}s{scale}", buf.getvalue()))
            return out
        except Exception:
            return [("raw", png)]

    def _dddd_classify(self, data: bytes):
        """One ddddocr pass; returns a cleaned 5-char code or None."""
        if self._dddd is False:
            return None
        try:
            if self._dddd is None:
                import ddddocr
                try:
                    self._dddd = ddddocr.DdddOcr(show_ad=False)
                except TypeError:
                    self._dddd = ddddocr.DdddOcr()
            raw = self._dddd.classification(data)
        except Exception:
            self._dddd = False      # engine unusable — don't retry
            return None
        txt = re.sub(r"[^A-Za-z0-9]", "", raw or "").upper()
        return txt if len(txt) == 5 else None

    def _tesseract_classify(self, data: bytes):
        """One pytesseract pass; returns a cleaned 5-char code or None."""
        try:
            import pytesseract
            from PIL import Image
            img = Image.open(io.BytesIO(data)).convert("L")
            raw = pytesseract.image_to_string(img, config="--psm 7")
        except Exception:
            return None
        txt = re.sub(r"[^A-Za-z0-9]", "", raw or "").upper()
        return txt if len(txt) == 5 else None

    def _ocr(self, png: bytes):
        """Read the captcha with OCR; return a 5-char guess or None.

        ddddocr is tried first (self-contained ONNX model, no external
        binary needed); pytesseract is the fallback.  Every engine is
        fed the cropped variants from _captcha_variants(); the reads
        vote, the winner is returned and the runner-ups are stored in
        ``self.ocr_candidates`` so the gate solver can retry them
        before burning a fresh image.
        """
        variants = self._captcha_variants(png)
        votes, order = {}, []
        for tag, data in variants:
            code = self._dddd_classify(data)
            if not code:
                continue
            if code not in votes:
                order.append(code)
                votes[code] = 0
            votes[code] += 1
        if votes:
            ranked = sorted(order, key=lambda c: votes[c], reverse=True)
            winner = ranked[0]
            self.ocr_candidates = [c for c in ranked[1:]][:2]
            if len(ranked) > 1:
                log("* OCR votes: " +
                    ", ".join(f"{c} x{votes[c]}" for c in ranked))
            log(f"* OCR read the captcha as {winner}")
            return winner
        self.ocr_candidates = []
        for data in (d for _tag, d in variants):
            code = self._tesseract_classify(data)
            if code:
                log(f"* OCR read the captcha as {code} (pytesseract)")
                return code
        log("! OCR could not read the captcha")
        return None

    @staticmethod
    def _ask_human():
        try:
            if not sys.stdin.isatty():
                print("  no interactive console — re-run with --captcha XXXXX")
                return None
        except Exception:
            return None
        print(f"\n  captcha image saved to: {CAPTCHA_FILE}")
        try:
            os.startfile(CAPTCHA_FILE)      # open it in the default viewer
        except Exception:
            pass
        try:
            return input("  type the 5 characters you see: ").strip()
        except (EOFError, KeyboardInterrupt):
            return None

    # ---- streaming downloads --------------------------------------------

    def probe(self, url: str, referer: str):
        """GET with a 1-byte Range; return the total size (int) or None."""
        try:
            r = self.http.get(url, headers={"Referer": referer,
                                            "Range": "bytes=0-0"},
                              allow_redirects=True, stream=True,
                              timeout=(10, 30))
        except requests.RequestException:
            return None
        with r:
            if r.status_code not in (200, 206):
                return None
            cr = r.headers.get("Content-Range", "")
            if "/" in cr:
                try:
                    return int(cr.rsplit("/", 1)[1].strip())
                except ValueError:
                    pass
            cl = r.headers.get("Content-Length", "")
            if cl.isdigit():
                return int(cl)
            return -1                    # unknown size — download anyway

    def fetch(self, url: str, dest: Path, referer: str, total):
        """Stream a file to ``dest`` with resume support.

        Returns (status, bytes_on_disk); status is one of
        ok | have | 404 | range-mismatch | size-mismatch | HTTP nnn.

        The server gives each fresh connection ~50 MiB at full speed before
        throttling non-premium users, so every FAST_WINDOW bytes we drop the
        connection and reopen with a Range — each new request is fast again.
        """
        dest.parent.mkdir(parents=True, exist_ok=True)
        done = dest.stat().st_size if dest.exists() else 0
        if total and total > 0:
            if done == total:
                return "have", done
            if done > total:
                done = 0                # existing file cannot be right
        reset_used = False               # allow at most one "server ignored Range" restart
        reconnects_ok = True             # disabled if the server plays Range games
        last_t = time.time()
        last_done = done
        while True:
            headers = {"Referer": referer}
            mode = "wb"
            if done:
                headers["Range"] = f"bytes={done}-"
                mode = "ab"
            r = self.http.get(url, headers=headers, stream=True,
                              allow_redirects=True, timeout=(10, 60))
            with r:
                if r.status_code == 404:
                    return "404", done
                if r.status_code >= 400:
                    return f"HTTP {r.status_code}", done
                if r.status_code == 206:
                    m = re.match(r"bytes\s+(\d+)-", r.headers.get("Content-Range", ""))
                    start = int(m.group(1)) if m else -1
                    if start != done:
                        if start == 0 and not reset_used:
                            mode, done, reset_used = "wb", 0, True
                        else:
                            return "range-mismatch", done
                elif done:                # mid-transfer 200: Range ignored again
                    if reset_used:
                        return "range-mismatch", done
                    mode, done, reset_used = "wb", 0, True
                    reconnects_ok = False   # finish this response without further swaps
                on_conn = 0
                with open(dest, mode) as fh:
                    for chunk in r.iter_content(chunk_size=CHUNK):
                        if not chunk:
                            continue
                        fh.write(chunk)
                        done += len(chunk)
                        on_conn += len(chunk)
                        now = time.time()
                        if now - last_t >= 0.5:
                            self._progress(dest.name, done, total,
                                           last_done, last_t, now)
                            last_t, last_done = now, done
                        if (reconnects_ok and on_conn >= FAST_WINDOW
                                and (not total or total < 0 or done < total)):
                            break       # swap this connection for a fresh fast one
                    else:
                        break           # stream exhausted — the file is finished
        # loop exits only via the natural-end break
        self._progress(dest.name, done, total, last_done, last_t,
                       time.time(), final=True)
        if total and total > 0 and done != total:
            return "size-mismatch", done
        return "ok", done

    @staticmethod
    def _progress(name, done, total, last_done, last_t, now, final=False):
        pct = f"{100 * done / total:5.1f}%" if total and total > 0 else "      "
        speed = human((done - last_done) / max(now - last_t, 1e-6))
        total_s = human(total) if total and total > 0 else "?"
        line = (f"\r  {name[:38]:<38} {human(done):>9} / {total_s:>9}"
                f"  {pct}  {speed:>10}/s   ")
        with PRINT_LOCK:
            sys.stdout.write(line + ("\n" if final else ""))
            sys.stdout.flush()


# --------------------------------------------------------------------------
# per-file download orchestration
# --------------------------------------------------------------------------

def stream_urls(entry: FileEntry):
    """Candidate direct-download URLs, most likely first."""
    stem = Path(entry.name).stem
    ext = Path(entry.name).suffix.lower()
    slugs = []
    for s in (entry.thumb_slug, slugify(stem)):
        if s and s not in slugs:
            slugs.append(s)
    m = HREF_SLUG_RE.search(entry.href)
    if m and m.group(1) not in slugs:
        slugs.append(m.group(1))
    urls = [f"{STREAM_BASE}/{entry.file_id}/{s}{ext}" for s in slugs]
    if ext:
        urls += [f"{STREAM_BASE}/{entry.file_id}/{s}" for s in slugs]
    return urls


def video_src_url(client: Freedisc, entry: FileEntry):
    """Last resort: load the file's own page and read its video_src link."""
    try:
        page = client.get_page(BASE + entry.href)
    except (RuntimeError, CaptchaNeeded):
        return None
    m = re.search(r'file=(https?://stream\.freedisc\.pl/video/[^"&\'\s]+)', page)
    return m.group(1) if m else None


def download_file(client: Freedisc, entry: FileEntry, dir_url: str,
                  dest: Path, force: bool = False) -> str:
    referer = BASE + entry.href
    if force and dest.exists():
        try:
            dest.unlink()
        except OSError as e:
            log(f"  ! cannot overwrite {dest.name} "
                f"(in use by another process?)")
            return "in use"

    # 1) find a working stream URL
    total = None
    url = None
    for u in stream_urls(entry):
        total = client.probe(u, referer)
        if total is not None:
            url = u
            break
    if url is None:
        u = video_src_url(client, entry)
        if u:
            total = client.probe(u, referer)
            if total is not None:
                url = u
    if url is None:
        return "no working stream URL"

    # 2) already complete?
    if (not force and total and total > 0
            and dest.exists() and dest.stat().st_size == total):
        return "skip"

    # 3) stream it (with retries)
    for attempt in range(6):
        try:
            status, _ = client.fetch(url, dest, referer, total)
        except requests.RequestException as e:
            status = f"network error ({e.__class__.__name__})"
        if status == "ok":
            return "ok"
        if status == "have":
            return "skip"
        if status == "404":
            # our session may have expired — touch a page to re-open the gate
            try:
                client.get_page(dir_url)
            except CaptchaNeeded:
                raise
            except RuntimeError:
                pass
            continue
        if status == "range-mismatch" and dest.exists():
            try:
                dest.unlink()
            except OSError:
                log(f"  ! cannot reset partial file {dest.name} (in use?)")
                return "in use"
        if (status == "size-mismatch" and total and dest.exists()
                and dest.stat().st_size > total):
            try:
                dest.unlink()
            except OSError:
                pass
        wait = min(60, 3 * (2 ** attempt))    # 3, 6, 12, 24, 48, 60 s
        log(f"  ! {status} — retrying ({attempt + 1}/6) in {wait}s")
        time.sleep(wait)
    return "failed after retries"


# --------------------------------------------------------------------------
# crawling
# --------------------------------------------------------------------------

def crawl(client: Freedisc, start_url: str, args) -> list:
    """Walk the directory tree; return [(FileEntry, dir_url, relative_path)].

    Progress is saved to ``downloads/.crawl_<root>.json`` after every page,
    so an interrupted crawl (e.g. an unsolved captcha in a non-interactive
    run) resumes where it stopped on the next launch; ``--recrawl`` rescans.
    The captcha gate re-opens roughly every 6-7 directory pages for anonymous
    sessions, so big trees take a few solves — each run makes forward progress.
    """
    path = start_url.strip().rstrip("/").rstrip(",=")
    slug = path.rsplit(",", 1)[-1] or "freedisc"
    root_name = sanitize(slug)
    root = Path(root_name)
    state_path = DOWNLOAD_DIR / f".crawl_{root_name}.json"
    log(f"\n* scanning {start_url}")
    log(f"* saving under: {DOWNLOAD_DIR / root}")

    tasks: list = []
    seen: set = set()
    queue: list = []

    if not args.recrawl and state_path.exists():
        try:
            st = json.loads(state_path.read_text(encoding="utf-8"))
            if st.get("root_url") == path:
                seen = set(st.get("seen", []))
                queue = [(BASE + h, Path(rel), (nd, nf))
                         for h, rel, nd, nf in st.get("pending", [])]
                tasks = [(FileEntry(h, n, i, s, t), du, Path(rp))
                         for h, n, i, s, t, du, rp in st.get("tasks", [])]
                log(f"* resuming cached crawl — {len(seen)} dir(s) scanned, "
                    f"{len(queue)} to go, {len(tasks)} file(s) known")
        except Exception:
            tasks, seen, queue = [], set(), []

    if not seen and not queue:
        queue = [(start_url, root, (-1, -1))]

    if not queue:
        log("* listing already cached (crawl complete) — use --recrawl to rescan")
        return tasks

    def save_state():
        try:
            state_path.write_text(json.dumps({
                "root_url": path,
                "seen": sorted(seen),
                "pending": [[u[len(BASE):], str(r), e[0], e[1]]
                            for u, r, e in queue],
                "tasks": [[f.href, f.name, f.file_id, f.size_text,
                           f.thumb_slug, du, str(rp)]
                          for f, du, rp in tasks],
            }), encoding="utf-8")
        except OSError:
            pass

    while queue:
        url, rel, expect = queue.pop(0)
        page = client.get_page(url)
        dirs, files = parse_dir(page)
        nsub, nfile = expect
        if (nsub >= 0 and len(dirs) != nsub) or (nfile >= 0 and len(files) != nfile):
            log(f"! {rel}: site announced {nsub} subdirs / {nfile} files "
                f"but the listing shows {len(dirs)} / {len(files)}")
        wanted = [f for f in files
                  if args.all or Path(f.name).suffix.lower() in VIDEO_EXTS]
        log(f"  {rel}  ({len(dirs)} subdirs, {len(files)} files, "
            f"{len(wanted)} to download)")
        for f in wanted:
            tasks.append((f, url, rel / sanitize(f.name)))
        for d in dirs:
            key = d.href.rsplit(",", 1)[0]
            if key in seen:
                continue
            seen.add(key)
            queue.append((BASE + d.href, rel / sanitize(d.name),
                          (d.n_dirs, d.n_files)))
        save_state()      # keep progress: an interrupted run resumes here
        # pace the crawl — the gate re-opens after rapid page requests
        time.sleep(args.delay + random.uniform(0, 0.5))
    save_state()
    return tasks


# --------------------------------------------------------------------------
# entry point
# --------------------------------------------------------------------------

def import_cookies(client: Freedisc, path: str) -> dict:
    """Seed the session from a Netscape/curl cookie jar; returns the jar."""
    jar = {}
    for line in Path(path).read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) == 7:
            jar[parts[5]] = parts[6]
    for k, v in jar.items():
        client.http.cookies.set(k, v, domain=".freedisc.pl", path="/")
    client.save_session()
    return jar


def parse_args(argv):
    p = argparse.ArgumentParser(
        prog="freedisc_downloader",
        description="Download videos from freedisc.pl directories, "
                    "mirroring the folder structure into ./downloads.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""examples:
  python freedisc_downloader.py "https://freedisc.pl/Aga19941628,d-2288731,scooby-doo"
  python freedisc_downloader.py URL --limit 2        # only the first 2 files
  python freedisc_downloader.py URL --all            # every file, not just videos
  python freedisc_downloader.py URL --captcha AB12C  # non-interactive captcha answer
  python freedisc_downloader.py URL --recrawl        # rescan (ignore cached listing)

If a captcha appears it is saved to downloads\\captcha.png (and opened);
type the 5 characters when prompted. The session is cached for 2 h in
downloads\\.fd_session.json, so re-runs usually skip the captcha.""")
    p.add_argument("urls", nargs="+", metavar="URL",
                   help="freedisc.pl directory URL(s)")
    p.add_argument("--all", action="store_true",
                   help="download all files, not just videos")
    p.add_argument("--limit", type=int, metavar="N",
                   help="download at most N files")
    p.add_argument("--force", action="store_true",
                   help="re-download files that are already complete")
    p.add_argument("--recrawl", action="store_true",
                   help="ignore the saved directory cache and rescan the tree")
    p.add_argument("--no-ocr", action="store_true",
                   help="never OCR the captcha; always ask for manual input")
    p.add_argument("--captcha", metavar="CODE",
                   help="captcha answer for non-interactive runs; "
                        "comma-separate several guesses, e.g. AB12C,AB12Z")
    p.add_argument("--user-agent", metavar="UA", default=DEFAULT_UA,
                   help="browser identity (must stay constant per session)")
    p.add_argument("--import-cookies", metavar="FILE",
                   help="seed the session from a curl/Netscape cookie jar")
    p.add_argument("--delay", type=float, default=1.5, metavar="SEC",
                   help="pause between page loads/downloads in seconds (default: 1.5)")
    p.add_argument("--connections", type=int, default=3, metavar="N",
                   help="parallel downloads (default: 3; the server allows "
                        "several connections but throttles each after ~50 MiB)")
    return p.parse_args(argv)


def main(argv=None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    args = parse_args(argv)
    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    client = Freedisc(args)
    if args.import_cookies:
        jar = import_cookies(client, args.import_cookies)
        log(f"* imported {len(jar)} cookie(s) from {args.import_cookies}")

    tasks = []
    for u in args.urls:
        tasks.extend(crawl(client, u, args))
    uniq = {}
    for entry, dir_url, rel in tasks:      # de-duplicate across start URLs
        uniq.setdefault(entry.file_id, (entry, dir_url, rel))
    tasks = list(uniq.values())
    if args.limit is not None:
        tasks = tasks[:args.limit]

    if not tasks:
        log("* no video files found — nothing to download.")
        return 0

    total_hint = sum(size_hint_bytes(e.size_text) or 0 for e, _, _ in tasks)
    log(f"\n* {len(tasks)} file(s) queued, about {human(total_hint)} total\n")

    stats = {"downloaded": 0, "skipped": 0, "failed": 0}
    workers = max(1, args.connections)
    if workers == 1:                   # sequential mode — the original loop
        for i, (entry, dir_url, rel) in enumerate(tasks, 1):
            dest = DOWNLOAD_DIR / rel
            print(f"[{i}/{len(tasks)}] {entry.name}   ({entry.size_text or 'size?'})")
            result = download_file(client, entry, dir_url, dest, args.force)
            if result == "ok":
                stats["downloaded"] += 1
            elif result == "skip":
                stats["skipped"] += 1
                log("  = already downloaded")
            else:
                stats["failed"] += 1
                log(f"  !! FAILED ({result}) → {dest}")
            if i < len(tasks):
                time.sleep(args.delay)
    else:                              # parallel mode — no inter-download sleep
        with ThreadPoolExecutor(max_workers=min(workers, len(tasks))) as pool:
            futs = {}
            for i, (entry, dir_url, rel) in enumerate(tasks, 1):
                dest = DOWNLOAD_DIR / rel
                futs[pool.submit(download_file, client, entry, dir_url,
                                 dest, args.force)] = (i, entry, dest)
            try:
                for fut in as_completed(futs):
                    i, entry, dest = futs[fut]
                    try:
                        result = fut.result()
                    except CaptchaNeeded:
                        raise
                    except Exception as e:
                        log(f"  !! unexpected error on {entry.name}: "
                            f"{e.__class__.__name__}")
                        stats["failed"] += 1
                        continue
                    log(f"[{i}/{len(tasks)}] {entry.name}   "
                        f"({entry.size_text or 'size?'})")
                    if result == "ok":
                        stats["downloaded"] += 1
                    elif result == "skip":
                        stats["skipped"] += 1
                        log("  = already downloaded")
                    else:
                        stats["failed"] += 1
                        log(f"  !! FAILED ({result}) → {dest}")
            except CaptchaNeeded:
                for f in futs:
                    f.cancel()
                raise

    print(f"\n* done: {stats['downloaded']} downloaded, "
          f"{stats['skipped']} already present, {stats['failed']} failed.")
    return 1 if stats["failed"] else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except CaptchaNeeded:
        print(f"\n! A captcha must be solved to continue.\n"
              f"  The image is saved at: {CAPTCHA_FILE}\n"
              f"  Open it, then re-run with:  --captcha XXXXX\n"
              f"  (the saved session is reused, so the code stays valid)",
              flush=True)
        sys.exit(2)
    except KeyboardInterrupt:
        print("\n* interrupted — partial files resume on the next run.",
              flush=True)
        sys.exit(130)
    except RuntimeError as e:
        print(f"\n! {e}", flush=True)
        sys.exit(1)
