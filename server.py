#!/usr/bin/env python3
"""kvarkStream v1.0 - Web-based IPTV player."""

import base64
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from http.server import HTTPServer, SimpleHTTPRequestHandler
from pathlib import Path

HOST = "0.0.0.0"
PORT = 8080
FFMPEG = "/usr/bin/ffmpeg"
M3U_URL = "http://n1ip.tv:2095/get.php?username=wqPf11Nb&password=j7guuk1&type=m3u_plus"
EPG_API = "http://n1ip.tv:2095/player_api.php?username=wqPf11Nb&password=j7guuk1&action=get_short_epg&stream_id="
M3U_CACHE = Path("/tmp/kvarkstream_full.m3u")
BASE_DIR = Path(__file__).parent
STREAM_DIR = BASE_DIR / "streams"

# Current active stream
active = {"proc": None, "channel": None, "lock": threading.Lock()}


GROUP_ORDER = ["Daily", "Viaplay Sport", "MAX", "Prime Video", "All"]

# Daily: specific channels from "Sweden" group
DAILY_NAMES = {"SVT1 HD SE", "SVT2 HD SE", "TV3 HD SE", "TV4 HD SE"}

# Viaplay Sport main channels from "Sweden" group (HD only, no FHD/4K/plain)
VIAPLAY_MAIN_RE = re.compile(
    r"^(V Sport|Viaplay Sport|Formula 1 TV|Viaplay Fotbolls|Viaplay Event).*HD SE",
    re.I,
)
# Skip FHD, 4K, UHD, duplicate tags
SKIP_RE = re.compile(r"\bFHD\b|\b4[kK]\b|\bUHD\b|\b2160p?\b|\[Viaplay\]|\[Multi-Audio\]")


def fetch_m3u():
    """Download full M3U from provider, cache locally."""
    if M3U_CACHE.exists() and (time.time() - M3U_CACHE.stat().st_mtime) < 3600:
        print("Using cached M3U")
        return
    print("Downloading M3U from provider...")
    urllib.request.urlretrieve(M3U_URL, M3U_CACHE)
    print("M3U downloaded")


# Groups we care about from the provider M3U
WANTED_GROUPS = {"Sweden", "Viaplay Sport SE", "HBO Max Sports SE", "Prime Sports SE"}


def load_channels(filepath):
    """Parse M3U file and filter into our 4 groups in a single pass."""
    channels = []
    seen_urls = set()

    with open(filepath, "r", encoding="utf-8", errors="replace") as f:
        prev_line = None
        for line in f:
            line = line.rstrip("\n\r")
            if prev_line is not None:
                # prev_line is an EXTINF, current line should be the URL
                if line.startswith("http"):
                    info_line, url = prev_line, line.strip()
                    prev_line = None

                    group_m = re.search(r'group-title="([^"]*)"', info_line)
                    group = group_m.group(1) if group_m else ""
                    name = info_line.split(",")[-1].strip()

                    # Skip placeholders
                    if "Reload your playlist" in name or name.startswith("-="):
                        continue
                    if url in seen_urls:
                        continue
                    # Skip VOD/series/movies (non-live content)
                    if group.startswith("VOD") or "/series/" in url or "/movie/" in url:
                        continue

                    logo_m = re.search(r'tvg-logo="([^"]*)"', info_line)
                    stream_id = url.rstrip("/").split("/")[-1]

                    # Determine curated group (if any)
                    target_group = None
                    if group in WANTED_GROUPS and not SKIP_RE.search(name):
                        if group == "Sweden":
                            if name in DAILY_NAMES:
                                target_group = "Daily"
                            elif VIAPLAY_MAIN_RE.match(name):
                                target_group = "Viaplay Sport"
                        elif group == "Viaplay Sport SE":
                            target_group = "Viaplay Sport"
                        elif group == "HBO Max Sports SE":
                            target_group = "MAX"
                        elif group == "Prime Sports SE":
                            target_group = "Prime Video"

                    seen_urls.add(url)
                    channels.append({
                        "id": hashlib.md5(url.encode()).hexdigest()[:8],
                        "name": name,
                        "url": url,
                        "logo": logo_m.group(1) if logo_m else "",
                        "group": target_group or "All",
                        "provider_group": group,
                        "stream_id": stream_id,
                    })
                else:
                    prev_line = None

            if line.startswith("#EXTINF:"):
                prev_line = line

    return channels


# Regex to parse "HH:MM" at start and "M/D" date near end of event names
TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})\s")
DATE_RE = re.compile(r"\b(\d{1,2})/(\d{1,2})\b")


