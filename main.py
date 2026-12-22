"""
7Stream - Android Video Streaming Server
Developed by Salman Sarod
Built with Flet, flet-permission-handler, and aiohttp.
Supports direct Mobile Hotspot (offline) and Wi-Fi Router modes.
"""

import asyncio
import base64
import hashlib
import html
import json
import mimetypes
import os
from pathlib import Path
import re
import socket
import struct
import subprocess
import sys
import threading
import time
from urllib.parse import quote, unquote
import zlib

import aiohttp
from aiohttp import web
import flet as ft
import qrcode

# Optional native Flet permission handler (Android / iOS / Windows / Web)
try:
    import flet_permission_handler as fph
    HAS_FPH = True
except Exception:
    fph = None
    HAS_FPH = False

# Platform-specific Linux/Android socket ioctl for SIOCGIFADDR
try:
    import fcntl
except ImportError:
    fcntl = None

SIOCGIFADDR = 0x8915

# Actual video file extensions ONLY (excludes audio-only & junk files)
VIDEO_EXTENSIONS = {
    ".mp4", ".mkv", ".avi", ".mov", ".webm", ".ts", ".flv", ".m4v",
    ".3gp", ".wmv", ".m2ts", ".vob", ".ogv", ".mpg", ".mpeg", ".m4p",
    ".mp2", ".mpe", ".mpv", ".m2v", ".divx", ".xvid", ".asf", ".rm",
    ".rmvb", ".m3u8",
}

# System / junk directory names to skip during recursive phone video scanning
SKIP_DIR_NAMES = {
    "android", "data", "obb", "lost+found", ".thumbnails", ".cache",
    "cache", "temp", "tmp", "$recycle.bin", "system volume information",
    "node_modules", ".git", "__pycache__",
}

# Comprehensive MIME mappings for mobile and desktop video streaming
EXTRA_MIME_TYPES = {
    ".mp4": "video/mp4",
    ".mkv": "video/x-matroska",
    ".webm": "video/webm",
    ".avi": "video/x-msvideo",
    ".mov": "video/quicktime",
    ".ts": "video/mp2t",
    ".flv": "video/x-flv",
    ".m4v": "video/x-m4v",
    ".3gp": "video/3gpp",
    ".wmv": "video/x-ms-wmv",
    ".mpg": "video/mpeg",
    ".mpeg": "video/mpeg",
    ".m3u": "audio/x-mpegurl",
    ".m3u8": "application/vnd.apple.mpegurl",
    ".vtt": "text/vtt",
}
for _ext, _mime in EXTRA_MIME_TYPES.items():
    mimetypes.add_type(_mime, _ext)


# ============================================================================
# 1. Pure-Python QR Code PNG Generator (Zero Pillow / PIL Dependency)
# ============================================================================
def generate_qr_base64(data: str, scale: int = 6, border: int = 4) -> str:
    """
    Generates a pure-Python, RFC 2083-compliant PNG image of a QR code
    encoded in Base64. Uses only standard library zlib & struct.
    """
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=1,
        border=border,
    )
    qr.add_data(data)
    qr.make(fit=True)
    matrix = qr.get_matrix()

    orig_h = len(matrix)
    orig_w = len(matrix[0]) if orig_h > 0 else 0
    width = orig_w * scale
    height = orig_h * scale

    raw_rows = []
    for row in matrix:
        pixel_row = bytearray()
        for cell in row:
            val = 0 if cell else 255
            pixel_row.extend([val] * scale)
        scanline = b"\x00" + bytes(pixel_row)
        for _ in range(scale):
            raw_rows.append(scanline)

    raw_data = b"".join(raw_rows)
    compressed_data = zlib.compress(raw_data)

    def make_chunk(chunk_type: bytes, chunk_payload: bytes) -> bytes:
        length = struct.pack(">I", len(chunk_payload))
        crc = struct.pack(">I", zlib.crc32(chunk_type + chunk_payload) & 0xFFFFFFFF)
        return length + chunk_type + chunk_payload + crc

    png_bytes = bytearray(b"\x89PNG\r\n\x1a\n")
    ihdr_data = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    png_bytes.extend(make_chunk(b"IHDR", ihdr_data))
    png_bytes.extend(make_chunk(b"IDAT", compressed_data))
    png_bytes.extend(make_chunk(b"IEND", b""))

    return base64.b64encode(png_bytes).decode("ascii")


# ============================================================================
# 2. Offline Network Interface & IP Detection Engine
# ============================================================================
def get_interface_ip_ioctl(ifname: str) -> str | None:
    if not fcntl:
        return None
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        ifname_bytes = ifname[:15].encode("utf-8")
        res = fcntl.ioctl(s.fileno(), SIOCGIFADDR, struct.pack("256s", ifname_bytes))
        ip_bytes = res[20:24]
        s.close()
        ip = socket.inet_ntoa(ip_bytes)
        if ip and not ip.startswith("127."):
            return ip
    except Exception:
        pass
    return None


def get_ips_from_ip_command() -> dict[str, str]:
    ip_map: dict[str, str] = {}
    try:
        output = subprocess.check_output(
            ["ip", "-4", "-o", "addr", "show"],
            stderr=subprocess.DEVNULL,
            timeout=1.5,
        ).decode("utf-8", errors="ignore")
        for line in output.splitlines():
            parts = line.strip().split()
            if len(parts) >= 4:
                ifname = parts[1].split("@")[0]
                ip = parts[3].split("/")[0]
                if not ip.startswith("127."):
                    ip_map[ifname] = ip
    except Exception:
        pass

    if not ip_map:
        try:
            output = subprocess.check_output(
                ["ifconfig"],
                stderr=subprocess.DEVNULL,
                timeout=1.5,
            ).decode("utf-8", errors="ignore")
            current_if = None
            for line in output.splitlines():
                m_if = re.match(r"^([a-zA-Z0-9_\-]+)", line)
                if m_if:
                    current_if = m_if.group(1)
                m_ip = re.search(r"inet (?:addr:)?(\d+\.\d+\.\d+\.\d+)", line)
                if m_ip and current_if and not m_ip.group(1).startswith("127."):
                    ip_map[current_if] = m_ip.group(1)
        except Exception:
            pass

    return ip_map


def get_all_host_ips() -> list[str]:
    ips = []
    try:
        for item in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = item[4][0]
            if ip and not ip.startswith("127.") and ip not in ips:
                ips.append(ip)
    except Exception:
        pass
    try:
        _, _, host_ips = socket.gethostbyname_ex(socket.gethostname())
        for ip in host_ips:
            if ip and not ip.startswith("127.") and ip not in ips:
                ips.append(ip)
    except Exception:
        pass
    for ip in get_ips_from_ip_command().values():
        if ip not in ips:
            ips.append(ip)
    return ips


def get_hotspot_ip() -> str:
    hotspot_interfaces = ["ap0", "swlan0", "wlan1", "rndis0", "wlan0", "tether"]
    for iface in hotspot_interfaces:
        ip = get_interface_ip_ioctl(iface)
        if ip:
            return ip
    cmd_map = get_ips_from_ip_command()
    for iface in hotspot_interfaces:
        if iface in cmd_map:
            return cmd_map[iface]
    for ip in get_all_host_ips():
        if ip.startswith("192.168.43."):
            return ip
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.168.43.255", 1))
        ip = s.getsockname()[0]
        s.close()
        if ip and not ip.startswith("127."):
            return ip
    except Exception:
        pass
    return "192.168.43.1"


def get_wifi_ip() -> str:
    wifi_interfaces = ["wlan0", "eth0", "en0", "wlan1"]
    for iface in wifi_interfaces:
        ip = get_interface_ip_ioctl(iface)
        if ip:
            return ip
    cmd_map = get_ips_from_ip_command()
    for iface in wifi_interfaces:
        if iface in cmd_map:
            return cmd_map[iface]
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        s.close()
        if ip and not ip.startswith("127."):
            return ip
    except Exception:
        pass
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("1.1.1.1", 80))
        ip = s.getsockname()[0]
        s.close()
        if ip and not ip.startswith("127."):
            return ip
    except Exception:
        pass
    all_ips = get_all_host_ips()
    wifi_candidates = [ip for ip in all_ips if not ip.startswith("192.168.43.")]
    if wifi_candidates:
        return wifi_candidates[0]
    if all_ips:
        return all_ips[0]
    return "127.0.0.1"


def detect_ip(mode: str) -> str:
    return get_hotspot_ip() if mode == "hotspot" else get_wifi_ip()


def is_android_device() -> bool:
    return Path("/storage/emulated/0").exists()


def get_default_media_dir() -> str:
    if is_android_device():
        for cand in [
            Path("/storage/emulated/0/Movies"),
            Path("/storage/emulated/0/Download"),
            Path("/storage/emulated/0"),
        ]:
            if cand.exists() and cand.is_dir():
                return str(cand)
        return "/storage/emulated/0"

    home = Path.home()
    for folder_name in ["Videos", "Movies", "Downloads"]:
        cand = home / folder_name
        if cand.exists() and cand.is_dir():
            return str(cand)
    return str(home)


# ============================================================================
# 3. Media Discovery & Metadata Parser
# ============================================================================
POSTER_PALETTES = [
    ("#1e1b4b", "#7c2d12", "#f59e0b"),
    ("#0f172a", "#1e3a8a", "#38bdf8"),
    ("#1a0b2e", "#581c87", "#c084fc"),
    ("#052e16", "#14532d", "#34d399"),
    ("#2a0a18", "#881337", "#fb7185"),
    ("#1c1917", "#44403c", "#fbbf24"),
    ("#082f49", "#155e75", "#22d3ee"),
    ("#171717", "#7f1d1d", "#f87171"),
]


def format_size(bytes_num: int) -> str:
    if bytes_num < 1024:
        return f"{bytes_num} B"
    if bytes_num < 1024 * 1024:
        return f"{bytes_num / 1024:.1f} KB"
    if bytes_num < 1024 * 1024 * 1024:
        return f"{bytes_num / (1024 * 1024):.1f} MB"
    return f"{bytes_num / (1024 * 1024 * 1024):.2f} GB"


def format_short_size(bytes_num: int) -> str:
    if bytes_num >= 1024 * 1024 * 1024:
        return f"{bytes_num / (1024 * 1024 * 1024):.1f} GB"
    if bytes_num >= 1024 * 1024:
        return f"{int(round(bytes_num / (1024 * 1024)))} MB"
    return format_size(bytes_num)


def parse_video_meta(filename: str, size_bytes: int, mtime: float, url_rel: str) -> dict:
    """Extracts clean display title, quality, year, season/episode, and language badges from filename."""
    stem = Path(filename).stem
    ext = Path(filename).suffix.lower().lstrip(".") or "mp4"
    lower = stem.lower()

    # Quality detection
    quality = ""
    if re.search(r"\b(2160p|4k|uhd)\b", lower):
        quality = "4K"
    elif re.search(r"\b(1080p|fhd)\b", lower):
        quality = "1080p"
    elif re.search(r"\b(720p|hdrip|hd)\b", lower):
        quality = "720p"
    elif re.search(r"\b(480p|sd)\b", lower):
        quality = "480p"
    elif re.search(r"\bimax\b", lower):
        quality = "IMAX"
    elif re.search(r"\b(hdcam|camrip|cam)\b", lower):
        quality = "HDCAM"

    # Season / Episode badge
    ep_badge = ""
    m_ep = re.search(r"\b(S\d{1,2}\s*[-–]?\s*(?:E\d{1,3}|S\d{1,2}|EP\s?\d{1,3}))\b", stem, re.IGNORECASE)
    if m_ep:
        ep_badge = re.sub(r"\s+", "", m_ep.group(1)).upper()
    else:
        m_s = re.search(r"\b(S\d{2})\b", stem, re.IGNORECASE)
        if m_s:
            ep_badge = m_s.group(1).upper()

    # Year detection
    m_yr = re.search(r"\b((?:19|20)\d{2})\b", stem)
    year = m_yr.group(1) if m_yr else time.strftime("%Y", time.localtime(mtime)) if mtime else ""

    # Language chips
    lang_map = [
        ("hindi", "HI"), ("hin", "HI"),
        ("english", "EN"), ("eng", "EN"),
        ("tamil", "TA"), ("tam", "TA"),
        ("telugu", "TE"), ("tel", "TE"),
        ("malayalam", "ML"), ("mal", "ML"),
        ("kannada", "KN"), ("kan", "KN"),
        ("korean", "KO"), ("japanese", "JA"),
        ("spanish", "ES"), ("french", "FR"),
        ("gujarati", "GU"), ("punjabi", "PA"),
        ("dual", "DUAL"),
    ]
    langs = []
    for kw, code in lang_map:
        if re.search(rf"\b{kw}\b", lower) and code not in langs:
            langs.append(code)
        if len(langs) >= 4:
            break

    # Clean display title
    clean_title = re.sub(r"[\._]+", " ", stem)
    clean_title = re.sub(
        r"\b(2160p|1080p|720p|480p|4k|uhd|web-?dl|webrip|bluray|brrip|hdrip|dvdrip|x264|x265|hevc|h\.?264|h\.?265|aac|ac3|ddp5\.1|10bit|dual\s*audio)\b.*$",
        "",
        clean_title,
        flags=re.IGNORECASE,
    ).strip(" -–_()[]")
    if not clean_title or len(clean_title) < 2:
        clean_title = re.sub(r"[\._]+", " ", stem).strip()

    # Poster color palette (deterministic from filename)
    digest = int(hashlib.md5(url_rel.encode("utf-8", errors="ignore")).hexdigest()[:8], 16)
    c1, c2, c3 = POSTER_PALETTES[digest % len(POSTER_PALETTES)]
    words = [w[0].upper() for w in re.findall(r"[A-Za-z0-9]+", clean_title)[:2]]
    initials = "".join(words) if words else "7S"

    parent_rel = str(Path(url_rel).parent).replace("\\", "/")
    folder_name = Path(parent_rel).name if parent_rel and parent_rel != "." else "Videos"

    return {
        "filename": filename,
        "title": clean_title,
        "ext": ext.upper(),
        "quality": quality,
        "quality_color": (
            "#0284c7" if quality in ("4K", "IMAX")
            else "#16a34a" if quality == "1080p"
            else "#d97706" if quality in ("720p", "HDCAM")
            else "#dc2626" if size_bytes >= 1024 * 1024 * 1024
            else "#334155"
        ),
        "ep_badge": ep_badge,
        "year": year,
        "langs": langs,
        "size": size_bytes,
        "size_str": format_size(size_bytes),
        "size_short": format_short_size(size_bytes),
        "mtime": mtime,
        "mtime_str": time.strftime("%Y-%m-%d %H:%M", time.localtime(mtime)) if mtime else "",
        "url_rel": url_rel,
        "folder": folder_name,
        "folder_rel": "" if parent_rel == "." else parent_rel,
        "c1": c1,
        "c2": c2,
        "c3": c3,
        "initials": initials,
    }


def srt_to_vtt(srt_content: str) -> str:
    lines = ["WEBVTT", ""]
    cleaned = re.sub(r"(\d{2}:\d{2}:\d{2}),(\d{3})", r"\1.\2", srt_content)
    lines.append(cleaned)
    return "\n".join(lines)


def scan_videos_recursive(base_dir: Path, selected_videos: set[str] | None = None, max_depth: int = 5) -> list[dict]:
    """Recursively scans ONLY actual video files, skipping hidden and Android system/junk folders."""
    results = []
    if not base_dir or not base_dir.exists():
        return results

    base_resolved = base_dir.resolve()
    base_parts = len(base_resolved.parts)

    try:
        for root, dirs, files in os.walk(base_resolved, topdown=True, followlinks=False):
            current_depth = len(Path(root).parts) - base_parts
            if current_depth >= max_depth:
                dirs[:] = []
            else:
                dirs[:] = sorted(
                    d for d in dirs
                    if not d.startswith(".") and d.lower() not in SKIP_DIR_NAMES
                )
            for fname in sorted(files):
                if fname.startswith("."):
                    continue
                ext = Path(fname).suffix.lower()
                if ext not in VIDEO_EXTENSIONS:
                    continue
                full_p = Path(root) / fname
                try:
                    rel = full_p.relative_to(base_resolved)
                    url_rel = str(rel).replace("\\", "/")
                    if selected_videos is not None and url_rel not in selected_videos:
                        continue
                    stat = full_p.stat()
                    results.append(parse_video_meta(fname, stat.st_size, stat.st_mtime, url_rel))
                except Exception:
                    continue
    except Exception:
        pass
    return results


def count_videos_in_dir(d_path: Path) -> int:
    return len(scan_videos_recursive(d_path))


