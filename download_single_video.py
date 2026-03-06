#!/usr/bin/env python3
"""Batch video downloader from Chrome bookmark HTML.

Design goals:
- Fast startup: parse local bookmark file only, no remote scan before selection.
- Interactive selection: checkbox list with a first item "Download All".
- Download concurrency: at most 9 parallel page tasks.
- Stable TUI: fixed number of progress rows (equal to worker count), no endless scrolling.
- Robust extraction: parse video/source tags, iframe pages, and inline JS for m3u8/mp4 links.
- Error logging: write failures to error.log with per-run reset and URL-level deduplication.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import html
from html.parser import HTMLParser
import queue
import re
import ssl
import subprocess
import sys
import threading
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable
from urllib.parse import urljoin, urlparse
from urllib.request import Request, urlopen


HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/123.0.0.0 Safari/537.36"
    )
}
SSL_CONTEXT = ssl.create_default_context()
VIDEO_EXTENSIONS = (".mp4", ".mkv", ".ts")


class DownloadError(Exception):
    """Raised when a page cannot be parsed or downloaded."""


@dataclass(frozen=True)
class BookmarkItem:
    title: str
    url: str


class ErrorLogger:
    def __init__(self, path: Path, reset: bool = True) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._seen: set[str] = set()
        if reset:
            header = f"# error log started at {datetime.now():%Y-%m-%d %H:%M:%S}\n"
            path.write_text(header, encoding="utf-8")

    def log(self, item: BookmarkItem, reason: str) -> None:
        key = f"{item.url}|{reason}"
        with self._lock:
            if key in self._seen:
                return
            self._seen.add(key)
            with self.path.open("a", encoding="utf-8") as f:
                f.write(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {item.title}\n")
                f.write(f"URL: {item.url}\n")
                f.write(f"Error: {reason}\n")
                f.write("-" * 80 + "\n")


class BookmarkParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.items: list[BookmarkItem] = []
        self._in_anchor = False
        self._href = ""
        self._text_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "a":
            return
        href = ""
        for key, value in attrs:
            if key.lower() == "href" and value:
                href = value.strip()
                break
        if href.startswith(("http://", "https://")):
            self._in_anchor = True
            self._href = html.unescape(href)
            self._text_parts = []

    def handle_data(self, data: str) -> None:
        if self._in_anchor:
            self._text_parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() != "a" or not self._in_anchor:
            return
        title = html.unescape("".join(self._text_parts).strip()) or self._href
        self.items.append(BookmarkItem(title=title, url=self._href))
        self._in_anchor = False
        self._href = ""
        self._text_parts = []


def sanitize_filename(name: str, max_len: int = 150) -> str:
    name = html.unescape(name).strip()
    name = re.sub(r"[\\/:*?\"<>|]", "_", name)
    name = re.sub(r"\s+", " ", name).strip(" .")
    if not name:
        name = "video"
    return name[:max_len]


def output_base_name(item: BookmarkItem) -> str:
    return sanitize_filename(item.title)


def has_downloaded_any(output_dir: Path, base: str) -> bool:
    # Match base.mp4 or base-<n>.mp4 variants from previous downloads.
    for ext in VIDEO_EXTENSIONS:
        if (output_dir / f"{base}{ext}").exists():
            return True
    for p in output_dir.glob(f"{base}-*.*"):
        if p.suffix.lower() in VIDEO_EXTENSIONS:
            return True
    return False


def parse_bookmark_file(path: Path) -> list[BookmarkItem]:
    parser = BookmarkParser()
    parser.feed(path.read_text(encoding="utf-8", errors="ignore"))

    deduped: list[BookmarkItem] = []
    seen = set()
    for item in parser.items:
        if item.url in seen:
            continue
        seen.add(item.url)
        deduped.append(item)
    return deduped


def fetch_text(url: str, timeout: int = 30) -> str:
    req = Request(url, headers=HEADERS)
    with urlopen(req, timeout=timeout, context=SSL_CONTEXT) as resp:  # noqa: S310
        raw = resp.read()
    for enc in ("utf-8", "utf-8-sig", "gb18030", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="ignore")


def _extract_src_from_tag(tag_text: str) -> list[str]:
    urls: list[str] = []
    for m in re.finditer(
        r"\bsrc\s*=\s*(?:\"([^\"]+)\"|'([^']+)'|([^\s>]+))",
        tag_text,
        flags=re.I,
    ):
        value = next(part for part in m.groups() if part)
        urls.append(html.unescape(value.strip()))
    return urls


def _extract_iframe_urls(page_html: str, page_url: str) -> list[str]:
    urls: list[str] = []
    for m in re.finditer(r"<iframe\b[^>]*>", page_html, flags=re.I):
        for src in _extract_src_from_tag(m.group(0)):
            urls.append(urljoin(page_url, src))
    return urls


def _extract_inline_candidates(page_html: str) -> list[str]:
    urls: list[str] = []
    patterns = [
        r"https?://[^\s\"'<>]+\.(?:m3u8|mp4)(?:[^\s\"'<>]*)",
        r"https?:\\/\\/[^\s\"'<>]+?\.(?:m3u8|mp4)(?:[^\"'<>\s]*)",
        r"\"(?:url|file|src)\"\s*:\s*\"([^\"]+\.(?:m3u8|mp4)[^\"]*)\"",
        r"'(?:url|file|src)'\s*:\s*'([^']+\.(?:m3u8|mp4)[^']*)'",
    ]
    for pattern in patterns:
        for m in re.finditer(pattern, page_html, flags=re.I):
            value = m.group(1) if m.lastindex else m.group(0)
            value = html.unescape(value)
            value = value.replace("\\/", "/").replace("\\u0026", "&")
            urls.append(value)
    return urls


def extract_video_urls(page_html: str, page_url: str, depth: int = 1) -> list[str]:
    urls: list[str] = []

    for m in re.finditer(r"<video\b[^>]*>", page_html, flags=re.I):
        urls.extend(_extract_src_from_tag(m.group(0)))
    for m in re.finditer(r"<source\b[^>]*>", page_html, flags=re.I):
        urls.extend(_extract_src_from_tag(m.group(0)))
    urls.extend(_extract_inline_candidates(page_html))

    abs_urls: list[str] = []
    seen = set()
    for u in urls:
        full = urljoin(page_url, u)
        if full not in seen:
            seen.add(full)
            abs_urls.append(full)

    if abs_urls:
        return abs_urls

    if depth <= 0:
        return []

    # Fallback: parse iframe pages for embedded players.
    for iframe_url in _extract_iframe_urls(page_html, page_url):
        try:
            iframe_html = fetch_text(iframe_url)
        except Exception:
            continue
        nested = extract_video_urls(iframe_html, iframe_url, depth=depth - 1)
        for u in nested:
            if u not in seen:
                seen.add(u)
                abs_urls.append(u)

    return abs_urls


def _probe_duration_seconds(url: str) -> float | None:
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        url,
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, check=False)
    except FileNotFoundError:
        return None
    if result.returncode != 0:
        return None
    try:
        val = float(result.stdout.strip())
    except ValueError:
        return None
    return val if val > 0 else None


def _parse_ffmpeg_time_to_seconds(value: str) -> float | None:
    m = re.match(r"^(\d+):(\d+):(\d+(?:\.\d+)?)$", value.strip())
    if not m:
        return None
    hh, mm, ss = m.groups()
    return int(hh) * 3600 + int(mm) * 60 + float(ss)


def download_m3u8(
    video_url: str,
    output_file: Path,
    on_progress: Callable[[float, float, str, bool], None] | None = None,
) -> None:
    duration = _probe_duration_seconds(video_url)
    if on_progress:
        if duration:
            on_progress(0, duration, "starting ffmpeg", False)
        else:
            on_progress(0, 100, "starting ffmpeg", True)

    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-y",
        "-user_agent",
        HEADERS["User-Agent"],
        "-i",
        video_url,
        "-progress",
        "pipe:1",
        "-nostats",
        "-c",
        "copy",
        "-bsf:a",
        "aac_adtstoasc",
        str(output_file),
    ]
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
    except FileNotFoundError as err:
        raise DownloadError("ffmpeg not found") from err

    current_sec = 0.0
    assert proc.stdout is not None
    for line in proc.stdout:
        if "=" not in line:
            continue
        key, val = line.strip().split("=", 1)
        if key in ("out_time_us", "out_time_ms"):
            try:
                current_sec = int(val) / 1_000_000
            except ValueError:
                pass
        elif key == "out_time":
            parsed = _parse_ffmpeg_time_to_seconds(val)
            if parsed is not None:
                current_sec = parsed

        if on_progress and key.startswith("out_time"):
            if duration:
                on_progress(min(current_sec, duration), duration, "downloading", False)
            else:
                on_progress(0, 100, "downloading", True)

    if proc.wait() != 0:
        raise DownloadError(f"ffmpeg failed: {video_url}")

    if on_progress:
        if duration:
            on_progress(duration, duration, "saved", False)
        else:
            on_progress(100, 100, "saved", False)


def download_direct(
    video_url: str,
    output_file: Path,
    on_progress: Callable[[float, float, str, bool], None] | None = None,
) -> None:
    req = Request(video_url, headers=HEADERS)
    with urlopen(req, timeout=60, context=SSL_CONTEXT) as resp:  # noqa: S310
        total_raw = resp.getheader("Content-Length")
        total = float(total_raw) if total_raw and total_raw.isdigit() else 0.0
        done = 0.0

        if on_progress:
            if total > 0:
                on_progress(0, total, "starting direct", False)
            else:
                on_progress(0, 100, "starting direct", True)

        with output_file.open("wb") as f:
            while True:
                chunk = resp.read(512 * 1024)
                if not chunk:
                    break
                f.write(chunk)
                done += len(chunk)
                if on_progress:
                    if total > 0:
                        on_progress(done, total, "downloading", False)
                    else:
                        on_progress(0, 100, "downloading", True)

        if on_progress:
            if total > 0:
                on_progress(total, total, "saved", False)
            else:
                on_progress(100, 100, "saved", False)


class DownloadTUI:
    def __init__(self, slots: int, enabled: bool = True) -> None:
        self.enabled = enabled and sys.stdout.isatty()
        self.slots = max(1, slots)
        self._lock = threading.Lock()
        self._last_lines = 0
        self.summary_done = 0
        self.summary_total = 0
        self.summary_fail = 0
        self.rows = [
            {
                "title": "(idle)",
                "done": 0.0,
                "total": 100.0,
                "status": "waiting",
                "indeterminate": False,
            }
            for _ in range(self.slots)
        ]
        self._tick = 0
        if self.enabled:
            sys.stdout.write("\x1b[?25l")
            sys.stdout.flush()

    def set_summary(self, done: int, total: int, fail: int) -> None:
        with self._lock:
            self.summary_done = done
            self.summary_total = total
            self.summary_fail = fail
            self._render_locked()

    def set_row(
        self,
        slot: int,
        *,
        title: str,
        done: float,
        total: float,
        status: str,
        indeterminate: bool,
    ) -> None:
        if not self.enabled:
            return
        with self._lock:
            self.rows[slot] = {
                "title": title,
                "done": max(0.0, done),
                "total": max(1.0, total),
                "status": status,
                "indeterminate": indeterminate,
            }
            self._render_locked()

    def idle_row(self, slot: int) -> None:
        self.set_row(
            slot,
            title="(idle)",
            done=0,
            total=100,
            status="waiting",
            indeterminate=False,
        )

    def close(self) -> None:
        if not self.enabled:
            return
        with self._lock:
            self._render_locked(final=True)
            sys.stdout.write("\x1b[?25h\n")
            sys.stdout.flush()
            self.enabled = False

    def _render_locked(self, final: bool = False) -> None:
        if not self.enabled:
            return
        spinner = "-\\|/"[self._tick % 4]
        self._tick += 1
        bar_w = 24

        lines = [
            f"Progress: {self.summary_done}/{self.summary_total} completed, failed={self.summary_fail}",
            f"Workers: {self.slots}",
        ]
        for i, row in enumerate(self.rows, start=1):
            title = str(row["title"])
            if len(title) > 28:
                title = f"{title[:27]}..."
            done = float(row["done"])
            total = float(row["total"])
            status = str(row["status"])
            if row["indeterminate"]:
                bar = spinner * bar_w
                pct = "  --.-%"
            else:
                ratio = min(1.0, max(0.0, done / total))
                fill = int(ratio * bar_w)
                bar = "#" * fill + "-" * (bar_w - fill)
                pct = f"{ratio * 100:6.2f}%"
            lines.append(f"{i:02d}. {title:<31} [{bar}] {pct} {status}")

        if self._last_lines:
            sys.stdout.write(f"\x1b[{self._last_lines}F")
        for line in lines:
            sys.stdout.write("\x1b[2K")
            sys.stdout.write(line)
            sys.stdout.write("\n")
        for _ in range(max(0, self._last_lines - len(lines))):
            sys.stdout.write("\x1b[2K\n")

        self._last_lines = len(lines)
        if final:
            sys.stdout.write("\x1b[2K")
        sys.stdout.flush()


def pick_output_file(output_dir: Path, base: str, idx: int, count: int) -> Path:
    suffix = f"-{idx + 1}" if count > 1 else ""
    return output_dir / f"{base}{suffix}.mp4"


def download_bookmark(
    item: BookmarkItem,
    output_dir: Path,
    force: bool,
    on_progress: Callable[[float, float, str, bool], None],
) -> int:
    page_html = fetch_text(item.url)
    video_urls = extract_video_urls(page_html, item.url, depth=1)
    if not video_urls:
        raise DownloadError("no video links found")

    base = output_base_name(item)
    saved_count = 0

    for idx, video_url in enumerate(video_urls):
        out_file = pick_output_file(output_dir, base, idx, len(video_urls))
        part_index = idx + 1

        if out_file.exists() and not force:
            on_progress(part_index, len(video_urls), f"part {part_index}/{len(video_urls)} skipped", False)
            continue

        def part_progress(done: float, total: float, status: str, indeterminate: bool) -> None:
            if indeterminate:
                on_progress(idx, len(video_urls), f"part {part_index}/{len(video_urls)} {status}", True)
                return
            ratio = min(1.0, max(0.0, done / max(1.0, total)))
            on_progress(
                idx + ratio,
                len(video_urls),
                f"part {part_index}/{len(video_urls)} {status}",
                False,
            )

        if ".m3u8" in video_url.lower():
            download_m3u8(video_url, out_file, on_progress=part_progress)
        else:
            download_direct(video_url, out_file, on_progress=part_progress)

        saved_count += 1

    on_progress(len(video_urls), len(video_urls), "completed", False)
    return saved_count


def select_with_checkbox(items: list[BookmarkItem]) -> list[BookmarkItem]:
    if not items:
        return []

    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return items

    try:
        import curses
    except Exception:
        return items

    labels = [f"{it.title}  ({it.url})" for it in items]

    def _run(stdscr: "curses._CursesWindow") -> list[int]:
        curses.curs_set(0)
        stdscr.keypad(True)

        cursor = 0
        offset = 0
        selected: set[int] = set()
        all_on = False

        while True:
            h, w = stdscr.getmaxyx()
            rows = ["下载全部"] + labels
            view_h = max(5, h - 4)

            if cursor < offset:
                offset = cursor
            if cursor >= offset + view_h:
                offset = cursor - view_h + 1

            stdscr.erase()
            stdscr.addnstr(0, 0, "选择下载内容: 空格勾选, 回车开始, q退出", w - 1)
            stdscr.addnstr(1, 0, "第一项固定为 下载全部", w - 1)

            for i in range(offset, min(len(rows), offset + view_h)):
                y = 3 + i - offset
                checked = all_on if i == 0 else (i - 1 in selected)
                mark = "[x]" if checked else "[ ]"
                line = f"{mark} {rows[i]}"
                if i == cursor:
                    stdscr.attron(curses.A_REVERSE)
                stdscr.addnstr(y, 0, line, w - 1)
                if i == cursor:
                    stdscr.attroff(curses.A_REVERSE)

            stdscr.refresh()
            key = stdscr.getch()

            if key in (curses.KEY_UP, ord("k")):
                cursor = max(0, cursor - 1)
            elif key in (curses.KEY_DOWN, ord("j")):
                cursor = min(len(rows) - 1, cursor + 1)
            elif key == ord(" "):
                if cursor == 0:
                    all_on = not all_on
                    selected = set(range(len(labels))) if all_on else set()
                else:
                    idx = cursor - 1
                    if all_on:
                        all_on = False
                    if idx in selected:
                        selected.remove(idx)
                    else:
                        selected.add(idx)
            elif key in (10, 13):
                if cursor == 0 or all_on:
                    return list(range(len(labels)))
                return sorted(selected)
            elif key in (ord("q"), 27):
                return []

    chosen = curses.wrapper(_run)
    return [items[i] for i in chosen]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Batch download videos from bookmark HTML")
    parser.add_argument("-i", "--input", default="video-url.html", help="Path to bookmark html")
    parser.add_argument("-o", "--output-dir", default="downloads", help="Output directory")
    parser.add_argument("-t", "--threads", type=int, default=9, help="Max concurrent downloads (1-9)")
    parser.add_argument("--force", action="store_true", help="Overwrite existing files")
    parser.add_argument("--no-tui", action="store_true", help="Disable progress TUI")
    parser.add_argument("--keep-error-log", action="store_true", help="Append to existing error.log")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    input_file = Path(args.input)
    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    if not input_file.exists():
        print(f"Error: input file not found: {input_file}", file=sys.stderr)
        return 1

    items = parse_bookmark_file(input_file)
    if not items:
        print("No valid http/https bookmarks found")
        return 1

    # Fast startup: local-only filtering by existing output filenames.
    pending: list[BookmarkItem] = []
    for item in items:
        if args.force:
            pending.append(item)
            continue
        base = output_base_name(item)
        if not has_downloaded_any(output_dir, base):
            pending.append(item)

    print(f"Bookmarks total: {len(items)}")
    print(f"Pending (not downloaded): {len(pending)}")

    if not pending:
        print("Nothing to download")
        return 0

    selected = select_with_checkbox(pending)
    if not selected:
        print("No item selected")
        return 0

    print(f"Selected items: {len(selected)}")

    logger = ErrorLogger(Path("error.log"), reset=(not args.keep_error_log))
    worker_count = max(1, min(args.threads, 9))
    worker_count = min(worker_count, len(selected))

    done_count = 0
    fail_count = 0
    saved_files = 0
    summary_lock = threading.Lock()

    tui = DownloadTUI(slots=worker_count, enabled=(not args.no_tui))
    tui.set_summary(done=0, total=len(selected), fail=0)

    tasks: queue.Queue[BookmarkItem] = queue.Queue()
    for item in selected:
        tasks.put(item)

    def worker(slot: int) -> int:
        nonlocal done_count, fail_count
        local_saved = 0
        while True:
            try:
                item = tasks.get_nowait()
            except queue.Empty:
                tui.idle_row(slot)
                break

            title = sanitize_filename(item.title)
            tui.set_row(
                slot,
                title=title,
                done=0,
                total=100,
                status="starting",
                indeterminate=True,
            )

            def row_progress(done: float, total: float, status: str, indeterminate: bool) -> None:
                tui.set_row(
                    slot,
                    title=title,
                    done=done,
                    total=total,
                    status=status,
                    indeterminate=indeterminate,
                )

            try:
                local_saved += download_bookmark(item, output_dir, args.force, row_progress)
                with summary_lock:
                    done_count += 1
            except Exception as err:  # noqa: BLE001
                logger.log(item, str(err))
                tui.set_row(
                    slot,
                    title=title,
                    done=100,
                    total=100,
                    status="failed",
                    indeterminate=False,
                )
                with summary_lock:
                    done_count += 1
                    fail_count += 1
            finally:
                with summary_lock:
                    tui.set_summary(done=done_count, total=len(selected), fail=fail_count)
                tasks.task_done()
        return local_saved

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=worker_count) as pool:
            futures = [pool.submit(worker, slot) for slot in range(worker_count)]
            for future in concurrent.futures.as_completed(futures):
                saved_files += future.result()
    finally:
        tui.close()

    print(f"Done. New files: {saved_files}")
    if fail_count > 0:
        print(f"Failed items: {fail_count}. See {Path('error.log').resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