def parse_event_time(name):
    """Parse start time from event name. Returns datetime or None."""
    tm = TIME_RE.match(name)
    if not tm:
        return None
    h, m = int(tm.group(1)), int(tm.group(2))
    now = datetime.now()
    dm = DATE_RE.search(name)
    if dm:
        month, day = int(dm.group(1)), int(dm.group(2))
        try:
            return now.replace(month=month, day=day, hour=h, minute=m, second=0)
        except ValueError:
            pass
    return now.replace(hour=h, minute=m, second=0)


def sort_and_filter(channels):
    """Sort by group then by event time."""
    result = []
    for ch in channels:
        ch["_sort_time"] = parse_event_time(ch["name"])
        result.append(ch)

    # Sort: group order, then non-events first, then by start time
    def sort_key(ch):
        gi = GROUP_ORDER.index(ch["group"]) if ch["group"] in GROUP_ORDER else 99
        et = ch.get("_sort_time")
        if et is None:
            return (gi, 0, "")
        return (gi, 1, et.strftime("%Y%m%d%H%M"))

    result.sort(key=sort_key)

    # Assign numbers after sorting
    starts = {"Daily": 1, "Viaplay Sport": 100, "MAX": 200, "Prime Video": 300, "All": 1000}
    counters = dict(starts)
    for ch in result:
        g = ch["group"]
        s = starts.get(g, 1000)
        n = counters.get(g, s)
        ch["num"] = n
        counters[g] = n + 1
        ch.pop("_sort_time", None)

    return result


_last_refresh = 0


def refresh_channels(force=False):
    """Reload channel list from M3U. Throttled to every 10 minutes."""
    global CHANNELS, CHAN_MAP, _last_refresh
    now = time.time()
    if not force and (now - _last_refresh) < 600:
        return
    _last_refresh = now
    fetch_m3u()
    raw = load_channels(str(M3U_CACHE))
    CHANNELS = sort_and_filter(raw)
    CHAN_MAP = {ch["id"]: ch for ch in CHANNELS}
    print(f"Channels: {len(CHANNELS)}")


refresh_channels(force=True)

# EPG cache: {channel_id: {"title": str, "desc": str, "start": str, "end": str}}
epg_data = {}
_epg_lock = threading.Lock()
_epg_last = 0