# ============================================================================
# 4. Android WakeLock (Safe No-Op when pyjnius is absent)
# ============================================================================
class AndroidWakeLockManager:
    def __init__(self):
        self.wake_lock = None
        self.wifi_lock = None

    def _get_app(self):
        try:
            from jnius import autoclass
            try:
                ActivityThread = autoclass("android.app.ActivityThread")
                app = ActivityThread.currentApplication()
                if app:
                    return app
            except Exception:
                pass
            for act_class in [
                "org.kivy.android.PythonActivity",
                "com.salmansarod.sevenstream.MainActivity",
                "com.sevenstream.app.MainActivity",
                "io.flutter.embedding.android.FlutterActivity",
            ]:
                try:
                    act = autoclass(act_class).mActivity
                    if act:
                        return act
                except Exception:
                    pass
        except Exception:
            pass
        return None

    def acquire(self):
        try:
            app = self._get_app()
            if app:
                from jnius import autoclass
                Context = autoclass("android.content.Context")
                try:
                    pm = app.getSystemService(Context.POWER_SERVICE)
                    self.wake_lock = pm.newWakeLock(1, "7Stream::BackgroundStreaming")
                    if self.wake_lock and not self.wake_lock.isHeld():
                        self.wake_lock.acquire()
                except Exception:
                    pass
                try:
                    wm = app.getSystemService(Context.WIFI_SERVICE)
                    self.wifi_lock = wm.createWifiLock(3, "7Stream::WifiLock")
                    if self.wifi_lock and not self.wifi_lock.isHeld():
                        self.wifi_lock.acquire()
                except Exception:
                    pass
        except Exception:
            pass

    def release(self):
        try:
            if self.wake_lock and hasattr(self.wake_lock, "isHeld") and self.wake_lock.isHeld():
                self.wake_lock.release()
        except Exception:
            pass
        self.wake_lock = None
        try:
            if self.wifi_lock and hasattr(self.wifi_lock, "isHeld") and self.wifi_lock.isHeld():
                self.wifi_lock.release()
        except Exception:
            pass
        self.wifi_lock = None


# ============================================================================
# 5. HDPlay4u-Inspired Offline Web UI (Catalog + Dedicated Watch Page Player)
# ============================================================================
COMMON_CSS = """
    :root {
        --bg: #0a0c12;
        --bg-elev: #0f131d;
        --surface: #131722;
        --surface-2: #191f2e;
        --border: #1f273a;
        --border-hi: #33405c;
        --accent: #f59e0b;
        --accent-hi: #fbbf24;
        --brand-red: #ef4444;
        --text: #f4f6fb;
        --muted: #8b95ad;
        --green: #10b981;
        --blue: #38bdf8;
        --rail-w: 60px;
        --header-h: 62px;
    }
    * { box-sizing: border-box; margin: 0; padding: 0; }
    html, body {
        background: var(--bg);
        color: var(--text);
        font-family: "Inter", "Segoe UI", system-ui, -apple-system, Roboto, sans-serif;
        min-height: 100vh;
        overflow-x: hidden;
    }
    a { color: inherit; text-decoration: none; }
    button { font-family: inherit; cursor: pointer; }

    /* Top Header */
    .topbar {
        position: fixed; top: 0; left: 0; right: 0; height: var(--header-h);
        background: rgba(10, 12, 18, 0.94);
        backdrop-filter: blur(12px);
        border-bottom: 1px solid var(--border);
        display: flex; align-items: center; gap: 16px;
        padding: 0 18px 0 12px; z-index: 60;
    }
    .menu-btn {
        width: 38px; height: 38px; border-radius: 10px;
        background: transparent; border: none; color: var(--muted);
        display: flex; align-items: center; justify-content: center;
        flex-shrink: 0; transition: all .18s;
    }
    .menu-btn:hover { background: var(--surface-2); color: #fff; }
    .brand {
        display: flex; align-items: center; gap: 2px;
        font-weight: 900; font-size: 1.25rem; letter-spacing: -0.04em;
        white-space: nowrap; flex-shrink: 0;
        padding: 2px 8px;
        border-left: 2px solid var(--brand-red);
        border-right: 2px solid var(--accent);
        border-radius: 4px;
    }
    .brand .b-red { color: var(--brand-red); }
    .brand .b-white { color: #ffffff; }
    .brand .b-amber { color: var(--accent); }

    .search-wrap {
        flex: 1; max-width: 680px; margin: 0 auto; position: relative;
    }
    .search-input {
        width: 100%; height: 42px;
        background: var(--surface); border: 1px solid var(--border);
        border-radius: 999px; color: #fff;
        padding: 0 46px 0 42px; font-size: 0.92rem; outline: none;
        transition: border-color .18s, background .18s;
    }
    .search-input::placeholder { color: var(--muted); }
    .search-input:focus { border-color: var(--accent); background: var(--surface-2); }
    .search-ic {
        position: absolute; left: 15px; top: 50%; transform: translateY(-50%);
        color: var(--muted); pointer-events: none; display: flex;
    }
    .search-kbd {
        position: absolute; right: 14px; top: 50%; transform: translateY(-50%);
        background: var(--surface-2); border: 1px solid var(--border-hi);
        color: var(--muted); font-size: 0.72rem; font-weight: 700;
        padding: 2px 7px; border-radius: 6px; pointer-events: none;
    }
    .header-cta {
        display: inline-flex; align-items: center; gap: 7px;
        background: var(--accent); color: #111;
        font-weight: 800; font-size: 0.82rem;
        padding: 9px 15px; border-radius: 999px;
        white-space: nowrap; flex-shrink: 0; border: none;
        transition: transform .15s, background .15s;
    }
    .header-cta:hover { background: var(--accent-hi); transform: translateY(-1px); }

    /* Left Slim Icon Rail */
    .rail {
        position: fixed; top: var(--header-h); left: 0; bottom: 0;
        width: var(--rail-w); background: var(--bg-elev);
        border-right: 1px solid var(--border);
        display: flex; flex-direction: column; padding: 12px 9px; gap: 6px;
        z-index: 55; overflow: hidden; transition: width .22s ease;
    }
    .rail.expanded { width: 210px; box-shadow: 8px 0 32px rgba(0,0,0,0.55); }
    .rail-item {
        display: flex; align-items: center; gap: 13px;
        height: 42px; padding: 0 10px; border-radius: 12px;
        color: var(--muted); font-size: 0.88rem; font-weight: 600;
        white-space: nowrap; transition: all .16s;
        flex-shrink: 0; border: none; background: transparent; text-align: left;
    }
    .rail-item svg { width: 20px; height: 20px; flex-shrink: 0; }
    .rail-item:hover { background: var(--surface-2); color: #fff; }
    .rail-item.active {
        background: var(--accent); color: #111; font-weight: 800;
        box-shadow: 0 4px 16px rgba(245, 158, 11, 0.35);
    }
    .rail-sep { height: 1px; background: var(--border); margin: 8px 4px; flex-shrink: 0; }
    .rail-label { opacity: 0; transition: opacity .15s; overflow: hidden; }
    .rail.expanded .rail-label { opacity: 1; }
    .rail-backdrop {
        display: none; position: fixed; inset: var(--header-h) 0 0 0;
        background: rgba(0,0,0,0.6); z-index: 50;
    }
    .rail-backdrop.show { display: block; }

    /* Main Shell */
    .shell {
        margin-top: var(--header-h);
        margin-left: var(--rail-w);
        padding: 18px 24px 36px;
        min-height: calc(100vh - var(--header-h));
        display: flex; flex-direction: column;
    }

    /* Filter Pill Bar */
    .pill-bar {
        display: flex; align-items: center; gap: 8px;
        overflow-x: auto; padding-bottom: 10px; margin-bottom: 14px;
        scrollbar-width: none;
    }
    .pill-bar::-webkit-scrollbar { display: none; }
    .pill {
        background: var(--surface); border: 1px solid var(--border);
        color: #cbd5e1; padding: 7px 15px; border-radius: 999px;
        font-size: 0.82rem; font-weight: 600; white-space: nowrap;
        flex-shrink: 0; transition: all .15s;
    }
    .pill:hover { border-color: var(--border-hi); color: #fff; background: var(--surface-2); }
    .pill.active {
        background: var(--accent); color: #111; border-color: var(--accent); font-weight: 800;
    }
    .pill-div {
        width: 1px; height: 22px; background: var(--border); flex-shrink: 0; margin: 0 2px;
    }

    /* Section Headers */
    .sec-head {
        display: flex; align-items: baseline; justify-content: space-between;
        margin: 8px 0 14px; gap: 12px;
    }
    .sec-title {
        font-size: 1.28rem; font-weight: 800; letter-spacing: -0.02em; color: #fff;
    }
    .sec-title.sm { font-size: 1rem; color: #e2e8f0; }
    .sec-count { font-size: 0.84rem; color: var(--muted); font-weight: 600; }

    /* Recent 16:9 Strip */
    .recent-strip {
        display: grid;
        grid-template-columns: repeat(auto-fill, minmax(220px, 1fr));
        gap: 14px; margin-bottom: 24px;
    }
    .wide-card {
        display: block; transition: transform .18s ease;
    }
    .wide-card:hover { transform: translateY(-2px); }
    .wide-thumb {
        position: relative; width: 100%; aspect-ratio: 16 / 9;
        border-radius: 12px; overflow: hidden;
        border: 1px solid var(--border);
        background: #141926;
    }
    .wide-card:hover .wide-thumb { border-color: var(--accent); }
    .wide-title {
        margin-top: 7px; font-size: 0.88rem; font-weight: 700;
        color: #f4f6fb; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
    }

    /* 2:3 Portrait Poster Grid */
    .poster-grid {
        display: grid;
        grid-template-columns: repeat(6, minmax(0, 1fr));
        gap: 16px;
    }
    .p-card {
        display: flex; flex-direction: column; min-width: 0;
    }
    .p-poster {
        position: relative; width: 100%; aspect-ratio: 2 / 3;
        border-radius: 12px; overflow: hidden;
        border: 1px solid var(--border);
        background: #131722;
        display: block;
        transition: border-color .18s, box-shadow .18s;
    }
    .p-card:hover .p-poster {
        border-color: var(--accent);
        box-shadow: 0 10px 28px rgba(0, 0, 0, 0.55);
    }

    /* Art Backdrop inside Poster / Thumbnails */
    .art-bg {
        position: absolute; inset: 0;
        display: flex; flex-direction: column; align-items: center; justify-content: center;
        padding: 16px; text-align: center; overflow: hidden;
    }
    .art-bg::before {
        content: ""; position: absolute; inset: 0;
        background:
            radial-gradient(circle at 80% 15%, rgba(255,255,255,0.16), transparent 45%),
            linear-gradient(180deg, rgba(0,0,0,0.08) 0%, rgba(0,0,0,0.35) 55%, rgba(0,0,0,0.88) 100%);
        pointer-events: none;
    }
    .art-monogram {
        position: relative; z-index: 1;
        font-size: 2.8rem; font-weight: 900; letter-spacing: -0.05em;
        color: rgba(255,255,255,0.92); text-shadow: 0 6px 24px rgba(0,0,0,0.55);
        line-height: 1;
    }
    .art-name {
        position: relative; z-index: 1; margin-top: 10px;
        font-size: 0.78rem; font-weight: 700; color: rgba(255,255,255,0.82);
        display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical;
        overflow: hidden; line-height: 1.25;
    }
    .thumb-frame {
        position: absolute; inset: 0; width: 100%; height: 100%;
        object-fit: cover; z-index: 1; opacity: 0; transition: opacity .35s ease;
    }
    .thumb-frame.ready { opacity: 1; }
    .scrim-bot {
        position: absolute; left: 0; right: 0; bottom: 0; height: 55%;
        background: linear-gradient(180deg, transparent 0%, rgba(8,10,16,0.92) 100%);
        z-index: 2; pointer-events: none;
    }

    /* Overlay Badges on Cards */
    .ov-tl {
        position: absolute; top: 8px; left: 8px; z-index: 3;
        background: #0284c7; color: #fff;
        font-size: 0.64rem; font-weight: 800; letter-spacing: 0.04em;
        padding: 3px 6px; border-radius: 5px; text-transform: uppercase;
    }
    .ov-tr {
        position: absolute; top: 8px; right: 8px; z-index: 3;
        color: #fff; font-size: 0.64rem; font-weight: 800;
        padding: 3px 7px; border-radius: 5px;
    }
    .ov-bl {
        position: absolute; left: 8px; right: 8px; bottom: 8px; z-index: 3;
        display: flex; flex-direction: column; gap: 4px; align-items: flex-start;
    }
    .ov-ep {
        background: var(--accent); color: #111;
        font-size: 0.62rem; font-weight: 900; padding: 2px 6px; border-radius: 4px;
        max-width: 100%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
    }
    .ov-chips { display: flex; flex-wrap: wrap; gap: 3px; }
    .chip-dark {
        background: rgba(10, 12, 18, 0.82); color: #f1f5f9;
        border: 1px solid rgba(255,255,255,0.16);
        font-size: 0.59rem; font-weight: 800; padding: 2px 5px; border-radius: 4px;
        letter-spacing: 0.03em;
    }
    .ov-br {
        position: absolute; right: 7px; bottom: 7px; z-index: 3;
        background: rgba(0,0,0,0.82); color: #fff;
        font-size: 0.66rem; font-weight: 700; padding: 2px 6px; border-radius: 5px;
    }

    /* Hover Play Circle */
    .hover-play {
        position: absolute; inset: 0; z-index: 4;
        display: flex; align-items: center; justify-content: center;
        background: rgba(0,0,0,0.38); opacity: 0; transition: opacity .18s;
    }
    .p-poster:hover .hover-play, .wide-thumb:hover .hover-play { opacity: 1; }
    .hover-play-btn {
        width: 50px; height: 50px; border-radius: 50%;
        background: var(--accent); color: #111;
        display: flex; align-items: center; justify-content: center;
        box-shadow: 0 6px 22px rgba(245,158,11,0.5);
    }

    /* Below-Card Metadata & Quick Actions */
    .p-meta { padding-top: 8px; }
    .p-title {
        font-size: 0.88rem; font-weight: 700; color: #f4f6fb;
        white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
    }
    .p-sub {
        margin-top: 2px; font-size: 0.76rem; color: var(--muted);
        white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
    }
    .p-actions {
        margin-top: 7px; display: flex; gap: 5px; align-items: center;
    }
    .mini-btn {
        height: 26px; padding: 0 8px; border-radius: 6px;
        background: var(--surface); border: 1px solid var(--border);
        color: #cbd5e1; font-size: 0.69rem; font-weight: 700;
        display: inline-flex; align-items: center; justify-content: center; gap: 3px;
        transition: all .15s;
    }
    .mini-btn:hover { background: var(--surface-2); color: #fff; border-color: var(--border-hi); }
    .mini-btn.vlc { color: #fb923c; border-color: rgba(249,115,22,0.35); background: rgba(249,115,22,0.1); }
    .mini-btn.vlc:hover { background: rgba(249,115,22,0.25); color: #ffedd5; }
    .mini-btn.play { background: var(--accent); color: #111; border-color: var(--accent); flex: 1; }
    .mini-btn.play:hover { background: var(--accent-hi); }
    .mini-btn.saved { color: var(--accent); border-color: rgba(245,158,11,0.5); }

    /* Pagination */
    .pager {
        display: flex; align-items: center; justify-content: center;
        gap: 8px; margin: 28px 0 12px; flex-wrap: wrap;
    }
    .pg-btn {
        min-width: 36px; height: 36px; padding: 0 12px;
        border-radius: 999px; background: var(--surface);
        border: 1px solid var(--border); color: #cbd5e1;
        font-size: 0.84rem; font-weight: 700;
        display: inline-flex; align-items: center; justify-content: center;
        transition: all .15s;
    }
    .pg-btn:hover:not(:disabled) { border-color: var(--border-hi); color: #fff; }
    .pg-btn.active { background: var(--accent); border-color: var(--accent); color: #111; }
    .pg-btn:disabled { opacity: 0.35; cursor: default; }

    /* Empty State */
    .empty-box {
        background: var(--surface); border: 1px dashed var(--border-hi);
        border-radius: 16px; padding: 48px 20px; text-align: center;
        color: var(--muted); line-height: 1.7;
    }
    .empty-box h3 { color: #fff; margin-bottom: 6px; font-size: 1.05rem; }

    /* Footer */
    footer.site-foot {
        margin-top: auto; padding-top: 22px;
        border-top: 1px solid var(--border);
        display: flex; align-items: center; justify-content: space-between;
        gap: 14px; flex-wrap: wrap; font-size: 0.8rem; color: var(--muted);
    }
    .foot-badges { display: flex; gap: 8px; flex-wrap: wrap; }
    .foot-badge {
        background: var(--surface); border: 1px solid var(--border);
        padding: 4px 10px; border-radius: 999px; font-size: 0.74rem; color: #cbd5e1;
    }

    /* VLC Helper Modal */
    .modal-bg {
        display: none; position: fixed; inset: 0;
        background: rgba(0, 0, 0, 0.78); backdrop-filter: blur(6px);
        z-index: 120; align-items: center; justify-content: center; padding: 18px;
    }
    .modal-bg.open { display: flex; }
    .vlc-card {
        background: var(--surface); border: 1px solid var(--border-hi);
        border-radius: 16px; max-width: 460px; width: 100%; padding: 22px;
        box-shadow: 0 20px 60px rgba(0,0,0,0.75);
    }
    .vlc-head {
        display: flex; align-items: center; justify-content: space-between; margin-bottom: 12px;
    }
    .vlc-title { font-size: 1.05rem; font-weight: 800; color: #fff; display: flex; align-items: center; gap: 8px; }
    .vlc-close {
        background: var(--surface-2); border: 1px solid var(--border);
        color: var(--muted); width: 32px; height: 32px; border-radius: 8px; font-size: 18px;
    }
    .vlc-close:hover { color: #fff; }
    .vlc-name {
        font-size: 0.84rem; color: var(--accent); font-weight: 700;
        margin-bottom: 10px; word-break: break-word;
    }
    .vlc-note { font-size: 0.82rem; color: #cbd5e1; line-height: 1.5; margin-bottom: 14px; }
    .vlc-btns { display: flex; flex-direction: column; gap: 8px; }
    .vlc-action {
        height: 40px; border-radius: 10px; border: 1px solid var(--border);
        background: var(--surface-2); color: #fff; font-weight: 700; font-size: 0.85rem;
        display: flex; align-items: center; justify-content: center; gap: 8px;
    }
    .vlc-action.primary { background: #f97316; border-color: #f97316; color: #111; }
    .vlc-action.primary:hover { background: #fb923c; }
    .vlc-action:hover { border-color: var(--border-hi); }

    /* Toast */
    .toast {
        position: fixed; bottom: 24px; left: 50%;
        transform: translateX(-50%) translateY(90px);
        background: #182032; border: 1px solid var(--accent);
        color: #fff; font-size: 0.84rem; font-weight: 700;
        padding: 10px 20px; border-radius: 999px;
        opacity: 0; transition: all .25s ease; z-index: 200;
        box-shadow: 0 10px 30px rgba(0,0,0,0.6);
        max-width: 90vw; text-align: center;
    }
    .toast.show { opacity: 1; transform: translateX(-50%) translateY(0); }

    /* Responsive Breakpoints */
    @media (max-width: 1280px) {
        .poster-grid { grid-template-columns: repeat(5, minmax(0, 1fr)); }
    }
    @media (max-width: 1040px) {
        .poster-grid { grid-template-columns: repeat(4, minmax(0, 1fr)); }
    }
    @media (max-width: 860px) {
        .rail {
            transform: translateX(-100%); width: 220px;
            transition: transform .22s ease;
        }
        .rail.expanded { transform: translateX(0); }
        .rail .rail-label { opacity: 1; }
        .shell { margin-left: 0; padding: 14px 14px 32px; }
        .search-kbd { display: none; }
        .header-cta span.cta-txt { display: none; }
        .poster-grid { grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 12px; }
    }
    @media (max-width: 540px) {
        .topbar { gap: 8px; padding: 0 10px; }
        .brand { font-size: 1.05rem; }
        .search-input { height: 38px; font-size: 0.82rem; padding: 0 14px 0 36px; }
        .poster-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; }
        .recent-strip { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; }
    }
"""

ICONS_SVG = {
    "menu": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"><path d="M4 6h16M4 12h16M4 18h16"/></svg>',
    "home": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 10.5L12 3l9 7.5"/><path d="M5 10v9a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1v-9"/></svg>',
    "clock": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></svg>',
    "film": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="16" rx="2"/><path d="M7 4v16M17 4v16M3 12h18"/></svg>',
    "folder": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/></svg>',
    "bookmark": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M6 4h12a1 1 0 0 1 1 1v15l-7-4-7 4V5a1 1 0 0 1 1-1z"/></svg>',
    "playlist": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M4 6h12M4 12h12M4 18h8"/><path d="M17 13l5 3-5 3z"/></svg>',
    "search": '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"><circle cx="11" cy="11" r="7"/><path d="M20 20l-3.5-3.5"/></svg>',
    "play": '<svg width="20" height="20" viewBox="0 0 24 24" fill="currentColor"><path d="M7 4v16l13-8z"/></svg>',
    "pause": '<svg width="20" height="20" viewBox="0 0 24 24" fill="currentColor"><rect x="6" y="4" width="4" height="16" rx="1"/><rect x="14" y="4" width="4" height="16" rx="1"/></svg>',
    "back": '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M15 18l-6-6 6-6"/></svg>',
    "share": '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><circle cx="18" cy="5" r="3"/><circle cx="6" cy="12" r="3"/><circle cx="18" cy="19" r="3"/><path d="M8.6 13.5l6.8 4M15.4 6.5l-6.8 4"/></svg>',
    "lock": '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><rect x="4" y="11" width="16" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 8 0v4"/></svg>',
    "vol": '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round"><path d="M11 5L6 9H2v6h4l5 4z"/><path d="M15.5 8.5a5 5 0 0 1 0 7M19 5a9.5 9.5 0 0 1 0 14"/></svg>',
    "mute": '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round"><path d="M11 5L6 9H2v6h4l5 4z"/><path d="M22 9l-6 6M16 9l6 6"/></svg>',
    "pip": '<svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="4" width="20" height="16" rx="2"/><rect x="11" y="11" width="8" height="6" rx="1" fill="currentColor"/></svg>',
    "fit": '<svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="5" width="18" height="14" rx="2"/><path d="M7 9h4M7 9v4M17 15h-4M17 15v-4"/></svg>',
    "fs": '<svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 9V4h5M20 9V4h-5M4 15v5h5M20 15v5h-5"/></svg>',
    "mic": '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="2" width="6" height="12" rx="3"/><path d="M5 10a7 7 0 0 0 14 0M12 17v5M8 22h8"/></svg>',
    "cc": '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="5" width="20" height="14" rx="2"/><path d="M10 10a2 2 0 1 0 0 4M17 10a2 2 0 1 0 0 4"/></svg>',
    "dl": '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3v12m0 0l-4-4m4 4l4-4M4 19h16"/></svg>',
    "back10": '<svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 12a9 9 0 1 0 3-6.7L3 8"/><path d="M3 3v5h5"/></svg>',
    "fwd10": '<svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12a9 9 0 1 1-3-6.7L21 8"/><path d="M21 3v5h-5"/></svg>',
}


def render_shell_chrome(active_nav: str, search_val: str = "", is_watch: bool = False) -> tuple[str, str, str]:
    def nav_cls(key: str) -> str:
        return "rail-item active" if active_nav == key else "rail-item"

    header = f"""
    <header class="topbar">
        <button class="menu-btn" onclick="toggleRail()" title="Toggle menu" aria-label="Menu">{ICONS_SVG['menu']}</button>
        <a href="/" class="brand" title="7Stream Home">
            <span class="b-red">7</span><span class="b-white">STREAM</span><span class="b-amber">4u</span>
        </a>
        <form class="search-wrap" action="/" method="get" onsubmit="return onGlobalSearch(event)">
            <span class="search-ic">{ICONS_SVG['search']}</span>
            <input type="text" id="globalSearch" name="q" class="search-input"
                   value="{html.escape(search_val)}"
                   placeholder="Search movies, videos, folders, MP4, MKV..."
                   oninput="if(typeof applyCatalogFilter==='function') applyCatalogFilter();">
            <span class="search-kbd">/</span>
        </form>
        <a href="/playlist.m3u" class="header-cta" title="Download full VLC playlist (.m3u)">
            {ICONS_SVG['playlist']} <span class="cta-txt">VLC Playlist</span>
        </a>
    </header>
    <nav class="rail" id="sideRail">
        <a href="/?tab=home" class="{nav_cls('home')}" title="Home">{ICONS_SVG['home']}<span class="rail-label">Home</span></a>
        <a href="/?tab=latest" class="{nav_cls('latest')}" title="Latest">{ICONS_SVG['clock']}<span class="rail-label">Latest</span></a>
        <a href="/?tab=home" class="{nav_cls('movies')}" title="All Videos">{ICONS_SVG['film']}<span class="rail-label">All Videos</span></a>
        <a href="/?tab=folders" class="{nav_cls('folders')}" title="Folders">{ICONS_SVG['folder']}<span class="rail-label">Folders</span></a>
        <a href="/?tab=watchlist" class="{nav_cls('watchlist')}" title="Watchlist">{ICONS_SVG['bookmark']}<span class="rail-label">Watchlist</span></a>
        <div class="rail-sep"></div>
        <a href="/playlist.m3u" class="rail-item" title="VLC .m3u Playlist">{ICONS_SVG['playlist']}<span class="rail-label">Open in VLC</span></a>
    </nav>
    <div class="rail-backdrop" id="railBackdrop" onclick="toggleRail()"></div>
    """

    vlc_modal = """
    <div class="modal-bg" id="vlcModal" onclick="if(event.target===this) closeVlcModal()">
        <div class="vlc-card">
            <div class="vlc-head">
                <div class="vlc-title">🎬 Open in VLC Media Player</div>
                <button class="vlc-close" onclick="closeVlcModal()">&times;</button>
            </div>
            <div class="vlc-name" id="vlcFileName"></div>
            <div class="vlc-note" id="vlcNote">
                A tiny <b>.m3u playlist</b> was downloaded! Click it in your browser downloads to open directly in VLC with full multi-audio &amp; embedded subtitles.
            </div>
            <div class="vlc-btns">
                <a class="vlc-action primary" id="vlcM3uDownload" href="#">📥 Download .m3u for VLC</a>
                <a class="vlc-action" id="vlcProtoLink" href="#">🚀 Try vlc:// Direct Launch</a>
                <button class="vlc-action" type="button" onclick="copyText(window._lastVlcStreamUrl || '')">🔗 Copy Direct Stream Link (Ctrl+N in VLC)</button>
            </div>
        </div>
    </div>
    <div class="toast" id="toast">Done!</div>
    """

    footer = """
    <footer class="site-foot">
        <div>
            <strong style="color:#fff;letter-spacing:-0.02em;">7STREAM</strong>
            &bull; &copy; 2026 Developed by <strong style="color:var(--accent);">Salman Sarod</strong>
        </div>
        <div class="foot-badges">
            <span class="foot-badge">100% Offline LAN &amp; Hotspot</span>
            <span class="foot-badge">HTTP 206 Seeking</span>
            <span class="foot-badge">Zero Ads</span>
        </div>
    </footer>
    """
    return header, vlc_modal, footer


COMMON_JS = """
    function toggleRail() {
        const rail = document.getElementById("sideRail");
        const bd = document.getElementById("railBackdrop");
        const open = rail.classList.toggle("expanded");
        bd.classList.toggle("show", open && window.innerWidth <= 860);
    }

    function onGlobalSearch(e) {
        if (typeof applyCatalogFilter === "function") {
            e.preventDefault();
            applyCatalogFilter();
            return false;
        }
        return true;
    }

    document.addEventListener("keydown", (e) => {
        const tag = (e.target && e.target.tagName) ? e.target.tagName.toLowerCase() : "";
        if (e.key === "/" && tag !== "input" && tag !== "textarea") {
            const s = document.getElementById("globalSearch");
            if (s) { e.preventDefault(); s.focus(); s.select(); }
        }
        if (e.key === "Escape") {
            closeVlcModal();
            if (typeof closeAllPopovers === "function") closeAllPopovers();
        }
    });

    function showToast(msg) {
        const t = document.getElementById("toast");
        if (!t) return;
        t.innerText = msg;
        t.classList.add("show");
        clearTimeout(window._toastTimer);
        window._toastTimer = setTimeout(() => t.classList.remove("show"), 2600);
    }

    function copyText(text) {
        if (!text) return;
        if (navigator.clipboard && navigator.clipboard.writeText) {
            navigator.clipboard.writeText(text).then(() => {
                showToast("Stream link copied!");
            }).catch(() => fallbackCopy(text));
        } else {
            fallbackCopy(text);
        }
    }

    function fallbackCopy(text) {
        let ok = false;
        try {
            const ta = document.createElement("textarea");
            ta.value = text;
            ta.setAttribute("readonly", "");
            ta.style.position = "fixed";
            ta.style.opacity = "0";
            ta.style.left = "-9999px";
            document.body.appendChild(ta);
            ta.focus(); ta.select();
            ok = document.execCommand("copy");
            document.body.removeChild(ta);
        } catch (err) { ok = false; }
        if (ok) showToast("Stream link copied!");
        else window.prompt("Copy Stream URL:", text);
    }

    function openVlcHelper(streamUrl, m3uUrl, title) {
        window._lastVlcStreamUrl = streamUrl;
        const isAndroid = /Android/i.test(navigator.userAgent);
        const clean = streamUrl.replace(/^https?:\\/\\//, "");
        const vlcUri = "vlc://" + streamUrl;
        if (isAndroid) {
            const intentUrl = "intent://" + clean + "#Intent;scheme=http;package=org.videolan.vlc;type=video/*;end";
            window.location.href = intentUrl;
            showToast("Opening VLC App...");
            setTimeout(() => { window.location.href = vlcUri; }, 1200);
            return;
        }
        // Desktop / Laptop: trigger immediate .m3u download + show sleek helper dialog
        const m3uLink = document.getElementById("vlcM3uDownload");
        const protoLink = document.getElementById("vlcProtoLink");
        const nameEl = document.getElementById("vlcFileName");
        if (nameEl) nameEl.innerText = title || "Video";
        if (m3uLink) m3uLink.href = m3uUrl;
        if (protoLink) protoLink.href = vlcUri;
        const a = document.createElement("a");
        a.href = m3uUrl;
        a.download = "";
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
        document.getElementById("vlcModal").classList.add("open");
        showToast("Downloading .m3u for VLC...");
    }

    function closeVlcModal() {
        const m = document.getElementById("vlcModal");
        if (m) m.classList.remove("open");
    }

    function getWatchlist() {
        try { return JSON.parse(localStorage.getItem("7s_watchlist") || "[]"); }
        catch (e) { return []; }
    }

    function toggleWatchlist(relPath, btn) {
        let wl = getWatchlist();
        const idx = wl.indexOf(relPath);
        let saved = false;
        if (idx >= 0) {
            wl.splice(idx, 1);
            showToast("Removed from Watchlist");
        } else {
            wl.push(relPath);
            saved = true;
            showToast("Saved to Watchlist");
        }
        try { localStorage.setItem("7s_watchlist", JSON.stringify(wl)); } catch (e) {}
        if (btn) {
            btn.classList.toggle("saved", saved);
            if (btn.hasAttribute("data-label")) {
                btn.innerHTML = saved ? "🔖 Saved" : "🔖 Watchlist";
            }
        }
        if (typeof applyCatalogFilter === "function" && window._activeTab === "watchlist") {
            applyCatalogFilter();
        }
    }

    // Gentle lazy client-side video frame thumbnails (100% offline, zero ffmpeg!)
    function initLazyThumbnails() {
        const targets = document.querySelectorAll("img.thumb-frame[data-vsrc]");
        if (!targets.length || !("IntersectionObserver" in window)) return;
        const queue = [];
        let busy = false;
        function processNext() {
            if (busy || !queue.length) return;
            busy = true;
            const img = queue.shift();
            const vsrc = img.getAttribute("data-vsrc");
            if (!vsrc || img.classList.contains("ready")) { busy = false; processNext(); return; }
            const v = document.createElement("video");
            v.muted = true; v.playsInline = true; v.preload = "metadata"; v.crossOrigin = "anonymous";
            let done = false;
            const finish = () => {
                if (done) return;
                done = true;
                clearTimeout(timer);
                try { v.pause(); v.removeAttribute("src"); v.load(); } catch (e) {}
                busy = false;
                setTimeout(processNext, 60);
            };
            const timer = setTimeout(finish, 4500);
            v.onloadeddata = () => {
                try { v.currentTime = Math.min(8, (v.duration || 10) * 0.12); }
                catch (e) { finish(); }
            };
            v.onseeked = () => {
                try {
                    const c = document.createElement("canvas");
                    c.width = 320;
                    c.height = Math.max(180, Math.round(320 * (v.videoHeight / (v.videoWidth || 16))));
                    c.getContext("2d").drawImage(v, 0, 0, c.width, c.height);
                    img.src = c.toDataURL("image/jpeg", 0.72);
                    img.classList.add("ready");
                } catch (e) {}
                finish();
            };
            v.onerror = finish;
            v.src = vsrc;
        }
        const obs = new IntersectionObserver((entries) => {
            entries.forEach(en => {
                if (en.isIntersecting) {
                    obs.unobserve(en.target);
                    queue.push(en.target);
                    processNext();
                }
            });
        }, { rootMargin: "120px" });
        targets.forEach(t => obs.observe(t));
    }
"""


def render_catalog_page(
    all_videos: list[dict],
    host_header: str,
    active_tab: str = "home",
    search_q: str = "",
) -> str:
    """Renders the HDPlay4u-inspired dark streaming catalog page (100% offline)."""
    # Collect unique formats and folders (only folders that actually have videos!)
    formats = sorted({v["ext"] for v in all_videos if v.get("ext")})
    folders = sorted({v["folder"] for v in all_videos if v.get("folder")})

    # Prepare JSON catalog data for blazing-fast client-side filter/sort/pagination/watchlist
    client_items = []
    for v in all_videos:
        stream_rel = quote(v["url_rel"])
        client_items.append({
            "rel": v["url_rel"],
            "title": v["title"],
            "filename": v["filename"],
            "ext": v["ext"],
            "quality": v["quality"] or v["ext"],
            "qColor": v["quality_color"],
            "ep": v["ep_badge"],
            "year": v["year"],
            "langs": v["langs"],
            "size": v["size"],
            "sizeShort": v["size_short"],
            "sizeStr": v["size_str"],
            "mtime": v["mtime"],
            "folder": v["folder"],
            "c1": v["c1"],
            "c2": v["c2"],
            "c3": v["c3"],
            "initials": v["initials"],
            "watchUrl": f"/watch/{stream_rel}",
            "streamUrl": f"/video/{stream_rel}",
            "fullUrl": f"http://{host_header}/video/{stream_rel}",
            "m3uUrl": f"/vlc/{stream_rel}",
        })

    items_json = json.dumps(client_items, ensure_ascii=False).replace("</", "<\\/")
    header_html, vlc_modal_html, footer_html = render_shell_chrome(active_tab, search_q)

    fmt_pills = "".join(
        f'<button class="pill" data-fmt="{html.escape(f)}" onclick="setFmtFilter(this.getAttribute(\'data-fmt\'), this)">{html.escape(f)}</button>'
        for f in formats
    )
    folder_pills = "".join(
        f'<button class="pill" data-folder="{html.escape(fd)}" onclick="setFolderFilter(this.getAttribute(\'data-folder\'), this)">📁 {html.escape(fd)}</button>'
        for fd in folders[:12]
    )
    folder_div = '<span class="pill-div"></span>' if folder_pills else ""

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>7Stream4u — Watch Your Videos in HD | By Salman Sarod</title>
    <style>{COMMON_CSS}</style>