def _fetch_one_epg(ch):
    """Fetch EPG for a single channel. Returns (channel_id, epg_dict) or None."""
    try:
        url = EPG_API + ch["stream_id"]
        req = urllib.request.Request(url, headers={"User-Agent": "kvarkStream/1.0"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read())
        listings = data.get("epg_listings", [])
        if not listings:
            return None
        now = datetime.now()
        # Find currently airing program
        for ep in listings:
            start = datetime.strptime(ep["start"], "%Y-%m-%d %H:%M:%S")
            end = datetime.strptime(ep["end"], "%Y-%m-%d %H:%M:%S")
            if start <= now <= end:
                title = base64.b64decode(ep.get("title", "")).decode("utf-8", errors="replace")
                desc = base64.b64decode(ep.get("description", "")).decode("utf-8", errors="replace")
                return (ch["id"], {
                    "title": title,
                    "desc": desc,
                    "start": ep["start"],
                    "end": ep["end"],
                })
        # If none currently airing, show next upcoming
        for ep in listings:
            start = datetime.strptime(ep["start"], "%Y-%m-%d %H:%M:%S")
            if start > now:
                title = base64.b64decode(ep.get("title", "")).decode("utf-8", errors="replace")
                return (ch["id"], {
                    "title": "Next: " + title,
                    "start": ep["start"],
                    "end": ep["end"],
                })
    except Exception:
        pass
    return None


def fetch_all_epg():
    """Fetch EPG for all channels concurrently."""
    global epg_data, _epg_last
    now = time.time()
    if (now - _epg_last) < 300:  # throttle to every 5 min
        return
    _epg_last = now
    print("[EPG] Fetching...")
    results = {}
    with ThreadPoolExecutor(max_workers=10) as pool:
        futures = {pool.submit(_fetch_one_epg, ch): ch for ch in CHANNELS}
        for fut in futures:
            r = fut.result()
            if r:
                results[r[0]] = r[1]
    with _epg_lock:
        epg_data = results
    print(f"[EPG] Got data for {len(results)} channels")


def _epg_loop():
    """Background thread: refresh EPG every 5 minutes."""
    while True:
        try:
            fetch_all_epg()
        except Exception as e:
            print(f"[EPG] Error: {e}")
        time.sleep(300)


threading.Thread(target=_epg_loop, daemon=True).start()


def clean_streams():
    for f in STREAM_DIR.glob("*"):
        f.unlink(missing_ok=True)


def stop_stream():
    with active["lock"]:
        proc = active["proc"]
        if proc:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
            active["proc"] = None
            active["channel"] = None
    time.sleep(0.3)
    clean_streams()


def start_stream(channel):
    stop_stream()
    clean_streams()

    cmd = [
        FFMPEG, "-hide_banner", "-loglevel", "warning",
        "-reconnect", "1",
        "-reconnect_streamed", "1",
        "-reconnect_delay_max", "5",
        "-i", channel["url"],
        "-c:v", "copy",
        "-c:a", "copy",
        "-f", "hls",
        "-hls_time", "2",
        "-hls_list_size", "6",
        "-hls_flags", "delete_segments+append_list+omit_endlist",
        "-hls_segment_filename", str(STREAM_DIR / "seg_%04d.ts"),
        str(STREAM_DIR / "live.m3u8"),
    ]

    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    with active["lock"]:
        active["proc"] = proc
        active["channel"] = channel["id"]

    # Wait for first segment
    for _ in range(50):
        if (STREAM_DIR / "live.m3u8").exists():
            return True
        time.sleep(0.2)
    return False


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(BASE_DIR), **kwargs)

    def log_message(self, fmt, *args):
        msg = fmt % args
        if "/streams/" not in msg:
            print(f"[{time.strftime('%H:%M:%S')}] {msg}")

    def do_GET(self):
        path = self.path.split("?")[0]

        if path == "/":
            self.send_file(BASE_DIR / "static" / "index.html", "text/html")
        elif path == "/api/channels":
            refresh_channels()
            self.send_api([{
                "id": c["id"], "num": c["num"], "name": c["name"],
                "logo": c["logo"], "group": c["group"],
                "provider_group": c.get("provider_group", ""),
            } for c in CHANNELS])
        elif path == "/api/epg":
            with _epg_lock:
                self.send_api(epg_data)
        elif path == "/api/status":
            self.send_api({"channel": active["channel"]})
        elif path.startswith("/streams/"):
            fname = path.split("/")[-1]
            fpath = STREAM_DIR / fname
            if fpath.exists():
                ct = "application/vnd.apple.mpegurl" if fname.endswith(".m3u8") else "video/mp2t"
                self.send_file(fpath, ct, cache=False)
            else:
                self.send_error(404)
        elif path.startswith("/static/"):
            fpath = BASE_DIR / path.lstrip("/")
            if fpath.exists():
                ct = "text/css" if path.endswith(".css") else "application/javascript"
                self.send_file(fpath, ct)
            else:
                self.send_error(404)
        else:
            self.send_error(404)

    def do_POST(self):
        path = self.path.split("?")[0]

        if path.startswith("/api/play/"):
            cid = path.split("/")[-1]
            ch = CHAN_MAP.get(cid)
            if not ch:
                self.send_api({"error": "Channel not found"}, 404)
                return
            print(f"[PLAY] {ch['name']}")
            ok = start_stream(ch)
            if ok:
                self.send_api({"ok": True, "channel": cid})
            else:
                self.send_api({"error": "Stream failed to start"}, 500)
        elif path == "/api/stop":
            stop_stream()
            print("[STOP]")
            self.send_api({"ok": True})
        else:
            self.send_error(404)

    def send_api(self, data, code=200):
        body = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", len(body))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def send_file(self, fpath, content_type, cache=True):
        try:
            data = fpath.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", len(data))
            if not cache:
                self.send_header("Cache-Control", "no-cache, no-store")
            self.end_headers()
            self.wfile.write(data)
        except Exception:
            self.send_error(500)


class ThreadedServer(HTTPServer):
    allow_reuse_address = True

    def process_request(self, request, client_address):
        t = threading.Thread(target=self._handle, args=(request, client_address))
        t.daemon = True
        t.start()

    def _handle(self, request, client_address):
        try:
            self.finish_request(request, client_address)
        except Exception:
            self.handle_error(request, client_address)
        finally:
            self.shutdown_request(request)


def main():
    clean_streams()
    print(f"kvarkStream v1.0")
    print(f"Channels: {len(CHANNELS)}")
    for ch in CHANNELS:
        print(f"  {ch['num']:>3}: {ch['name']} [{ch['group']}]")
    print(f"\nhttp://{HOST}:{PORT}")

    server = ThreadedServer((HOST, PORT), Handler)

    def shutdown(sig, frame):
        print("\nShutting down...")
        stop_stream()
        server.shutdown()
        sys.exit(0)

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    server.serve_forever()


if __name__ == "__main__":
    main()