</head>
<body>
    {header_html}
    <main class="shell">
        <div class="pill-bar" id="pillBar">
            <button class="pill {'active' if active_tab in ('home','movies') else ''}" data-sort="home" onclick="setSortMode('latest', this)">Latest</button>
            <button class="pill" data-sort="largest" onclick="setSortMode('largest', this)">Largest</button>
            <button class="pill" data-sort="az" onclick="setSortMode('az', this)">A–Z</button>
            <button class="pill {'active' if active_tab == 'watchlist' else ''}" data-sort="watchlist" onclick="setSortMode('watchlist', this)">🔖 Watchlist</button>
            <span class="pill-div"></span>
            <button class="pill active" id="pillAllFmt" data-fmt="" onclick="setFmtFilter('', this)">All Formats</button>
            {fmt_pills}
            {folder_div}
            {folder_pills}
        </div>

        <section id="recentSection" style="display:none;">
            <div class="sec-head">
                <h2 class="sec-title sm">Recently Added</h2>
                <span class="sec-count">Quick Play</span>
            </div>
            <div class="recent-strip" id="recentStrip"></div>
        </section>

        <section>
            <div class="sec-head">
                <h1 class="sec-title" id="mainHeading">Now playing</h1>
                <span class="sec-count" id="countLabel">0 videos</span>
            </div>
            <div class="poster-grid" id="posterGrid"></div>
            <div class="empty-box" id="emptyBox" style="display:none;">
                <h3>No videos found</h3>
                <p id="emptyMsg">Try clearing your search filter, or open the 7Stream phone app and grant video storage permission.</p>
            </div>
            <div class="pager" id="pager"></div>
        </section>

        {footer_html}
    </main>

    {vlc_modal_html}

    <script>
        const ALL_VIDEOS = {items_json};
        const PAGE_SIZE = 24;
        window._activeTab = {json.dumps(active_tab)};
        let currentSort = window._activeTab === "watchlist" ? "watchlist" : "latest";
        let currentFmt = "";
        let currentFolder = "";
        let currentPage = 1;

        function escHtml(s) {{
            return String(s || "").replace(/[&<>"']/g, c => (
                {{"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}}[c]
            ));
        }}

        function setSortMode(mode, el) {{
            currentSort = mode;
            window._activeTab = mode === "watchlist" ? "watchlist" : "home";
            currentPage = 1;
            document.querySelectorAll(".pill[data-sort]").forEach(p => p.classList.remove("active"));
            if (el) el.classList.add("active");
            const h = document.getElementById("mainHeading");
            h.innerText = mode === "watchlist" ? "Your Watchlist"
                        : mode === "largest" ? "Largest Videos"
                        : mode === "az" ? "A–Z Library"
                        : "Now playing";
            applyCatalogFilter();
        }}

        function setFmtFilter(fmt, el) {{
            currentFmt = fmt;
            currentPage = 1;
            document.querySelectorAll(".pill[data-fmt]").forEach(p => p.classList.remove("active"));
            if (el) el.classList.add("active");
            applyCatalogFilter();
        }}

        function setFolderFilter(folder, el) {{
            if (currentFolder === folder) {{
                currentFolder = "";
                if (el) el.classList.remove("active");
            }} else {{
                currentFolder = folder;
                document.querySelectorAll(".pill[data-folder]").forEach(p => p.classList.remove("active"));
                if (el) el.classList.add("active");
            }}
            currentPage = 1;
            applyCatalogFilter();
        }}

        function renderPosterArt(v) {{
            const bg = "linear-gradient(155deg," + v.c1 + " 0%," + v.c2 + " 62%,#0b0d14 100%)";
            return `
                <div class="art-bg" style="background:${{bg}}">
                    <div class="art-monogram" style="color:${{v.c3}}">${{escHtml(v.initials)}}</div>
                    <div class="art-name">${{escHtml(v.title)}}</div>
                </div>
                <img class="thumb-frame" alt="" data-vsrc="${{v.streamUrl}}#t=6">
                <div class="scrim-bot"></div>
            `;
        }}

        function renderRecent() {{
            const sec = document.getElementById("recentSection");
            const strip = document.getElementById("recentStrip");
            const q = (document.getElementById("globalSearch").value || "").trim();
            if (!ALL_VIDEOS.length || q || currentFmt || currentFolder || currentSort === "watchlist") {{
                sec.style.display = "none";
                return;
            }}
            const recents = ALL_VIDEOS.slice().sort((a, b) => b.mtime - a.mtime).slice(0, 4);
            sec.style.display = "block";
            strip.innerHTML = recents.map(v => `
                <a class="wide-card" href="${{v.watchUrl}}">
                    <div class="wide-thumb">
                        ${{renderPosterArt(v)}}
                        <span class="ov-tl" style="background:${{v.qColor}}">${{escHtml(v.quality)}}</span>
                        <span class="ov-br">${{escHtml(v.sizeShort)}}</span>
                        <div class="hover-play"><div class="hover-play-btn">{ICONS_SVG['play']}</div></div>
                    </div>
                    <div class="wide-title" title="${{escHtml(v.filename)}}">${{escHtml(v.title)}}</div>
                </a>
            `).join("");
        }}

        function applyCatalogFilter() {{
            const q = (document.getElementById("globalSearch").value || "").toLowerCase().trim();
            const wl = getWatchlist();
            let list = ALL_VIDEOS.filter(v => {{
                if (currentSort === "watchlist" && !wl.includes(v.rel)) return false;
                if (currentFmt && v.ext !== currentFmt) return false;
                if (currentFolder && v.folder !== currentFolder) return false;
                if (q) {{
                    const hay = (v.title + " " + v.filename + " " + v.ext + " " + v.folder + " " + v.year).toLowerCase();
                    if (!hay.includes(q)) return false;
                }}
                return true;
            }});

            if (currentSort === "largest") list.sort((a, b) => b.size - a.size);
            else if (currentSort === "az") list.sort((a, b) => a.title.localeCompare(b.title));
            else list.sort((a, b) => b.mtime - a.mtime);

            renderRecent();

            const total = list.length;
            const totalPages = Math.max(1, Math.ceil(total / PAGE_SIZE));
            if (currentPage > totalPages) currentPage = totalPages;
            const start = (currentPage - 1) * PAGE_SIZE;
            const slice = list.slice(start, start + PAGE_SIZE);

            const countEl = document.getElementById("countLabel");
            countEl.innerText = total ? (start + 1) + "–" + Math.min(start + PAGE_SIZE, total) + " of " + total : "0 videos";

            const grid = document.getElementById("posterGrid");
            const empty = document.getElementById("emptyBox");
            if (!total) {{
                grid.innerHTML = "";
                empty.style.display = "block";
                document.getElementById("emptyMsg").innerText = currentSort === "watchlist"
                    ? "Your Watchlist is empty. Click the bookmark button on any video to save it here."
                    : "No matching videos found. Try clearing your search filter or check storage permissions in the phone app.";
                document.getElementById("pager").innerHTML = "";
                return;
            }}
            empty.style.display = "none";

            grid.innerHTML = slice.map((v, idx) => {{
                const saved = wl.includes(v.rel);
                const chips = [v.ext].concat(v.langs || []).slice(0, 4).map(c => `<span class="chip-dark">${{escHtml(c)}}</span>`).join("");
                const epHtml = v.ep ? `<span class="ov-ep">${{escHtml(v.ep)}}</span>` : `<span class="ov-ep">${{escHtml(v.folder)}}</span>`;
                return `
                    <article class="p-card">
                        <a class="p-poster" href="${{v.watchUrl}}" title="${{escHtml(v.filename)}}">
                            ${{renderPosterArt(v)}}
                            <span class="ov-tl">${{escHtml(v.quality)}}</span>
                            <span class="ov-tr" style="background:${{v.qColor}}">${{escHtml(v.sizeShort)}}</span>
                            <div class="ov-bl">
                                ${{epHtml}}
                                <div class="ov-chips">${{chips}}</div>
                            </div>
                            <div class="hover-play"><div class="hover-play-btn">{ICONS_SVG['play']}</div></div>
                        </a>
                        <div class="p-meta">
                            <a href="${{v.watchUrl}}" class="p-title" title="${{escHtml(v.filename)}}">${{escHtml(v.title)}}</a>
                            <div class="p-sub">${{escHtml(v.year)}} &middot; ${{escHtml(v.sizeStr)}}</div>
                            <div class="p-actions">
                                <a href="${{v.watchUrl}}" class="mini-btn play">▶ Play</a>
                                <button type="button" class="mini-btn vlc" data-idx="${{start + idx}}" onclick="handleCardVlc(this)" title="Open in VLC">VLC</button>
                                <a href="${{v.streamUrl}}" download="${{escHtml(v.filename)}}" class="mini-btn" title="Download">{ICONS_SVG['dl']}</a>
                                <button type="button" class="mini-btn ${{saved ? 'saved' : ''}}" data-rel="${{escHtml(v.rel)}}" onclick="toggleWatchlist(this.getAttribute('data-rel'), this)" title="Save to Watchlist">🔖</button>
                            </div>
                        </div>
                    </article>
                `;
            }}).join("");

            window._currentVisibleList = list;
            renderPager(totalPages);
            initLazyThumbnails();
        }}

        function handleCardVlc(btn) {{
            const idx = parseInt(btn.getAttribute("data-idx"));
            const v = (window._currentVisibleList || [])[idx];
            if (!v) return;
            openVlcHelper(v.fullUrl, v.m3uUrl, v.filename);
        }}

        function renderPager(totalPages) {{
            const pager = document.getElementById("pager");
            if (totalPages <= 1) {{ pager.innerHTML = ""; return; }}
            let html = `<button class="pg-btn" ${{currentPage <= 1 ? "disabled" : ""}} onclick="goPage(${{currentPage - 1}})">Previous</button>`;
            for (let p = 1; p <= totalPages; p++) {{
                if (p === 1 || p === totalPages || Math.abs(p - currentPage) <= 1) {{
                    html += `<button class="pg-btn ${{p === currentPage ? "active" : ""}}" onclick="goPage(${{p}})">${{p}}</button>`;
                }} else if (Math.abs(p - currentPage) === 2) {{
                    html += `<span style="color:var(--muted);padding:0 4px;">…</span>`;
                }}
            }}
            html += `<button class="pg-btn" ${{currentPage >= totalPages ? "disabled" : ""}} onclick="goPage(${{currentPage + 1}})">Next</button>`;
            pager.innerHTML = html;
        }}

        function goPage(p) {{
            currentPage = p;
            applyCatalogFilter();
            window.scrollTo({{ top: 0, behavior: "smooth" }});
        }}

        {COMMON_JS}
        applyCatalogFilter();
    </script>
</body>
</html>
"""


def render_watch_page(video: dict, related: list[dict], host_header: str) -> str:
    """Renders the HDPlay4u-inspired Watch Page & Custom HTML5 Video Player (100% offline)."""
    stream_rel = quote(video["url_rel"])
    stream_url = f"/video/{stream_rel}"
    full_stream_url = f"http://{host_header}{stream_url}"
    m3u_url = f"/vlc/{stream_rel}"
    bg_grad = f"linear-gradient(155deg,{video['c1']} 0%,{video['c2']} 62%,#0b0d14 100%)"
    sub_line = " · ".join(x for x in [video["quality"] or video["ext"], video["ext"], video["size_str"], video["folder"]] if x)

    related_html = []
    for rv in related[:12]:
        r_rel = quote(rv["url_rel"])
        r_bg = f"linear-gradient(155deg,{rv['c1']} 0%,{rv['c2']} 62%,#0b0d14 100%)"
        chips = "".join(f'<span class="chip-dark">{html.escape(c)}</span>' for c in ([rv["ext"]] + rv["langs"])[:4])
        related_html.append(f"""
            <a href="/watch/{r_rel}" class="rel-row" title="{html.escape(rv['filename'])}">
                <div class="rel-thumb">
                    <div class="art-bg" style="background:{r_bg}">
                        <div class="art-monogram" style="font-size:1.35rem;color:{rv['c3']}">{html.escape(rv['initials'])}</div>
                    </div>
                    <img class="thumb-frame" alt="" data-vsrc="/video/{r_rel}#t=6">
                    <span class="ov-tl" style="font-size:0.58rem;padding:2px 5px;background:{rv['quality_color']}">{html.escape(rv['quality'] or rv['ext'])}</span>
                    <span class="ov-br">{html.escape(rv['size_short'])}</span>
                </div>
                <div class="rel-info">
                    <div class="rel-title">{html.escape(rv['title'])}</div>
                    <div class="rel-sub">{html.escape(rv['year'])} &middot; {html.escape(rv['folder'])}</div>
                    <div class="ov-chips" style="margin-top:5px;">{chips}</div>
                </div>
            </a>
        """)
    related_block = "\n".join(related_html) if related_html else '<div style="color:var(--muted);font-size:0.86rem;padding:12px 0;">No other videos in this library yet.</div>'

    lang_pills = "".join(
        f'<span class="meta-pill">{html.escape(l)}</span>' for l in (video["langs"] or ["Default"])
    )

    header_html, vlc_modal_html, footer_html = render_shell_chrome("movies", "")

    watch_css = """
        .watch-layout {
            display: grid;
            grid-template-columns: minmax(0, 1fr) 360px;
            gap: 22px;
            align-items: start;
        }
        /* Player Container */
        .player-band {
            position: relative; width: 100%; aspect-ratio: 16 / 9;
            background: #000; border-radius: 14px; overflow: hidden;
            border: 1px solid var(--border);
            box-shadow: 0 18px 50px rgba(0, 0, 0, 0.65);
            user-select: none;
        }
        .player-band video {
            width: 100%; height: 100%; object-fit: contain; background: #000; display: block;
        }
        .player-scrim-top {
            position: absolute; top: 0; left: 0; right: 0; height: 100px;
            background: linear-gradient(180deg, rgba(0,0,0,0.82) 0%, transparent 100%);
            pointer-events: none; transition: opacity .25s ease; z-index: 4;
        }
        .player-scrim-bot {
            position: absolute; bottom: 0; left: 0; right: 0; height: 130px;
            background: linear-gradient(0deg, rgba(0,0,0,0.92) 0%, rgba(0,0,0,0.45) 55%, transparent 100%);
            pointer-events: none; transition: opacity .25s ease; z-index: 4;
        }
        .p-top-bar {
            position: absolute; top: 14px; left: 14px; right: 14px; z-index: 6;
            display: flex; align-items: flex-start; justify-content: space-between; gap: 12px;
            transition: opacity .25s ease;
        }
        .p-top-left { display: flex; align-items: center; gap: 12px; min-width: 0; }
        .p-circ {
            width: 38px; height: 38px; border-radius: 50%;
            background: rgba(15, 20, 32, 0.72); border: 1px solid rgba(255,255,255,0.16);
            color: #fff; display: flex; align-items: center; justify-content: center;
            backdrop-filter: blur(8px); flex-shrink: 0; transition: all .15s;
        }
        .p-circ:hover { background: rgba(245, 158, 11, 0.9); color: #111; border-color: transparent; }
        .p-top-title {
            font-size: 1.05rem; font-weight: 800; color: #fff;
            white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
            text-shadow: 0 2px 10px rgba(0,0,0,0.7);
        }
        .p-top-sub {
            font-size: 0.76rem; color: var(--accent); font-weight: 600;
            text-shadow: 0 2px 8px rgba(0,0,0,0.8);
        }
        .p-lock {
            position: absolute; left: 14px; top: 50%; transform: translateY(-50%); z-index: 7;
            transition: opacity .25s ease;
        }
        .p-big-play {
            position: absolute; left: 50%; top: 50%; transform: translate(-50%, -50%); z-index: 5;
            width: 66px; height: 66px; border-radius: 50%;
            background: rgba(15, 20, 32, 0.65); border: 2px solid rgba(255,255,255,0.28);
            color: #fff; display: flex; align-items: center; justify-content: center;
            backdrop-filter: blur(8px); transition: all .18s ease;
        }
        .p-big-play:hover { background: var(--accent); color: #111; border-color: var(--accent); transform: translate(-50%, -50%) scale(1.06); }
        .p-big-play.hidden { opacity: 0; pointer-events: none; }

        /* Controls Bar */
        .p-controls {
            position: absolute; left: 14px; right: 14px; bottom: 12px; z-index: 6;
            transition: opacity .25s ease;
        }
        .player-band.idle .player-scrim-top,
        .player-band.idle .player-scrim-bot,
        .player-band.idle .p-top-bar,
        .player-band.idle .p-controls,
        .player-band.idle .p-lock { opacity: 0; pointer-events: none; }
        .player-band.locked .player-scrim-top,
        .player-band.locked .player-scrim-bot,
        .player-band.locked .p-top-bar,
        .player-band.locked .p-controls,
        .player-band.locked .p-big-play { opacity: 0 !important; pointer-events: none !important; }
        .player-band.locked .p-lock { opacity: 1 !important; pointer-events: auto !important; }
        .player-band.locked .p-lock .p-circ { background: var(--accent); color: #111; }

        .p-times {
            display: flex; justify-content: space-between; font-size: 0.75rem;
            font-weight: 700; color: rgba(255,255,255,0.9); margin-bottom: 5px;
            font-variant-numeric: tabular-nums;
        }
        .p-rail {
            position: relative; height: 14px; display: flex; align-items: center; cursor: pointer;
            margin-bottom: 6px;
        }
        .p-track {
            position: relative; width: 100%; height: 4px;
            background: rgba(255,255,255,0.22); border-radius: 999px; overflow: visible;
            transition: height .12s;
        }
        .p-rail:hover .p-track { height: 6px; }
        .p-buffered {
            position: absolute; left: 0; top: 0; bottom: 0; width: 0%;
            background: rgba(255,255,255,0.36); border-radius: 999px;
        }
        .p-filled {
            position: absolute; left: 0; top: 0; bottom: 0; width: 0%;
            background: var(--accent); border-radius: 999px;
        }
        .p-thumb {
            position: absolute; top: 50%; left: 0%; transform: translate(-50%, -50%);
            width: 13px; height: 13px; border-radius: 50%; background: #fff;
            box-shadow: 0 0 8px rgba(0,0,0,0.6); pointer-events: none;
        }
        .p-row {
            display: flex; align-items: center; justify-content: space-between; gap: 10px;
        }
        .p-grp { display: flex; align-items: center; gap: 6px; }
        .ctrl-btn {
            height: 32px; min-width: 32px; padding: 0 7px; border-radius: 8px;
            background: transparent; border: none; color: #f1f5f9;
            display: inline-flex; align-items: center; justify-content: center; gap: 5px;
            font-size: 0.78rem; font-weight: 700; transition: background .15s, color .15s;
        }
        .ctrl-btn:hover { background: rgba(255,255,255,0.14); color: #fff; }
        .ctrl-btn.amber { color: var(--accent); }
        .vol-slider {
            width: 72px; accent-color: var(--accent); cursor: pointer; height: 4px;
        }
        .q-pill {
            background: rgba(255,255,255,0.12); border: 1px solid rgba(255,255,255,0.18);
            border-radius: 6px; padding: 4px 8px; font-size: 0.72rem; font-weight: 800; color: #fff;
        }

        /* Popovers inside Player */
        .p-pop {
            display: none; position: absolute; right: 14px; bottom: 64px; z-index: 20;
            background: rgba(16, 21, 33, 0.96); border: 1px solid var(--border-hi);
            border-radius: 12px; min-width: 210px; padding: 8px;
            box-shadow: 0 12px 36px rgba(0,0,0,0.75); backdrop-filter: blur(12px);
        }
        .p-pop.open { display: block; }
        .p-pop-title {
            font-size: 0.72rem; font-weight: 800; color: var(--muted);
            text-transform: uppercase; letter-spacing: 0.05em; padding: 4px 10px 6px;
        }
        .p-pop-item {
            width: 100%; text-align: left; padding: 8px 10px; border-radius: 8px;
            background: transparent; border: none; color: #e2e8f0;
            font-size: 0.82rem; font-weight: 600; display: flex; justify-content: space-between; align-items: center;
        }
        .p-pop-item:hover { background: var(--surface-2); color: #fff; }
        .p-pop-item.active { background: rgba(245,158,11,0.18); color: var(--accent); font-weight: 800; }

        /* Below-Player Detail Card (.vinfo-card) */
        .vinfo-card {
            margin-top: 18px;
            background: var(--surface); border: 1px solid var(--border);
            border-radius: 16px; padding: 20px;
            display: flex; gap: 22px; align-items: flex-start;
        }
        .vinfo-poster {
            position: relative; width: 148px; flex-shrink: 0; aspect-ratio: 2 / 3;
            border-radius: 12px; overflow: hidden; border: 1px solid var(--border-hi);
        }
        .vinfo-body { flex: 1; min-width: 0; }
        .vinfo-title {
            font-size: 1.55rem; font-weight: 900; letter-spacing: -0.02em; color: #fff;
            line-height: 1.2; word-break: break-word;
        }
        .vinfo-badges { display: flex; gap: 8px; flex-wrap: wrap; margin: 10px 0 12px; }
        .q-outline {
            border: 1px solid var(--accent); color: var(--accent);
            font-size: 0.72rem; font-weight: 800; padding: 3px 9px; border-radius: 6px;
            text-transform: uppercase;
        }
        .vinfo-fname {
            font-size: 0.82rem; color: var(--muted); word-break: break-all; margin-bottom: 14px;
        }
        .meta-grid {
            display: flex; flex-wrap: wrap; gap: 18px; margin-bottom: 18px;
        }
        .meta-blk { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
        .meta-key {
            font-size: 0.7rem; font-weight: 800; color: var(--muted);
            letter-spacing: 0.06em; text-transform: uppercase;
        }
        .meta-pill {
            background: var(--surface-2); border: 1px solid var(--border);
            color: #e2e8f0; padding: 4px 10px; border-radius: 999px;
            font-size: 0.78rem; font-weight: 600;
        }
        .vinfo-actions { display: flex; gap: 10px; flex-wrap: wrap; align-items: center; }
        .act-btn {
            height: 38px; padding: 0 15px; border-radius: 10px;
            border: 1px solid var(--border); background: var(--surface-2);
            color: #f1f5f9; font-size: 0.82rem; font-weight: 700;
            display: inline-flex; align-items: center; gap: 7px; transition: all .15s;
        }
        .act-btn:hover { border-color: var(--border-hi); color: #fff; }
        .act-btn.vlc { background: #f97316; border-color: #f97316; color: #111; font-weight: 800; }
        .act-btn.vlc:hover { background: #fb923c; }
        .act-btn.saved { border-color: var(--accent); color: var(--accent); }
        .vlc-tip {
            margin-top: 12px; font-size: 0.76rem; color: var(--muted);
        }

        /* Right Sidebar: More Like This */
        .rel-panel-title {
            font-size: 1.08rem; font-weight: 800; color: #fff; margin-bottom: 12px;
        }
        .rel-list { display: flex; flex-direction: column; gap: 12px; }
        .rel-row {
            display: flex; gap: 12px; align-items: flex-start;
            padding: 4px; border-radius: 10px; transition: background .15s;
        }
        .rel-row:hover { background: var(--surface); }
        .rel-thumb {
            position: relative; width: 162px; flex-shrink: 0; aspect-ratio: 16 / 9;
            border-radius: 9px; overflow: hidden; border: 1px solid var(--border);
        }
        .rel-row:hover .rel-thumb { border-color: var(--accent); }
        .rel-info { flex: 1; min-width: 0; }
        .rel-title {
            font-size: 0.85rem; font-weight: 700; color: #f4f6fb;
            display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical;
            overflow: hidden; line-height: 1.28;
        }
        .rel-sub { font-size: 0.73rem; color: var(--muted); margin-top: 3px; }

        @media (max-width: 1120px) {
            .watch-layout { grid-template-columns: 1fr; }
            .rel-list {
                display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 12px;
            }
            .rel-row { flex-direction: column; }
            .rel-thumb { width: 100%; }
        }
        @media (max-width: 640px) {
            .vinfo-card { flex-direction: column; gap: 14px; padding: 14px; }
            .vinfo-poster { width: 110px; }
            .vinfo-title { font-size: 1.22rem; }
            .vol-slider { display: none; }
            .q-pill { display: none; }
            .rel-list { grid-template-columns: repeat(2, minmax(0, 1fr)); }
        }
    """

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>{html.escape(video['title'])} — 7Stream4u</title>
    <style>{COMMON_CSS}{watch_css}</style>
</head>
<body>
    {header_html}
    <main class="shell">
        <div class="watch-layout">
            <div>
                <div class="player-band" id="playerBand">
                    <video id="vid" src="{stream_url}" playsinline preload="metadata" crossorigin="anonymous"></video>
                    <div class="player-scrim-top"></div>
                    <div class="player-scrim-bot"></div>

                    <div class="p-top-bar">
                        <div class="p-top-left">
                            <a href="/" class="p-circ" title="Back to library">{ICONS_SVG['back']}</a>
                            <div style="min-width:0;">
                                <div class="p-top-title">{html.escape(video['title'])}</div>
                                <div class="p-top-sub">{html.escape(sub_line)}</div>
                            </div>
                        </div>
                        <button class="p-circ" type="button" onclick="copyText(FULL_STREAM_URL)" title="Share / Copy Stream Link">{ICONS_SVG['share']}</button>
                    </div>

                    <div class="p-lock">
                        <button class="p-circ" type="button" id="btnLock" onclick="toggleLock()" title="Lock Screen (Shift+L)">{ICONS_SVG['lock']}</button>
                    </div>

                    <button class="p-big-play" type="button" id="bigPlay" onclick="togglePlay()" aria-label="Play">{ICONS_SVG['play']}</button>

                    <div class="p-controls" id="pControls">
                        <div class="p-times">
                            <span id="tCur">0:00</span>
                            <span id="tDur">0:00</span>
                        </div>
                        <div class="p-rail" id="seekRail">
                            <div class="p-track">
                                <div class="p-buffered" id="pBuf"></div>
                                <div class="p-filled" id="pFill"></div>
                                <div class="p-thumb" id="pThumb"></div>
                            </div>
                        </div>
                        <div class="p-row">
                            <div class="p-grp">
                                <button class="ctrl-btn" id="btnPlay" onclick="togglePlay()" title="Play/Pause (Space)">{ICONS_SVG['play']}</button>
                                <button class="ctrl-btn" onclick="skipBy(-10)" title="Back 10s">{ICONS_SVG['back10']}</button>
                                <button class="ctrl-btn" onclick="skipBy(10)" title="Forward 10s">{ICONS_SVG['fwd10']}</button>
                                <button class="ctrl-btn" id="btnMute" onclick="toggleMute()" title="Mute (M)">{ICONS_SVG['vol']}</button>
                                <input type="range" class="vol-slider" id="volSlider" min="0" max="1" step="0.05" value="1" oninput="setVolume(this.value)">
                            </div>
                            <div class="p-grp">
                                <button class="ctrl-btn" onclick="togglePip()" title="Picture in Picture">{ICONS_SVG['pip']}</button>
                                <button class="ctrl-btn" id="btnFit" onclick="cycleFit()" title="Screen Fit">{ICONS_SVG['fit']}</button>
                                <button class="ctrl-btn" id="btnSpeed" onclick="togglePop('popSpeed')" title="Playback Speed">1×</button>
                                <button class="ctrl-btn" id="btnSub" onclick="togglePop('popSub')" title="Subtitles (CC)">{ICONS_SVG['cc']}</button>
                                <button class="ctrl-btn amber" id="btnAudio" onclick="togglePop('popAudio')" title="Audio Track">{ICONS_SVG['mic']}<span id="audioTag">AUD</span></button>
                                <span class="q-pill">{html.escape(video['quality'] or video['ext'])}</span>
                                <button class="ctrl-btn" onclick="toggleFullscreen()" title="Fullscreen (F)">{ICONS_SVG['fs']}</button>
                            </div>
                        </div>
                    </div>

                    <!-- Popovers -->
                    <div class="p-pop" id="popSpeed">
                        <div class="p-pop-title">Playback Speed</div>
                        <button class="p-pop-item" onclick="setSpeed(0.5)">0.5×</button>
                        <button class="p-pop-item" onclick="setSpeed(0.75)">0.75×</button>
                        <button class="p-pop-item active" onclick="setSpeed(1)">1× Normal</button>
                        <button class="p-pop-item" onclick="setSpeed(1.25)">1.25×</button>
                        <button class="p-pop-item" onclick="setSpeed(1.5)">1.5×</button>
                        <button class="p-pop-item" onclick="setSpeed(2)">2×</button>
                    </div>
                    <div class="p-pop" id="popAudio">
                        <div class="p-pop-title">Audio Track</div>
                        <div id="audioList">
                            <button class="p-pop-item active">Default Audio</button>
                        </div>
                    </div>
                    <div class="p-pop" id="popSub">
                        <div class="p-pop-title">Subtitles / Captions</div>
                        <div id="subList">
                            <button class="p-pop-item active" onclick="selectSubtitle('off', this)">Off</button>
                        </div>
                        <label class="p-pop-item" style="color:var(--accent);cursor:pointer;border-top:1px solid var(--border);margin-top:4px;padding-top:10px;">
                            + Load .srt / .vtt file
                            <input type="file" accept=".srt,.vtt,.sub" style="display:none" onchange="loadLocalSub(event)">
                        </label>
                    </div>
                </div>

                <!-- Below-Player Info Card -->
                <div class="vinfo-card">
                    <div class="vinfo-poster">
                        <div class="art-bg" style="background:{bg_grad}">
                            <div class="art-monogram" style="color:{video['c3']}">{html.escape(video['initials'])}</div>
                        </div>
                        <img class="thumb-frame" alt="" data-vsrc="{stream_url}#t=6">
                    </div>
                    <div class="vinfo-body">
                        <h1 class="vinfo-title">{html.escape(video['title'])}</h1>
                        <div class="vinfo-badges">
                            <span class="q-outline">{html.escape(video['quality'] or video['ext'])}</span>
                            <span class="meta-pill">{html.escape(video['ext'])}</span>
                            <span class="meta-pill">{html.escape(video['size_str'])}</span>
                            <span class="meta-pill">{html.escape(video['year'])}</span>
                        </div>
                        <div class="vinfo-fname">{html.escape(video['filename'])}</div>

                        <div class="meta-grid">
                            <div class="meta-blk">
                                <span class="meta-key">Audio</span>
                                {lang_pills}
                            </div>
                            <div class="meta-blk">
                                <span class="meta-key">Folder</span>
                                <span class="meta-pill">📁 {html.escape(video['folder'])}</span>
                            </div>
                        </div>

                        <div class="vinfo-actions">
                            <button class="act-btn vlc" type="button" onclick="openCurrentVideoVlc()">
                                🎬 Open in VLC
                            </button>
                            <a class="act-btn" href="{stream_url}" download="{html.escape(video['filename'])}">
                                {ICONS_SVG['dl']} Download
                            </a>
                            <button class="act-btn" type="button" onclick="copyText(FULL_STREAM_URL)">
                                🔗 Copy Link
                            </button>
                            <button class="act-btn" type="button" id="watchWlBtn" data-label="1" onclick="toggleWatchlist(VIDEO_REL, this)">
                                🔖 Watchlist
                            </button>
                        </div>
                        <div class="vlc-tip">
                            💡 Multi-language MKV or embedded subtitles? Click <b>Open in VLC</b> to launch directly with all tracks enabled.
                        </div>
                    </div>
                </div>
            </div>

            <aside>
                <div class="rel-panel-title">More like this</div>
                <div class="rel-list">{related_block}</div>
            </aside>
        </div>
        {footer_html}
    </main>

    {vlc_modal_html}

    <script>
        const VIDEO_REL = {json.dumps(video['url_rel'])};
        const FULL_STREAM_URL = {json.dumps(full_stream_url)};
        const M3U_URL = {json.dumps(m3u_url)};
        const VIDEO_FILENAME = {json.dumps(video['filename'])};
        function openCurrentVideoVlc() {{
            openVlcHelper(FULL_STREAM_URL, M3U_URL, VIDEO_FILENAME);
        }}
        const band = document.getElementById("playerBand");
        const vid = document.getElementById("vid");
        const bigPlay = document.getElementById("bigPlay");
        const btnPlay = document.getElementById("btnPlay");
        const btnMute = document.getElementById("btnMute");
        const seekRail = document.getElementById("seekRail");
        const pFill = document.getElementById("pFill");
        const pBuf = document.getElementById("pBuf");
        const pThumb = document.getElementById("pThumb");
        const tCur = document.getElementById("tCur");
        const tDur = document.getElementById("tDur");
        const PLAY_SVG = {json.dumps(ICONS_SVG['play'])};
        const PAUSE_SVG = {json.dumps(ICONS_SVG['pause'])};
        const VOL_SVG = {json.dumps(ICONS_SVG['vol'])};
        const MUTE_SVG = {json.dumps(ICONS_SVG['mute'])};
        let isLocked = false;
        let idleTimer = null;
        const fitModes = ["contain", "cover", "fill"];
        let fitIdx = 0;

        function fmtTime(s) {{
            if (!isFinite(s) || s < 0) return "0:00";
            s = Math.floor(s);
            const h = Math.floor(s / 3600);
            const m = Math.floor((s % 3600) / 60);
            const sec = s % 60;
            const ss = sec < 10 ? "0" + sec : sec;
            if (h > 0) return h + ":" + (m < 10 ? "0" + m : m) + ":" + ss;
            return m + ":" + ss;
        }}

        function pokeControls() {{
            band.classList.remove("idle");
            clearTimeout(idleTimer);
            if (!vid.paused && !isLocked) {{
                idleTimer = setTimeout(() => {{
                    if (!document.querySelector(".p-pop.open")) band.classList.add("idle");
                }}, 3200);
            }}
        }}
        band.addEventListener("mousemove", pokeControls);
        band.addEventListener("touchstart", pokeControls, {{ passive: true }});

        function togglePlay() {{
            if (isLocked) return;
            if (vid.paused) vid.play().catch(() => {{}});
            else vid.pause();
            pokeControls();
        }}
        vid.addEventListener("click", togglePlay);
        vid.addEventListener("dblclick", () => {{ if (!isLocked) toggleFullscreen(); }});
        vid.addEventListener("play", () => {{
            btnPlay.innerHTML = PAUSE_SVG;
            bigPlay.innerHTML = PAUSE_SVG;
            bigPlay.classList.add("hidden");
            pokeControls();
        }});
        vid.addEventListener("pause", () => {{
            btnPlay.innerHTML = PLAY_SVG;
            bigPlay.innerHTML = PLAY_SVG;
            bigPlay.classList.remove("hidden");
            band.classList.remove("idle");
        }});
        vid.addEventListener("loadedmetadata", () => {{
            tDur.innerText = fmtTime(vid.duration);
            populateAudioTracks();
        }});
        vid.addEventListener("timeupdate", () => {{
            tCur.innerText = fmtTime(vid.currentTime);
            const pct = vid.duration ? (vid.currentTime / vid.duration) * 100 : 0;
            pFill.style.width = pct + "%";
            pThumb.style.left = pct + "%";
        }});
        vid.addEventListener("progress", () => {{
            if (vid.buffered.length && vid.duration) {{
                const end = vid.buffered.end(vid.buffered.length - 1);
                pBuf.style.width = Math.min(100, (end / vid.duration) * 100) + "%";
            }}
        }});

        function skipBy(sec) {{
            if (isLocked) return;
            vid.currentTime = Math.max(0, Math.min(vid.duration || 0, vid.currentTime + sec));
            showToast((sec > 0 ? "+" : "") + sec + "s");
            pokeControls();
        }}

        let scrubbing = false;
        function seekFromEvent(e) {{
            const rect = seekRail.getBoundingClientRect();
            const cx = e.touches ? e.touches[0].clientX : e.clientX;
            const pct = Math.max(0, Math.min(1, (cx - rect.left) / rect.width));
            if (vid.duration) vid.currentTime = pct * vid.duration;
        }}
        seekRail.addEventListener("mousedown", (e) => {{ scrubbing = true; seekFromEvent(e); }});
        window.addEventListener("mousemove", (e) => {{ if (scrubbing) seekFromEvent(e); }});
        window.addEventListener("mouseup", () => {{ scrubbing = false; }});
        seekRail.addEventListener("touchstart", (e) => {{ seekFromEvent(e); }}, {{ passive: true }});

        function toggleMute() {{
            vid.muted = !vid.muted;
            btnMute.innerHTML = vid.muted || vid.volume === 0 ? MUTE_SVG : VOL_SVG;
        }}
        function setVolume(v) {{
            vid.volume = parseFloat(v);
            vid.muted = vid.volume === 0;
            btnMute.innerHTML = vid.muted ? MUTE_SVG : VOL_SVG;
        }}
        function toggleLock() {{
            isLocked = !isLocked;
            band.classList.toggle("locked", isLocked);
            showToast(isLocked ? "Screen locked (Shift+L to unlock)" : "Screen unlocked");
        }}
        function cycleFit() {{
            fitIdx = (fitIdx + 1) % fitModes.length;
            vid.style.objectFit = fitModes[fitIdx];
            showToast("Screen Fit: " + fitModes[fitIdx].toUpperCase());
        }}
        function togglePip() {{
            if (document.pictureInPictureElement) document.exitPictureInPicture().catch(() => {{}});
            else if (vid.requestPictureInPicture) vid.requestPictureInPicture().catch(() => showToast("PiP not supported in this browser"));
        }}
        function toggleFullscreen() {{
            if (document.fullscreenElement) document.exitFullscreen().catch(() => {{}});
            else if (band.requestFullscreen) band.requestFullscreen().catch(() => {{}});
            else if (vid.webkitEnterFullscreen) vid.webkitEnterFullscreen();
        }}
        function closeAllPopovers() {{
            document.querySelectorAll(".p-pop").forEach(p => p.classList.remove("open"));
        }}
        function togglePop(id) {{
            const el = document.getElementById(id);
            const was = el.classList.contains("open");
            closeAllPopovers();
            if (!was) el.classList.add("open");
            pokeControls();
        }}
        function setSpeed(s) {{
            vid.playbackRate = s;
            document.getElementById("btnSpeed").innerText = s + "×";
            document.querySelectorAll("#popSpeed .p-pop-item").forEach(b => {{
                b.classList.toggle("active", b.innerText.startsWith(s + "×"));
            }});
            closeAllPopovers();
            showToast("Speed: " + s + "×");
        }}

        function populateAudioTracks() {{
            const list = document.getElementById("audioList");
            const tag = document.getElementById("audioTag");
            if (vid.audioTracks && vid.audioTracks.length > 0) {{
                list.innerHTML = "";
                for (let i = 0; i < vid.audioTracks.length; i++) {{
                    const t = vid.audioTracks[i];
                    const lbl = t.label || t.language || ("Track " + (i + 1));
                    const b = document.createElement("button");
                    b.className = "p-pop-item" + (t.enabled ? " active" : "");
                    b.innerText = lbl;
                    b.onclick = () => {{
                        for (let j = 0; j < vid.audioTracks.length; j++) vid.audioTracks[j].enabled = (j === i);
                        populateAudioTracks();
                        closeAllPopovers();
                        showToast("Audio: " + lbl);
                    }};
                    list.appendChild(b);
                    if (t.enabled) tag.innerText = (t.language || lbl).slice(0, 3).toUpperCase();
                }}
            }} else {{
                list.innerHTML = '<button class="p-pop-item active" onclick="closeAllPopovers()">Default Audio</button>'
                    + '<button class="p-pop-item" style="color:#fb923c" onclick="closeAllPopovers();openCurrentVideoVlc()">Use VLC for Dual-Audio</button>';
            }}
        }}

        function selectSubtitle(url, btn) {{
            while (vid.querySelector("track")) vid.removeChild(vid.querySelector("track"));
            document.querySelectorAll("#subList .p-pop-item").forEach(b => b.classList.remove("active"));
            if (btn) btn.classList.add("active");
            if (url === "off") {{
                for (let i = 0; i < vid.textTracks.length; i++) vid.textTracks[i].mode = "disabled";
                closeAllPopovers();
                showToast("Subtitles Off");
                return;
            }}
            const tr = document.createElement("track");
            tr.kind = "subtitles";
            tr.label = btn ? btn.innerText : "Subtitles";
            tr.srclang = "en";
            tr.src = url;
            tr.default = true;
            tr.onload = function() {{ this.track.mode = "showing"; }};
            vid.appendChild(tr);
            try {{ if (vid.textTracks.length) vid.textTracks[vid.textTracks.length - 1].mode = "showing"; }} catch (e) {{}}
            closeAllPopovers();
            showToast("Subtitles enabled");
        }}

        function loadLocalSub(ev) {{
            const file = ev.target.files && ev.target.files[0];
            if (!file) return;
            const reader = new FileReader();
            reader.onload = (e) => {{
                let txt = e.target.result || "";
                if (file.name.toLowerCase().endsWith(".srt") || !txt.startsWith("WEBVTT")) {{
                    const nl = String.fromCharCode(10);
                    txt = ["WEBVTT", "", ""].join(nl) + txt.replace(new RegExp("(\\d{{2}}:\\d{{2}}:\\d{{2}}),(\\d{{3}})", "g"), "$1.$2");
                }}
                const url = URL.createObjectURL(new Blob([txt], {{ type: "text/vtt" }}));
                const list = document.getElementById("subList");
                const b = document.createElement("button");
                b.className = "p-pop-item";
                b.innerText = file.name;
                b.onclick = () => selectSubtitle(url, b);
                list.appendChild(b);
                selectSubtitle(url, b);
            }};
            reader.readAsText(file);
        }}

        fetch("/api/subtitles?video=" + encodeURIComponent(VIDEO_REL))
            .then(r => r.json())
            .then(items => {{
                if (!Array.isArray(items) || !items.length) return;
                const list = document.getElementById("subList");
                items.forEach((it, i) => {{
                    const b = document.createElement("button");
                    b.className = "p-pop-item";
                    b.innerText = it.label;
                    b.onclick = () => selectSubtitle(it.url, b);
                    list.appendChild(b);
                    if (i === 0) selectSubtitle(it.url, b);
                }});
            }}).catch(() => {{}});

        document.addEventListener("keydown", (e) => {{
            const tag = (e.target && e.target.tagName) ? e.target.tagName.toLowerCase() : "";
            if (tag === "input" || tag === "textarea") return;
            if (e.shiftKey && e.key.toLowerCase() === "l") {{ toggleLock(); return; }}
            if (isLocked) return;
            if (e.code === "Space" || e.key.toLowerCase() === "k") {{ e.preventDefault(); togglePlay(); }}
            else if (e.key === "ArrowLeft") skipBy(-10);
            else if (e.key === "ArrowRight") skipBy(10);
            else if (e.key === "ArrowUp") {{ e.preventDefault(); setVolume(Math.min(1, vid.volume + 0.1)); document.getElementById("volSlider").value = vid.volume; }}
            else if (e.key === "ArrowDown") {{ e.preventDefault(); setVolume(Math.max(0, vid.volume - 0.1)); document.getElementById("volSlider").value = vid.volume; }}
            else if (e.key.toLowerCase() === "m") toggleMute();
            else if (e.key.toLowerCase() === "f") toggleFullscreen();
        }});

        {COMMON_JS}

        // Sync watchlist button initial state
        (function() {{
            const wlBtn = document.getElementById("watchWlBtn");
            if (wlBtn && getWatchlist().includes(VIDEO_REL)) {{
                wlBtn.classList.add("saved");
                wlBtn.innerHTML = "🔖 Saved";
            }}
        }})();

        // Auto-start playback smoothly
        vid.play().catch(() => {{}});
        initLazyThumbnails();
    </script>
</body>
</html>
"""


# ============================================================================
# 6. Async HTTP Streaming Server (HTTP 206 Byte-Range + VLC .m3u Endpoint)
# ============================================================================
class VideoServerManager:
    def __init__(self):
        self.media_root: Path = Path(get_default_media_dir())
        self.selected_videos: set[str] | None = None  # Python-only state (never in Flet controls!)
        self.host: str = "0.0.0.0"
        self.port: int = 8080
        self.loop: asyncio.AbstractEventLoop | None = None
        self.thread: threading.Thread | None = None
        self.runner: web.AppRunner | None = None
        self.is_running: bool = False
        self.start_error: str | None = None
        self.wakelock = AndroidWakeLockManager()

    def set_config(self, media_root_path: str, port: int, selected_videos: set[str] | None = None):
        self.media_root = Path(media_root_path).resolve()
        self.port = port
        self.selected_videos = set(selected_videos) if selected_videos is not None else None

    def resolve_safe_path(self, req_path: str) -> Path:
        clean_rel = req_path.lstrip("/\\")
        target = (self.media_root / clean_rel).resolve()
        base = self.media_root.resolve()
        try:
            target.relative_to(base)
        except ValueError:
            raise web.HTTPForbidden(text="Access denied: Path traversal detected")
        return target

    def _get_videos(self) -> list[dict]:
        return scan_videos_recursive(self.media_root, self.selected_videos)

    async def handle_index(self, request: web.Request) -> web.Response:
        tab = request.query.get("tab", "home")
        q = request.query.get("q", "")
        videos = self._get_videos()
        html_content = render_catalog_page(videos, request.host, active_tab=tab, search_q=q)
        return web.Response(text=html_content, content_type="text/html", headers={"Access-Control-Allow-Origin": "*"})

    async def handle_watch(self, request: web.Request) -> web.Response:
        rel_path = unquote(request.match_info.get("tail", "")).replace("\\", "/")
        target = self.resolve_safe_path(rel_path)
        if not target.exists() or not target.is_file():
            raise web.HTTPNotFound(text="Video file not found")
        if self.selected_videos is not None and rel_path not in self.selected_videos:
            raise web.HTTPForbidden(text="Video is not selected for sharing")
        stat = target.stat()
        video = parse_video_meta(target.name, stat.st_size, stat.st_mtime, rel_path)
        all_vids = self._get_videos()
        related = [v for v in all_vids if v["url_rel"] != rel_path]
        related.sort(key=lambda v: (v["folder"] != video["folder"], -v["mtime"]))
        html_content = render_watch_page(video, related, request.host)
        return web.Response(text=html_content, content_type="text/html", headers={"Access-Control-Allow-Origin": "*"})

    async def handle_video(self, request: web.Request) -> web.StreamResponse:
        rel_path = unquote(request.match_info.get("tail", "")).replace("\\", "/")
        target = self.resolve_safe_path(rel_path)
        if not target.exists() or not target.is_file():
            raise web.HTTPNotFound(text="Video file not found")
        if self.selected_videos is not None and rel_path not in self.selected_videos:
            raise web.HTTPForbidden(text="Video is not selected for sharing")
        ext = target.suffix.lower()
        content_type = EXTRA_MIME_TYPES.get(ext) or mimetypes.guess_type(target.name)[0] or "video/mp4"
        response = web.FileResponse(target)
        response.content_type = content_type
        response.headers["Accept-Ranges"] = "bytes"
        response.headers["Access-Control-Allow-Origin"] = "*"
        response.headers["Access-Control-Allow-Headers"] = "Range, Content-Type"
        return response

    async def handle_vlc_single(self, request: web.Request) -> web.Response:
        """Downloads a single-video .m3u file that opens immediately in desktop VLC with 1 click."""
        rel_path = unquote(request.match_info.get("tail", "")).replace("\\", "/")
        target = self.resolve_safe_path(rel_path)
        if not target.exists() or not target.is_file():
            raise web.HTTPNotFound(text="Video file not found")
        if self.selected_videos is not None and rel_path not in self.selected_videos:
            raise web.HTTPForbidden(text="Video is not selected for sharing")
        stream_url = f"http://{request.host}/video/{quote(rel_path)}"
        m3u_text = f"#EXTM3U\n#EXTINF:-1,{target.name}\n{stream_url}\n"
        safe_m3u_name = re.sub(r'[^A-Za-z0-9._\- ]+', '_', target.stem)[:60].strip() or "video"
        return web.Response(
            text=m3u_text,
            content_type="audio/x-mpegurl",
            charset="utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="{safe_m3u_name}.m3u"',
                "Access-Control-Allow-Origin": "*",
            },
        )

    async def handle_api_subtitles(self, request: web.Request) -> web.Response:
        video_rel = unquote(request.query.get("video", "")).replace("\\", "/")
        if not video_rel:
            return web.json_response([])
        try:
            target_vid = self.resolve_safe_path(video_rel)
            if not target_vid.exists():
                return web.json_response([])
            results = []
            for entry in os.scandir(target_vid.parent):
                if entry.is_file() and Path(entry.name).suffix.lower() in (".srt", ".vtt", ".sub"):
                    rel = Path(entry.path).relative_to(self.media_root)
                    url_rel = str(rel).replace("\\", "/")
                    low = entry.name.lower()
                    label = entry.name
                    if ".en." in low or low.endswith("eng.srt"):
                        label = "English"
                    elif ".hi." in low or low.endswith("hin.srt"):
                        label = "Hindi"
                    elif ".es." in low:
                        label = "Spanish"
                    results.append({"label": label, "url": f"/subtitle/{quote(url_rel)}"})
            return web.json_response(results, headers={"Access-Control-Allow-Origin": "*"})
        except Exception:
            return web.json_response([])

    async def handle_subtitle(self, request: web.Request) -> web.Response:
        rel_path = unquote(request.match_info.get("tail", ""))
        target = self.resolve_safe_path(rel_path)
        if not target.exists() or not target.is_file():
            raise web.HTTPNotFound(text="Subtitle not found")
        try:
            raw_text = target.read_text(encoding="utf-8", errors="replace")
            vtt_text = srt_to_vtt(raw_text) if target.suffix.lower() == ".srt" else raw_text
            return web.Response(text=vtt_text, content_type="text/vtt", charset="utf-8", headers={"Access-Control-Allow-Origin": "*"})
        except Exception as e:
            raise web.HTTPInternalServerError(text=f"Error reading subtitle: {e}")

    async def handle_playlist(self, request: web.Request) -> web.Response:
        videos = self._get_videos()
        lines = ["#EXTM3U"]
        for v in videos:
            lines.append(f"#EXTINF:-1,{v['filename']}")
            lines.append(f"http://{request.host}/video/{quote(v['url_rel'])}")
        return web.Response(
            text="\n".join(lines) + "\n",
            content_type="audio/x-mpegurl",
            charset="utf-8",
            headers={
                "Content-Disposition": 'attachment; filename="7Stream-Playlist.m3u"',
                "Access-Control-Allow-Origin": "*",
            },
        )

    async def handle_health(self, request: web.Request) -> web.Response:
        return web.json_response({"status": "ok", "server": "7Stream", "author": "Salman Sarod"})

    def start(self) -> tuple[bool, str]:
        if self.is_running:
            return True, "Already running"
        if not self.media_root.exists():
            try:
                self.media_root.mkdir(parents=True, exist_ok=True)
            except Exception as e:
                return False, f"Invalid media directory: {e}"

        startup_event = threading.Event()
        self.start_error = None

        def run_thread():
            self.loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self.loop)
            app = web.Application()
            app.router.add_get("/", self.handle_index)
            app.router.add_get("/all", self.handle_index)
            app.router.add_get("/browse", self.handle_index)
            app.router.add_get(r"/browse/{tail:.*}", self.handle_index)
            app.router.add_get(r"/watch/{tail:.*}", self.handle_watch)
            app.router.add_get(r"/video/{tail:.*}", self.handle_video)
            app.router.add_get(r"/vlc/{tail:.*}", self.handle_vlc_single)
            app.router.add_get(r"/subtitle/{tail:.*}", self.handle_subtitle)
            app.router.add_get("/api/subtitles", self.handle_api_subtitles)
            app.router.add_get("/playlist.m3u", self.handle_playlist)
            app.router.add_get("/health", self.handle_health)

            self.runner = web.AppRunner(app)
            try:
                self.loop.run_until_complete(self.runner.setup())
                site = web.TCPSite(self.runner, self.host, self.port)
                self.loop.run_until_complete(site.start())
                self.is_running = True
                startup_event.set()
            except Exception as e:
                self.start_error = str(e)
                self.is_running = False
                startup_event.set()
                return
            try:
                self.loop.run_forever()
            finally:
                self.loop.run_until_complete(self.runner.cleanup())
                self.loop.close()

        self.thread = threading.Thread(target=run_thread, daemon=True)
        self.thread.start()
        startup_event.wait(timeout=3.5)
        if self.is_running:
            self.wakelock.acquire()
            return True, "Server started"
        return False, self.start_error or "Failed to start server"

    def stop(self):
        if not self.is_running or not self.loop:
            return

        async def shutdown():
            if self.runner:
                await self.runner.cleanup()
            if self.loop:
                self.loop.stop()

        self.loop.call_soon_threadsafe(lambda: asyncio.create_task(shutdown()))
        if self.thread and self.thread.is_alive():
            self.thread.join(timeout=2.0)
        self.wakelock.release()
        self.is_running = False


# ============================================================================
# 7. Flet Mobile GUI Application (Native Permissions + Video-Only Picker)
# ============================================================================
def build_app(page: ft.Page):
    page.title = "7Stream - by Salman Sarod"
    page.theme_mode = ft.ThemeMode.DARK
    page.bgcolor = "#0a0c12"
    page.padding = 16
    page.scroll = ft.ScrollMode.AUTO

    # Platform detection
    is_android = is_android_device() or (
        page.platform in (ft.PagePlatform.ANDROID, ft.PagePlatform.ANDROID_TV)
    )

    # Register Flet Clipboard service
    clipboard = ft.Clipboard()
    try:
        page.services.append(clipboard)
    except Exception:
        pass

    # Register native Flet PermissionHandler service (Android/iOS/Windows/Web)
    perm_handler = None
    if HAS_FPH and fph is not None:
        try:
            perm_handler = fph.PermissionHandler()
            page.services.append(perm_handler)
        except Exception:
            perm_handler = None

    server = VideoServerManager()
    active_mode = "hotspot"
    current_detected_ip = detect_ip(active_mode)

    # Video-only selection state (stored strictly in Python, NEVER in Flet props)
    selection_state = {
        "root": "/storage/emulated/0" if is_android else get_default_media_dir(),
        "selected": None,      # None = ALL videos under root; set[str] = specific video rel paths
        "all_videos": [],      # cached list[dict]
        "perm_granted": not is_android,
        "perm_permanent": False,
        "is_busy": False,
    }

    def make_border(color, width: float = 1.0):
        try:
            return ft.Border(
                top=ft.BorderSide(width, color),
                right=ft.BorderSide(width, color),
                bottom=ft.BorderSide(width, color),
                left=ft.BorderSide(width, color),
            )
        except Exception:
            return None

    def notify(msg: str):
        try:
            sb = ft.SnackBar(content=ft.Text(msg, color="#ffffff", size=13), bgcolor="#191f2e")
            if hasattr(page, "show_dialog"):
                try:
                    page.show_dialog(sb)
                    return
                except Exception:
                    pass
            if hasattr(page, "overlay"):
                page.overlay.append(sb)
                sb.open = True
                page.update()
        except Exception:
            pass

    def copy_to_clipboard(text_val: str):
        try:
            page.run_task(clipboard.set, text_val)
        except Exception:
            pass
        notify(f"Copied: {text_val}")

    def safe_show_dialog(dlg):
        if hasattr(page, "show_dialog"):
            try:
                page.show_dialog(dlg)
                return
            except Exception:
                pass
        page.dialog = dlg
        dlg.open = True
        page.update()

    def safe_close_dialog(dlg=None):
        if hasattr(page, "pop_dialog"):
            try:
                page.pop_dialog()
                return
            except Exception:
                pass
        if dlg:
            dlg.open = False
        page.update()

    # ── Native In-App Android Permission Flow (Zero Manual Settings!) ──
    perm_badge_icon = ft.Icon(ft.Icons.VERIFIED_USER_ROUNDED if not is_android else ft.Icons.SECURITY_ROUNDED,
                              color="#22c55e" if not is_android else "#f59e0b", size=18)
    perm_badge_title = ft.Text(
        "Storage Access Ready" if not is_android else "Video Permission Required",
        size=12, weight=ft.FontWeight.BOLD,
        color="#22c55e" if not is_android else "#f59e0b",
    )
    perm_badge_sub = ft.Text(
        "Ready to stream your videos." if not is_android else "Tap 'Allow Videos' for a 1-tap native popup.",
        size=11, color="#8b95ad",
    )
    perm_allow_btn = ft.FilledButton(
        content=ft.Text("Allow Videos", size=12, weight=ft.FontWeight.BOLD, color="#111111"),
        bgcolor="#f59e0b",
        style=ft.ButtonStyle(shape=ft.RoundedRectangleBorder(radius=8)),
    )
    perm_battery_btn = ft.FilledButton(
        content=ft.Text("No Sleep", size=12, weight=ft.FontWeight.W_600, color="#38bdf8"),
        bgcolor="#191f2e",
        style=ft.ButtonStyle(shape=ft.RoundedRectangleBorder(radius=8)),
    )
    perm_settings_btn = ft.TextButton(
        content=ft.Text("App Settings", size=11, color="#8b95ad"),
        visible=False,
    )

    def refresh_perm_ui(granted: bool, permanent: bool = False, status_note: str = ""):
        selection_state["perm_granted"] = granted
        selection_state["perm_permanent"] = permanent
        if granted:
            perm_badge_icon.name = ft.Icons.CHECK_CIRCLE_ROUNDED
            perm_badge_icon.color = "#22c55e"
            perm_badge_title.value = "Video Storage Allowed"
            perm_badge_title.color = "#22c55e"
            perm_badge_sub.value = status_note or "All video folders are accessible."
            perm_allow_btn.visible = False
            perm_settings_btn.visible = False
        elif permanent:
            perm_badge_icon.name = ft.Icons.ERROR_ROUNDED
            perm_badge_icon.color = "#ef4444"
            perm_badge_title.value = "Permission Blocked"
            perm_badge_title.color = "#ef4444"
            perm_badge_sub.value = status_note or "Tap App Settings > Permissions > Videos > Allow."
            perm_allow_btn.visible = False
            perm_settings_btn.visible = True
        else:
            perm_badge_icon.name = ft.Icons.SECURITY_ROUNDED
            perm_badge_icon.color = "#f59e0b"
            perm_badge_title.value = "Video Permission Needed"
            perm_badge_title.color = "#f59e0b"
            perm_badge_sub.value = status_note or "Tap Allow Videos to grant access directly."
            perm_allow_btn.visible = True
            perm_settings_btn.visible = False
        page.update()

    async def check_and_request_permissions(auto_prompt: bool = False):
        if not is_android:
            refresh_perm_ui(True, False, "Desktop mode — full access enabled.")
            refresh_video_library()
            return
        if not perm_handler or not fph:
            # Fallback if extension not installed
            refresh_perm_ui(False, True, "Tap App Settings > Permissions > Videos > Allow.")
            return

        granted = False
        permanent = False
        try:
            # 1. Check existing status silently first
            for p_enum in (fph.Permission.VIDEOS, fph.Permission.STORAGE, fph.Permission.MANAGE_EXTERNAL_STORAGE):
                try:
                    st = await perm_handler.get_status(p_enum)
                    if st in (fph.PermissionStatus.GRANTED, fph.PermissionStatus.LIMITED):
                        granted = True
                        break
                except Exception:
                    continue

            if not granted and auto_prompt:
                # 2. Request native Android 13+ VIDEOS popup directly in-app!
                try:
                    st_vid = await perm_handler.request(fph.Permission.VIDEOS)
                    if st_vid in (fph.PermissionStatus.GRANTED, fph.PermissionStatus.LIMITED):
                        granted = True
                    elif st_vid == fph.PermissionStatus.PERMANENTLY_DENIED:
                        permanent = True
                except Exception:
                    pass

                # 3. If Android <= 12 (API <= 32), VIDEOS may return denied/none -> request STORAGE popup
                if not granted:
                    try:
                        st_sto = await perm_handler.request(fph.Permission.STORAGE)
                        if st_sto in (fph.PermissionStatus.GRANTED, fph.PermissionStatus.LIMITED):
                            granted = True
                            permanent = False
                        elif st_sto == fph.PermissionStatus.PERMANENTLY_DENIED:
                            permanent = True
                    except Exception:
                        pass

            refresh_perm_ui(granted, permanent)
            if granted:
                if auto_prompt:
                    notify("✅ Video permission granted! Scanning your videos...")
                refresh_video_library()
            elif auto_prompt and permanent:
                notify("Permission blocked. Tap 'App Settings' to enable Videos.")
        except Exception as ex:
            refresh_perm_ui(False, False, f"Permission check: {ex}")

    async def request_full_storage_access():
        if not perm_handler or not fph:
            notify("Open Settings > Apps > 7Stream > Permissions > Videos > Allow")
            return
        try:
            st = await perm_handler.request(fph.Permission.MANAGE_EXTERNAL_STORAGE)
            if st == fph.PermissionStatus.GRANTED:
                refresh_perm_ui(True, False, "Full device storage access enabled.")
                refresh_video_library()
                notify("✅ Full storage access enabled!")
            else:
                await perm_handler.open_app_settings()
        except Exception:
            try:
                await perm_handler.open_app_settings()
            except Exception:
                notify("Open Settings > Apps > 7Stream > Permissions > Videos > Allow")

    async def request_battery_unrestricted():
        if not is_android or not perm_handler or not fph:
            notify("Battery optimization not needed on desktop.")
            return
        try:
            st = await perm_handler.request(fph.Permission.IGNORE_BATTERY_OPTIMIZATIONS)
            if st == fph.PermissionStatus.GRANTED:
                notify("⚡ Background streaming unlocked! Server won't sleep.")
            else:
                notify("Set Battery to Unrestricted for nonstop streaming.")
        except Exception:
            notify("Set Battery to Unrestricted in App Info for nonstop streaming.")

    perm_allow_btn.on_click = lambda e: page.run_task(check_and_request_permissions, True)
    perm_battery_btn.on_click = lambda e: page.run_task(request_battery_unrestricted)
    perm_settings_btn.on_click = lambda e: page.run_task(request_full_storage_access)

    # ── 1. Top Header (Salman Sarod Branding) ──
    logo_path = Path(__file__).resolve().parent / "assets" / "logo.png"
    if logo_path.exists():
        brand_icon = ft.Image(src=str(logo_path), width=42, height=42, border_radius=12, fit=ft.BoxFit.CONTAIN)
    else:
        brand_icon = ft.Container(
            content=ft.Text("7S", size=16, weight=ft.FontWeight.W_900, color="#111111"),
            bgcolor="#f59e0b", width=42, height=42, border_radius=12, alignment=ft.Alignment(0, 0),
        )

    status_pill_dot = ft.Container(
        width=8, height=8, border_radius=4, bgcolor="#8b95ad",
        animate=ft.Animation(250, ft.AnimationCurve.EASE_OUT),
    )
    status_pill_text = ft.Text("OFFLINE", size=11, weight=ft.FontWeight.BOLD, color="#8b95ad")
    status_pill = ft.Container(
        content=ft.Row([status_pill_dot, status_pill_text], spacing=6, alignment=ft.MainAxisAlignment.CENTER),
        bgcolor="#131722",
        padding=ft.Padding(top=6, bottom=6, left=12, right=12),
        border_radius=20,
        border=make_border("#1f273a"),
        animate=ft.Animation(250, ft.AnimationCurve.EASE_OUT),
    )

    top_header = ft.Container(
        content=ft.Row([
            ft.Row([
                brand_icon,
                ft.Column([
                    ft.Row([
                        ft.Text("7Stream", size=21, weight=ft.FontWeight.BOLD, color="#ffffff"),
                        ft.Container(
                            content=ft.Text("4U", size=10, weight=ft.FontWeight.W_900, color="#111111"),
                            bgcolor="#f59e0b",
                            padding=ft.Padding(top=2, bottom=2, left=6, right=6),
                            border_radius=6,
                        ),
                    ], spacing=6),
                    ft.Text("Developed by Salman Sarod", size=11, weight=ft.FontWeight.W_500, color="#f59e0b"),
                ], spacing=1),
            ], spacing=12),
            status_pill,
        ], alignment=ft.MainAxisAlignment.SPACE_BETWEEN),
        padding=ft.Padding(top=2, bottom=4, left=0, right=0),
    )

    # ── 2. Connection Mode Toggle ──
    mode_hotspot_btn = ft.FilledButton(
        content=ft.Text("📡  Offline Hotspot", size=12, weight=ft.FontWeight.BOLD, color="#111111"),
        bgcolor="#f59e0b",
        style=ft.ButtonStyle(shape=ft.RoundedRectangleBorder(radius=10)),
        expand=True,
    )
    mode_wifi_btn = ft.FilledButton(
        content=ft.Text("📶  Home Wi-Fi", size=12, weight=ft.FontWeight.W_600, color="#8b95ad"),
        bgcolor="#191f2e",
        style=ft.ButtonStyle(shape=ft.RoundedRectangleBorder(radius=10)),
        expand=True,
    )
    mode_tip_text = ft.Text(
        "100% offline — connect laptop or TV to your phone's hotspot.",
        size=11, color="#8b95ad", text_align=ft.TextAlign.CENTER,
    )

    def select_mode(m: str):
        nonlocal active_mode, current_detected_ip
        active_mode = m
        current_detected_ip = detect_ip(active_mode)
        if m == "hotspot":
            mode_hotspot_btn.bgcolor = "#f59e0b"
            mode_hotspot_btn.content = ft.Text("📡  Offline Hotspot", size=12, weight=ft.FontWeight.BOLD, color="#111111")
            mode_wifi_btn.bgcolor = "#191f2e"
            mode_wifi_btn.content = ft.Text("📶  Home Wi-Fi", size=12, weight=ft.FontWeight.W_600, color="#8b95ad")
            mode_tip_text.value = "100% offline — connect laptop or TV to your phone's hotspot."
        else:
            mode_wifi_btn.bgcolor = "#f59e0b"
            mode_wifi_btn.content = ft.Text("📶  Home Wi-Fi", size=12, weight=ft.FontWeight.BOLD, color="#111111")
            mode_hotspot_btn.bgcolor = "#191f2e"
            mode_hotspot_btn.content = ft.Text("📡  Offline Hotspot", size=12, weight=ft.FontWeight.W_600, color="#8b95ad")
            mode_tip_text.value = "Connect phone and laptop/TV to the same Wi-Fi router."
        update_url_and_qr()
        page.update()

    mode_hotspot_btn.on_click = lambda e: select_mode("hotspot")
    mode_wifi_btn.on_click = lambda e: select_mode("wifi")

    mode_card = ft.Container(
        content=ft.Column([
            ft.Row([mode_hotspot_btn, mode_wifi_btn], spacing=8),
            mode_tip_text,
        ], spacing=8, horizontal_alignment=ft.CrossAxisAlignment.CENTER),
        bgcolor="#131722", padding=12, border_radius=14, border=make_border("#1f273a"),
    )

    # ── 3. Broadcast Deck (URL + QR) ──
    port_input = ft.TextField(
        label="Port", value="8080", width=92,
        keyboard_type=ft.KeyboardType.NUMBER, text_size=13,
        border_color="#1f273a", focused_border_color="#f59e0b",
        on_change=lambda e: (update_url_and_qr(), page.update()),
    )
    url_display = ft.Text(f"http://{current_detected_ip}:8080", size=17, weight=ft.FontWeight.BOLD, color="#f59e0b", selectable=True)
    qr_image = ft.Image(
        src=f"data:image/png;base64,{generate_qr_base64(f'http://{current_detected_ip}:8080')}",
        width=144, height=144, fit=ft.BoxFit.CONTAIN,
    )
    qr_card = ft.Container(
        content=qr_image, bgcolor="#ffffff", padding=8, border_radius=14,
        alignment=ft.Alignment(0, 0), width=160, height=160,
    )

    def update_url_and_qr():
        port_v = (port_input.value or "8080").strip()
        full_u = f"http://{current_detected_ip}:{port_v}"
        url_display.value = full_u
        try:
            qr_image.src = f"data:image/png;base64,{generate_qr_base64(full_u)}"
        except Exception:
            pass

    def on_refresh_ip(e):
        nonlocal current_detected_ip
        current_detected_ip = detect_ip(active_mode)
        update_url_and_qr()
        page.update()
        notify(f"IP updated: {current_detected_ip}")

    broadcast_deck = ft.Container(
        content=ft.Column([
            ft.Text("STREAMING ADDRESS", size=10, weight=ft.FontWeight.BOLD, color="#8b95ad"),
            ft.Row([
                url_display,
                ft.Row([
                    ft.IconButton(ft.Icons.COPY, tooltip="Copy URL", icon_color="#f59e0b", on_click=lambda e: copy_to_clipboard(url_display.value)),
                    ft.IconButton(ft.Icons.REFRESH, tooltip="Refresh IP", icon_color="#f59e0b", on_click=on_refresh_ip),
                ], spacing=0),
            ], alignment=ft.MainAxisAlignment.SPACE_BETWEEN),
            ft.Row([qr_card], alignment=ft.MainAxisAlignment.CENTER),
            ft.Text("Open the link above on your laptop or Smart TV browser", size=11, color="#8b95ad", text_align=ft.TextAlign.CENTER),
            ft.Row([
                ft.FilledButton(
                    content=ft.Text("📋 Copy VLC .m3u Link", size=12, weight=ft.FontWeight.W_600, color="#fb923c"),
                    bgcolor="#191f2e",
                    style=ft.ButtonStyle(shape=ft.RoundedRectangleBorder(radius=8)),
                    on_click=lambda e: copy_to_clipboard(f"{url_display.value}/playlist.m3u"),
                ),
            ], alignment=ft.MainAxisAlignment.CENTER),
        ], horizontal_alignment=ft.CrossAxisAlignment.CENTER, spacing=6),
        bgcolor="#131722", padding=15, border_radius=16, border=make_border("#1f273a"),
    )

    # ── 4. Videos-Only Media Library (NO Folder Clutter!) ──
    radar_title = ft.Text("Scanning videos...", size=14, weight=ft.FontWeight.BOLD, color="#f59e0b")
    radar_subtitle = ft.Text("", size=11, color="#8b95ad")
    radar_box = ft.Container(
        content=ft.Row([
            ft.Icon(ft.Icons.VIDEO_LIBRARY_ROUNDED, color="#f59e0b", size=24),
            ft.Column([radar_title, radar_subtitle], spacing=2, expand=True),
        ], spacing=12),
        bgcolor="#191f2e", padding=12, border_radius=12, border=make_border("#2a344c"),
    )

    def refresh_video_library():
        root_p = Path(selection_state["root"])
        vids = scan_videos_recursive(root_p)
        selection_state["all_videos"] = vids
        sel = selection_state["selected"]
        if sel is not None:
            valid_rels = {v["url_rel"] for v in vids}
            sel = sel & valid_rels
            selection_state["selected"] = sel

        active_count = len(vids) if sel is None else len(sel)
        total_bytes = sum(v["size"] for v in vids if sel is None or v["url_rel"] in sel)

        if len(vids) > 0:
            if sel is None:
                radar_title.value = f"🎬 All {len(vids)} Videos Selected ({format_size(total_bytes)})"
                radar_subtitle.value = "Only video files are shown and streamed (no empty folders)."
            else:
                radar_title.value = f"🎬 {active_count} of {len(vids)} Videos Selected ({format_size(total_bytes)})"
                radar_subtitle.value = "Streaming only your checked video files."
            radar_title.color = "#22c55e"
        else:
            radar_title.value = "No Videos Found Yet"
            radar_title.color = "#f59e0b"
            radar_subtitle.value = (
                "Tap 'Allow Videos' below so 7Stream can load your phone's videos."
                if is_android else "Tap 'Select Videos' to choose a video folder."
            )
        page.update()

    # Sleek Video-Only Picker Modal (Checkboxes for Videos ONLY — zero folders shown!)
    def open_video_picker(e):
        vids = scan_videos_recursive(Path(selection_state["root"]))
        selection_state["all_videos"] = vids
        temp_selected = set(vids_rel for vids_rel in (
            [v["url_rel"] for v in vids] if selection_state["selected"] is None else selection_state["selected"]
        ))

        picker_search = ft.TextField(
            hint_text="Search videos...",
            prefix_icon=ft.Icons.SEARCH,
            height=42, text_size=12,
            border_color="#1f273a", focused_border_color="#f59e0b",
        )
        picker_list = ft.ListView(expand=True, spacing=2, height=300)
        picker_count = ft.Text("", size=11, color="#f59e0b", weight=ft.FontWeight.BOLD)

        def rebuild_list():
            q = (picker_search.value or "").lower().strip()
            picker_list.controls.clear()
            visible = [v for v in vids if not q or q in v["filename"].lower() or q in v["title"].lower()]
            picker_count.value = f"{len(temp_selected)} of {len(vids)} videos selected (Videos Only)"

            if not visible:
                picker_list.controls.append(
                    ft.Container(
                        content=ft.Text("No videos found matching your search.", size=12, color="#8b95ad"),
                        padding=16, alignment=ft.Alignment(0, 0),
                    )
                )
            else:
                for v in visible[:250]:
                    rel = v["url_rel"]
                    cb = ft.Checkbox(
                        value=(rel in temp_selected),
                        active_color="#f59e0b",
                        check_color="#111111",
                    )

                    def on_chk(ev, r=rel, box=cb):
                        if box.value:
                            temp_selected.add(r)
                        else:
                            temp_selected.discard(r)
                        picker_count.value = f"{len(temp_selected)} of {len(vids)} videos selected (Videos Only)"
                        page.update()

                    cb.on_change = on_chk
                    badge_txt = f"{v['ext']} · {v['size_short']} · {v['folder']}"
                    picker_list.controls.append(
                        ft.Container(
                            content=ft.Row([
                                cb,
                                ft.Icon(ft.Icons.MOVIE_ROUNDED, color="#f59e0b", size=20),
                                ft.Column([
                                    ft.Text(v["title"], size=12, weight=ft.FontWeight.W_600, color="#ffffff",
                                            max_lines=1, overflow=ft.TextOverflow.ELLIPSIS),
                                    ft.Text(badge_txt, size=10, color="#8b95ad"),
                                ], spacing=1, expand=True),
                            ], spacing=6),
                            padding=ft.Padding(top=4, bottom=4, left=2, right=4),
                            border_radius=8,
                            bgcolor="#191f2e",
                        )
                    )
            page.update()

        picker_search.on_change = lambda ev: rebuild_list()

        def select_all_vids(ev):
            temp_selected.clear()
            temp_selected.update(v["url_rel"] for v in vids)
            rebuild_list()

        def clear_all_vids(ev):
            temp_selected.clear()
            rebuild_list()

        def apply_selection(ev):
            if len(temp_selected) == len(vids):
                selection_state["selected"] = None
            else:
                selection_state["selected"] = set(temp_selected)
            safe_close_dialog(dlg)
            refresh_video_library()
            count_txt = "all" if selection_state["selected"] is None else str(len(selection_state["selected"]))
            notify(f"Selected {count_txt} video(s) for streaming.")

        dlg = ft.AlertDialog(
            title=ft.Row([
                ft.Icon(ft.Icons.VIDEO_LIBRARY_ROUNDED, color="#f59e0b", size=22),
                ft.Text("Select Videos Only", size=16, weight=ft.FontWeight.BOLD, color="#ffffff"),
            ], spacing=8),
            content=ft.Container(
                content=ft.Column([
                    picker_count,
                    picker_search,
                    ft.Row([
                        ft.TextButton(content=ft.Text("Select All", size=11, color="#f59e0b"), on_click=select_all_vids),
                        ft.TextButton(content=ft.Text("Clear", size=11, color="#8b95ad"), on_click=clear_all_vids),
                    ], spacing=4),
                    ft.Divider(color="#1f273a", height=1),
                    picker_list,
                ], spacing=6),
                width=350, height=390,
            ),
            actions=[
                ft.TextButton(content=ft.Text("Cancel", color="#8b95ad"), on_click=lambda ev: safe_close_dialog(dlg)),
                ft.FilledButton(
                    content=ft.Text("Done", color="#111111", weight=ft.FontWeight.BOLD),
                    bgcolor="#f59e0b",
                    on_click=apply_selection,
                ),
            ],
            actions_alignment=ft.MainAxisAlignment.END,
        )
        rebuild_list()
        safe_show_dialog(dlg)

    def set_scan_preset(label: str, path_str: str):
        selection_state["root"] = path_str
        selection_state["selected"] = None
        refresh_video_library()
        notify(f"Scanning {label} (videos only)")

    movies_p = "/storage/emulated/0/Movies" if is_android else str(Path.home() / "Videos")
    download_p = "/storage/emulated/0/Download" if is_android else str(Path.home() / "Downloads")
    dcim_p = "/storage/emulated/0/DCIM" if is_android else str(Path.home() / "Pictures")
    all_p = "/storage/emulated/0" if is_android else str(Path.home())

    select_videos_btn = ft.FilledButton(
        content=ft.Row([
            ft.Icon(ft.Icons.CHECK_BOX_OUTLINED, color="#111111", size=18),
            ft.Text("Select Videos", size=12, weight=ft.FontWeight.BOLD, color="#111111"),
        ], spacing=6, alignment=ft.MainAxisAlignment.CENTER),
        bgcolor="#f59e0b",
        style=ft.ButtonStyle(shape=ft.RoundedRectangleBorder(radius=10)),
        on_click=open_video_picker,
        expand=True,
    )
    rescan_btn = ft.FilledButton(
        content=ft.Row([
            ft.Icon(ft.Icons.REFRESH_ROUNDED, color="#f4f6fb", size=18),
            ft.Text("Rescan", size=12, weight=ft.FontWeight.W_600, color="#f4f6fb"),
        ], spacing=6, alignment=ft.MainAxisAlignment.CENTER),
        bgcolor="#191f2e",
        style=ft.ButtonStyle(shape=ft.RoundedRectangleBorder(radius=10)),
        on_click=lambda e: (refresh_video_library(), notify("Rescanned video library.")),
    )

    preset_row = ft.Row([
        ft.TextButton(content=ft.Text("All Storage", size=11, color="#f59e0b"), on_click=lambda e: set_scan_preset("All Storage", all_p)),
        ft.TextButton(content=ft.Text("Movies", size=11, color="#cbd5e1"), on_click=lambda e: set_scan_preset("Movies", movies_p)),
        ft.TextButton(content=ft.Text("Download", size=11, color="#cbd5e1"), on_click=lambda e: set_scan_preset("Download", download_p)),
        ft.TextButton(content=ft.Text("DCIM", size=11, color="#cbd5e1"), on_click=lambda e: set_scan_preset("DCIM", dcim_p)),
    ], wrap=True, spacing=2)

    perm_card = ft.Container(
        content=ft.Column([
            ft.Row([
                perm_badge_icon,
                ft.Column([perm_badge_title, perm_badge_sub], spacing=1, expand=True),
            ], spacing=10),
            ft.Row([perm_allow_btn, perm_battery_btn, perm_settings_btn], wrap=True, spacing=8),
        ], spacing=8),
        bgcolor="#191f2e", padding=12, border_radius=12, border=make_border("#2a344c"),
    )

    media_hub_card = ft.Container(
        content=ft.Column([
            ft.Text("VIDEO LIBRARY (VIDEOS ONLY)", size=10, weight=ft.FontWeight.BOLD, color="#8b95ad"),
            radar_box,
            ft.Row([select_videos_btn, rescan_btn], spacing=8),
            preset_row,
            ft.Row([
                port_input,
                ft.Text("Streaming port (default 8080)", size=11, color="#8b95ad", expand=True),
            ], spacing=10),
            perm_card,
        ], spacing=10),
        bgcolor="#131722", padding=15, border_radius=16, border=make_border("#1f273a"),
    )

    # ── 5. DYNAMIC Animated Start / Stop Server Button ──
    btn_icon_ctrl = ft.Icon(ft.Icons.PLAY_ARROW_ROUNDED, color="#111111", size=24)
    btn_spinner = ft.ProgressRing(width=18, height=18, stroke_width=2.5, color="#111111", visible=False)
    btn_title_ctrl = ft.Text("START STREAMING SERVER", size=14, weight=ft.FontWeight.W_900, color="#111111")
    btn_sub_ctrl = ft.Text("Tap to go live on Hotspot / Wi-Fi", size=10, weight=ft.FontWeight.W_600, color="#291d05")

    start_stop_container = ft.Container(
        content=ft.Row([
            btn_spinner,
            btn_icon_ctrl,
            ft.Column([btn_title_ctrl, btn_sub_ctrl], spacing=0, horizontal_alignment=ft.CrossAxisAlignment.CENTER),
        ], spacing=10, alignment=ft.MainAxisAlignment.CENTER),
        height=60,
        border_radius=16,
        bgcolor="#f59e0b",
        border=make_border("#fbbf24", 1.5),
        alignment=ft.Alignment(0, 0),
        animate=ft.Animation(260, ft.AnimationCurve.EASE_OUT),
        ink=True,
    )

    def apply_server_ui_state(state: str):
        if state == "starting":
            btn_spinner.visible = True
            btn_icon_ctrl.visible = False
            btn_title_ctrl.value = "STARTING SERVER..."
            btn_title_ctrl.color = "#111111"
            btn_sub_ctrl.value = "Preparing media stream"
            btn_sub_ctrl.color = "#3b2f0b"
            start_stop_container.bgcolor = "#fbbf24"
            start_stop_container.border = make_border("#fde68a", 1.5)
            status_pill_dot.bgcolor = "#fbbf24"
            status_pill_text.value = "STARTING"
            status_pill_text.color = "#fbbf24"
            status_pill.bgcolor = "#2d2204"
            status_pill.border = make_border("#78350f")
        elif state == "live":
            btn_spinner.visible = False
            btn_icon_ctrl.visible = True
            btn_icon_ctrl.name = ft.Icons.STOP_ROUNDED
            btn_icon_ctrl.color = "#ffffff"
            btn_title_ctrl.value = "STOP SERVER"
            btn_title_ctrl.color = "#ffffff"
            btn_sub_ctrl.value = f"LIVE at {url_display.value}"
            btn_sub_ctrl.color = "#fecaca"
            start_stop_container.bgcolor = "#dc2626"
            start_stop_container.border = make_border("#ef4444", 1.5)
            status_pill_dot.bgcolor = "#22c55e"
            status_pill_text.value = "LIVE"
            status_pill_text.color = "#22c55e"
            status_pill.bgcolor = "#052e16"
            status_pill.border = make_border("#166534")
            port_input.disabled = True
            select_videos_btn.disabled = True
        else:
            btn_spinner.visible = False
            btn_icon_ctrl.visible = True
            btn_icon_ctrl.name = ft.Icons.PLAY_ARROW_ROUNDED
            btn_icon_ctrl.color = "#111111"
            btn_title_ctrl.value = "START STREAMING SERVER"
            btn_title_ctrl.color = "#111111"
            btn_sub_ctrl.value = "Tap to go live on Hotspot / Wi-Fi"
            btn_sub_ctrl.color = "#291d05"
            start_stop_container.bgcolor = "#f59e0b"
            start_stop_container.border = make_border("#fbbf24", 1.5)
            status_pill_dot.bgcolor = "#8b95ad"
            status_pill_text.value = "OFFLINE"
            status_pill_text.color = "#8b95ad"
            status_pill.bgcolor = "#131722"
            status_pill.border = make_border("#1f273a")
            port_input.disabled = False
            select_videos_btn.disabled = False
        page.update()

    def toggle_server(e):
        if selection_state["is_busy"]:
            return
        selection_state["is_busy"] = True
        try:
            if not server.is_running:
                try:
                    port_num = int((port_input.value or "8080").strip())
                except ValueError:
                    notify("Port must be a valid number (e.g. 8080)")
                    return

                apply_server_ui_state("starting")
                server.set_config(selection_state["root"], port_num, selection_state["selected"])
                ok, msg = server.start()
                if ok:
                    update_url_and_qr()
                    apply_server_ui_state("live")
                    notify(f"🟢 LIVE! Open {url_display.value} on your laptop or TV")
                else:
                    apply_server_ui_state("offline")
                    notify(f"Failed to start: {msg}")
            else:
                server.stop()
                apply_server_ui_state("offline")
                notify("Server stopped.")
        finally:
            selection_state["is_busy"] = False

    start_stop_container.on_click = toggle_server

    # ── 6. Assemble Page ──
    page.add(
        ft.Column([
            top_header,
            mode_card,
            broadcast_deck,
            media_hub_card,
            ft.Container(
                content=start_stop_container,
                padding=ft.Padding(top=4, bottom=24, left=0, right=0),
            ),
        ], spacing=14, scroll=ft.ScrollMode.AUTO)
    )

    # Initial scan & automatic smooth native permission popup on Android launch!
    refresh_video_library()
    if is_android:
        page.run_task(check_and_request_permissions, True)


def main(page: ft.Page):
    build_app(page)


if __name__ == "__main__":
    if hasattr(ft, "run"):
        ft.run(main)
    elif hasattr(ft, "app"):
        ft.app(target=main)
    else:
        raise RuntimeError("No recognized Flet application runner found.")
