#!/usr/bin/env python3
"""Plex Open Web: a small authenticated web UI for a local Plex server.

This app uses the Plex API with your server token, then proxies metadata,
posters, and media parts through its own cookie-authenticated web server. It
does not bypass Plex DRM or account systems; it is intended for a server and
media library you control.
"""

from __future__ import annotations

import base64
import collections
import gzip
import hashlib
import hmac
import http.cookies
import io
import json
import mimetypes
import os
import re
import secrets
import shutil
import stat
import struct
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple


ROOT = Path(__file__).resolve().parent
STATIC_DIR = ROOT / "static"
APP_VERSION = "0.26.4"
COOKIE_NAME = "plex_open_session"
MY_LIST_MAX_ITEMS = 500
MY_LIST_LOCK = threading.Lock()
PLAY_QUEUE_MAX_ITEMS = 100
PLAY_QUEUE_LOCK = threading.Lock()
STREAM_CHUNK_SIZE = 64 * 1024
TRANSCODE_STARTUP_CHUNK_SIZE = 32 * 1024
HLS_SEGMENT_PATTERN = re.compile(r"segment-\d{5}\.ts")
PLEX_HLS_SESSION_PATTERN = re.compile(r"^[a-f0-9]{32}$")
PLEX_HLS_VARIANT_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
PLEX_HLS_SEGMENT_PATTERN = re.compile(r"^\d{5}\.ts$")
PLEX_HLS_WARMUP_SEGMENT = "00000.ts"
MATCH_GUID_PATTERN = re.compile(r"^plex://(movie|show)/[A-Za-z0-9._-]{1,160}$")
MATCH_LANGUAGE_PATTERN = re.compile(r"^[a-z]{2}(?:-[A-Z]{2})?$")
JSON_COMPRESSION_MIN_BYTES = 1024
BROWSE_CACHE_CONTROL = "private, max-age=3, stale-if-error=86400"
POSTER_WIDTH = 480
POSTER_HEIGHT = 720
ART_WIDTH = 1280
ART_HEIGHT = 720
DEFAULT_PREFS = (
    "/var/lib/plexmediaserver/Library/Application Support/"
    "Plex Media Server/Preferences.xml"
)


def load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for raw_line in path.read_text(errors="ignore").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


load_dotenv(ROOT / ".env")


def env_bool(name: str, default: bool = False) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def env_int(name: str, default: int) -> int:
    value = os.environ.get(name)
    if value is None:
        return default
    try:
        return int(value)
    except ValueError:
        return default


class Settings:
    host = os.environ.get("APP_HOST", "0.0.0.0")
    port = env_int("APP_PORT", 5055)
    app_password = os.environ.get("APP_PASSWORD", "")
    app_secret = os.environ.get("APP_SECRET") or secrets.token_urlsafe(48)
    secure_cookie = env_bool("APP_SECURE_COOKIE", False)
    disable_auth = env_bool("APP_DISABLE_AUTH", False)
    session_days = env_int("APP_SESSION_DAYS", 30)
    plex_base_url = os.environ.get("PLEX_BASE_URL", "http://127.0.0.1:32400").rstrip("/")
    plex_token = os.environ.get("PLEX_TOKEN", "")
    plex_preferences_path = os.environ.get("PLEX_PREFERENCES_PATH", DEFAULT_PREFS)
    request_timeout = env_int("PLEX_REQUEST_TIMEOUT", 30)
    stream_timeout = env_int("PLEX_STREAM_TIMEOUT", 3600)
    ffmpeg_path = os.environ.get("FFMPEG_PATH", "ffmpeg")
    saved_media_dir = os.environ.get("SAVED_MEDIA_DIR", str(ROOT.parent / "plex-open-web-saved"))
    hls_cache_ttl = env_int("HLS_CACHE_TTL", 4 * 60 * 60)
    hls_cache_max_bytes = env_int("HLS_CACHE_MAX_BYTES", 6 * 1024 * 1024 * 1024)
    hls_startup_timeout = env_int("HLS_STARTUP_TIMEOUT", 15)
    hls_transcode_timeout = env_int("HLS_TRANSCODE_TIMEOUT", 4 * 60 * 60)
    hls_background_grace = env_int("HLS_BACKGROUND_GRACE", 10 * 60)
    hls_background_max_grace = env_int("HLS_BACKGROUND_MAX_GRACE", 12 * 60 * 60)
    subtitle_extract_timeout = env_int("SUBTITLE_EXTRACT_TIMEOUT", 300)
    subtitle_cache_ttl = env_int("SUBTITLE_CACHE_TTL", 30 * 24 * 60 * 60)
    subtitle_cache_max_bytes = env_int("SUBTITLE_CACHE_MAX_BYTES", 256 * 1024 * 1024)
    intro_analysis_enabled = env_bool("INTRO_ANALYSIS_ENABLED", True)
    intro_analysis_window_seconds = env_int("INTRO_ANALYSIS_WINDOW_SECONDS", 12 * 60)
    intro_analysis_min_seconds = env_int("INTRO_ANALYSIS_MIN_SECONDS", 20)
    intro_analysis_max_seconds = env_int("INTRO_ANALYSIS_MAX_SECONDS", 3 * 60)
    intro_analysis_seed_episodes = env_int("INTRO_ANALYSIS_SEED_EPISODES", 3)
    intro_analysis_timeout = env_int("INTRO_ANALYSIS_TIMEOUT", 180)
    data_dir = Path(os.environ.get("APP_DATA_DIR", str(ROOT.parent / "plex-open-web-data")))
    media_delete_enabled = env_bool("MEDIA_DELETE_ENABLED", False)
    media_delete_roots = os.environ.get("MEDIA_DELETE_ROOTS", "")
    media_delete_plan_ttl = env_int("MEDIA_DELETE_PLAN_TTL", 300)
    qbittorrent_backup_dir = os.environ.get("QBITTORRENT_BACKUP_DIR", "")
    opensubtitles_base_url = os.environ.get(
        "OPENSUBTITLES_BASE_URL", "https://api.opensubtitles.com/api/v1"
    )
    opensubtitles_api_key = os.environ.get("OPENSUBTITLES_API_KEY", "")
    opensubtitles_username = os.environ.get("OPENSUBTITLES_USERNAME", "")
    opensubtitles_password = os.environ.get("OPENSUBTITLES_PASSWORD", "")
    opensubtitles_user_agent = os.environ.get(
        "OPENSUBTITLES_USER_AGENT", f"PlexOpenWeb v{APP_VERSION}"
    )


class TimedResultCache:
    """Small bounded cache that also coalesces concurrent identical work."""

    def __init__(self, max_entries: int = 128) -> None:
        self.max_entries = max_entries
        self.lock = threading.Lock()
        self.values: "collections.OrderedDict[str, Tuple[float, Any]]" = collections.OrderedDict()
        self.inflight: Dict[str, Dict[str, Any]] = {}
        self.generation = 0

    def get_or_load(self, key: str, ttl: float, loader: Callable[[], Any]) -> Any:
        with self.lock:
            now = time.monotonic()
            cached = self.values.get(key)
            if cached and cached[0] > now:
                self.values.move_to_end(key)
                return cached[1]
            if cached:
                self.values.pop(key, None)
            pending = self.inflight.get(key)
            owner = pending is None
            if owner:
                pending = {"event": threading.Event(), "generation": self.generation}
                self.inflight[key] = pending

        if not owner:
            pending["event"].wait(Settings.request_timeout + 5)
            if "error" in pending:
                raise pending["error"]
            if "result" in pending:
                return pending["result"]
            return self.get_or_load(key, ttl, loader)

        try:
            result = loader()
        except BaseException as exc:
            with self.lock:
                pending["error"] = exc
                self.inflight.pop(key, None)
                pending["event"].set()
            raise

        with self.lock:
            pending["result"] = result
            if pending["generation"] == self.generation:
                self.values[key] = (time.monotonic() + ttl, result)
                self.values.move_to_end(key)
                while len(self.values) > self.max_entries:
                    self.values.popitem(last=False)
            self.inflight.pop(key, None)
            pending["event"].set()
        return result

    def clear(self) -> None:
        with self.lock:
            self.generation += 1
            self.values.clear()


API_CACHE = TimedResultCache()
BROWSE_EXECUTOR = ThreadPoolExecutor(max_workers=8, thread_name_prefix="plex-browse")
INTRO_ANALYSIS_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="intro-analysis")
STATIC_CACHE_LOCK = threading.Lock()
STATIC_CACHE: Dict[Path, Tuple[int, bytes]] = {}


MY_LIST_FILE = Settings.data_dir / "my-list.json"
PLAY_QUEUE_FILE = Settings.data_dir / "play-queue.json"
PLAYBACK_RESTARTS_FILE = Settings.data_dir / "playback-restarts.json"
PLAYBACK_RESTARTS_MAX_ITEMS = 1000
PLAYBACK_RESTARTS_LOCK = threading.Lock()
PLAYBACK_RESTARTS_CACHE: Optional[Dict[str, Dict[str, int]]] = None
MEDIA_DELETE_LOG_FILE = Settings.data_dir / "media-delete-log.jsonl"
MEDIA_DELETE_LOCK = threading.Lock()
EMBEDDED_SUBTITLE_CACHE_LOCK = threading.Lock()
INTRO_MARKERS_FILE = Settings.data_dir / "intro-markers.json"
INTRO_MARKERS_LOCK = threading.Lock()
INTRO_MARKERS_CACHE: Optional[Dict[str, Any]] = None
INTRO_JOBS_LOCK = threading.Lock()
INTRO_JOBS: Dict[str, Dict[str, Any]] = {}
INTRO_FINGERPRINT_HZ = 8.077
INTRO_FINGERPRINT_DELAY_SECONDS = 2.6
INTRO_FINGERPRINT_MASKS = (
    0x000000FF,
    0x0000FF00,
    0x00FF0000,
    0xFF000000,
    0x11111111,
    0x22222222,
    0x44444444,
    0x88888888,
)
BYTE_BIT_COUNTS = tuple(bin(value).count("1") for value in range(256))
VIDEO_EXTENSIONS = {
    ".3g2", ".3gp", ".asf", ".avi", ".flv", ".m2ts", ".m4v", ".mkv", ".mov",
    ".mp4", ".mpeg", ".mpg", ".mts", ".ogm", ".ogv", ".ts", ".vob", ".webm", ".wmv",
}
MEDIA_SIDECAR_EXTENSIONS = {
    ".ass", ".idx", ".jpeg", ".jpg", ".nfo", ".png", ".sfv", ".srt", ".ssa",
    ".sub", ".txt", ".vtt", ".webp",
}


def read_plex_token_from_preferences(path: str) -> str:
    try:
        text = Path(path).read_text(errors="ignore")
    except OSError:
        return ""
    match = re.search(r'PlexOnlineToken="([^"]+)"', text)
    return match.group(1) if match else ""


if not Settings.plex_token:
    Settings.plex_token = read_plex_token_from_preferences(Settings.plex_preferences_path)


def json_bytes(payload: Any) -> bytes:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def b64url_decode(data: str) -> bytes:
    pad = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode((data + pad).encode("ascii"))


def sign_payload(payload: str) -> str:
    digest = hmac.new(Settings.app_secret.encode("utf-8"), payload.encode("ascii"), hashlib.sha256)
    return b64url(digest.digest())


def make_session_cookie() -> str:
    now = int(time.time())
    payload = b64url(json_bytes({"iat": now, "exp": now + Settings.session_days * 86400}))
    return f"{payload}.{sign_payload(payload)}"


def verify_session_cookie(value: str) -> bool:
    if not value or "." not in value:
        return False
    payload, signature = value.rsplit(".", 1)
    expected = sign_payload(payload)
    if not hmac.compare_digest(signature, expected):
        return False
    try:
        data = json.loads(b64url_decode(payload).decode("utf-8"))
    except (ValueError, json.JSONDecodeError):
        return False
    return int(data.get("exp", 0)) >= int(time.time())


def parse_cookies(header: str) -> Dict[str, str]:
    cookies = http.cookies.SimpleCookie()
    cookies.load(header or "")
    return {key: morsel.value for key, morsel in cookies.items()}


def safe_static_path(url_path: str) -> Optional[Path]:
    if url_path == "/":
        url_path = "/index.html"
    rel = urllib.parse.unquote(url_path.lstrip("/"))
    target = (STATIC_DIR / rel).resolve()
    try:
        target.relative_to(STATIC_DIR.resolve())
    except ValueError:
        return None
    if target.is_dir():
        target = target / "index.html"
    return target if target.exists() and target.is_file() else None


def safe_plex_path(path: str, prefix: str = "/") -> Optional[str]:
    if not path or not path.startswith(prefix) or "\x00" in path:
        return None
    return urllib.parse.quote(path, safe="/:@!$&'()*+,;=-._~%")


PLEX_IMAGE_QUERY_KEYS = {"width", "height", "minSize", "upscale", "quality"}


def plex_image_request(path: str) -> Tuple[Optional[str], Dict[str, str]]:
    parsed = urllib.parse.urlsplit(path)
    plex_path = safe_plex_path(parsed.path)
    if not plex_path:
        return None, {}
    query = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
    params = {
        key: values[-1]
        for key, values in query.items()
        if key in PLEX_IMAGE_QUERY_KEYS and values
    }
    if plex_path == "/photo/:/transcode":
        source = query.get("url", [""])[-1]
        source_path = safe_plex_path(urllib.parse.urlsplit(source).path)
        if not source_path:
            return None, {}
        plex_path = source_path
    return plex_path, params


def plex_image_upstream_request(path: str) -> Tuple[Optional[str], Dict[str, str]]:
    source_path, params = plex_image_request(path)
    if not source_path:
        return None, {}
    if not params:
        return source_path, {}
    return "/photo/:/transcode", {"url": source_path, **params}


def to_int(value: Optional[str]) -> Optional[int]:
    if value in (None, ""):
        return None
    try:
        return int(float(value))
    except ValueError:
        return None


def to_float(value: Optional[str]) -> Optional[float]:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except ValueError:
        return None


def format_bytes(value: int) -> str:
    amount = float(max(0, value))
    units = ["B", "KB", "MB", "GB", "TB"]
    unit = units[0]
    for candidate in units:
        unit = candidate
        if amount < 1024 or candidate == units[-1]:
            break
        amount /= 1024
    return f"{amount:.0f} {unit}" if unit == "B" else f"{amount:.1f} {unit}"


def read_stream_chunk(stream: Any, chunk_size: int = STREAM_CHUNK_SIZE) -> bytes:
    read1 = getattr(stream, "read1", None)
    if callable(read1):
        return read1(chunk_size)
    return stream.read(chunk_size)


def copy_stream(stream: Any, output: Any, chunk_size: int = STREAM_CHUNK_SIZE) -> None:
    while True:
        chunk = read_stream_chunk(stream, chunk_size)
        if not chunk:
            break
        output.write(chunk)
        output.flush()


def write_chunked(output: Any, chunk: bytes) -> None:
    if not chunk:
        return
    output.write(f"{len(chunk):x}\r\n".encode("ascii"))
    output.write(chunk)
    output.write(b"\r\n")
    output.flush()


def copy_chunked_stream(stream: Any, output: Any, chunk_size: int = STREAM_CHUNK_SIZE) -> None:
    while True:
        chunk = read_stream_chunk(stream, chunk_size)
        if not chunk:
            break
        write_chunked(output, chunk)


def finish_chunked(output: Any) -> None:
    output.write(b"0\r\n\r\n")
    output.flush()


def unix_date(value: Optional[str]) -> Optional[str]:
    stamp = to_int(value)
    if not stamp:
        return None
    return time.strftime("%Y-%m-%d", time.localtime(stamp))


class PlexClient:
    def __init__(self, base_url: str, token: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token

    def _url(self, path: str, params: Optional[Dict[str, Any]] = None) -> str:
        if not path.startswith("/"):
            path = "/" + path
        query: Dict[str, Any] = dict(params or {})
        query["X-Plex-Token"] = self.token
        return f"{self.base_url}{path}?{urllib.parse.urlencode(query, doseq=True)}"

    def open(
        self,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
        timeout: Optional[int] = None,
        method: Optional[str] = None,
    ):
        if not self.token:
            raise RuntimeError("PLEX_TOKEN is not configured and could not be read from Preferences.xml")
        request_headers = {
            "Accept": "application/xml, */*",
            "X-Plex-Product": "Plex Open Web",
            "X-Plex-Client-Identifier": "plex-open-web",
        }
        request_headers.update(headers or {})
        request = urllib.request.Request(self._url(path, params), headers=request_headers, method=method)
        return urllib.request.urlopen(request, timeout=timeout or Settings.request_timeout)

    def xml(self, path: str, params: Optional[Dict[str, Any]] = None) -> ET.Element:
        with self.open(path, params=params) as response:
            return ET.fromstring(response.read())


PLEX = PlexClient(Settings.plex_base_url, Settings.plex_token)
OPENSUBTITLES_SESSION: Dict[str, Any] = {
    "token": "",
    "base_url": "",
    "expires_at": 0,
    "user": None,
}


def library_from_xml(elem: ET.Element) -> Dict[str, Any]:
    return {
        "key": elem.get("key"),
        "title": elem.get("title"),
        "type": elem.get("type"),
        "agent": elem.get("agent"),
        "scanner": elem.get("scanner"),
        "language": elem.get("language"),
        "updatedAt": to_int(elem.get("updatedAt")),
        "createdAt": to_int(elem.get("createdAt")),
    }


def cached_server_info() -> Dict[str, Any]:
    def load() -> Dict[str, Any]:
        root = PLEX.xml("/")
        return {
            "friendlyName": root.get("friendlyName"),
            "machineIdentifier": root.get("machineIdentifier"),
            "platform": root.get("platform"),
            "version": root.get("version"),
            "updatedAt": root.get("updatedAt"),
        }

    return API_CACHE.get_or_load(f"server:{id(PLEX)}", 30.0, load)


def cached_libraries() -> List[Dict[str, Any]]:
    def load() -> List[Dict[str, Any]]:
        root = PLEX.xml("/library/sections")
        return [library_from_xml(child) for child in root.findall("Directory")]

    return API_CACHE.get_or_load(f"libraries:{id(PLEX)}", 15.0, load)


def image_url(
    path: Optional[str],
    width: int = POSTER_WIDTH,
    height: int = POSTER_HEIGHT,
    quality: int = 88,
) -> Optional[str]:
    if not path:
        return None
    plex_path, params = plex_image_request(path)
    if not plex_path:
        return None
    params.setdefault("width", str(width))
    params.setdefault("height", str(height))
    params.setdefault("minSize", "1")
    params.setdefault("upscale", "0")
    params.setdefault("quality", str(quality))
    resized_path = plex_path
    if params:
        resized_path += "?" + urllib.parse.urlencode(params)
    return "/api/image?" + urllib.parse.urlencode({"path": resized_path})


LANGUAGE_CODES = {
    "eng": "en",
    "spa": "es",
    "fre": "fr",
    "fra": "fr",
    "ger": "de",
    "deu": "de",
    "ita": "it",
    "por": "pt",
    "dut": "nl",
    "nld": "nl",
    "gre": "el",
    "ell": "el",
    "jpn": "ja",
    "kor": "ko",
    "chi": "zh",
    "zho": "zh",
    "rus": "ru",
    "ara": "ar",
    "hin": "hi",
}
LANGUAGE_NAMES = {
    "el": "Greek",
    "en": "English",
    "es": "Spanish",
    "fr": "French",
    "de": "German",
    "it": "Italian",
    "pt": "Portuguese",
    "nl": "Dutch",
    "ja": "Japanese",
    "ko": "Korean",
    "zh": "Chinese",
    "ru": "Russian",
    "ar": "Arabic",
    "hi": "Hindi",
}
TEXT_SUBTITLE_CODECS = {"srt", "subrip", "vtt", "webvtt", "ass", "ssa"}
LOCAL_SUBTITLE_EXTENSIONS = {"srt", "vtt", "ass", "ssa"}
BROWSER_AUDIO_CODECS = {"aac", "mp3", "mp4a", "opus"}
BROWSER_VIDEO_CODECS = {"h264", "avc1"}
TRANSCODE_AUDIO_CODECS = {"ac3", "eac3", "dca", "dts", "truehd", "mlp", "flac"}
SAVE_JOBS: Dict[str, Dict[str, Any]] = {}
SAVE_JOBS_LOCK = threading.Lock()
HLS_JOBS: Dict[str, Dict[str, Any]] = {}
HLS_JOBS_LOCK = threading.Lock()
PLEX_HLS_SESSIONS: Dict[str, Dict[str, Any]] = {}
PLEX_HLS_SESSIONS_LOCK = threading.Lock()
PLEX_HLS_RECOVERY_LOCK = threading.Lock()


def subtitle_codec_aliases(codec: Optional[str]) -> set:
    normalized = (codec or "").strip().lower()
    aliases = {normalized} if normalized else set()
    if normalized == "srt":
        aliases.add("subrip")
    elif normalized == "subrip":
        aliases.add("srt")
    elif normalized == "vtt":
        aliases.add("webvtt")
    elif normalized == "webvtt":
        aliases.add("vtt")
    return aliases


def part_stream_url(part_key: Optional[str]) -> Optional[str]:
    if not part_key:
        return None
    return "/api/stream?" + urllib.parse.urlencode({"partKey": part_key})


def compatible_stream_url(
    part_key: Optional[str],
    transcode_video: bool = False,
    rating_key: Optional[str] = None,
) -> Optional[str]:
    if not part_key:
        return None
    params = {"partKey": part_key}
    if rating_key:
        params["ratingKey"] = rating_key
    if transcode_video:
        params["video"] = "h264"
    return "/api/stream-compatible?" + urllib.parse.urlencode(params)


def original_download_url(rating_key: Optional[str]) -> Optional[str]:
    if not rating_key:
        return None
    return "/api/download-original?" + urllib.parse.urlencode({"ratingKey": rating_key})


def subtitle_url(stream_key: Optional[str], codec: Optional[str]) -> Optional[str]:
    if not stream_key:
        return None
    return "/api/subtitle?" + urllib.parse.urlencode(
        {"streamKey": stream_key, "codec": (codec or "").lower()}
    )


def embedded_subtitle_url(
    rating_key: Optional[str],
    part_id: Optional[str],
    stream_id: Optional[str],
    stream_index: Optional[str],
    codec: Optional[str],
) -> Optional[str]:
    if not rating_key or not part_id or not stream_id or stream_index in (None, ""):
        return None
    return "/api/embedded-subtitle?" + urllib.parse.urlencode(
        {
            "ratingKey": rating_key,
            "partId": part_id,
            "streamId": stream_id,
            "streamIndex": stream_index,
            "codec": (codec or "").lower(),
        }
    )


def language_code(value: Optional[str]) -> str:
    code = (value or "und").lower()
    return LANGUAGE_CODES.get(code, code)


def subtitle_language_name(code: Optional[str]) -> str:
    normalized = language_code(code)
    return LANGUAGE_NAMES.get(normalized, normalized.upper() if normalized != "und" else "Subtitle")


def opensubtitles_language_code(value: Optional[str], default: str = "el") -> str:
    code = language_code(value or default).strip().lower()
    return code if code and code != "und" else default


def bool_attr(elem: ET.Element, name: str) -> bool:
    return elem.get(name) == "1"


def truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def subtitle_from_stream(
    elem: ET.Element,
    rating_key: Optional[str] = None,
    part_elem: Optional[ET.Element] = None,
) -> Optional[Dict[str, Any]]:
    if elem.get("streamType") != "3":
        return None
    codec = (elem.get("codec") or elem.get("format") or "").lower()
    stream_key = elem.get("key")
    stream_id = elem.get("id")
    stream_index = elem.get("index")
    part_id = part_elem.get("id") if part_elem is not None else None
    sidecar_url = subtitle_url(stream_key, codec) if codec in TEXT_SUBTITLE_CODECS else None
    embedded_url = (
        embedded_subtitle_url(rating_key, part_id, stream_id, stream_index, codec)
        if codec in TEXT_SUBTITLE_CODECS and not sidecar_url
        else None
    )
    subtitle_stream_url = sidecar_url or embedded_url
    supported = codec in TEXT_SUBTITLE_CODECS and bool(subtitle_stream_url)
    label_parts = [
        elem.get("displayTitle") or elem.get("language") or elem.get("title") or "Subtitle",
        elem.get("title") if elem.get("title") != elem.get("displayTitle") else None,
    ]
    if bool_attr(elem, "forced"):
        label_parts.append("Forced")
    if bool_attr(elem, "hearingImpaired"):
        label_parts.append("SDH")
    label = " - ".join(part for part in label_parts if part)
    return {
        "id": elem.get("id"),
        "key": stream_key,
        "partId": part_id,
        "streamId": stream_id,
        "streamIndex": to_int(stream_index),
        "codec": codec or None,
        "language": elem.get("language"),
        "languageCode": elem.get("languageCode"),
        "srclang": language_code(elem.get("languageCode")),
        "title": elem.get("title"),
        "displayTitle": elem.get("displayTitle"),
        "label": label,
        "default": bool_attr(elem, "default"),
        "selected": bool_attr(elem, "selected"),
        "forced": bool_attr(elem, "forced"),
        "hearingImpaired": bool_attr(elem, "hearingImpaired"),
        "external": bool_attr(elem, "external") or bool(stream_key),
        "embedded": bool(embedded_url),
        "supported": supported,
        "source": "embedded" if embedded_url else ("plex" if stream_key else None),
        "subtitleUrl": subtitle_stream_url if supported else None,
    }


def local_subtitle_url(rating_key: str, filename: str, codec: str) -> str:
    return "/api/local-subtitle?" + urllib.parse.urlencode(
        {"ratingKey": rating_key, "name": filename, "codec": codec}
    )


def subtitle_filename_tokens(media_path: Path, subtitle_path: Path) -> List[str]:
    stem = subtitle_path.stem
    prefix = media_path.stem
    if stem == prefix:
        return []
    if stem.startswith(prefix):
        stem = stem[len(prefix) :]
    stem = stem.strip(" ._-")
    return [token.lower() for token in re.split(r"[ ._-]+", stem) if token]


def infer_sidecar_language(media_path: Path, subtitle_path: Path) -> str:
    ignored = {"default", "forced", "sdh", "cc", "hi", "opensubtitles"}
    for token in subtitle_filename_tokens(media_path, subtitle_path):
        if token in ignored or token.startswith("opensubtitles"):
            continue
        code = language_code(token)
        if token in LANGUAGE_CODES or code in LANGUAGE_NAMES:
            return code
    return "und"


def local_subtitle_from_path(
    rating_key: str,
    media_path: Path,
    subtitle_path: Path,
    selected: bool = False,
) -> Optional[Dict[str, Any]]:
    codec = subtitle_path.suffix.lower().lstrip(".")
    if codec not in LOCAL_SUBTITLE_EXTENSIONS:
        return None
    tokens = set(subtitle_filename_tokens(media_path, subtitle_path))
    srclang = infer_sidecar_language(media_path, subtitle_path)
    source = "OpenSubtitles" if any(token.startswith("opensubtitles") for token in tokens) else "Local"
    label_parts = [subtitle_language_name(srclang), source]
    if "forced" in tokens:
        label_parts.append("Forced")
    if tokens.intersection({"sdh", "cc", "hi"}):
        label_parts.append("SDH")
    label = " - ".join(part for part in label_parts if part)
    return {
        "id": f"local:{subtitle_path.name}",
        "key": subtitle_path.name,
        "codec": codec,
        "language": subtitle_language_name(srclang) if srclang != "und" else None,
        "languageCode": srclang,
        "srclang": srclang,
        "title": subtitle_path.name,
        "displayTitle": label,
        "label": label,
        "default": "default" in tokens,
        "selected": selected,
        "forced": "forced" in tokens,
        "hearingImpaired": bool(tokens.intersection({"sdh", "cc", "hi"})),
        "external": True,
        "supported": True,
        "source": source.lower(),
        "subtitleUrl": local_subtitle_url(rating_key, subtitle_path.name, codec),
    }


def local_subtitles_for_part(rating_key: Optional[str], part_file: Optional[str]) -> List[Dict[str, Any]]:
    if not rating_key or not part_file:
        return []
    media_path = Path(part_file)
    if not media_path.is_absolute():
        return []
    try:
        candidates = sorted(media_path.parent.iterdir(), key=lambda path: path.name.lower())
    except OSError:
        return []
    subtitles: List[Dict[str, Any]] = []
    for candidate in candidates:
        if not candidate.is_file():
            continue
        if candidate.suffix.lower().lstrip(".") not in LOCAL_SUBTITLE_EXTENSIONS:
            continue
        if candidate.stem != media_path.stem and not candidate.name.startswith(f"{media_path.stem}."):
            continue
        subtitle = local_subtitle_from_path(rating_key, media_path, candidate)
        if subtitle:
            subtitles.append(subtitle)
    return subtitles


def subtitles_for_part(
    rating_key: Optional[str],
    part_elem: ET.Element,
) -> List[Dict[str, Any]]:
    subtitles: List[Dict[str, Any]] = []
    for stream in part_elem.findall("Stream"):
        subtitle = subtitle_from_stream(stream, rating_key, part_elem)
        if subtitle is not None:
            subtitles.append(subtitle)
    subtitles.extend(local_subtitles_for_part(rating_key, part_elem.get("file")))
    return subtitles


def has_preferred_supported_subtitle(subtitles: List[Dict[str, Any]]) -> bool:
    return any(
        subtitle.get("supported")
        and (subtitle.get("selected") or subtitle.get("default") or subtitle.get("forced"))
        for subtitle in subtitles
    )


def media_is_direct_playable(media_elem: ET.Element) -> bool:
    audio_codec = (media_elem.get("audioCodec") or "").lower()
    video_codec = (media_elem.get("videoCodec") or "").lower()
    needs_audio_transcode = audio_codec in TRANSCODE_AUDIO_CODECS or (
        audio_codec and audio_codec not in BROWSER_AUDIO_CODECS
    )
    needs_video_transcode = bool(video_codec and video_codec not in BROWSER_VIDEO_CODECS)
    return not needs_audio_transcode and not needs_video_transcode


def media_candidate_rank(
    media_elem: ET.Element,
    subtitles: List[Dict[str, Any]],
) -> Tuple[int, int, int, int]:
    container = (media_elem.get("container") or "").lower()
    return (
        int(has_preferred_supported_subtitle(subtitles)),
        int(media_is_direct_playable(media_elem)),
        int(media_elem.get("optimizedForStreaming") in {"1", "true", "True"}),
        int(container in {"mp4", "m4v", "mov"}),
    )


def media_details(media_elem: Optional[ET.Element], part_elem: ET.Element) -> Dict[str, Any]:
    return {
        "partId": part_elem.get("id"),
        "partKey": part_elem.get("key"),
        "container": media_elem.get("container") if media_elem is not None else None,
        "videoCodec": media_elem.get("videoCodec") if media_elem is not None else None,
        "audioCodec": media_elem.get("audioCodec") if media_elem is not None else None,
        "videoResolution": media_elem.get("videoResolution") if media_elem is not None else None,
        "bitrate": to_int(media_elem.get("bitrate")) if media_elem is not None else None,
        "file": Path(part_elem.get("file", "")).name if part_elem.get("file") else None,
        "size": to_int(part_elem.get("size")),
        "duration": to_int(part_elem.get("duration")),
    }


class MediaUnavailable(Exception):
    """A client followed a cached link after Plex moved the video to Trash."""


def unavailable_source(node: ET.Element) -> bool:
    return bool(to_int(node.get("deletedAt"))) or any(
        (node.get(flag) or "").lower() in {"0", "false"} for flag in ("exists", "accessible")
    )


def available_parts(elem: ET.Element) -> Iterable[Tuple[ET.Element, ET.Element]]:
    for media in elem.findall("Media"):
        if unavailable_source(media):
            continue
        part = media.find("Part")
        if part is not None and not unavailable_source(part):
            yield media, part


def unavailable_video(elem: ET.Element) -> bool:
    # Show and season directories can be marked deleted while still containing live episodes.
    if elem.tag != "Video":
        return False
    if unavailable_source(elem):
        return True
    # Lightweight Plex responses can omit Media or Part entirely. Absence isn't a deletion.
    versions = elem.findall("Media")
    for media in versions:
        part = media.find("Part")
        if not unavailable_source(media) and (part is None or not unavailable_source(part)):
            return False
    return bool(versions)


def selected_version(elem: ET.Element) -> Optional[Tuple[ET.Element, ET.Element, List[Dict[str, Any]]]]:
    candidates = [
        (media, part, subtitles_for_part(elem.get("ratingKey"), part))
        for media, part in available_parts(elem)
    ]
    if not candidates:
        return None

    return max(
        candidates,
        key=lambda candidate: media_candidate_rank(candidate[0], candidate[2]),
    )


def first_part(elem: ET.Element) -> Tuple[Optional[str], Dict[str, Any], List[Dict[str, Any]]]:
    selected = selected_version(elem)
    if selected is None:
        return None, {}, []
    selected_media, selected_part, selected_subtitles = selected
    return selected_part.get("key"), media_details(selected_media, selected_part), selected_subtitles


def media_part_indices(elem: ET.Element, part_key: str) -> Optional[Tuple[int, int]]:
    for media_index, media in enumerate(elem.findall("Media")):
        if unavailable_source(media):
            continue
        for part_index, part in enumerate(media.findall("Part")):
            if unavailable_source(part):
                continue
            candidate = safe_plex_path(part.get("key") or "", prefix="/library/parts/")
            if candidate == part_key:
                return media_index, part_index
    return None


def playback_info(
    part_key: Optional[str],
    media: Dict[str, Any],
    rating_key: Optional[str] = None,
) -> Dict[str, Any]:
    audio_codec = (media.get("audioCodec") or "").lower()
    video_codec = (media.get("videoCodec") or "").lower()
    needs_audio_transcode = audio_codec in TRANSCODE_AUDIO_CODECS or (
        audio_codec and audio_codec not in BROWSER_AUDIO_CODECS
    )
    needs_video_transcode = bool(video_codec and video_codec not in BROWSER_VIDEO_CODECS)
    needs_compatible_stream = bool(needs_audio_transcode or needs_video_transcode)
    return {
        "audioCodec": audio_codec or None,
        "videoCodec": video_codec or None,
        "directStreamUrl": part_stream_url(part_key),
        "compatibleStreamUrl": (
            compatible_stream_url(part_key, needs_video_transcode, rating_key)
            if needs_compatible_stream
            else part_stream_url(part_key)
        ),
        "compatibilityTranscodeRequired": needs_compatible_stream,
        "audioTranscodeRequired": needs_audio_transcode,
        "audioTranscodeReason": (
            f"{audio_codec.upper()} audio is not reliably supported by browser video playback"
            if needs_audio_transcode and audio_codec
            else None
        ),
        "videoTranscodeRequired": needs_video_transcode,
        "videoTranscodeReason": (
            f"{video_codec.upper()} video is not reliably supported by browser streaming"
            if needs_video_transcode
            else None
        ),
    }


def watched_threshold_reached(time_ms: Optional[int], duration_ms: Optional[int]) -> bool:
    if not time_ms or not duration_ms or duration_ms <= 0:
        return False
    remaining_ms = max(0, duration_ms - time_ms)
    return time_ms >= duration_ms * 0.9 or remaining_ms <= 120000


def update_plex_progress(rating_key: str, time_ms: int) -> None:
    PLEX.open(
        "/:/progress",
        params={
            "key": rating_key,
            "identifier": "com.plexapp.plugins.library",
            "time": max(60001, time_ms),
            "state": "stopped",
        },
        method="PUT",
        timeout=Settings.request_timeout,
    ).close()


def reset_plex_progress(rating_key: str) -> None:
    PLEX.open(
        "/:/progress",
        params={
            "key": rating_key,
            "identifier": "com.plexapp.plugins.library",
            "time": 0,
            "state": "stopped",
        },
        method="PUT",
        timeout=Settings.request_timeout,
    ).close()


def _read_playback_restarts() -> Dict[str, Dict[str, int]]:
    try:
        payload = json.loads(PLAYBACK_RESTARTS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    values = payload.get("items", {}) if isinstance(payload, dict) else {}
    if not isinstance(values, dict):
        return {}
    entries: Dict[str, Dict[str, int]] = {}
    for raw_key, raw_entry in values.items():
        rating_key = str(raw_key).strip()
        if not re.fullmatch(r"\d+", rating_key) or not isinstance(raw_entry, dict):
            continue
        plex_offset = max(0, to_int(str(raw_entry.get("plexOffset") or "0")) or 0)
        restarted_at = max(0, to_int(str(raw_entry.get("restartedAt") or "0")) or 0)
        entries[rating_key] = {
            "plexOffset": plex_offset,
            "restartedAt": restarted_at,
        }
    return dict(
        sorted(
            entries.items(),
            key=lambda item: item[1]["restartedAt"],
            reverse=True,
        )[:PLAYBACK_RESTARTS_MAX_ITEMS]
    )


def _playback_restarts_locked() -> Dict[str, Dict[str, int]]:
    global PLAYBACK_RESTARTS_CACHE
    if PLAYBACK_RESTARTS_CACHE is None:
        PLAYBACK_RESTARTS_CACHE = _read_playback_restarts()
    return PLAYBACK_RESTARTS_CACHE


def _write_playback_restarts_locked(entries: Dict[str, Dict[str, int]]) -> None:
    PLAYBACK_RESTARTS_FILE.parent.mkdir(parents=True, exist_ok=True)
    temporary = PLAYBACK_RESTARTS_FILE.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(
            {"items": entries, "updatedAt": int(time.time())},
            separators=(",", ":"),
        ),
        encoding="utf-8",
    )
    os.replace(temporary, PLAYBACK_RESTARTS_FILE)


def record_playback_restart(rating_key: str, plex_offset: int) -> None:
    with PLAYBACK_RESTARTS_LOCK:
        entries = _playback_restarts_locked()
        entries[rating_key] = {
            "plexOffset": max(0, plex_offset),
            "restartedAt": int(time.time()),
        }
        ordered = dict(
            sorted(
                entries.items(),
                key=lambda item: item[1]["restartedAt"],
                reverse=True,
            )[:PLAYBACK_RESTARTS_MAX_ITEMS]
        )
        entries.clear()
        entries.update(ordered)
        _write_playback_restarts_locked(entries)


def clear_playback_restart(rating_key: str) -> None:
    with PLAYBACK_RESTARTS_LOCK:
        entries = _playback_restarts_locked()
        if entries.pop(rating_key, None) is not None:
            _write_playback_restarts_locked(entries)


def effective_view_offset(rating_key: Optional[str], plex_offset: int) -> int:
    if not rating_key:
        return max(0, plex_offset)
    with PLAYBACK_RESTARTS_LOCK:
        entries = _playback_restarts_locked()
        entry = entries.get(rating_key)
        if entry is None:
            return max(0, plex_offset)
        baseline = entry["plexOffset"]
        if plex_offset >= 10000 and abs(plex_offset - baseline) > 30000:
            entries.pop(rating_key, None)
            _write_playback_restarts_locked(entries)
            return plex_offset
        return 0


def mark_plex_watched(rating_key: str) -> None:
    PLEX.open(
        "/:/scrobble",
        params={"identifier": "com.plexapp.plugins.library", "key": rating_key},
        timeout=Settings.request_timeout,
    ).close()


def mark_plex_unwatched(rating_key: str) -> None:
    PLEX.open(
        "/:/unscrobble",
        params={"identifier": "com.plexapp.plugins.library", "key": rating_key},
        timeout=Settings.request_timeout,
    ).close()


def saved_playback_dir(create: bool = False) -> Path:
    path = Path(Settings.saved_media_dir).expanduser()
    if not path.is_absolute():
        path = ROOT / path
    if create:
        path.mkdir(parents=True, exist_ok=True)
    return path


def saved_playback_id(rating_key: Optional[str], part_key: Optional[str]) -> Optional[str]:
    if not rating_key or not part_key:
        return None
    return hashlib.sha256(f"{rating_key}:{part_key}".encode("utf-8")).hexdigest()[:24]


def saved_playback_paths(playback_id: str, create: bool = False) -> Tuple[Path, Path, Path]:
    base = saved_playback_dir(create=create)
    return base / f"{playback_id}.mp4", base / f"{playback_id}.tmp.mp4", base / f"{playback_id}.json"


def saved_playback_stream_url(playback_id: str) -> str:
    return "/api/saved-stream?" + urllib.parse.urlencode({"id": playback_id})


def saved_playback_status(
    rating_key: Optional[str],
    part_key: Optional[str],
    media: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    playback_id = saved_playback_id(rating_key, part_key)
    if not playback_id:
        return {"state": "unavailable", "ready": False}

    final_path, _, _ = saved_playback_paths(playback_id)
    with SAVE_JOBS_LOCK:
        job = dict(SAVE_JOBS.get(playback_id) or {})
    if final_path.is_file():
        stat = final_path.stat()
        return {
            "id": playback_id,
            "state": "ready",
            "ready": True,
            "streamUrl": saved_playback_stream_url(playback_id),
            "bytes": stat.st_size,
            "updatedAt": int(stat.st_mtime),
            "media": media or {},
        }
    if job:
        return {
            "id": playback_id,
            "state": job.get("state", "saving"),
            "ready": False,
            "startedAt": job.get("startedAt"),
            "message": job.get("message"),
            "media": media or {},
        }
    return {"id": playback_id, "state": "missing", "ready": False, "media": media or {}}


def saved_playback_command(part_key: str, media: Dict[str, Any], output_path: Path) -> List[str]:
    plex_path = safe_plex_path(part_key, prefix="/library/parts/")
    if not plex_path:
        raise ValueError("bad_part_key")
    input_url = PLEX._url(plex_path, {"download": "1"})
    video_codec = (media.get("videoCodec") or "").lower()
    audio_codec = (media.get("audioCodec") or "").lower()
    transcode_video = video_codec not in BROWSER_VIDEO_CODECS
    transcode_audio = audio_codec in TRANSCODE_AUDIO_CODECS or (
        audio_codec and audio_codec not in BROWSER_AUDIO_CODECS
    )
    command = [
        Settings.ffmpeg_path,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-nostdin",
        "-fflags",
        "+genpts",
        "-i",
        input_url,
        "-map",
        "0:v:0",
        "-map",
        "0:a:0?",
        "-sn",
        "-dn",
    ]
    if transcode_video:
        command.extend(
            [
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "23",
                "-pix_fmt",
                "yuv420p",
            ]
        )
    else:
        command.extend(["-c:v", "copy"])
    if transcode_audio:
        command.extend(["-c:a", "aac", "-b:a", "160k", "-ac", "2"])
    else:
        command.extend(["-c:a", "copy"])
    command.extend(["-movflags", "+faststart", "-f", "mp4", str(output_path)])
    return command


def compatible_video_command_args(
    remote_quality: bool = False,
    transcode_video: bool = False,
) -> List[str]:
    if remote_quality:
        return [
            "-vf",
            "scale=-2:480",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-profile:v",
            "main",
            "-pix_fmt",
            "yuv420p",
            "-b:v",
            "900k",
            "-maxrate",
            "1100k",
            "-bufsize",
            "1800k",
            "-g",
            "48",
            "-keyint_min",
            "48",
            "-sc_threshold",
            "0",
        ]
    if transcode_video:
        return [
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "23",
            "-profile:v",
            "high",
            "-pix_fmt",
            "yuv420p",
            "-g",
            "48",
            "-keyint_min",
            "48",
            "-sc_threshold",
            "0",
        ]
    return ["-c:v", "copy"]


def compatible_stream_command(
    part_key: str,
    remote_quality: bool = False,
    transcode_video: bool = False,
) -> List[str]:
    plex_path = safe_plex_path(part_key, prefix="/library/parts/")
    if not plex_path:
        raise ValueError("bad_part_key")
    input_url = PLEX._url(plex_path, {"download": "1"})
    command = [
        Settings.ffmpeg_path,
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-fflags",
        "+genpts",
        "-i",
        input_url,
        "-map",
        "0:v:0",
        "-map",
        "0:a:0?",
        "-sn",
        "-dn",
    ]
    command.extend(compatible_video_command_args(remote_quality, transcode_video))
    command.extend(
        [
            "-c:a",
            "aac",
            "-b:a",
            "96k" if remote_quality else "192k",
            "-ac",
            "2",
            "-movflags",
            "frag_keyframe+delay_moov+default_base_moof",
            "-f",
            "mp4",
            "pipe:1",
        ]
    )
    return command


def hls_stream_id(
    part_key: str,
    remote_quality: bool = False,
    transcode_video: bool = False,
) -> str:
    quality = "480p" if remote_quality else "original"
    video_mode = "h264" if remote_quality or transcode_video else "copy"
    cache_key = f"hls-v2:{quality}:{video_mode}:{part_key}"
    return hashlib.sha256(cache_key.encode("utf-8")).hexdigest()[:24]


def hls_cache_dir(create: bool = False) -> Path:
    path = saved_playback_dir(create=create) / "hls"
    if create:
        path.mkdir(parents=True, exist_ok=True)
    return path


def hls_session_dir(playback_id: str, create: bool = False) -> Path:
    path = hls_cache_dir(create=create) / playback_id
    if create:
        path.mkdir(parents=True, exist_ok=True)
    return path


def hls_stream_command(
    part_key: str,
    output_dir: Path,
    remote_quality: bool = False,
    transcode_video: bool = False,
) -> List[str]:
    plex_path = safe_plex_path(part_key, prefix="/library/parts/")
    if not plex_path:
        raise ValueError("bad_part_key")
    input_url = PLEX._url(plex_path, {"download": "1"})
    command = [
        Settings.ffmpeg_path,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-nostdin",
        "-fflags",
        "+genpts",
        "-i",
        input_url,
        "-map",
        "0:v:0",
        "-map",
        "0:a:0?",
        "-sn",
        "-dn",
    ]
    command.extend(compatible_video_command_args(remote_quality, transcode_video))
    command.extend(
        [
            "-c:a",
            "aac",
            "-b:a",
            "96k" if remote_quality else "192k",
            "-ac",
            "2",
            "-hls_time",
            "4",
            "-hls_list_size",
            "0",
            "-hls_playlist_type",
            "event",
            "-hls_segment_type",
            "mpegts",
            "-hls_flags",
            "independent_segments+temp_file",
            "-hls_segment_filename",
            str(output_dir / "segment-%05d.ts"),
            str(output_dir / "index.m3u8"),
        ]
    )
    return command


def hls_manifest_text(playback_id: str, raw_manifest: str) -> str:
    lines: List[str] = []
    has_start = "#EXT-X-START:" in raw_manifest
    for raw_line in raw_manifest.splitlines():
        line = raw_line.strip()
        if line and not line.startswith("#"):
            name = Path(line).name
            if not HLS_SEGMENT_PATTERN.fullmatch(name):
                raise ValueError("invalid_hls_segment")
            line = "/api/hls-segment?" + urllib.parse.urlencode(
                {"id": playback_id, "name": name}
            )
        lines.append(line)
        if line == "#EXTM3U" and not has_start:
            lines.append("#EXT-X-START:TIME-OFFSET=0,PRECISE=YES")
    return "\n".join(lines) + "\n"


def ready_hls_manifest(session_dir: Path) -> Optional[str]:
    manifest_path = session_dir / "index.m3u8"
    try:
        raw = manifest_path.read_text(encoding="utf-8")
    except (FileNotFoundError, OSError, UnicodeDecodeError):
        return None
    segment_names = [
        Path(line.strip()).name
        for line in raw.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    if not segment_names or not all(
        HLS_SEGMENT_PATTERN.fullmatch(name) and (session_dir / name).is_file()
        for name in segment_names
    ):
        return None
    return raw


def hls_directory_size(path: Path) -> int:
    total = 0
    try:
        children = list(path.iterdir())
    except OSError:
        return 0
    for child in children:
        try:
            if child.is_file() and not child.is_symlink():
                total += child.stat().st_size
        except OSError:
            continue
    return total


def touch_hls_session(path: Path) -> None:
    try:
        os.utime(path, None)
    except OSError:
        pass


def prune_hls_cache(keep_ids: Optional[set] = None) -> None:
    root = hls_cache_dir()
    if not root.is_dir():
        return
    keep = set(keep_ids or set())
    with HLS_JOBS_LOCK:
        keep.update(
            playback_id
            for playback_id, job in HLS_JOBS.items()
            if job.get("state") == "generating"
        )
    now = time.time()
    sessions: List[Tuple[float, int, Path]] = []
    try:
        candidates = list(root.iterdir())
    except OSError:
        return
    for path in candidates:
        if not path.is_dir() or not re.fullmatch(r"[a-f0-9]{24}", path.name):
            continue
        try:
            modified = path.stat().st_mtime
        except OSError:
            continue
        if path.name not in keep and now - modified > max(60, Settings.hls_cache_ttl):
            shutil.rmtree(path, ignore_errors=True)
            with HLS_JOBS_LOCK:
                HLS_JOBS.pop(path.name, None)
            continue
        sessions.append((modified, hls_directory_size(path), path))

    total = sum(size for _, size, _ in sessions)
    maximum = max(256 * 1024 * 1024, Settings.hls_cache_max_bytes)
    for _, size, path in sorted(sessions):
        if total <= maximum:
            break
        if path.name in keep:
            continue
        shutil.rmtree(path, ignore_errors=True)
        total -= size
        with HLS_JOBS_LOCK:
            HLS_JOBS.pop(path.name, None)


def run_hls_job(
    playback_id: str,
    part_key: str,
    remote_quality: bool,
    transcode_video: bool,
) -> None:
    session_dir = hls_session_dir(playback_id, create=True)
    try:
        process = subprocess.run(
            hls_stream_command(part_key, session_dir, remote_quality, transcode_video),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            timeout=Settings.hls_transcode_timeout,
        )
        if process.returncode != 0:
            message = process.stderr.decode("utf-8", errors="ignore").strip()
            raise RuntimeError(message or "ffmpeg could not create the HLS stream")
        with HLS_JOBS_LOCK:
            HLS_JOBS[playback_id] = {"state": "ready", "message": None}
        touch_hls_session(session_dir)
        prune_hls_cache({playback_id})
    except Exception as exc:
        with HLS_JOBS_LOCK:
            HLS_JOBS[playback_id] = {"state": "error", "message": str(exc)[:500]}


def ensure_hls_stream(
    part_key: str,
    remote_quality: bool = False,
    transcode_video: bool = False,
) -> Tuple[str, Path, str]:
    plex_path = safe_plex_path(part_key, prefix="/library/parts/")
    if not plex_path:
        raise ValueError("bad_part_key")
    playback_id = hls_stream_id(plex_path, remote_quality, transcode_video)
    session_dir = hls_session_dir(playback_id)
    manifest = ready_hls_manifest(session_dir)
    if manifest and "#EXT-X-ENDLIST" in manifest:
        touch_hls_session(session_dir)
        return playback_id, session_dir, manifest

    start_job = False
    with HLS_JOBS_LOCK:
        job = HLS_JOBS.get(playback_id)
        if not job or job.get("state") not in {"generating", "ready"}:
            HLS_JOBS[playback_id] = {"state": "generating", "message": None}
            start_job = True
    if start_job:
        prune_hls_cache({playback_id})
        shutil.rmtree(session_dir, ignore_errors=True)
        session_dir.mkdir(parents=True, exist_ok=True)
        threading.Thread(
            target=run_hls_job,
            args=(playback_id, plex_path, remote_quality, transcode_video),
            daemon=True,
            name=f"plex-hls-{playback_id[:8]}",
        ).start()

    deadline = time.monotonic() + max(2, Settings.hls_startup_timeout)
    while time.monotonic() < deadline:
        manifest = ready_hls_manifest(session_dir)
        if manifest:
            touch_hls_session(session_dir)
            return playback_id, session_dir, manifest
        with HLS_JOBS_LOCK:
            job = dict(HLS_JOBS.get(playback_id) or {})
        if job.get("state") == "error":
            raise RuntimeError(job.get("message") or "HLS stream failed")
        time.sleep(0.05)
    raise TimeoutError("HLS stream did not start in time")


def plex_hls_headers(session_id: str) -> Dict[str, str]:
    return {
        "Accept": "application/vnd.apple.mpegurl, application/xml;q=0.9, */*;q=0.8",
        "X-Plex-Product": "Plex Web",
        "X-Plex-Version": APP_VERSION,
        "X-Plex-Platform": "Safari",
        "X-Plex-Platform-Version": "26.0",
        "X-Plex-Device": "OS X",
        "X-Plex-Device-Name": "Plex Open Web",
        "X-Plex-Model": "hosted",
        "X-Plex-Client-Identifier": "plex-open-web",
        "X-Plex-Session-Identifier": session_id,
    }


def plex_hls_transcode_params(
    rating_key: str,
    session_id: str,
    remote_quality: bool = False,
    media_index: int = 0,
    part_index: int = 0,
) -> Dict[str, Any]:
    # Copied H.264 can start on a sparse source keyframe while Plex still advertises
    # fixed segment lengths, shifting external subtitle cues after seeks.
    return {
        "hasMDE": "1",
        "path": f"/library/metadata/{rating_key}",
        "mediaIndex": str(media_index),
        "partIndex": str(part_index),
        "protocol": "hls",
        "fastSeek": "1",
        "directPlay": "0",
        "directStream": "0",
        "directStreamAudio": "0",
        "videoCodec": "h264",
        "audioCodec": "aac",
        "subtitles": "none",
        "subtitleSize": "100",
        "audioBoost": "100",
        "videoQuality": "60" if remote_quality else "100",
        "videoResolution": "720x480" if remote_quality else "1920x1080",
        "maxVideoBitrate": "2000" if remote_quality else "20000",
        "location": "wan" if remote_quality else "lan",
        "session": session_id,
        "X-Plex-Session-Identifier": session_id,
        "X-Plex-Incomplete-Segments": "1",
    }


def plex_hls_master_text(
    session_id: str,
    raw_manifest: str,
    upstream_session_id: Optional[str] = None,
) -> Tuple[str, set]:
    lines: List[str] = []
    variants = set()
    upstream_id = upstream_session_id or session_id
    pattern = re.compile(
        rf"(?:^|/)session/{re.escape(upstream_id)}/([A-Za-z0-9_-]+)/(?:index\.m3u8)$"
    )
    for raw_line in raw_manifest.splitlines():
        line = raw_line.strip()
        if line and not line.startswith("#"):
            match = pattern.search(urllib.parse.urlsplit(line).path)
            if not match or not PLEX_HLS_VARIANT_PATTERN.fullmatch(match.group(1)):
                raise ValueError("invalid_plex_hls_variant")
            variant = match.group(1)
            variants.add(variant)
            line = "/api/plex-hls-playlist?" + urllib.parse.urlencode(
                {"id": session_id, "variant": variant}
            )
        lines.append(line)
    if not variants:
        raise ValueError("empty_plex_hls_master")
    return "\n".join(lines) + "\n", variants


def plex_hls_playlist_text(
    session_id: str,
    variant: str,
    raw_manifest: str,
) -> str:
    raw_lines = [line.strip() for line in raw_manifest.splitlines()]
    if "#EXT-X-ENDLIST" not in raw_lines:
        raise RuntimeError("Plex returned an incomplete VOD playlist")
    has_playlist_type = any(line.startswith("#EXT-X-PLAYLIST-TYPE:") for line in raw_lines)
    lines: List[str] = []
    for line in raw_lines:
        if line and not line.startswith("#"):
            name = Path(urllib.parse.urlsplit(line).path).name
            if not PLEX_HLS_SEGMENT_PATTERN.fullmatch(name):
                raise ValueError("invalid_plex_hls_segment")
            line = "/api/plex-hls-segment?" + urllib.parse.urlencode(
                {"id": session_id, "variant": variant, "name": name}
            )
        lines.append(line)
        if line == "#EXTM3U" and not has_playlist_type:
            lines.append("#EXT-X-PLAYLIST-TYPE:VOD")
    return "\n".join(lines) + "\n"


def stop_plex_hls_upstream(session_id: str) -> None:
    try:
        PLEX.open(
            "/video/:/transcode/universal/stop",
            params={"session": session_id},
            headers=plex_hls_headers(session_id),
            timeout=Settings.request_timeout,
        ).close()
    except Exception:
        pass


def stop_plex_hls_session(session_id: str) -> bool:
    with PLEX_HLS_SESSIONS_LOCK:
        session = PLEX_HLS_SESSIONS.pop(session_id, None)
    upstream_id = session_id
    if session:
        session["stopped"] = True
        session["event"].set()
        candidate = str(session.get("upstreamId") or session_id).strip().lower()
        if PLEX_HLS_SESSION_PATTERN.fullmatch(candidate):
            upstream_id = candidate
    stop_plex_hls_upstream(upstream_id)
    return session is not None


def schedule_plex_hls_idle_stop(
    session_id: str,
    token: str,
    idle_seconds: int,
    delay: Optional[float] = None,
) -> None:
    wait_seconds = max(1.0, float(idle_seconds if delay is None else delay))
    timer = threading.Timer(
        wait_seconds,
        expire_plex_hls_session_if_idle,
        args=(session_id, token, idle_seconds),
    )
    timer.daemon = True
    timer.start()


def expire_plex_hls_session_if_idle(session_id: str, token: str, idle_seconds: int) -> None:
    reschedule_after: Optional[float] = None
    expired = False
    upstream_id = session_id
    now = time.monotonic()
    with PLEX_HLS_SESSIONS_LOCK:
        session = PLEX_HLS_SESSIONS.get(session_id)
        if not session or session.get("idleStopToken") != token:
            return
        idle_for = max(0.0, now - float(session.get("lastAccess", 0)))
        if idle_for < idle_seconds:
            reschedule_after = idle_seconds - idle_for
        else:
            PLEX_HLS_SESSIONS.pop(session_id, None)
            session["stopped"] = True
            session["event"].set()
            candidate = str(session.get("upstreamId") or session_id).strip().lower()
            if PLEX_HLS_SESSION_PATTERN.fullmatch(candidate):
                upstream_id = candidate
            expired = True
    if reschedule_after is not None:
        schedule_plex_hls_idle_stop(session_id, token, idle_seconds, reschedule_after)
    elif expired:
        stop_plex_hls_upstream(upstream_id)


def plex_hls_background_idle_seconds(requested_idle_seconds: Optional[int] = None) -> int:
    minimum = max(60, Settings.hls_background_grace)
    maximum = max(minimum, Settings.hls_background_max_grace)
    if requested_idle_seconds is None:
        return minimum
    return min(maximum, max(minimum, requested_idle_seconds))


def defer_plex_hls_session_stop(
    session_id: str,
    requested_idle_seconds: Optional[int] = None,
) -> bool:
    idle_seconds = plex_hls_background_idle_seconds(requested_idle_seconds)
    token = secrets.token_hex(8)
    now = time.monotonic()
    with PLEX_HLS_SESSIONS_LOCK:
        session = PLEX_HLS_SESSIONS.get(session_id)
        if not session:
            return False
        session["idleStopToken"] = token
        idle_for = max(0.0, now - float(session.get("lastAccess", 0)))
    schedule_plex_hls_idle_stop(
        session_id,
        token,
        idle_seconds,
        max(1.0, idle_seconds - idle_for),
    )
    return True


def prune_plex_hls_sessions() -> None:
    cutoff = time.monotonic() - max(300, Settings.hls_cache_ttl)
    with PLEX_HLS_SESSIONS_LOCK:
        expired = [
            (
                session_id,
                str(session.get("upstreamId") or session_id).strip().lower(),
            )
            for session_id, session in PLEX_HLS_SESSIONS.items()
            if session.get("lastAccess", 0) < cutoff
        ]
        for session_id, _ in expired:
            session = PLEX_HLS_SESSIONS.pop(session_id, None)
            if session:
                session["stopped"] = True
                session["event"].set()
    for session_id, upstream_id in expired:
        stop_plex_hls_upstream(
            upstream_id
            if PLEX_HLS_SESSION_PATTERN.fullmatch(upstream_id)
            else session_id
        )


def ensure_plex_hls_session(
    session_id: str,
    rating_key: str,
    remote_quality: bool = False,
    media_index: int = 0,
    part_index: int = 0,
    *,
    upstream_session_id: Optional[str] = None,
) -> Dict[str, Any]:
    prune_plex_hls_sessions()
    now = time.monotonic()
    with PLEX_HLS_SESSIONS_LOCK:
        session = PLEX_HLS_SESSIONS.get(session_id)
        if session and (
            session.get("ratingKey") != rating_key
            or bool(session.get("remoteQuality")) != remote_quality
            or session.get("mediaIndex") != media_index
            or session.get("partIndex") != part_index
        ):
            raise ValueError("plex_hls_session_conflict")
        owner = session is None
        if owner:
            upstream_id = str(upstream_session_id or session_id).strip().lower()
            if not PLEX_HLS_SESSION_PATTERN.fullmatch(upstream_id):
                raise ValueError("invalid_plex_hls_upstream_session")
            session = {
                "state": "starting",
                "ratingKey": rating_key,
                "remoteQuality": remote_quality,
                "mediaIndex": media_index,
                "partIndex": part_index,
                "upstreamId": upstream_id,
                "lastAccess": now,
                "event": threading.Event(),
                "stopped": False,
            }
            PLEX_HLS_SESSIONS[session_id] = session
        elif session.get("state") == "ready":
            session["lastAccess"] = now
            return session
        elif session.get("state") == "error":
            raise RuntimeError(session.get("message") or "Plex HLS session failed")

    if not owner:
        session["event"].wait(max(2, Settings.hls_startup_timeout))
        if session.get("state") == "ready":
            session["lastAccess"] = time.monotonic()
            return session
        raise RuntimeError(session.get("message") or "Plex HLS session did not start")

    try:
        upstream_id = str(session.get("upstreamId") or session_id)
        params = plex_hls_transcode_params(
            rating_key,
            upstream_id,
            remote_quality,
            media_index,
            part_index,
        )
        headers = plex_hls_headers(upstream_id)
        with PLEX.open(
            "/video/:/transcode/universal/decision",
            params=params,
            headers=headers,
            timeout=Settings.hls_startup_timeout,
        ) as response:
            ET.fromstring(response.read())
        with PLEX.open(
            "/video/:/transcode/universal/start.m3u8",
            params=params,
            headers=headers,
            timeout=Settings.hls_startup_timeout,
        ) as response:
            raw_master = response.read().decode("utf-8")
        master, variants = plex_hls_master_text(session_id, raw_master, upstream_id)
        with PLEX_HLS_SESSIONS_LOCK:
            current = PLEX_HLS_SESSIONS.get(session_id)
            if current is not session or session.get("stopped"):
                stopped = True
            else:
                stopped = False
                session.update(
                    {
                        "state": "ready",
                        "master": master,
                        "variants": variants,
                        "lastAccess": time.monotonic(),
                    }
                )
                session["event"].set()
        if stopped:
            stop_plex_hls_upstream(upstream_id)
            raise RuntimeError("Plex HLS session was stopped")
        return session
    except Exception as exc:
        with PLEX_HLS_SESSIONS_LOCK:
            current = PLEX_HLS_SESSIONS.get(session_id)
            if current is session:
                session.update({"state": "error", "message": str(exc)[:500]})
                session["event"].set()
        raise


def recover_plex_hls_session(session_id: str, failed_session: Dict[str, Any]) -> Dict[str, Any]:
    rating_key = str(failed_session.get("ratingKey") or "").strip()
    if not rating_key:
        raise RuntimeError("Plex HLS session cannot be recovered without an item id")
    remote_quality = bool(failed_session.get("remoteQuality"))
    media_index = int(failed_session.get("mediaIndex") or 0)
    part_index = int(failed_session.get("partIndex") or 0)
    failed_upstream_id = str(failed_session.get("upstreamId") or session_id).strip().lower()

    # Plex retires idle transcode sessions independently of our browser lease. Serialize
    # replacement so concurrent segment retries cannot stop a newly created session.
    with PLEX_HLS_RECOVERY_LOCK:
        should_stop = False
        with PLEX_HLS_SESSIONS_LOCK:
            current = PLEX_HLS_SESSIONS.get(session_id)
            if current is failed_session:
                PLEX_HLS_SESSIONS.pop(session_id, None)
                failed_session["stopped"] = True
                failed_session["event"].set()
                should_stop = True
        if should_stop:
            stop_plex_hls_upstream(failed_upstream_id)
        replacement_upstream_id = secrets.token_hex(16)
        while replacement_upstream_id == failed_upstream_id:
            replacement_upstream_id = secrets.token_hex(16)
        return ensure_plex_hls_session(
            session_id,
            rating_key,
            remote_quality,
            media_index,
            part_index,
            upstream_session_id=replacement_upstream_id,
        )


def active_plex_hls_session(session_id: str, variant: str) -> Optional[Dict[str, Any]]:
    if not PLEX_HLS_SESSION_PATTERN.fullmatch(session_id):
        return None
    if not PLEX_HLS_VARIANT_PATTERN.fullmatch(variant):
        return None
    with PLEX_HLS_SESSIONS_LOCK:
        session = PLEX_HLS_SESSIONS.get(session_id)
        if not session or session.get("state") != "ready":
            return None
        if variant not in session.get("variants", set()):
            return None
        session["lastAccess"] = time.monotonic()
        return session


def fetch_plex_hls_playlist(
    session_id: str,
    variant: str,
    session: Dict[str, Any],
) -> str:
    upstream_id = str(session.get("upstreamId") or session_id).strip().lower()
    if not PLEX_HLS_SESSION_PATTERN.fullmatch(upstream_id):
        raise ValueError("invalid_plex_hls_upstream_session")
    path = f"/video/:/transcode/universal/session/{upstream_id}/{variant}/index.m3u8"
    with PLEX.open(
        path,
        params={"X-Plex-Incomplete-Segments": "1"},
        headers=plex_hls_headers(upstream_id),
        timeout=Settings.hls_startup_timeout,
    ) as response:
        return response.read().decode("utf-8")


def metadata_item_for_rating_key(rating_key: str) -> Optional[Dict[str, Any]]:
    elem = metadata_item_element(rating_key)
    return item_from_xml(elem) if elem is not None else None


def match_metadata(rating_key: str) -> Optional[ET.Element]:
    try:
        return metadata_item_element(rating_key)
    except MediaUnavailable:
        return None
    except urllib.error.HTTPError as exc:
        if exc.code not in (404, 410):
            raise
        exc.close()
        return None


def merged_movie(original: Dict[str, Any], guid: str) -> Optional[ET.Element]:
    # Plex may retire the source key when Fix Match merges two movies.
    # Match the actual file, not just the GUID shared by different editions.
    section = str(original.get("librarySectionID") or "")
    part_id = (original.get("media") or {}).get("partId")
    if original.get("type") != "movie" or not section.isdigit() or not part_id:
        return None

    def contains_part(elem: ET.Element) -> bool:
        return (
            elem.get("guid") == guid
            and elem.get("type") == "movie"
            and not unavailable_video(elem)
            and any(part.get("id") == part_id for _, part in available_parts(elem))
        )

    root = PLEX.xml(f"/library/sections/{section}/all", params={"type": 1, "guid": guid})
    for candidate in root.findall("Video"):
        key = candidate.get("ratingKey", "")
        if not key.isdigit() or not contains_part(candidate):
            continue
        detail = match_metadata(key)
        if (
            detail is not None and detail.get("ratingKey") == key
            and detail.get("librarySectionID") == section and contains_part(detail)
        ):
            return detail
    return None


def normalize_match_language(value: Any) -> Optional[str]:
    raw = str(value or "").strip().replace("_", "-")
    if not raw:
        return None
    parts = raw.split("-", 1)
    normalized = parts[0].lower()
    if len(parts) == 2:
        normalized += f"-{parts[1].upper()}"
    if not MATCH_LANGUAGE_PATTERN.fullmatch(normalized):
        raise ValueError("invalid_language")
    return normalized


def normalize_match_year(value: Any) -> Optional[int]:
    raw = str(value or "").strip()
    if not raw:
        return None
    if not re.fullmatch(r"\d{4}", raw):
        raise ValueError("invalid_year")
    year = int(raw)
    if year < 1800 or year > 2200:
        raise ValueError("invalid_year")
    return year


def matching_library_for_item(item: Dict[str, Any]) -> Dict[str, Any]:
    section_id = str(item.get("librarySectionID") or "")
    return next(
        (library for library in cached_libraries() if str(library.get("key") or "") == section_id),
        {},
    )


def match_poster_url(value: Optional[str]) -> Optional[str]:
    raw = str(value or "").strip()
    if raw.startswith("/"):
        return image_url(raw)
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme == "https" and parsed.netloc == "images.plex.tv":
        return raw
    return None


def match_candidate_from_xml(
    elem: ET.Element,
    expected_type: str,
    current_guid: Optional[str],
    rank: int,
) -> Optional[Dict[str, Any]]:
    guid = str(elem.get("guid") or "").strip()
    match = MATCH_GUID_PATTERN.fullmatch(guid)
    name = str(elem.get("name") or elem.get("title") or "").strip()
    candidate_type = str(elem.get("type") or expected_type).strip().lower()
    if not match or match.group(1) != expected_type or candidate_type != expected_type or not name:
        return None
    raw_poster_url = str(elem.get("thumb") or "").strip()
    poster_url = match_poster_url(raw_poster_url)
    return {
        "guid": guid,
        "name": name[:300],
        "year": to_int(elem.get("year")),
        "summary": str(elem.get("summary") or "")[:3000] or None,
        "posterUrl": poster_url,
        "posterCanApply": bool(poster_url and poster_url == raw_poster_url),
        "type": candidate_type,
        "rank": rank,
        "best": rank == 1,
        "current": guid == current_guid,
    }


def search_plex_matches(
    item: Dict[str, Any],
    title: str,
    year: Optional[int],
    language: Optional[str],
) -> Dict[str, Any]:
    rating_key = str(item.get("ratingKey") or "")
    item_type = str(item.get("type") or "")
    library = matching_library_for_item(item)
    selected_language = language or normalize_match_language(library.get("language"))
    params: Dict[str, Any] = {"manual": 1, "title": title}
    if year is not None:
        params["year"] = year
    if library.get("agent"):
        params["agent"] = library["agent"]
    if selected_language:
        params["language"] = selected_language
    root = PLEX.xml(
        f"/library/metadata/{urllib.parse.quote(rating_key)}/matches",
        params=params,
    )
    results: List[Dict[str, Any]] = []
    for elem in root.findall("SearchResult"):
        candidate = match_candidate_from_xml(
            elem,
            item_type,
            item.get("guid"),
            len(results) + 1,
        )
        if candidate is not None:
            results.append(candidate)
        if len(results) >= 25:
            break
    return {
        "ratingKey": rating_key,
        "type": item_type,
        "currentGuid": item.get("guid"),
        "title": title,
        "year": year,
        "language": selected_language,
        "agent": library.get("agent"),
        "results": results,
    }


def run_saved_playback_job(
    playback_id: str,
    rating_key: str,
    part_key: str,
    media: Dict[str, Any],
    title: Optional[str],
) -> None:
    final_path, temp_path, meta_path = saved_playback_paths(playback_id, create=True)
    try:
        if final_path.is_file():
            with SAVE_JOBS_LOCK:
                SAVE_JOBS.pop(playback_id, None)
            return
        try:
            temp_path.unlink()
        except FileNotFoundError:
            pass
        command = saved_playback_command(part_key, media, temp_path)
        process = subprocess.run(
            command,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            timeout=Settings.stream_timeout,
        )
        if process.returncode != 0:
            message = process.stderr.decode("utf-8", errors="ignore").strip()
            raise RuntimeError(message or "ffmpeg could not save a compatible playback file")
        temp_path.replace(final_path)
        meta_path.write_text(
            json.dumps(
                {
                    "id": playback_id,
                    "ratingKey": rating_key,
                    "partKey": part_key,
                    "title": title,
                    "media": media,
                    "createdAt": int(time.time()),
                    "bytes": final_path.stat().st_size,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    except Exception as exc:
        try:
            temp_path.unlink()
        except FileNotFoundError:
            pass
        with SAVE_JOBS_LOCK:
            SAVE_JOBS[playback_id] = {
                "state": "error",
                "ready": False,
                "startedAt": SAVE_JOBS.get(playback_id, {}).get("startedAt"),
                "message": str(exc)[:500],
            }
        return
    with SAVE_JOBS_LOCK:
        SAVE_JOBS.pop(playback_id, None)


def start_saved_playback(item: Dict[str, Any]) -> Dict[str, Any]:
    rating_key = item.get("ratingKey")
    part_key = item.get("partKey")
    media = item.get("media") or {}
    playback_id = saved_playback_id(rating_key, part_key)
    if not playback_id or not part_key:
        return {"state": "unavailable", "ready": False}
    status = saved_playback_status(rating_key, part_key, media)
    if status.get("ready"):
        return status
    already_saving = False
    with SAVE_JOBS_LOCK:
        existing = SAVE_JOBS.get(playback_id)
        if existing and existing.get("state") == "saving":
            already_saving = True
        else:
            SAVE_JOBS[playback_id] = {"state": "saving", "ready": False, "startedAt": int(time.time())}
    if already_saving:
        return saved_playback_status(rating_key, part_key, media)
    thread = threading.Thread(
        target=run_saved_playback_job,
        args=(playback_id, str(rating_key), str(part_key), media, item.get("title")),
        daemon=True,
    )
    thread.start()
    return saved_playback_status(rating_key, part_key, media)


def delete_saved_playback(item: Dict[str, Any]) -> Dict[str, Any]:
    rating_key = item.get("ratingKey")
    part_key = item.get("partKey")
    media = item.get("media") or {}
    playback_id = saved_playback_id(rating_key, part_key)
    if not playback_id:
        return {"state": "unavailable", "ready": False}
    with SAVE_JOBS_LOCK:
        job = SAVE_JOBS.get(playback_id)
        if job and job.get("state") == "saving":
            delete_blocked = True
        else:
            delete_blocked = False
            SAVE_JOBS.pop(playback_id, None)
    if delete_blocked:
        return {**saved_playback_status(rating_key, part_key, media), "deleteBlocked": True}
    for path in saved_playback_paths(playback_id):
        try:
            path.unlink()
        except FileNotFoundError:
            pass
    return saved_playback_status(rating_key, part_key, media)


def parse_range_header(value: Optional[str], size: int) -> Optional[Tuple[int, int]]:
    if not value:
        return None
    match = re.match(r"bytes=(\d*)-(\d*)$", value.strip())
    if not match:
        return None
    start_raw, end_raw = match.groups()
    if not start_raw and not end_raw:
        return None
    if start_raw:
        start = int(start_raw)
        end = int(end_raw) if end_raw else size - 1
    else:
        suffix = int(end_raw)
        if suffix <= 0:
            return None
        start = max(0, size - suffix)
        end = size - 1
    if start >= size or end < start:
        return None
    return start, min(end, size - 1)


def external_ids_from_xml(elem: ET.Element) -> Tuple[List[Dict[str, str]], Dict[str, str]]:
    guids: List[Dict[str, str]] = []
    ids: Dict[str, str] = {}
    for child in elem.findall("Guid"):
        raw = child.get("id") or ""
        if "://" not in raw:
            continue
        source, value = raw.split("://", 1)
        source = source.lower()
        if not source or not value:
            continue
        guids.append({"source": source, "id": value})
        if source in {"imdb", "tmdb", "tvdb"}:
            ids[f"{source}Id"] = value
    return guids, ids


def item_from_xml(
    elem: ET.Element,
    *,
    include_saved_playback: bool = True,
    include_guids: bool = True,
) -> Dict[str, Any]:
    part_key, media, subtitles = first_part(elem)
    title = elem.get("title") or elem.get("parentTitle") or elem.get("grandparentTitle") or "Untitled"
    item_type = elem.get("type") or elem.tag.lower()
    guids, external_ids = external_ids_from_xml(elem) if include_guids else ([], {})
    playback = playback_info(part_key, media, elem.get("ratingKey"))
    view_offset = effective_view_offset(
        elem.get("ratingKey"),
        to_int(elem.get("viewOffset")) or 0,
    )
    native_intro_marker = native_intro_marker_from_xml(elem) if item_type == "episode" else None
    cached_intro_marker = cached_intro_marker_for_episode(
        elem.get("ratingKey"),
        elem.get("parentRatingKey"),
    ) if item_type == "episode" else None
    intro_marker = native_intro_marker or cached_intro_marker
    item = {
        "ratingKey": elem.get("ratingKey"),
        "key": elem.get("key"),
        "guid": elem.get("guid"),
        "type": item_type,
        "title": title,
        "sortTitle": elem.get("titleSort"),
        "year": to_int(elem.get("year")),
        "summary": elem.get("summary"),
        "tagline": elem.get("tagline"),
        "contentRating": elem.get("contentRating"),
        "rating": to_float(elem.get("rating")),
        "audienceRating": to_float(elem.get("audienceRating")),
        "duration": to_int(elem.get("duration")),
        "durationText": duration_text(to_int(elem.get("duration"))),
        "viewOffset": view_offset,
        "addedAt": to_int(elem.get("addedAt")),
        "addedDate": unix_date(elem.get("addedAt")),
        "updatedAt": to_int(elem.get("updatedAt")),
        "viewCount": to_int(elem.get("viewCount")) or 0,
        "lastViewedAt": to_int(elem.get("lastViewedAt")),
        "lastViewedDate": unix_date(elem.get("lastViewedAt")),
        "originallyAvailableAt": elem.get("originallyAvailableAt"),
        "librarySectionID": elem.get("librarySectionID"),
        "librarySectionTitle": elem.get("librarySectionTitle"),
        "parentRatingKey": elem.get("parentRatingKey"),
        "grandparentRatingKey": elem.get("grandparentRatingKey"),
        "parentTitle": elem.get("parentTitle"),
        "grandparentTitle": elem.get("grandparentTitle"),
        "index": to_int(elem.get("index")),
        "parentIndex": to_int(elem.get("parentIndex")),
        "leafCount": to_int(elem.get("leafCount")),
        "viewedLeafCount": to_int(elem.get("viewedLeafCount")),
        "childCount": to_int(elem.get("childCount")),
        "subtype": elem.get("subtype"),
        "smart": elem.get("smart") in {"1", "true", "True"},
        "collections": [
            {"id": child.get("id"), "tag": child.get("tag")}
            for child in elem.findall("Collection")
            if child.get("tag")
        ],
        "thumb": elem.get("thumb"),
        "art": elem.get("art"),
        "posterUrl": image_url(elem.get("thumb")),
        "artUrl": image_url(elem.get("art"), ART_WIDTH, ART_HEIGHT, 86),
        "partKey": part_key,
        "streamUrl": part_stream_url(part_key),
        "compatibleStreamUrl": playback["compatibleStreamUrl"],
        "downloadOriginalUrl": original_download_url(elem.get("ratingKey")) if part_key else None,
        "playback": playback,
        "savedPlayback": saved_playback_status(elem.get("ratingKey"), part_key, media)
        if include_saved_playback
        else {"state": "unknown", "ready": False},
        "subtitles": subtitles,
        "media": media,
        "guids": guids,
        "introMarker": intro_marker,
        "introAnalysis": intro_analysis_status(
            elem.get("ratingKey"),
            elem.get("parentRatingKey"),
            native_intro_marker,
        ) if item_type == "episode" else None,
    }
    item.update(external_ids)
    return item


def duration_text(ms: Optional[int]) -> Optional[str]:
    if not ms:
        return None
    minutes = max(1, round(ms / 60000))
    hours, rem = divmod(minutes, 60)
    if hours:
        return f"{hours}h {rem}m" if rem else f"{hours}h"
    return f"{rem}m"


def decode_subtitle(data: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-16", "cp1253", "cp1252", "latin-1"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def srt_to_vtt(text: str) -> str:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").strip("\ufeff\n ")
    if normalized.lstrip().upper().startswith("WEBVTT"):
        return normalized if normalized.endswith("\n") else normalized + "\n"
    lines = ["WEBVTT", ""]
    for raw_block in re.split(r"\n{2,}", normalized):
        block = raw_block.strip()
        if not block:
            continue
        block_lines = block.split("\n")
        if block_lines and re.fullmatch(r"\d+", block_lines[0].strip()):
            block_lines = block_lines[1:]
        if not block_lines:
            continue
        timing_index = next((i for i, line in enumerate(block_lines) if "-->" in line), None)
        if timing_index is None:
            continue
        timing = block_lines[timing_index].replace(",", ".")
        cue_lines = [line.strip("\ufeff") for line in block_lines[timing_index + 1 :]]
        lines.append(timing)
        lines.extend(cue_lines)
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def ass_timestamp_to_vtt(value: str) -> str:
    match = re.match(r"(?:(\d+):)?(\d{1,2}):(\d{2})[.](\d{1,2})", value.strip())
    if not match:
        return "00:00:00.000"
    hours = int(match.group(1) or 0)
    minutes = int(match.group(2))
    seconds = int(match.group(3))
    centiseconds = int(match.group(4).ljust(2, "0")[:2])
    return f"{hours:02}:{minutes:02}:{seconds:02}.{centiseconds * 10:03}"


def ass_to_vtt(text: str) -> str:
    lines = ["WEBVTT", ""]
    fields: List[str] = []
    for raw_line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = raw_line.strip()
        if line.lower().startswith("format:"):
            fields = [part.strip().lower() for part in line.split(":", 1)[1].split(",")]
        elif line.lower().startswith("dialogue:"):
            payload = line.split(":", 1)[1].lstrip()
            parts = payload.split(",", max(0, len(fields) - 1)) if fields else payload.split(",", 9)
            if fields and len(parts) == len(fields):
                row = dict(zip(fields, parts))
                start, end, text_value = row.get("start"), row.get("end"), row.get("text")
            elif len(parts) >= 10:
                start, end, text_value = parts[1], parts[2], parts[9]
            else:
                continue
            if not start or not end or text_value is None:
                continue
            clean_text = re.sub(r"\{[^}]*\}", "", text_value).replace(r"\N", "\n").replace(r"\n", "\n")
            lines.append(f"{ass_timestamp_to_vtt(start)} --> {ass_timestamp_to_vtt(end)}")
            lines.extend(clean_text.split("\n"))
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def subtitle_to_vtt(data: bytes, codec: str) -> bytes:
    text = decode_subtitle(data)
    normalized_codec = codec.lower()
    if normalized_codec in {"ass", "ssa"} or "[script info]" in text[:300].lower():
        return ass_to_vtt(text).encode("utf-8")
    return srt_to_vtt(text).encode("utf-8")


class OpenSubtitlesError(Exception):
    def __init__(self, message: str, status: int = 502, upstream_status: Optional[int] = None) -> None:
        super().__init__(message)
        self.status = status
        self.upstream_status = upstream_status


def normalize_opensubtitles_base(value: str) -> str:
    base = (value or "https://api.opensubtitles.com/api/v1").strip().rstrip("/")
    if not urllib.parse.urlparse(base).scheme:
        base = "https://" + base
    parsed = urllib.parse.urlparse(base)
    if parsed.path in {"", "/"}:
        base = base.rstrip("/") + "/api/v1"
    return base.rstrip("/")


def opensubtitles_base_url() -> str:
    return normalize_opensubtitles_base(
        str(OPENSUBTITLES_SESSION.get("base_url") or Settings.opensubtitles_base_url)
    )


def opensubtitles_url(path: str, base_url: Optional[str] = None) -> str:
    base = normalize_opensubtitles_base(base_url or opensubtitles_base_url())
    return f"{base}/{path.lstrip('/')}"


def opensubtitles_headers(auth: bool = False, json_body: bool = False) -> Dict[str, str]:
    headers = {
        "Api-Key": Settings.opensubtitles_api_key,
        "User-Agent": Settings.opensubtitles_user_agent,
        "Accept": "application/json",
    }
    if json_body:
        headers["Content-Type"] = "application/json"
    if auth:
        headers["Authorization"] = f"Bearer {opensubtitles_token()}"
    return headers


def opensubtitles_configured(require_login: bool = False) -> Tuple[bool, str]:
    if not Settings.opensubtitles_api_key:
        return False, "OpenSubtitles API key is not configured."
    if require_login and (not Settings.opensubtitles_username or not Settings.opensubtitles_password):
        return False, "OpenSubtitles username and password are not configured."
    return True, ""


def opensubtitles_token() -> str:
    configured, message = opensubtitles_configured(require_login=True)
    if not configured:
        raise OpenSubtitlesError(message, status=400)
    now = int(time.time())
    token = str(OPENSUBTITLES_SESSION.get("token") or "")
    expires_at = int(OPENSUBTITLES_SESSION.get("expires_at") or 0)
    if token and expires_at > now + 60:
        return token

    payload = {
        "username": Settings.opensubtitles_username,
        "password": Settings.opensubtitles_password,
    }
    request = urllib.request.Request(
        opensubtitles_url("/login", Settings.opensubtitles_base_url),
        data=json_bytes(payload),
        headers=opensubtitles_headers(json_body=True),
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=Settings.request_timeout) as response:
            data = json.loads(response.read(1024 * 1024).decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read(4096).decode("utf-8", errors="ignore")
        raise OpenSubtitlesError(body or "OpenSubtitles login failed.", status=502, upstream_status=exc.code)
    except OSError as exc:
        raise OpenSubtitlesError(str(exc), status=502)

    token = str(data.get("token") or "")
    if not token:
        raise OpenSubtitlesError("OpenSubtitles login did not return a token.", status=502)
    OPENSUBTITLES_SESSION.update(
        {
            "token": token,
            "base_url": data.get("base_url") or Settings.opensubtitles_base_url,
            "expires_at": now + 12 * 3600,
            "user": data.get("user"),
        }
    )
    return token


def opensubtitles_json(
    method: str,
    path: str,
    params: Optional[Dict[str, Any]] = None,
    payload: Optional[Dict[str, Any]] = None,
    auth: bool = False,
    retry: bool = True,
) -> Dict[str, Any]:
    url = opensubtitles_url(path)
    if params:
        url = f"{url}?{urllib.parse.urlencode(params, doseq=True)}"
    request = urllib.request.Request(
        url,
        data=json_bytes(payload) if payload is not None else None,
        headers=opensubtitles_headers(auth=auth, json_body=payload is not None),
        method=method,
    )
    try:
        with urllib.request.urlopen(request, timeout=Settings.request_timeout) as response:
            body = response.read(4 * 1024 * 1024)
            return json.loads(body.decode("utf-8")) if body else {}
    except urllib.error.HTTPError as exc:
        body = exc.read(4096).decode("utf-8", errors="ignore")
        if auth and retry and exc.code == 401:
            OPENSUBTITLES_SESSION.update({"token": "", "expires_at": 0})
            return opensubtitles_json(method, path, params=params, payload=payload, auth=auth, retry=False)
        raise OpenSubtitlesError(body or "OpenSubtitles request failed.", status=502, upstream_status=exc.code)
    except OSError as exc:
        raise OpenSubtitlesError(str(exc), status=502)


def metadata_item_element(rating_key: str) -> Optional[ET.Element]:
    root = PLEX.xml(
        f"/library/metadata/{urllib.parse.quote(rating_key)}",
        params={"includeGuids": "1", "includeMarkers": "1"},
    )
    for elem in root.iter():
        if elem.tag in {"Video", "Directory", "Track"} and elem.get("ratingKey") == rating_key:
            if unavailable_video(elem):
                raise MediaUnavailable()
            return elem
    for elem in root:
        if elem.tag in {"Video", "Directory", "Track"}:
            if unavailable_video(elem):
                raise MediaUnavailable()
            return elem
    return None


def first_part_file(elem: ET.Element) -> Optional[Path]:
    part = first_part_element(elem)
    return Path(part.get("file", "")) if part is not None and part.get("file") else None


def first_part_element(elem: ET.Element) -> Optional[ET.Element]:
    if len(elem.findall("Media")) <= 1:
        return next((part for _, part in available_parts(elem)), None)
    selected = selected_version(elem)
    return selected[1] if selected else None


def normalized_intro_marker(
    start_ms: Any,
    end_ms: Any,
    source: str,
    confidence: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    start = to_int(str(start_ms)) if start_ms is not None else None
    end = to_int(str(end_ms)) if end_ms is not None else None
    if start is None or end is None or start < 0 or end <= start:
        return None
    marker: Dict[str, Any] = {
        "type": "intro",
        "startTimeOffset": start,
        "endTimeOffset": end,
        "source": source,
    }
    if confidence is not None:
        marker["confidence"] = round(max(0.0, min(1.0, float(confidence))), 3)
    return marker


def native_intro_marker_from_xml(elem: ET.Element) -> Optional[Dict[str, Any]]:
    for marker in elem.findall("Marker"):
        if (marker.get("type") or "").lower() != "intro":
            continue
        normalized = normalized_intro_marker(
            marker.get("startTimeOffset"),
            marker.get("endTimeOffset"),
            "plex",
            1.0,
        )
        if normalized:
            return normalized
    return None


def _load_intro_marker_store_locked() -> Dict[str, Any]:
    global INTRO_MARKERS_CACHE
    if INTRO_MARKERS_CACHE is not None:
        return INTRO_MARKERS_CACHE
    try:
        payload = json.loads(INTRO_MARKERS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    seasons = payload.get("seasons")
    if not isinstance(seasons, dict):
        seasons = {}
    INTRO_MARKERS_CACHE = {"version": 1, "seasons": seasons}
    return INTRO_MARKERS_CACHE


def _save_intro_marker_store_locked(store: Dict[str, Any]) -> None:
    INTRO_MARKERS_FILE.parent.mkdir(parents=True, exist_ok=True)
    temporary = INTRO_MARKERS_FILE.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(store, ensure_ascii=True, separators=(",", ":")),
        encoding="utf-8",
    )
    os.replace(temporary, INTRO_MARKERS_FILE)


def cached_intro_marker_for_episode(
    rating_key: Optional[str],
    season_key: Optional[str],
) -> Optional[Dict[str, Any]]:
    if not rating_key or not season_key:
        return None
    with INTRO_MARKERS_LOCK:
        store = _load_intro_marker_store_locked()
        season = store["seasons"].get(str(season_key), {})
        marker = season.get("markers", {}).get(str(rating_key)) if isinstance(season, dict) else None
        if not isinstance(marker, dict):
            return None
        normalized = normalized_intro_marker(
            marker.get("startTimeOffset"),
            marker.get("endTimeOffset"),
            "audio",
            to_float(str(marker.get("confidence"))) if marker.get("confidence") is not None else None,
        )
        return normalized


def _intro_record_for_season(season_key: Optional[str]) -> Dict[str, Any]:
    if not season_key:
        return {}
    with INTRO_MARKERS_LOCK:
        record = _load_intro_marker_store_locked()["seasons"].get(str(season_key), {})
        return dict(record) if isinstance(record, dict) else {}


def _intro_record_current_for_item(item: Dict[str, Any]) -> bool:
    rating_key = str(item.get("ratingKey") or "")
    season_key = str(item.get("parentRatingKey") or "")
    if not rating_key or not season_key:
        return False
    record = _intro_record_for_season(season_key)
    versions = record.get("episodeVersions", {})
    if record.get("state") != "ready" or not isinstance(versions, dict):
        return False
    return str(versions.get(rating_key, "")) == str(item.get("updatedAt") or 0)


def intro_analysis_status(
    rating_key: Optional[str],
    season_key: Optional[str],
    native_marker: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    if native_marker:
        return {"state": "ready", "source": "plex", "markerFound": True}
    if not Settings.intro_analysis_enabled:
        return {"state": "disabled", "source": "audio", "markerFound": False}
    if not rating_key or not season_key:
        return {"state": "unavailable", "source": "audio", "markerFound": False}
    marker = cached_intro_marker_for_episode(str(rating_key), str(season_key))
    with INTRO_JOBS_LOCK:
        job = dict(INTRO_JOBS.get(str(season_key), {}))
    if job.get("state") in {"queued", "analyzing"}:
        return {
            "state": job["state"],
            "source": "audio",
            "markerFound": bool(marker),
        }
    if job.get("state") == "failed":
        return {
            "state": "failed",
            "source": "audio",
            "markerFound": False,
            "reason": job.get("reason") or "analysis_failed",
        }
    record = _intro_record_for_season(str(season_key))
    if record.get("state") == "ready":
        return {
            "state": "ready",
            "source": "audio",
            "markerFound": bool(marker),
            "reason": record.get("reason"),
            "updatedAt": record.get("updatedAt"),
        }
    return {"state": "idle", "source": "audio", "markerFound": False}


def _intro_candidate_shifts(
    reference: List[int],
    target: List[int],
    limit: int = 40,
) -> List[Tuple[int, int]]:
    if not reference or not target:
        return []
    buckets: Dict[Tuple[int, int], List[int]] = collections.defaultdict(list)
    for target_index, word in enumerate(target):
        for mask_index, mask in enumerate(INTRO_FINGERPRINT_MASKS):
            buckets[(mask_index, word & mask)].append(target_index)
    votes: "collections.Counter[int]" = collections.Counter()
    for reference_index, word in enumerate(reference):
        for mask_index, mask in enumerate(INTRO_FINGERPRINT_MASKS):
            positions = buckets.get((mask_index, word & mask), [])
            if len(positions) > 96:
                continue
            for target_index in positions:
                votes[target_index - reference_index] += 1
    return [candidate for candidate in votes.most_common(limit) if candidate[1] >= 12]


def fingerprint_hamming_distance(left: int, right: int) -> int:
    value = left ^ right
    return (
        BYTE_BIT_COUNTS[value & 0xFF]
        + BYTE_BIT_COUNTS[(value >> 8) & 0xFF]
        + BYTE_BIT_COUNTS[(value >> 16) & 0xFF]
        + BYTE_BIT_COUNTS[(value >> 24) & 0xFF]
    )


def _intro_runs_for_shift(
    reference: List[int],
    target: List[int],
    shift: int,
    reference_duration_ms: Optional[int],
    target_duration_ms: Optional[int],
) -> List[Dict[str, Any]]:
    overlap_start = max(0, -shift)
    overlap_end = min(len(reference), len(target) - shift)
    smooth_frames = max(4, round(INTRO_FINGERPRINT_HZ * 2))
    if overlap_end - overlap_start < smooth_frames:
        return []
    distances = [
        fingerprint_hamming_distance(reference[index], target[index + shift])
        for index in range(overlap_start, overlap_end)
    ]
    window_total = sum(distances[:smooth_frames])
    averages = [window_total / smooth_frames]
    for index in range(smooth_frames, len(distances)):
        window_total += distances[index] - distances[index - smooth_frames]
        averages.append(window_total / smooth_frames)

    raw_runs: List[Tuple[int, int]] = []
    run_start: Optional[int] = None
    for index, average in enumerate(averages + [99.0]):
        if average <= 8.0 and run_start is None:
            run_start = index
        elif average > 8.0 and run_start is not None:
            raw_runs.append((run_start, index))
            run_start = None
    merged: List[Tuple[int, int]] = []
    allowed_gap = round(INTRO_FINGERPRINT_HZ * 1.5)
    for start, end in raw_runs:
        if merged and start - merged[-1][1] <= allowed_gap:
            merged[-1] = (merged[-1][0], end)
        else:
            merged.append((start, end))

    minimum = max(10, Settings.intro_analysis_min_seconds)
    maximum = max(minimum, Settings.intro_analysis_max_seconds)
    matches: List[Dict[str, Any]] = []
    for start, end in merged:
        reference_start = overlap_start + start
        reference_end = overlap_start + end + smooth_frames - 1
        seconds = (reference_end - reference_start) / INTRO_FINGERPRINT_HZ
        if seconds < minimum or seconds > maximum:
            continue
        target_start = reference_start + shift
        target_end = reference_end + shift
        reference_end_seconds = INTRO_FINGERPRINT_DELAY_SECONDS + reference_end / INTRO_FINGERPRINT_HZ
        target_end_seconds = INTRO_FINGERPRINT_DELAY_SECONDS + target_end / INTRO_FINGERPRINT_HZ
        if reference_duration_ms and reference_end_seconds * 2000 > reference_duration_ms + 4000:
            continue
        if target_duration_ms and target_end_seconds * 2000 > target_duration_ms + 4000:
            continue
        local_start = max(0, reference_start - overlap_start)
        local_end = min(len(distances), reference_end - overlap_start)
        average_distance = sum(distances[local_start:local_end]) / max(1, local_end - local_start)
        confidence = max(0.0, min(1.0, 1.0 - average_distance / 16.0))
        if confidence < 0.5:
            continue
        matches.append(
            {
                "referenceStart": reference_start,
                "referenceEnd": reference_end,
                "targetStart": target_start,
                "targetEnd": target_end,
                "seconds": seconds,
                "averageDistance": average_distance,
                "confidence": confidence,
                "score": seconds * confidence * confidence,
            }
        )
    return matches


def find_common_intro_pair(
    reference: List[int],
    target: List[int],
    reference_duration_ms: Optional[int] = None,
    target_duration_ms: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    matches: List[Dict[str, Any]] = []
    for shift, votes in _intro_candidate_shifts(reference, target):
        for match in _intro_runs_for_shift(
            reference,
            target,
            shift,
            reference_duration_ms,
            target_duration_ms,
        ):
            match["shift"] = shift
            match["votes"] = votes
            matches.append(match)
    return max(matches, key=lambda candidate: candidate["score"], default=None)


def _intro_marker_from_frames(
    start_frame: int,
    end_frame: int,
    confidence: float,
) -> Optional[Dict[str, Any]]:
    start_ms = round(
        (INTRO_FINGERPRINT_DELAY_SECONDS + start_frame / INTRO_FINGERPRINT_HZ) * 1000 + 500
    )
    end_ms = round(
        (INTRO_FINGERPRINT_DELAY_SECONDS + end_frame / INTRO_FINGERPRINT_HZ) * 1000 - 1500
    )
    return normalized_intro_marker(start_ms, end_ms, "audio", confidence)


def align_intro_template(
    template: List[int],
    target: List[int],
    target_duration_ms: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    best: Optional[Dict[str, Any]] = None
    for shift, votes in _intro_candidate_shifts(template, target, limit=48):
        if shift < 0 or shift + len(template) > len(target):
            continue
        distances = [
            fingerprint_hamming_distance(word, target[shift + index])
            for index, word in enumerate(template)
        ]
        average_distance = sum(distances) / max(1, len(distances))
        close_fraction = sum(distance <= 10 for distance in distances) / max(1, len(distances))
        if average_distance > 8.0 or close_fraction < 0.72:
            continue
        marker = _intro_marker_from_frames(
            shift,
            shift + len(template),
            1.0 - average_distance / 16.0,
        )
        if not marker:
            continue
        if target_duration_ms and marker["endTimeOffset"] * 2 > target_duration_ms + 4000:
            continue
        candidate = {
            "marker": marker,
            "averageDistance": average_distance,
            "closeFraction": close_fraction,
            "votes": votes,
        }
        if best is None or (
            candidate["averageDistance"], -candidate["closeFraction"], -candidate["votes"]
        ) < (
            best["averageDistance"], -best["closeFraction"], -best["votes"]
        ):
            best = candidate
    return best


def detect_intro_markers(
    fingerprints: Dict[str, List[int]],
    durations_ms: Dict[str, Optional[int]],
) -> Dict[str, Dict[str, Any]]:
    keys = [key for key, fingerprint in fingerprints.items() if fingerprint]
    seed_count = max(2, min(len(keys), Settings.intro_analysis_seed_episodes))
    seeds = keys[:seed_count]
    anchor: Optional[Dict[str, Any]] = None
    for left_index, left_key in enumerate(seeds):
        for right_key in seeds[left_index + 1 :]:
            match = find_common_intro_pair(
                fingerprints[left_key],
                fingerprints[right_key],
                durations_ms.get(left_key),
                durations_ms.get(right_key),
            )
            if match and (anchor is None or match["score"] > anchor["match"]["score"]):
                anchor = {"key": left_key, "match": match}
    if not anchor:
        return {}
    match = anchor["match"]
    reference = fingerprints[anchor["key"]]
    template = reference[match["referenceStart"] : match["referenceEnd"]]
    minimum_frames = round(max(10, Settings.intro_analysis_min_seconds) * INTRO_FINGERPRINT_HZ)
    if len(template) < minimum_frames:
        return {}
    markers: Dict[str, Dict[str, Any]] = {}
    for key in keys:
        aligned = align_intro_template(template, fingerprints[key], durations_ms.get(key))
        if aligned:
            markers[key] = aligned["marker"]
    return markers if len(markers) >= 2 else {}


def extract_intro_fingerprint(media_path: Path, duration_ms: Optional[int]) -> List[int]:
    if not media_path.is_absolute() or not media_path.is_file():
        return []
    analysis_seconds = max(30, Settings.intro_analysis_window_seconds)
    if duration_ms and duration_ms > 0:
        analysis_seconds = min(analysis_seconds, max(1, int(duration_ms / 2000)))
    if analysis_seconds < max(10, Settings.intro_analysis_min_seconds):
        return []
    command = [
        Settings.ffmpeg_path,
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-threads",
        "1",
        "-i",
        str(media_path),
        "-map",
        "0:a:0",
        "-vn",
        "-ac",
        "1",
        "-ar",
        "11025",
        "-t",
        str(analysis_seconds),
        "-f",
        "chromaprint",
        "-fp_format",
        "raw",
        "pipe:1",
    ]
    nice_path = shutil.which("nice")
    if nice_path:
        command = [nice_path, "-n", "10", *command]
    process = subprocess.run(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL,
        timeout=max(30, Settings.intro_analysis_timeout),
    )
    if process.returncode != 0 or len(process.stdout) < 4:
        return []
    usable = len(process.stdout) - (len(process.stdout) % 4)
    return [value[0] for value in struct.iter_unpack("=I", process.stdout[:usable])]


def _season_episode_rows(season_key: str) -> List[Dict[str, Any]]:
    root = PLEX.xml(
        f"/library/metadata/{urllib.parse.quote(season_key)}/children",
        params={"includeMarkers": "1"},
    )
    rows: List[Dict[str, Any]] = []
    for elem in root.findall("Video"):
        rating_key = str(elem.get("ratingKey") or "")
        part = first_part_element(elem)
        path = Path(part.get("file", "")) if part is not None and part.get("file") else None
        if not re.fullmatch(r"\d+", rating_key) or path is None or not path.is_absolute():
            continue
        rows.append(
            {
                "ratingKey": rating_key,
                "updatedAt": to_int(elem.get("updatedAt")) or 0,
                "duration": to_int(elem.get("duration")) or to_int(part.get("duration")),
                "size": to_int(part.get("size")) or 0,
                "index": to_int(elem.get("index")) or 0,
                "path": path,
                "nativeMarker": native_intro_marker_from_xml(elem),
            }
        )
    rows.sort(key=lambda row: (row["index"], int(row["ratingKey"])))
    return rows


def _intro_season_signature(rows: List[Dict[str, Any]]) -> str:
    values = []
    for row in rows:
        try:
            file_stamp = row["path"].stat().st_mtime_ns
        except OSError:
            file_stamp = 0
        values.append(
            ":".join(
                str(value)
                for value in (
                    row["ratingKey"],
                    row["updatedAt"],
                    row["duration"] or 0,
                    row["size"],
                    file_stamp,
                )
            )
        )
    return hashlib.sha256("|".join(values).encode("utf-8")).hexdigest()[:24]


def _store_intro_season_record(season_key: str, record: Dict[str, Any]) -> None:
    with INTRO_MARKERS_LOCK:
        store = _load_intro_marker_store_locked()
        store["seasons"][str(season_key)] = record
        _save_intro_marker_store_locked(store)


def analyze_intro_season(
    season_key: str,
    priority_rating_key: Optional[str] = None,
) -> Dict[str, Any]:
    rows = _season_episode_rows(season_key)
    signature = _intro_season_signature(rows)
    existing = _intro_record_for_season(season_key)
    if existing.get("state") == "ready" and existing.get("signature") == signature:
        return existing

    fingerprints: Dict[str, List[int]] = {}
    durations = {row["ratingKey"]: row["duration"] for row in rows}
    seed_target = max(2, min(len(rows), Settings.intro_analysis_seed_episodes))
    analysis_rows = sorted(
        rows,
        key=lambda row: (0 if row["ratingKey"] == priority_rating_key else 1, row["index"]),
    )
    for row in analysis_rows:
        fingerprint = extract_intro_fingerprint(row["path"], row["duration"])
        if fingerprint:
            fingerprints[row["ratingKey"]] = fingerprint
        if len(fingerprints) >= seed_target:
            break

    markers = detect_intro_markers(fingerprints, durations) if len(fingerprints) >= 2 else {}
    if markers:
        _store_intro_season_record(
            season_key,
            {
                "state": "analyzing",
                "reason": "detected_partial",
                "signature": signature,
                "updatedAt": int(time.time()),
                "episodeCount": len(rows),
                "analyzedCount": len(fingerprints),
                "episodeVersions": {
                    row["ratingKey"]: str(row["updatedAt"] or 0)
                    for row in rows
                },
                "markers": markers,
            },
        )
        for row in analysis_rows:
            if row["ratingKey"] in fingerprints:
                continue
            fingerprint = extract_intro_fingerprint(row["path"], row["duration"])
            if fingerprint:
                fingerprints[row["ratingKey"]] = fingerprint
        markers = detect_intro_markers(fingerprints, durations)
    for row in rows:
        if row["nativeMarker"]:
            markers.pop(row["ratingKey"], None)

    if len(rows) < 2:
        reason = "insufficient_episodes"
    elif markers:
        reason = "detected"
    else:
        reason = "no_common_intro"
    record = {
        "state": "ready",
        "reason": reason,
        "signature": signature,
        "updatedAt": int(time.time()),
        "episodeCount": len(rows),
        "analyzedCount": len(fingerprints),
        "episodeVersions": {
            row["ratingKey"]: str(row["updatedAt"] or 0)
            for row in rows
        },
        "markers": markers,
    }
    _store_intro_season_record(season_key, record)
    return record


def _run_intro_analysis_job(season_key: str, priority_rating_key: Optional[str] = None) -> None:
    with INTRO_JOBS_LOCK:
        INTRO_JOBS[season_key] = {"state": "analyzing", "startedAt": int(time.time())}
    try:
        analyze_intro_season(season_key, priority_rating_key)
    except Exception as exc:
        print(f"Intro analysis failed for season {season_key}: {exc}", file=sys.stderr)
        with INTRO_JOBS_LOCK:
            INTRO_JOBS[season_key] = {
                "state": "failed",
                "startedAt": int(time.time()),
                "reason": "analysis_failed",
            }
    else:
        with INTRO_JOBS_LOCK:
            INTRO_JOBS.pop(season_key, None)


def schedule_intro_analysis(item: Dict[str, Any]) -> bool:
    if not Settings.intro_analysis_enabled or item.get("type") != "episode":
        return False
    if (item.get("introMarker") or {}).get("source") == "plex":
        return False
    rating_key = str(item.get("ratingKey") or "")
    season_key = str(item.get("parentRatingKey") or "")
    if not re.fullmatch(r"\d+", rating_key) or not re.fullmatch(r"\d+", season_key):
        return False
    if _intro_record_current_for_item(item):
        return False
    now = int(time.time())
    with INTRO_JOBS_LOCK:
        job = INTRO_JOBS.get(season_key)
        if job and job.get("state") in {"queued", "analyzing"}:
            return False
        if job and job.get("state") == "failed" and now - int(job.get("startedAt") or 0) < 21600:
            return False
        INTRO_JOBS[season_key] = {"state": "queued", "startedAt": now}
    INTRO_ANALYSIS_EXECUTOR.submit(_run_intro_analysis_job, season_key, rating_key)
    return True


def prepare_intro_analysis(item: Dict[str, Any]) -> None:
    if item.get("type") != "episode":
        return
    current = _intro_record_current_for_item(item)
    schedule_intro_analysis(item)
    native = item.get("introMarker") if (item.get("introMarker") or {}).get("source") == "plex" else None
    status = intro_analysis_status(item.get("ratingKey"), item.get("parentRatingKey"), native)
    cached = cached_intro_marker_for_episode(
        item.get("ratingKey"),
        item.get("parentRatingKey"),
    ) if not native else None
    if cached:
        item["introMarker"] = cached
    elif not native and not current and status.get("state") in {"queued", "analyzing"}:
        item["introMarker"] = None
    elif not native:
        item["introMarker"] = cached
    item["introAnalysis"] = status


class MediaDeletionError(Exception):
    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


def configured_media_delete_roots() -> List[Path]:
    raw = Settings.media_delete_roots
    values = raw if isinstance(raw, (list, tuple)) else str(raw or "").split(os.pathsep)
    roots: List[Path] = []
    seen = set()
    for value in values:
        if not str(value).strip():
            continue
        root = Path(str(value).strip()).expanduser().resolve()
        if root in seen or not root.is_dir():
            continue
        seen.add(root)
        roots.append(root)
    return sorted(roots, key=lambda path: len(path.parts), reverse=True)


def approved_media_root(path: Path, roots: List[Path]) -> Optional[Path]:
    for root in roots:
        try:
            path.relative_to(root)
            return root
        except ValueError:
            continue
    return None


def media_delete_display_path(path: Path, roots: List[Path]) -> str:
    root = approved_media_root(path, roots)
    if root is None:
        return path.name
    relative = path.relative_to(root)
    return f"{root.name}/{relative}" if str(relative) != "." else root.name


def media_part_paths(elem: ET.Element) -> List[Path]:
    paths: List[Path] = []
    seen = set()
    for media in elem.findall("Media"):
        for part in media.findall("Part"):
            value = str(part.get("file") or "").strip()
            if not value:
                continue
            path = Path(value)
            if path in seen:
                continue
            seen.add(path)
            paths.append(path)
    return paths


def media_sidecars(video_path: Path) -> List[Path]:
    matches: List[Path] = []
    prefix = video_path.stem.casefold() + "."
    try:
        candidates = list(video_path.parent.iterdir())
    except OSError:
        return matches
    for candidate in candidates:
        try:
            is_file = candidate.is_file() and not candidate.is_symlink()
        except OSError:
            continue
        if not is_file or candidate.suffix.casefold() not in MEDIA_SIDECAR_EXTENSIONS:
            continue
        name = candidate.name.casefold()
        if candidate.stem.casefold() == video_path.stem.casefold() or name.startswith(prefix):
            matches.append(candidate.resolve())
    return matches


def find_approved_hardlinks(paths: List[Path], roots: List[Path]) -> Tuple[List[Path], int]:
    inode_stats: Dict[Tuple[int, int], os.stat_result] = {}
    locations: Dict[Tuple[int, int], set] = {}
    for path in paths:
        info = path.stat()
        key = (info.st_dev, info.st_ino)
        inode_stats[key] = info
        locations.setdefault(key, set()).add(path)

    wanted = {key for key, info in inode_stats.items() if info.st_nlink > len(locations[key])}
    for device, inode in wanted:
        device_roots = []
        for root in roots:
            try:
                if root.stat().st_dev == device:
                    device_roots.append(root)
            except OSError:
                continue
        if not device_roots:
            continue
        command = [
            "find",
            *[str(root) for root in device_roots],
            "-xdev",
            "-type",
            "f",
            "-inum",
            str(inode),
            "-print0",
        ]
        try:
            result = subprocess.run(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                timeout=max(5, min(60, Settings.request_timeout)),
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            result = None
        if result is not None:
            candidates = [Path(os.fsdecode(value)) for value in result.stdout.split(b"\0") if value]
        else:
            candidates = []
            for root in device_roots:
                for directory, dirnames, filenames in os.walk(root, followlinks=False):
                    dirnames[:] = [
                        name for name in dirnames if not (Path(directory) / name).is_symlink()
                    ]
                    candidates.extend(Path(directory) / filename for filename in filenames)
        for candidate in candidates:
            try:
                info = candidate.lstat()
            except OSError:
                continue
            if (
                info.st_dev == device
                and info.st_ino == inode
                and stat.S_ISREG(info.st_mode)
                and not candidate.is_symlink()
            ):
                locations[(device, inode)].add(candidate.resolve())

    missing = sum(max(0, inode_stats[key].st_nlink - len(found)) for key, found in locations.items())
    all_paths = sorted({path for found in locations.values() for path in found}, key=str)
    return all_paths, missing


def auxiliary_movie_video(path: Path) -> bool:
    return bool(re.search(r"(?:^|[ ._\-])(sample|trailer|featurette|extra)(?:[ ._\-]|$)", path.stem, re.I))


def dedicated_movie_folders(
    original_paths: List[Path],
    all_video_paths: List[Path],
    roots: List[Path],
) -> Tuple[List[Path], bool]:
    target_inodes = {(path.stat().st_dev, path.stat().st_ino) for path in all_video_paths}
    folders = set()
    shared_folder_found = False
    for path in original_paths:
        root = approved_media_root(path, roots)
        if root is None:
            continue
        relative = path.relative_to(root)
        if len(relative.parts) < 2:
            shared_folder_found = True
            continue
        candidate = root / relative.parts[0]
        if not candidate.is_dir() or candidate.is_symlink():
            shared_folder_found = True
            continue
        safe = True
        for directory, dirnames, filenames in os.walk(candidate, followlinks=False):
            dirnames[:] = [
                name for name in dirnames if not (Path(directory) / name).is_symlink()
            ]
            for filename in filenames:
                nested = Path(directory) / filename
                if nested.suffix.casefold() not in VIDEO_EXTENSIONS:
                    continue
                try:
                    info = nested.stat()
                except OSError:
                    safe = False
                    break
                if (info.st_dev, info.st_ino) not in target_inodes and not auxiliary_movie_video(nested):
                    safe = False
                    break
            if not safe:
                break
        if safe:
            folders.add(candidate.resolve())
        else:
            shared_folder_found = True
    return sorted(folders, key=str), shared_folder_found


def _bdecode(raw: bytes) -> Any:
    def parse(index: int) -> Tuple[Any, int]:
        marker = raw[index : index + 1]
        if marker == b"i":
            end = raw.index(b"e", index)
            return int(raw[index + 1 : end]), end + 1
        if marker == b"l":
            values = []
            index += 1
            while raw[index : index + 1] != b"e":
                value, index = parse(index)
                values.append(value)
            return values, index + 1
        if marker == b"d":
            values = {}
            index += 1
            while raw[index : index + 1] != b"e":
                key, index = parse(index)
                value, index = parse(index)
                values[key] = value
            return values, index + 1
        colon = raw.index(b":", index)
        length = int(raw[index:colon])
        start = colon + 1
        return raw[start : start + length], start + length

    value, end = parse(0)
    if end != len(raw):
        raise ValueError("trailing_bencode_data")
    return value


def _bvalue(mapping: Dict[bytes, Any], key: str, default: Any = None) -> Any:
    return mapping.get(key.encode("utf-8"), default)


def _btext(value: Any) -> str:
    return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else str(value or "")


def qbittorrent_records_for_paths(paths: List[Path]) -> List[Dict[str, Any]]:
    raw_dir = str(Settings.qbittorrent_backup_dir or "").strip()
    if not raw_dir:
        return []
    backup_dir = Path(raw_dir).expanduser()
    if not backup_dir.is_dir():
        return []
    targets = {path.resolve() for path in paths}
    records: List[Dict[str, Any]] = []
    for resume_path in sorted(backup_dir.glob("*.fastresume")):
        torrent_path = resume_path.with_suffix(".torrent")
        if not torrent_path.is_file():
            continue
        try:
            resume = _bdecode(resume_path.read_bytes())
            torrent = _bdecode(torrent_path.read_bytes())
            info = _bvalue(torrent, "info", {})
            if not isinstance(resume, dict) or not isinstance(info, dict):
                continue
            save_path = Path(
                _btext(_bvalue(resume, "qBt-savePath") or _bvalue(resume, "save_path"))
            ).expanduser()
            torrent_name = _btext(_bvalue(info, "name") or _bvalue(resume, "name"))
            files = _bvalue(info, "files")
            relative_paths: List[Path] = []
            if isinstance(files, list):
                for entry in files:
                    components = _bvalue(entry, "path", []) if isinstance(entry, dict) else []
                    if isinstance(components, list) and components:
                        relative_paths.append(Path(*[_btext(component) for component in components]))
            else:
                relative_paths.append(Path(torrent_name))
            candidates = set()
            for relative in relative_paths:
                candidates.add((save_path / relative).resolve())
                if torrent_name:
                    candidates.add((save_path / torrent_name / relative).resolve())
            matched = targets.intersection(candidates)
            if not matched:
                continue
            completed_time = int(_bvalue(resume, "completed_time", 0) or 0)
            records.append(
                {
                    "name": _btext(_bvalue(resume, "qBt-name") or _bvalue(resume, "name") or torrent_name),
                    "complete": completed_time > 0,
                    "containsOtherFiles": len(relative_paths) > len(matched),
                    "fileCount": len(relative_paths),
                }
            )
        except (OSError, ValueError, TypeError, IndexError):
            continue
    return records


def media_delete_fingerprint(files: List[Path], folders: List[Path]) -> Tuple[str, List[Path]]:
    entries: List[Tuple[Any, ...]] = []
    regular_files = set(files)
    for folder in folders:
        try:
            root_info = folder.lstat()
        except OSError as exc:
            raise MediaDeletionError("media_changed", f"Could not inspect {folder.name}: {exc}", 409)
        entries.append((str(folder), root_info.st_mode, root_info.st_size, root_info.st_mtime_ns, root_info.st_ino))
        for directory, dirnames, filenames in os.walk(folder, followlinks=False):
            dirnames.sort()
            filenames.sort()
            for name in dirnames + filenames:
                path = Path(directory) / name
                try:
                    info = path.lstat()
                except OSError as exc:
                    raise MediaDeletionError("media_changed", f"Could not inspect {path.name}: {exc}", 409)
                entries.append((str(path), info.st_mode, info.st_size, info.st_mtime_ns, info.st_ino))
                if stat.S_ISREG(info.st_mode):
                    regular_files.add(path)
    for path in files:
        try:
            info = path.lstat()
        except OSError as exc:
            raise MediaDeletionError("media_changed", f"Could not inspect {path.name}: {exc}", 409)
        entries.append((str(path), info.st_mode, info.st_size, info.st_mtime_ns, info.st_ino))
    digest = hashlib.sha256(json_bytes(sorted(entries, key=lambda entry: entry[0]))).hexdigest()
    return digest, sorted(regular_files, key=str)


def media_delete_title(elem: ET.Element) -> str:
    title = elem.get("title") or "Untitled"
    if elem.get("type") != "episode":
        return title
    season = to_int(elem.get("parentIndex"))
    episode = to_int(elem.get("index"))
    code = "".join(
        [f"S{season:02}" if season is not None else "", f"E{episode:02}" if episode is not None else ""]
    )
    show = elem.get("grandparentTitle") or elem.get("parentTitle")
    return " - ".join(part for part in [" ".join(part for part in [show, code] if part), title] if part)


def build_media_delete_plan(rating_key: str) -> Dict[str, Any]:
    if not Settings.media_delete_enabled:
        raise MediaDeletionError(
            "media_deletion_disabled",
            "Deleting original media is not enabled on this server.",
            403,
        )
    if not re.fullmatch(r"\d+", rating_key):
        raise MediaDeletionError("invalid_rating_key", "Invalid Plex item identifier.")
    roots = configured_media_delete_roots()
    if not roots:
        raise MediaDeletionError(
            "media_delete_roots_missing",
            "No approved media folders are configured for deletion.",
            503,
        )
    elem = metadata_item_element(rating_key)
    if elem is None:
        raise MediaDeletionError("metadata_not_found", "This Plex item no longer exists.", 404)
    item_type = str(elem.get("type") or "")
    if item_type not in {"movie", "episode"}:
        raise MediaDeletionError(
            "unsupported_media_type",
            "Only movies and individual TV episodes can be deleted.",
        )
    raw_paths = media_part_paths(elem)
    if not raw_paths:
        raise MediaDeletionError("media_file_unavailable", "Plex did not provide an original media file.", 404)

    original_paths: List[Path] = []
    for raw_path in raw_paths:
        if not raw_path.is_absolute() or raw_path.is_symlink():
            raise MediaDeletionError("unsafe_media_path", "The original media path is not safe to delete.", 409)
        try:
            path = raw_path.resolve(strict=True)
        except OSError:
            raise MediaDeletionError("media_file_missing", f"{raw_path.name} is already missing from disk.", 409)
        if approved_media_root(path, roots) is None:
            raise MediaDeletionError(
                "media_outside_approved_roots",
                f"{path.name} is outside the folders approved for deletion.",
                403,
            )
        info = path.stat()
        if not stat.S_ISREG(info.st_mode):
            raise MediaDeletionError("unsafe_media_path", f"{path.name} is not a regular media file.", 409)
        original_paths.append(path)

    all_video_paths, missing_links = find_approved_hardlinks(original_paths, roots)
    if missing_links:
        raise MediaDeletionError(
            "hardlinks_outside_approved_roots",
            "This media has linked copies outside the approved folders, so a complete deletion cannot be guaranteed.",
            409,
        )

    sidecars = sorted(
        {sidecar for video_path in all_video_paths for sidecar in media_sidecars(video_path)},
        key=str,
    )
    folders: List[Path] = []
    shared_folder_found = False
    if item_type == "movie":
        folders, shared_folder_found = dedicated_movie_folders(original_paths, all_video_paths, roots)

    def inside_deleted_folder(path: Path) -> bool:
        return approved_media_root(path, folders) is not None

    files = sorted(
        {path for path in all_video_paths + sidecars if not inside_deleted_folder(path)},
        key=str,
    )
    if not files and not folders:
        raise MediaDeletionError("nothing_to_delete", "No original media remains on disk.", 409)
    for path in files:
        if approved_media_root(path, roots) is None:
            raise MediaDeletionError("unsafe_media_path", f"{path.name} is outside approved folders.", 403)
    for folder in folders:
        if folder in roots or approved_media_root(folder, roots) is None:
            raise MediaDeletionError("unsafe_media_folder", "A library root can never be deleted.", 403)

    fingerprint, all_files = media_delete_fingerprint(files, folders)
    digest = hashlib.sha256(
        json_bytes(
            {
                "ratingKey": rating_key,
                "type": item_type,
                "sectionKey": elem.get("librarySectionID"),
                "files": [str(path) for path in files],
                "folders": [str(path) for path in folders],
                "fingerprint": fingerprint,
            }
        )
    ).hexdigest()
    unique_bytes = 0
    seen_inodes = set()
    for path in all_files:
        try:
            info = path.stat()
        except OSError:
            continue
        inode = (info.st_dev, info.st_ino)
        if inode not in seen_inodes:
            seen_inodes.add(inode)
            unique_bytes += info.st_size

    torrents = qbittorrent_records_for_paths(all_video_paths)
    incomplete = [torrent for torrent in torrents if not torrent["complete"]]
    unwritable = []
    for path in files:
        if not os.access(path.parent, os.W_OK | os.X_OK):
            unwritable.append(path.parent)
    for folder in folders:
        if not os.access(folder.parent, os.W_OK | os.X_OK):
            unwritable.append(folder.parent)
        for directory, _, _ in os.walk(folder, followlinks=False):
            directory_path = Path(directory)
            if not os.access(directory_path, os.W_OK | os.X_OK):
                unwritable.append(directory_path)
                break
    warnings: List[str] = []
    hardlink_copies = max(0, len(all_video_paths) - len(original_paths))
    if hardlink_copies:
        warnings.append(
            f"{hardlink_copies} linked disk cop{'y' if hardlink_copies == 1 else 'ies'} will also be removed."
        )
    if shared_folder_found:
        warnings.append(
            "The containing folder has other video files, so only this title and its matching sidecars will be removed."
        )
    if torrents:
        warnings.append(
            "qBittorrent still tracks this download and may restore missing files after a forced recheck."
        )
    if incomplete:
        warnings.append("The download is still active in qBittorrent. Wait for it to finish or stop it first.")
    if unwritable:
        warnings.append(
            "The server account cannot write one or more containing folders, so disk deletion is blocked."
        )
    block_reason = ""
    if incomplete:
        block_reason = "The download is still active in qBittorrent. Stop it or wait for it to finish."
    elif unwritable:
        block_reason = "The server account cannot write the containing media folder."

    return {
        "enabled": True,
        "canDelete": not incomplete and not unwritable,
        "blockReason": block_reason or None,
        "ratingKey": rating_key,
        "type": item_type,
        "title": media_delete_title(elem),
        "sectionKey": elem.get("librarySectionID"),
        "fileCount": len(all_files),
        "folderCount": len(folders),
        "totalBytes": unique_bytes,
        "totalSizeText": format_bytes(unique_bytes),
        "hardLinkCopies": hardlink_copies,
        "files": [media_delete_display_path(path, roots) for path in files],
        "folders": [media_delete_display_path(path, roots) for path in folders],
        "warnings": warnings,
        "torrents": torrents,
        "confirmationPhrase": "DELETE",
        "_files": files,
        "_folders": folders,
        "_roots": roots,
        "_digest": digest,
        "_element": elem,
    }


def make_media_delete_token(plan: Dict[str, Any]) -> str:
    now = int(time.time())
    payload = b64url(
        json_bytes(
            {
                "ratingKey": plan["ratingKey"],
                "digest": plan["_digest"],
                "iat": now,
                "exp": now + max(30, Settings.media_delete_plan_ttl),
            }
        )
    )
    signature = hmac.new(
        Settings.app_secret.encode("utf-8"),
        f"media-delete:{payload}".encode("ascii"),
        hashlib.sha256,
    ).digest()
    return f"{payload}.{b64url(signature)}"


def verify_media_delete_token(token: str) -> Dict[str, Any]:
    if not token or "." not in token:
        raise MediaDeletionError("confirmation_expired", "Open a fresh deletion confirmation.", 409)
    payload, signature = token.rsplit(".", 1)
    expected = hmac.new(
        Settings.app_secret.encode("utf-8"),
        f"media-delete:{payload}".encode("ascii"),
        hashlib.sha256,
    ).digest()
    try:
        actual = b64url_decode(signature)
        data = json.loads(b64url_decode(payload).decode("utf-8"))
    except (ValueError, json.JSONDecodeError):
        raise MediaDeletionError("confirmation_invalid", "The deletion confirmation is invalid.", 409)
    if not hmac.compare_digest(actual, expected):
        raise MediaDeletionError("confirmation_invalid", "The deletion confirmation is invalid.", 409)
    if int(data.get("exp") or 0) < int(time.time()):
        raise MediaDeletionError("confirmation_expired", "The deletion preview expired. Review it again.", 409)
    return data


def public_media_delete_plan(plan: Dict[str, Any]) -> Dict[str, Any]:
    return {
        key: value
        for key, value in plan.items()
        if not key.startswith("_")
    } | {"confirmationToken": make_media_delete_token(plan)}


def append_media_delete_audit(plan: Dict[str, Any], result: Dict[str, Any]) -> None:
    MEDIA_DELETE_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "deletedAt": int(time.time()),
        "ratingKey": plan["ratingKey"],
        "type": plan["type"],
        "title": plan["title"],
        "fileCount": result["deletedFileCount"],
        "folderCount": result["deletedFolderCount"],
        "totalBytes": plan["totalBytes"],
        "files": plan["files"],
        "folders": plan["folders"],
    }
    with MEDIA_DELETE_LOG_FILE.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")


def execute_media_delete(plan: Dict[str, Any]) -> Dict[str, Any]:
    item = item_from_xml(plan["_element"])
    saved_status = delete_saved_playback(item)
    if saved_status.get("deleteBlocked"):
        raise MediaDeletionError(
            "save_in_progress",
            "A server copy is still being prepared for this item. Stop it and try again.",
            409,
        )
    for path in plan["_files"]:
        if not os.access(path.parent, os.W_OK | os.X_OK):
            raise MediaDeletionError("media_not_writable", f"Cannot remove {path.name} from disk.", 403)
    for folder in plan["_folders"]:
        if not os.access(folder.parent, os.W_OK | os.X_OK):
            raise MediaDeletionError("media_not_writable", f"Cannot remove {folder.name} from disk.", 403)

    deleted_file_count = plan["fileCount"]
    deleted_folder_count = len(plan["_folders"])
    prune_candidates: Dict[Path, Path] = {}
    for path in plan["_files"]:
        root = approved_media_root(path, plan["_roots"])
        if root is not None:
            prune_candidates[path.parent] = root
        path.unlink()
    for folder in sorted(plan["_folders"], key=lambda path: len(path.parts), reverse=True):
        shutil.rmtree(folder)

    pruned = 0
    for directory, root in sorted(prune_candidates.items(), key=lambda entry: len(entry[0].parts), reverse=True):
        current = directory
        while current != root:
            try:
                current.rmdir()
                pruned += 1
            except OSError:
                break
            current = current.parent

    warnings = list(plan["warnings"])
    try:
        update_my_list(plan["ratingKey"], False)
    except OSError:
        warnings.append("The item was deleted, but My List could not be updated.")
    try:
        update_play_queue(plan["ratingKey"], False)
    except OSError:
        warnings.append("The item was deleted, but Play Queue could not be updated.")

    plex_removed = False
    try:
        PLEX.open(
            f"/library/metadata/{urllib.parse.quote(plan['ratingKey'])}",
            method="DELETE",
        ).close()
        plex_removed = True
    except (urllib.error.HTTPError, OSError, RuntimeError):
        warnings.append("Plex will remove its stale library entry during the requested scan.")

    scan_started = False
    section_key = str(plan.get("sectionKey") or "")
    if re.fullmatch(r"\d+", section_key):
        try:
            PLEX.open(f"/library/sections/{urllib.parse.quote(section_key)}/refresh").close()
            scan_started = True
        except (urllib.error.HTTPError, OSError, RuntimeError):
            warnings.append("The files are gone, but Plex could not start a library scan automatically.")

    result = {
        "ok": True,
        "ratingKey": plan["ratingKey"],
        "type": plan["type"],
        "title": plan["title"],
        "deletedFileCount": deleted_file_count,
        "deletedFolderCount": deleted_folder_count,
        "prunedDirectoryCount": pruned,
        "deletedBytes": plan["totalBytes"],
        "deletedSizeText": plan["totalSizeText"],
        "plexRemoved": plex_removed,
        "scanStarted": scan_started,
        "warnings": warnings,
    }
    try:
        append_media_delete_audit(plan, result)
    except OSError:
        result["warnings"].append("The deletion completed, but its local audit entry could not be written.")
    API_CACHE.clear()
    return result


def imdb_numeric(imdb_id: Optional[str]) -> Optional[str]:
    if not imdb_id:
        return None
    match = re.search(r"tt0*(\d+)", imdb_id, re.I)
    if match:
        return match.group(1)
    digits = re.sub(r"\D+", "", imdb_id).lstrip("0")
    return digits or None


def subtitle_search_params(elem: ET.Element, query_text: str, language: str) -> Dict[str, Any]:
    _, ids = external_ids_from_xml(elem)
    params: Dict[str, Any] = {}
    if language and language != "all":
        params["languages"] = language
    imdb_id = imdb_numeric(ids.get("imdbId"))
    if imdb_id:
        params["imdb_id"] = imdb_id
    elif ids.get("tmdbId"):
        params["tmdb_id"] = ids["tmdbId"]
    if query_text:
        params["query"] = query_text
    else:
        title = elem.get("grandparentTitle") if elem.get("type") == "episode" else elem.get("title")
        if title:
            params["query"] = title
    if elem.get("type") == "episode":
        if elem.get("parentIndex"):
            params["season_number"] = elem.get("parentIndex")
        if elem.get("index"):
            params["episode_number"] = elem.get("index")
    elif elem.get("year"):
        params["year"] = elem.get("year")
    return params


def normalize_opensubtitles_result(entry: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    attrs = entry.get("attributes") or {}
    files = attrs.get("files") or []
    file_info = next((file for file in files if file.get("file_id")), files[0] if files else None)
    if not file_info or not file_info.get("file_id"):
        return None
    language = opensubtitles_language_code(attrs.get("language"), default="und")
    release = attrs.get("release") or file_info.get("file_name") or attrs.get("feature_details", {}).get("title")
    return {
        "id": entry.get("id") or attrs.get("subtitle_id"),
        "subtitleId": attrs.get("subtitle_id"),
        "fileId": file_info.get("file_id"),
        "fileName": file_info.get("file_name"),
        "language": language,
        "languageName": subtitle_language_name(language),
        "release": release,
        "downloads": attrs.get("download_count") or attrs.get("new_download_count"),
        "fps": attrs.get("fps"),
        "rating": attrs.get("ratings"),
        "votes": attrs.get("votes"),
        "hearingImpaired": truthy(attrs.get("hearing_impaired")),
        "trusted": truthy(attrs.get("from_trusted")),
        "foreignPartsOnly": truthy(attrs.get("foreign_parts_only")),
        "aiTranslated": truthy(attrs.get("ai_translated")) or truthy(attrs.get("machine_translated")),
        "uploadDate": attrs.get("upload_date"),
    }


def content_disposition_filename(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    match = re.search(r"filename\*=UTF-8''([^;]+)", value, re.I)
    if match:
        return urllib.parse.unquote(match.group(1).strip().strip('"'))
    match = re.search(r'filename="?([^";]+)"?', value, re.I)
    if match:
        return match.group(1).strip()
    return None


def safe_download_filename(value: Optional[str], fallback: str = "download") -> str:
    cleaned = re.sub(r"[\x00-\x1f/\\:*?\"<>|]+", " ", str(value or "")).strip(" .")
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned[:180] or fallback


def content_disposition_attachment(filename: str) -> str:
    ascii_name = filename.encode("ascii", errors="ignore").decode("ascii") or "download"
    ascii_name = safe_download_filename(ascii_name, "download")
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{urllib.parse.quote(filename)}"


def subtitle_download_extension(codec: Optional[str]) -> str:
    normalized = (codec or "srt").strip().lower()
    if normalized in {"subrip", "srt"}:
        return "srt"
    if normalized in {"webvtt", "vtt"}:
        return "vtt"
    return normalized if normalized in LOCAL_SUBTITLE_EXTENSIONS else "srt"


def subtitle_download_label(subtitle: Dict[str, Any], index: int) -> str:
    parts = [
        subtitle.get("srclang") or subtitle.get("languageCode") or "und",
        subtitle.get("source") or "subtitle",
    ]
    if subtitle.get("forced"):
        parts.append("forced")
    if subtitle.get("hearingImpaired"):
        parts.append("sdh")
    parts.append(str(index + 1))
    return ".".join(safe_download_filename(str(part).lower(), "subtitle") for part in parts if part)


def unique_zip_name(name: str, used: set) -> str:
    candidate = name
    stem = str(Path(name).with_suffix(""))
    suffix = Path(name).suffix
    counter = 2
    while candidate in used:
        candidate = f"{stem}-{counter}{suffix}"
        counter += 1
    used.add(candidate)
    return candidate


def subtitle_download_entries(
    rating_key: str,
    media_path: Path,
    subtitles: List[Dict[str, Any]],
) -> List[Tuple[str, bytes]]:
    entries: List[Tuple[str, bytes]] = []
    used = {media_path.name}
    for index, subtitle in enumerate(subtitles):
        if not subtitle.get("supported"):
            continue
        try:
            source = subtitle.get("source")
            codec = subtitle_download_extension(subtitle.get("codec"))
            if source in {"local", "opensubtitles"} or str(subtitle.get("id") or "").startswith("local:"):
                _, subtitle_path = resolve_local_subtitle(rating_key, str(subtitle.get("key") or ""))
                if subtitle_path is None or subtitle_path.stat().st_size > 30 * 1024 * 1024:
                    continue
                name = subtitle_path.name
                data = subtitle_path.read_bytes()
            elif source == "embedded":
                resolved = resolve_embedded_subtitle(
                    rating_key,
                    str(subtitle.get("partId") or ""),
                    str(subtitle.get("streamId") or ""),
                    to_int(str(subtitle.get("streamIndex") if subtitle.get("streamIndex") is not None else "")),
                    str(subtitle.get("codec") or ""),
                )
                if resolved is None:
                    continue
                resolved_media_path, stream_index, _ = resolved
                if resolved_media_path != media_path:
                    continue
                codec = "vtt"
                data = extract_embedded_subtitle(media_path, stream_index)
                name = f"{media_path.stem}.{subtitle_download_label(subtitle, index)}.{codec}"
            else:
                stream_key = str(subtitle.get("key") or "")
                plex_path = safe_plex_path(stream_key, prefix="/library/streams/")
                if not plex_path:
                    continue
                with PLEX.open(plex_path, timeout=Settings.request_timeout) as response:
                    data = response.read(30 * 1024 * 1024 + 1)
                if len(data) > 30 * 1024 * 1024:
                    continue
                name = f"{media_path.stem}.{subtitle_download_label(subtitle, index)}.{codec}"
            safe_name = safe_download_filename(name, f"subtitle-{index + 1}.{codec}")
            entries.append((unique_zip_name(safe_name, used), data))
        except Exception:
            traceback.print_exc()
            continue
    return entries


def subtitle_payload_ext(filename: Optional[str], data: bytes) -> str:
    suffix = Path(filename or "").suffix.lower().lstrip(".")
    if suffix in LOCAL_SUBTITLE_EXTENSIONS:
        return suffix
    sample = decode_subtitle(data[:4096]).lstrip().lower()
    if sample.startswith("webvtt"):
        return "vtt"
    if "[script info]" in sample or sample.startswith("[v4"):
        return "ass"
    return "srt"


def unpack_subtitle_payload(
    data: bytes,
    filename: Optional[str] = None,
) -> Tuple[bytes, str, Optional[str]]:
    if data.startswith(b"\x1f\x8b"):
        data = gzip.decompress(data)
    if zipfile.is_zipfile(io.BytesIO(data)):
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            names = [
                name
                for name in archive.namelist()
                if Path(name).suffix.lower().lstrip(".") in LOCAL_SUBTITLE_EXTENSIONS
            ]
            if not names:
                raise OpenSubtitlesError("Downloaded archive did not contain a supported subtitle file.", status=502)
            filename = names[0]
            data = archive.read(filename)
    ext = subtitle_payload_ext(filename, data)
    return decode_subtitle(data).strip("\ufeff").encode("utf-8"), ext, filename


def download_opensubtitles_file(file_id: Any) -> Tuple[bytes, str, Optional[str], Dict[str, Any]]:
    try:
        normalized_file_id: Any = int(str(file_id))
    except ValueError:
        normalized_file_id = str(file_id)
    payload = {
        "file_id": normalized_file_id,
        "sub_format": "srt",
        "strip_html": True,
        "cleanup_links": True,
        "remove_adds": True,
    }
    data = opensubtitles_json("POST", "/download", payload=payload, auth=True)
    link = data.get("link")
    if not link:
        raise OpenSubtitlesError("OpenSubtitles did not return a download link.", status=502)
    request = urllib.request.Request(str(link), headers={"User-Agent": Settings.opensubtitles_user_agent})
    try:
        with urllib.request.urlopen(request, timeout=Settings.stream_timeout) as response:
            raw = response.read(30 * 1024 * 1024)
            filename = content_disposition_filename(response.headers.get("Content-Disposition")) or data.get("file_name")
    except urllib.error.HTTPError as exc:
        body = exc.read(4096).decode("utf-8", errors="ignore")
        raise OpenSubtitlesError(body or "Subtitle download failed.", status=502, upstream_status=exc.code)
    except OSError as exc:
        raise OpenSubtitlesError(str(exc), status=502)
    subtitle_data, ext, inner_name = unpack_subtitle_payload(raw, filename)
    return subtitle_data, ext, inner_name or filename, data


def subtitle_save_path(media_path: Path, language: str, file_id: Any, ext: str) -> Path:
    safe_language = re.sub(r"[^a-z0-9-]+", "", opensubtitles_language_code(language)) or "und"
    safe_file_id = re.sub(r"[^A-Za-z0-9_-]+", "", str(file_id)) or secrets.token_hex(4)
    safe_ext = ext if ext in LOCAL_SUBTITLE_EXTENSIONS else "srt"
    return media_path.parent / f"{media_path.stem}.{safe_language}.opensubtitles-{safe_file_id}.{safe_ext}"


def resolve_local_subtitle(rating_key: str, filename: str) -> Tuple[Optional[Path], Optional[Path]]:
    if not rating_key or not filename or "/" in filename or "\\" in filename or "\x00" in filename:
        return None, None
    elem = metadata_item_element(rating_key)
    if elem is None:
        return None, None
    media_path = first_part_file(elem)
    if media_path is None or not media_path.is_absolute():
        return None, None
    candidate = (media_path.parent / filename).resolve()
    try:
        candidate.relative_to(media_path.parent.resolve())
    except ValueError:
        return None, None
    if candidate.suffix.lower().lstrip(".") not in LOCAL_SUBTITLE_EXTENSIONS:
        return None, None
    if candidate.stem != media_path.stem and not candidate.name.startswith(f"{media_path.stem}."):
        return None, None
    if not candidate.is_file():
        return None, None
    return media_path, candidate


def resolve_embedded_subtitle(
    rating_key: str,
    part_id: str,
    stream_id: str,
    stream_index: Optional[int],
    requested_codec: str,
) -> Optional[Tuple[Path, int, str]]:
    if not rating_key or not part_id or not stream_id or stream_index is None:
        return None
    elem = metadata_item_element(rating_key)
    if elem is None:
        return None
    requested_aliases = subtitle_codec_aliases(requested_codec)
    for _, part in available_parts(elem):
        if part.get("id") != part_id:
            continue
        media_path = Path(part.get("file", ""))
        if not media_path.is_absolute() or not media_path.is_file():
            return None
        for stream in part.findall("Stream"):
            if stream.get("streamType") != "3" or stream.get("id") != stream_id:
                continue
            actual_index = to_int(stream.get("index"))
            actual_codec = (stream.get("codec") or stream.get("format") or "").lower()
            if actual_index != stream_index or actual_codec not in TEXT_SUBTITLE_CODECS:
                return None
            if requested_aliases and actual_codec not in requested_aliases:
                return None
            return media_path, actual_index, actual_codec
    return None


def embedded_subtitle_cache_dir(create: bool = False) -> Path:
    path = Settings.data_dir / "subtitle-cache"
    if create:
        path.mkdir(parents=True, exist_ok=True)
    return path


def embedded_subtitle_cache_path(
    media_path: Path,
    stream_index: int,
    start_ms: Optional[int],
    window_ms: Optional[int],
) -> Path:
    media_stat = media_path.stat()
    identity = "\0".join(
        [
            str(media_path.resolve()),
            str(media_stat.st_size),
            str(media_stat.st_mtime_ns),
            str(stream_index),
            str(start_ms if start_ms is not None else "full"),
            str(window_ms if window_ms is not None else "full"),
            "webvtt-v2",
        ]
    )
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
    return embedded_subtitle_cache_dir(create=True) / f"{digest}.vtt"


def read_cached_embedded_subtitle(cache_path: Path) -> Optional[bytes]:
    try:
        if not cache_path.is_file() or cache_path.stat().st_size > 30 * 1024 * 1024:
            return None
        body = cache_path.read_bytes()
        if not body.startswith(b"WEBVTT"):
            cache_path.unlink(missing_ok=True)
            return None
        os.utime(cache_path, None)
        return body
    except OSError:
        return None


def prune_embedded_subtitle_cache() -> None:
    cache_dir = embedded_subtitle_cache_dir()
    try:
        files = [path for path in cache_dir.iterdir() if path.is_file() and path.suffix == ".vtt"]
    except OSError:
        return
    now = time.time()
    retained = []
    for path in files:
        try:
            info = path.stat()
        except OSError:
            continue
        if now - info.st_mtime > max(0, Settings.subtitle_cache_ttl):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            continue
        retained.append((info.st_mtime, info.st_size, path))
    total = sum(size for _, size, _ in retained)
    for _, size, path in sorted(retained):
        if total <= max(0, Settings.subtitle_cache_max_bytes):
            break
        try:
            path.unlink()
            total -= size
        except OSError:
            continue


def embedded_subtitle_window(
    start_ms: Optional[int],
    window_ms: Optional[int],
) -> Tuple[Optional[int], Optional[int]]:
    if start_ms is None or window_ms is None:
        return None, None
    bounded_start = max(0, min(start_ms, 7 * 24 * 60 * 60 * 1000))
    bounded_window = max(60_000, min(window_ms, 30 * 60 * 1000))
    return bounded_start, bounded_window


def extract_embedded_subtitle(
    media_path: Path,
    stream_index: int,
    start_ms: Optional[int] = None,
    window_ms: Optional[int] = None,
) -> bytes:
    start_ms, window_ms = embedded_subtitle_window(start_ms, window_ms)
    cache_path = embedded_subtitle_cache_path(media_path, stream_index, start_ms, window_ms)
    cached = read_cached_embedded_subtitle(cache_path)
    if cached is not None:
        return cached

    with EMBEDDED_SUBTITLE_CACHE_LOCK:
        cached = read_cached_embedded_subtitle(cache_path)
        if cached is not None:
            return cached
        body = run_embedded_subtitle_extract(media_path, stream_index, start_ms, window_ms)
        temporary_path = cache_path.with_name(f".{cache_path.name}.{secrets.token_hex(6)}.tmp")
        try:
            temporary_path.write_bytes(body)
            os.replace(temporary_path, cache_path)
        finally:
            temporary_path.unlink(missing_ok=True)
        prune_embedded_subtitle_cache()
        return body


def run_embedded_subtitle_extract(
    media_path: Path,
    stream_index: int,
    start_ms: Optional[int],
    window_ms: Optional[int],
) -> bytes:
    command = [
        Settings.ffmpeg_path,
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
    ]
    if start_ms is not None and start_ms > 0:
        command.extend(["-ss", f"{start_ms / 1000:.3f}"])
    command.extend([
        "-i",
        str(media_path),
        "-map",
        f"0:{stream_index}",
    ])
    if window_ms is not None:
        command.extend(["-t", f"{window_ms / 1000:.3f}"])
    if start_ms is not None and start_ms > 0:
        command.extend(["-output_ts_offset", f"{start_ms / 1000:.3f}"])
    command.extend([
        "-f",
        "webvtt",
        "pipe:1",
    ])
    process = subprocess.run(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL,
        timeout=min(Settings.stream_timeout, max(30, Settings.subtitle_extract_timeout)),
    )
    if process.returncode != 0:
        message = process.stderr.decode("utf-8", errors="ignore").strip()
        raise RuntimeError(message or "ffmpeg could not extract the embedded subtitle stream")
    if len(process.stdout) > 30 * 1024 * 1024:
        raise ValueError("subtitle_too_large")
    return process.stdout


def items_from_container(
    root: ET.Element,
    recursive: bool = False,
    detailed: bool = False,
) -> List[Dict[str, Any]]:
    nodes: Iterable[ET.Element]
    if recursive:
        nodes = root.iter()
    else:
        nodes = list(root)
    seen = set()
    items: List[Dict[str, Any]] = []
    for elem in nodes:
        if elem.tag not in {"Video", "Directory", "Track"}:
            continue
        rating_key = elem.get("ratingKey")
        if not rating_key or rating_key in seen or unavailable_video(elem):
            continue
        seen.add(rating_key)
        items.append(
            item_from_xml(
                elem,
                include_saved_playback=detailed,
                include_guids=detailed,
            )
        )
    return items


def _read_my_list_keys() -> List[str]:
    try:
        payload = json.loads(MY_LIST_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return []
    values = payload.get("ratingKeys", []) if isinstance(payload, dict) else payload
    if not isinstance(values, list):
        return []
    keys: List[str] = []
    seen = set()
    for value in values:
        key = str(value).strip()
        if not re.fullmatch(r"\d+", key) or key in seen:
            continue
        seen.add(key)
        keys.append(key)
        if len(keys) >= MY_LIST_MAX_ITEMS:
            break
    return keys


def _read_play_queue_keys() -> List[str]:
    try:
        payload = json.loads(PLAY_QUEUE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return []
    values = payload.get("ratingKeys", []) if isinstance(payload, dict) else payload
    if not isinstance(values, list):
        return []
    keys: List[str] = []
    seen = set()
    for value in values:
        key = str(value).strip()
        if not re.fullmatch(r"\d+", key) or key in seen:
            continue
        seen.add(key)
        keys.append(key)
        if len(keys) >= PLAY_QUEUE_MAX_ITEMS:
            break
    return keys


def my_list_keys() -> List[str]:
    with MY_LIST_LOCK:
        return _read_my_list_keys()


def update_my_list(rating_key: str, saved: bool) -> List[str]:
    with MY_LIST_LOCK:
        keys = [key for key in _read_my_list_keys() if key != rating_key]
        if saved:
            keys.insert(0, rating_key)
        keys = keys[:MY_LIST_MAX_ITEMS]
        MY_LIST_FILE.parent.mkdir(parents=True, exist_ok=True)
        temporary = MY_LIST_FILE.with_suffix(".tmp")
        temporary.write_text(
            json.dumps({"ratingKeys": keys, "updatedAt": int(time.time())}, separators=(",", ":")),
            encoding="utf-8",
        )
        os.replace(temporary, MY_LIST_FILE)
        return keys


def play_queue_keys() -> List[str]:
    with PLAY_QUEUE_LOCK:
        return _read_play_queue_keys()


def update_play_queue(rating_key: str, queued: bool) -> List[str]:
    with PLAY_QUEUE_LOCK:
        keys = _read_play_queue_keys()
        if queued and rating_key not in keys:
            keys.append(rating_key)
        elif not queued:
            keys = [key for key in keys if key != rating_key]
        keys = keys[:PLAY_QUEUE_MAX_ITEMS]
        PLAY_QUEUE_FILE.parent.mkdir(parents=True, exist_ok=True)
        temporary = PLAY_QUEUE_FILE.with_suffix(".tmp")
        temporary.write_text(
            json.dumps({"ratingKeys": keys, "updatedAt": int(time.time())}, separators=(",", ":")),
            encoding="utf-8",
        )
        os.replace(temporary, PLAY_QUEUE_FILE)
        return keys


def metadata_items_for_rating_keys(
    rating_keys: List[str],
    detailed: bool = False,
) -> List[Dict[str, Any]]:
    found: Dict[str, Dict[str, Any]] = {}
    for start in range(0, len(rating_keys), 50):
        chunk = rating_keys[start : start + 50]
        if not chunk:
            continue
        joined = urllib.parse.quote(",".join(chunk), safe=",")
        root = PLEX.xml(
            f"/library/metadata/{joined}",
            params={"includeGuids": "1", "includeCollections": "1", "includeMarkers": "1"},
        )
        for item in items_from_container(root, detailed=detailed):
            rating_key = str(item.get("ratingKey") or "")
            if rating_key:
                found[rating_key] = item
    return [found[key] for key in rating_keys if key in found]


def episode_neighbors(rating_key: str) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]], int, int]:
    current = metadata_item_element(rating_key)
    if current is None:
        raise LookupError("metadata_not_found")
    if current.get("type") != "episode":
        raise ValueError("unsupported_media_type")
    show_key = str(current.get("grandparentRatingKey") or "").strip()
    if not re.fullmatch(r"\d+", show_key):
        raise LookupError("show_not_found")
    root = PLEX.xml(
        f"/library/metadata/{urllib.parse.quote(show_key)}/allLeaves",
        params={"includeGuids": "1"},
    )
    episodes = [item for item in items_from_container(root) if item.get("type") == "episode"]
    position = next(
        (index for index, item in enumerate(episodes) if str(item.get("ratingKey") or "") == rating_key),
        -1,
    )
    if position < 0:
        raise LookupError("episode_not_in_show")
    previous_item = episodes[position - 1] if position > 0 else None
    next_item = episodes[position + 1] if position + 1 < len(episodes) else None
    return previous_item, next_item, position, len(episodes)


def my_list_items(section_key: str = "") -> Tuple[List[str], List[Dict[str, Any]]]:
    keys = my_list_keys()
    items = metadata_items_for_rating_keys(keys)
    if section_key:
        items = [item for item in items if str(item.get("librarySectionID") or "") == section_key]
    key_set = set(keys)
    for item in items:
        item["inMyList"] = str(item.get("ratingKey") or "") in key_set
    return keys, items


def play_queue_items(section_key: str = "") -> Tuple[List[str], List[Dict[str, Any]]]:
    keys = play_queue_keys()
    items = metadata_items_for_rating_keys(keys)
    if section_key:
        items = [item for item in items if str(item.get("librarySectionID") or "") == section_key]
    my_list = set(my_list_keys())
    for item in items:
        rating_key = str(item.get("ratingKey") or "")
        item["inMyList"] = rating_key in my_list
        item["inPlayQueue"] = True
    return keys, items


def library_genres_for_section(section_key: str) -> List[Dict[str, Any]]:
    def load() -> List[Dict[str, Any]]:
        root = PLEX.xml(f"/library/sections/{urllib.parse.quote(section_key)}/genre")
        genres = [
            {"key": item.get("key"), "title": item.get("title")}
            for item in root.findall("Directory")
            if item.get("key") and item.get("title")
        ]
        genres.sort(key=lambda item: item["title"].casefold())
        return genres

    return API_CACHE.get_or_load(f"genres:{id(PLEX)}:{section_key}", 300.0, load)


def library_page_for_section(section_key: str, query: Dict[str, List[str]]) -> Dict[str, Any]:
    view = one(query, "view", "all")
    start = max(0, to_int(one(query, "start", "0")) or 0)
    limit = min(300, max(1, to_int(one(query, "limit", "48")) or 48))
    sort = one(query, "sort", "")
    genre = one(query, "genre", "").strip()
    if genre and not re.fullmatch(r"\d+", genre):
        raise ValueError("invalid_genre")
    if view == "mylist":
        keys, items = my_list_items(section_key)
        total = len(items)
        page = items[start : start + limit]
        return {
            "library": section_key,
            "view": view,
            "ratingKeys": keys,
            "genre": None,
            "start": start,
            "limit": limit,
            "size": len(page),
            "totalSize": total,
            "items": page,
        }
    if view == "queue":
        keys, items = play_queue_items(section_key)
        total = len(items)
        page = items[start : start + limit]
        return {
            "library": section_key,
            "view": view,
            "queueRatingKeys": keys,
            "genre": None,
            "start": start,
            "limit": limit,
            "size": len(page),
            "totalSize": total,
            "items": page,
        }

    params: Dict[str, Any] = {
        "includeCollections": "1",
        "X-Plex-Container-Start": start,
        "X-Plex-Container-Size": limit,
    }
    endpoint = f"/library/sections/{urllib.parse.quote(section_key)}/all"
    if view == "continue":
        endpoint = f"/library/sections/{urllib.parse.quote(section_key)}/onDeck"
        start = 0
        limit = 300
        params["X-Plex-Container-Start"] = start
        params["X-Plex-Container-Size"] = limit
    elif view == "recent":
        endpoint = f"/library/sections/{urllib.parse.quote(section_key)}/recentlyAdded"
        # This bounded feed ignores Plex's trash filter. Page the live entries, not the raw offsets.
        del params["X-Plex-Container-Start"], params["X-Plex-Container-Size"]
    elif view == "unwatched":
        params["unwatched"] = "1"
    elif view == "collections":
        endpoint = f"/library/sections/{urllib.parse.quote(section_key)}/collections"
        params["sort"] = "titleSort"
    if endpoint.endswith("/all"):
        params["trash"] = "0"
    active_genre = genre if view != "collections" else ""
    if active_genre:
        params["genre"] = active_genre
    if sort and view not in {"continue", "collections", "queue"}:
        params["sort"] = sort
    cache_key = ":".join(
        ["library", str(id(PLEX)), section_key, view, sort, active_genre, str(start), str(limit)]
    )

    def load() -> Dict[str, Any]:
        root = PLEX.xml(endpoint, params=params)
        items = items_from_container(root)
        if view == "continue":
            items = [item for item in items if not item.get("viewCount")]
        if view in {"recent", "continue"}:
            total = len(items)
            items = items[start : start + limit]
        else:
            total = to_int(root.get("totalSize"))
        return {
            "library": section_key,
            "view": view,
            "genre": active_genre or None,
            "start": start,
            "limit": limit,
            "size": len(items),
            "totalSize": total,
            "items": items,
        }

    return API_CACHE.get_or_load(cache_key, 3.0, load)


def browse_bundle(section_key: str, query: Dict[str, List[str]]) -> Dict[str, Any]:
    genres_future = BROWSE_EXECUTOR.submit(library_genres_for_section, section_key)
    page_future = BROWSE_EXECUTOR.submit(library_page_for_section, section_key, query)
    return {
        "library": section_key,
        "genres": genres_future.result(),
        "page": page_future.result(),
    }


class AppHandler(BaseHTTPRequestHandler):
    server_version = f"PlexOpenWeb/{APP_VERSION}"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        sys.stderr.write("[%s] %s\n" % (self.log_date_time_string(), fmt % args))

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self.send_header("Access-Control-Allow-Methods", "GET,POST,HEAD,OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type,Range")
        self.send_header("Access-Control-Allow-Credentials", "true")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        self.route("GET")

    def do_HEAD(self) -> None:
        self.route("HEAD")

    def do_POST(self) -> None:
        self.route("POST")

    def route(self, method: str) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        try:
            if path == "/api/health":
                self.handle_health(method)
            elif path == "/api/me":
                self.handle_me(method)
            elif path == "/api/login":
                self.handle_login(method)
            elif path == "/api/logout":
                self.handle_logout(method)
            elif path == "/api/bootstrap":
                self.api_bootstrap(method, query)
            elif path.startswith("/api/"):
                self.require_auth()
                self.handle_api(method, path, query)
            elif path == "/api/image":
                self.require_auth()
                self.handle_image(method, query)
            else:
                self.handle_static(method, path)
        except AuthError:
            self.send_json({"error": "authentication_required"}, status=401)
        except MediaUnavailable:
            self.send_json(
                {"error": "media_unavailable", "message": "This video is no longer available in Plex. Refresh the library."},
                status=410,
            )
        except urllib.error.HTTPError as exc:
            if path.startswith("/api/metadata/") and exc.code in (404, 410):
                exc.close()
                self.send_json(
                    {"error": "media_unavailable", "message": "This Plex entry changed or was removed. Refresh the library."},
                    status=410,
                )
                return
            message = exc.read(4096).decode("utf-8", errors="ignore") if method != "HEAD" else ""
            self.send_json({"error": "plex_http_error", "status": exc.code, "message": message}, status=502)
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:
            traceback.print_exc()
            self.send_json({"error": "server_error", "message": str(exc)}, status=500)

    def is_authenticated(self) -> bool:
        if Settings.disable_auth:
            return True
        cookies = parse_cookies(self.headers.get("Cookie", ""))
        return verify_session_cookie(cookies.get(COOKIE_NAME, ""))

    def require_auth(self) -> None:
        if not self.is_authenticated():
            raise AuthError()

    def send_json(
        self,
        payload: Any,
        status: int = 200,
        headers: Optional[Dict[str, str]] = None,
        cache_control: str = "no-store",
    ) -> None:
        body = json_bytes(payload)
        compressed = False
        accept_encoding = self.headers.get("Accept-Encoding", "") if hasattr(self, "headers") else ""
        if len(body) >= JSON_COMPRESSION_MIN_BYTES and "gzip" in accept_encoding.lower():
            body = gzip.compress(body, compresslevel=4)
            compressed = True
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", cache_control)
        self.send_header("X-Content-Type-Options", "nosniff")
        if compressed:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(body)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def read_json(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0:
            return {}
        raw = self.rfile.read(min(length, 1024 * 1024))
        return json.loads(raw.decode("utf-8"))

    def handle_static(self, method: str, path: str) -> None:
        if method not in {"GET", "HEAD"}:
            self.send_json({"error": "method_not_allowed"}, status=405)
            return
        target = safe_static_path(path)
        if target is None:
            target = STATIC_DIR / "index.html"
        stamp = target.stat().st_mtime_ns
        with STATIC_CACHE_LOCK:
            cached = STATIC_CACHE.get(target)
            if cached and cached[0] == stamp:
                body = cached[1]
            else:
                body = target.read_bytes()
                STATIC_CACHE[target] = (stamp, body)
        if target.name == "index.html":
            body = body.replace(b"__APP_VERSION__", APP_VERSION.encode("utf-8"))
        mime, _ = mimetypes.guess_type(str(target))
        self.send_response(200)
        self.send_header("Content-Type", mime or "application/octet-stream")
        cache_control = "public, max-age=3600"
        version = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("v", [""])[0]
        if target.name == "index.html":
            cache_control = "no-cache"
        elif target.suffix in {".css", ".js"}:
            cache_control = (
                "public, max-age=31536000, immutable" if version == APP_VERSION else "no-cache"
            )
        self.send_header("Cache-Control", cache_control)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if method != "HEAD":
            self.wfile.write(body)

    def handle_health(self, method: str) -> None:
        if method not in {"GET", "HEAD"}:
            self.send_json({"error": "method_not_allowed"}, status=405)
            return
        payload = {
            "ok": True,
            "version": APP_VERSION,
            "authRequired": not Settings.disable_auth,
            "plexConfigured": bool(Settings.plex_token),
            "plexBaseUrl": Settings.plex_base_url,
            "opensubtitlesConfigured": bool(Settings.opensubtitles_api_key),
        }
        self.send_json(payload)

    def handle_me(self, method: str) -> None:
        if method not in {"GET", "HEAD"}:
            self.send_json({"error": "method_not_allowed"}, status=405)
            return
        self.send_json(
            {
                "authenticated": self.is_authenticated(),
                "authRequired": not Settings.disable_auth,
                "serverName": os.environ.get("APP_NAME", "Plex Open Web"),
                "version": APP_VERSION,
            }
        )

    def handle_login(self, method: str) -> None:
        if method != "POST":
            self.send_json({"error": "method_not_allowed"}, status=405)
            return
        if Settings.disable_auth:
            self.send_json({"authenticated": True})
            return
        if not Settings.app_password:
            self.send_json({"error": "APP_PASSWORD is not configured"}, status=500)
            return
        payload = self.read_json()
        password = str(payload.get("password", "")).strip()
        if not hmac.compare_digest(password, Settings.app_password):
            self.send_json({"error": "invalid_password"}, status=403)
            return
        cookie = http.cookies.SimpleCookie()
        cookie[COOKIE_NAME] = make_session_cookie()
        cookie[COOKIE_NAME]["path"] = "/"
        cookie[COOKIE_NAME]["httponly"] = True
        cookie[COOKIE_NAME]["samesite"] = "Lax"
        cookie[COOKIE_NAME]["max-age"] = Settings.session_days * 86400
        if Settings.secure_cookie:
            cookie[COOKIE_NAME]["secure"] = True
        self.send_json({"authenticated": True}, headers={"Set-Cookie": cookie.output(header="").strip()})

    def handle_logout(self, method: str) -> None:
        if method != "POST":
            self.send_json({"error": "method_not_allowed"}, status=405)
            return
        cookie = http.cookies.SimpleCookie()
        cookie[COOKIE_NAME] = ""
        cookie[COOKIE_NAME]["path"] = "/"
        cookie[COOKIE_NAME]["max-age"] = 0
        self.send_json({"authenticated": False}, headers={"Set-Cookie": cookie.output(header="").strip()})

    def handle_api(self, method: str, path: str, query: Dict[str, List[str]]) -> None:
        if method == "POST" and path != "/api/plex-hls-stop":
            API_CACHE.clear()
        if path == "/api/my-list":
            self.api_my_list(method, query)
            return
        if path == "/api/play-queue":
            self.api_play_queue(method, query)
            return
        if path == "/api/collection-membership":
            self.api_collection_membership(method, query)
            return
        if path == "/api/collection-management":
            self.api_collection_management(method)
            return
        if path == "/api/library-scan":
            self.api_library_scan(method)
            return
        if path == "/api/media-delete":
            self.api_media_delete(method, query)
            return
        if path == "/api/media-match":
            self.api_media_match(method, query)
            return
        if path == "/api/media-refresh":
            self.api_media_refresh(method)
            return
        if path == "/api/media-poster":
            self.api_media_poster(method)
            return
        if path == "/api/watch-state":
            self.api_watch_state(method)
            return
        if path == "/api/subtitle-selection":
            self.api_subtitle_selection(method)
            return
        if path == "/api/subtitle-download":
            self.api_subtitle_download(method)
            return
        if path == "/api/saved-playback":
            self.api_saved_playback(method, query)
            return
        if path == "/api/playback-progress":
            self.api_playback_progress(method)
            return
        if path == "/api/plex-hls-stop":
            self.api_plex_hls_stop(method)
            return
        if method not in {"GET", "HEAD"}:
            self.send_json({"error": "method_not_allowed"}, status=405)
            return
        if path == "/api/server":
            self.api_server()
        elif path == "/api/libraries":
            self.api_libraries()
        elif path == "/api/random-item":
            self.api_random_item(query)
        elif path == "/api/episode-neighbors":
            self.api_episode_neighbors(query)
        elif path.startswith("/api/library/") and path.endswith("/genres"):
            self.api_library_genres(path)
        elif path.startswith("/api/browse/"):
            self.api_browse(path, query)
        elif path.startswith("/api/library/"):
            self.api_library(path, query)
        elif path.startswith("/api/metadata/"):
            rating_key = path.rsplit("/", 1)[-1]
            self.api_metadata(rating_key, query)
        elif path.startswith("/api/children/"):
            rating_key = path.rsplit("/", 1)[-1]
            self.api_children(rating_key)
        elif path == "/api/search":
            self.api_search(query)
        elif path == "/api/metadata-batch":
            self.api_metadata_batch(query)
        elif path == "/api/intro-marker":
            self.api_intro_marker(query)
        elif path == "/api/image":
            self.handle_image(method, query)
        elif path == "/api/stream":
            self.handle_stream(method, query)
        elif path == "/api/stream-compatible":
            self.handle_stream_compatible(method, query)
        elif path == "/api/hls-segment":
            self.handle_hls_segment(method, query)
        elif path == "/api/plex-hls-playlist":
            self.handle_plex_hls_playlist(method, query)
        elif path == "/api/plex-hls-segment":
            self.handle_plex_hls_segment(method, query)
        elif path == "/api/saved-stream":
            self.handle_saved_stream(method, query)
        elif path == "/api/download-original":
            self.handle_original_download(method, query)
        elif path == "/api/subtitle":
            self.handle_subtitle(method, query)
        elif path == "/api/local-subtitle":
            self.handle_local_subtitle(method, query)
        elif path == "/api/embedded-subtitle":
            self.handle_embedded_subtitle(method, query)
        elif path == "/api/subtitle-search":
            self.api_subtitle_search(method, query)
        else:
            self.send_json({"error": "not_found"}, status=404)

    def api_server(self) -> None:
        self.send_json(cached_server_info())

    def api_bootstrap(self, method: str, query: Dict[str, List[str]]) -> None:
        if method not in {"GET", "HEAD"}:
            self.send_json({"error": "method_not_allowed"}, status=405)
            return
        authenticated = self.is_authenticated()
        payload: Dict[str, Any] = {
            "authenticated": authenticated,
            "authRequired": not Settings.disable_auth,
            "version": APP_VERSION,
            "mediaDeletionEnabled": Settings.media_delete_enabled,
        }
        if not authenticated:
            self.send_json(payload)
            return

        libraries = cached_libraries()
        requested_key = one(query, "libraryKey", "").strip()
        selected = next(
            (library for library in libraries if str(library.get("key") or "") == requested_key),
            libraries[0] if libraries else None,
        )
        payload.update(
            {
                "server": cached_server_info(),
                "libraries": libraries,
                "ratingKeys": my_list_keys(),
                "queueRatingKeys": play_queue_keys(),
                "selectedLibraryKey": selected.get("key") if selected else None,
            }
        )
        include_browse = one(query, "includeBrowse", "").strip().lower() in {"1", "true", "yes", "on"}
        if include_browse and selected and re.fullmatch(r"\d+", str(selected.get("key") or "")):
            try:
                payload["browse"] = browse_bundle(str(selected["key"]), query)
            except ValueError as exc:
                self.send_json({"error": str(exc)}, status=400)
                return
        self.send_json(payload)

    def api_libraries(self) -> None:
        self.send_json({"libraries": cached_libraries()})

    def api_library_genres(self, path: str) -> None:
        section_key = path[len("/api/library/") : -len("/genres")].strip("/")
        if not re.fullmatch(r"\d+", section_key):
            self.send_json({"error": "invalid_section"}, status=400)
            return
        self.send_json(
            {"library": section_key, "genres": library_genres_for_section(section_key)},
            cache_control=BROWSE_CACHE_CONTROL,
        )

    def api_browse(self, path: str, query: Dict[str, List[str]]) -> None:
        section_key = path[len("/api/browse/") :].strip("/").split("/", 1)[0]
        if not re.fullmatch(r"\d+", section_key):
            self.send_json({"error": "invalid_section"}, status=400)
            return
        try:
            payload = browse_bundle(section_key, query)
        except ValueError as exc:
            self.send_json({"error": str(exc)}, status=400)
            return
        self.send_json(payload, cache_control=BROWSE_CACHE_CONTROL)

    def api_random_item(self, query: Dict[str, List[str]]) -> None:
        section_key = one(query, "sectionKey", "").strip()
        if not re.fullmatch(r"\d+", section_key):
            self.send_json({"error": "invalid_section"}, status=400)
            return
        genre = one(query, "genre", "").strip()
        if genre and not re.fullmatch(r"\d+", genre):
            self.send_json({"error": "invalid_genre"}, status=400)
            return
        unwatched_value = one(query, "unwatched", "").strip().lower()
        if unwatched_value not in {"", "0", "1", "false", "true"}:
            self.send_json({"error": "invalid_unwatched"}, status=400)
            return
        unwatched = unwatched_value in {"1", "true"}
        sections = PLEX.xml("/library/sections")
        section = next(
            (item for item in sections.findall("Directory") if item.get("key") == section_key),
            None,
        )
        if section is None:
            self.send_json({"error": "library_not_found"}, status=404)
            return

        endpoint = f"/library/sections/{urllib.parse.quote(section_key)}/all"
        params: Dict[str, Any] = {
            "includeCollections": "1",
            "trash": "0",
            "X-Plex-Container-Start": 0,
            "X-Plex-Container-Size": 1,
        }
        if genre:
            params["genre"] = genre
        if unwatched:
            params["unwatched"] = "1"
        first = PLEX.xml(endpoint, params=params)
        total = to_int(first.get("totalSize")) or to_int(first.get("size")) or 0
        if total <= 0:
            self.send_json(
                {
                    "library": section_key,
                    "totalSize": 0,
                    "genre": genre or None,
                    "unwatched": unwatched,
                    "item": None,
                }
            )
            return

        offset = secrets.randbelow(total)
        root = first
        if offset:
            params["X-Plex-Container-Start"] = offset
            root = PLEX.xml(endpoint, params=params)
        items = items_from_container(root)
        self.send_json(
            {
                "library": section_key,
                "totalSize": total,
                "offset": offset,
                "genre": genre or None,
                "unwatched": unwatched,
                "item": items[0] if items else None,
            }
        )

    def api_library_scan(self, method: str) -> None:
        if method != "POST":
            self.send_json({"error": "method_not_allowed"}, status=405)
            return
        payload = self.read_json()
        section_key = str(payload.get("sectionKey") or "").strip()
        if not re.fullmatch(r"\d+", section_key):
            self.send_json({"error": "invalid_section"}, status=400)
            return
        sections = PLEX.xml("/library/sections")
        section = next(
            (item for item in sections.findall("Directory") if item.get("key") == section_key),
            None,
        )
        if section is None:
            self.send_json({"error": "library_not_found"}, status=404)
            return
        endpoint = f"/library/sections/{urllib.parse.quote(section_key)}/refresh"
        with PLEX.open(endpoint) as response:
            plex_status = response.getcode()
        self.send_json(
            {
                "ok": True,
                "scanStarted": True,
                "sectionKey": section_key,
                "libraryTitle": section.get("title"),
                "plexStatus": plex_status,
            }
        )

    def api_media_delete(self, method: str, query: Dict[str, List[str]]) -> None:
        if method not in {"GET", "HEAD", "POST"}:
            self.send_json({"error": "method_not_allowed"}, status=405)
            return
        payload: Dict[str, Any] = self.read_json() if method == "POST" else {}
        rating_key = (
            str(payload.get("ratingKey") or "").strip()
            if method == "POST"
            else one(query, "ratingKey", "").strip()
        )
        try:
            if method != "POST":
                plan = build_media_delete_plan(rating_key)
                self.send_json(public_media_delete_plan(plan))
                return
            if payload.get("confirmation") != "DELETE":
                raise MediaDeletionError(
                    "confirmation_required",
                    "Type DELETE exactly to confirm permanent deletion.",
                )
            token_data = verify_media_delete_token(str(payload.get("confirmationToken") or ""))
            if rating_key != str(token_data.get("ratingKey") or ""):
                raise MediaDeletionError(
                    "confirmation_invalid",
                    "The confirmation does not match this Plex item.",
                    409,
                )
            with MEDIA_DELETE_LOCK:
                plan = build_media_delete_plan(rating_key)
                if plan["_digest"] != token_data.get("digest"):
                    raise MediaDeletionError(
                        "deletion_plan_changed",
                        "The files changed after the preview. Review the deletion again.",
                        409,
                    )
                if not plan["canDelete"]:
                    raise MediaDeletionError(
                        "media_delete_blocked",
                        plan.get("blockReason") or "Disk deletion is currently blocked.",
                        409,
                    )
                self.send_json(execute_media_delete(plan))
        except MediaDeletionError as exc:
            self.send_json({"error": exc.code, "message": str(exc)}, status=exc.status)

    def api_watch_state(self, method: str) -> None:
        if method != "POST":
            self.send_json({"error": "method_not_allowed"}, status=405)
            return
        payload = self.read_json()
        rating_key = str(payload.get("ratingKey") or "").strip()
        watched = payload.get("watched")
        if not rating_key:
            self.send_json({"error": "missing_rating_key"}, status=400)
            return
        if not isinstance(watched, bool):
            self.send_json({"error": "invalid_watched_state"}, status=400)
            return
        item = metadata_item_for_rating_key(rating_key)
        if item is None:
            self.send_json({"error": "metadata_not_found"}, status=404)
            return
        if item.get("type") not in {"movie", "episode"}:
            self.send_json({"error": "unsupported_media_type"}, status=400)
            return

        if watched:
            mark_plex_watched(rating_key)
        else:
            mark_plex_unwatched(rating_key)

        refreshed = metadata_item_for_rating_key(rating_key) or item
        refreshed["viewCount"] = max(1, refreshed.get("viewCount") or 0) if watched else 0
        if not watched:
            refreshed["viewOffset"] = 0
        self.send_json({"ok": True, "watched": watched, "item": refreshed})

    def api_subtitle_selection(self, method: str) -> None:
        if method != "POST":
            self.send_json({"error": "method_not_allowed"}, status=405)
            return
        payload = self.read_json()
        rating_key = str(payload.get("ratingKey") or "").strip()
        part_id = str(payload.get("partId") or "").strip()
        stream_id = str(payload.get("streamId") or "").strip()
        if not re.fullmatch(r"\d+", rating_key):
            self.send_json({"error": "invalid_rating_key"}, status=400)
            return
        if not re.fullmatch(r"\d+", part_id):
            self.send_json({"error": "invalid_part_id"}, status=400)
            return
        if not re.fullmatch(r"\d+", stream_id):
            self.send_json({"error": "invalid_subtitle_stream_id"}, status=400)
            return

        elem = metadata_item_element(rating_key)
        if elem is None:
            self.send_json({"error": "metadata_not_found"}, status=404)
            return
        part = next(
            (candidate for _, candidate in available_parts(elem) if candidate.get("id") == part_id),
            None,
        )
        if part is None:
            self.send_json({"error": "subtitle_part_not_found"}, status=400)
            return
        if stream_id != "0" and not any(
            stream.get("streamType") == "3" and stream.get("id") == stream_id
            for stream in part.findall("Stream")
        ):
            self.send_json({"error": "subtitle_stream_not_found"}, status=400)
            return

        response = PLEX.open(
            f"/library/parts/{urllib.parse.quote(part_id)}",
            params={"subtitleStreamID": stream_id, "allParts": "1"},
            method="PUT",
        )
        response.close()
        API_CACHE.clear()
        self.send_json(
            {
                "ok": True,
                "ratingKey": rating_key,
                "partId": part_id,
                "streamId": stream_id,
                "off": stream_id == "0",
            }
        )

    def api_my_list(self, method: str, query: Dict[str, List[str]]) -> None:
        if method == "POST":
            payload = self.read_json()
            rating_key = str(payload.get("ratingKey") or "").strip()
            saved = payload.get("saved")
            if not re.fullmatch(r"\d+", rating_key):
                self.send_json({"error": "invalid_rating_key"}, status=400)
                return
            if not isinstance(saved, bool):
                self.send_json({"error": "invalid_saved_state"}, status=400)
                return
            item = metadata_item_for_rating_key(rating_key) if saved else None
            if saved and item is None:
                self.send_json({"error": "metadata_not_found"}, status=404)
                return
            if saved and item.get("type") not in {"movie", "show", "episode"}:
                self.send_json({"error": "unsupported_media_type"}, status=400)
                return
            keys = update_my_list(rating_key, saved)
            if item is not None:
                item["inMyList"] = saved
            self.send_json(
                {
                    "ok": True,
                    "ratingKey": rating_key,
                    "saved": saved,
                    "ratingKeys": keys,
                    "item": item,
                }
            )
            return
        if method not in {"GET", "HEAD"}:
            self.send_json({"error": "method_not_allowed"}, status=405)
            return
        keys = my_list_keys()
        if one(query, "keysOnly", "").strip().lower() in {"1", "true", "yes", "on"}:
            self.send_json({"ratingKeys": keys, "totalSize": len(keys)})
            return
        section_key = one(query, "sectionKey", "").strip()
        if section_key and not re.fullmatch(r"\d+", section_key):
            self.send_json({"error": "invalid_section"}, status=400)
            return
        start = max(0, to_int(one(query, "start", "0")) or 0)
        limit = min(300, max(1, to_int(one(query, "limit", "48")) or 48))
        keys, items = my_list_items(section_key)
        total = len(items)
        self.send_json(
            {
                "ratingKeys": keys,
                "sectionKey": section_key or None,
                "start": start,
                "limit": limit,
                "size": len(items[start : start + limit]),
                "totalSize": total,
                "items": items[start : start + limit],
            }
        )

    def api_play_queue(self, method: str, query: Dict[str, List[str]]) -> None:
        if method == "POST":
            payload = self.read_json()
            rating_key = str(payload.get("ratingKey") or "").strip()
            queued = payload.get("queued")
            if not re.fullmatch(r"\d+", rating_key):
                self.send_json({"error": "invalid_rating_key"}, status=400)
                return
            if not isinstance(queued, bool):
                self.send_json({"error": "invalid_queued_state"}, status=400)
                return
            existing_keys = play_queue_keys()
            if queued and rating_key in existing_keys:
                self.send_json(
                    {
                        "ok": True,
                        "ratingKey": rating_key,
                        "queued": True,
                        "queueRatingKeys": existing_keys,
                        "item": None,
                    }
                )
                return
            if queued and len(existing_keys) >= PLAY_QUEUE_MAX_ITEMS:
                self.send_json(
                    {"error": "play_queue_full", "message": "Play Queue is full."},
                    status=409,
                )
                return
            item = metadata_item_for_rating_key(rating_key) if queued else None
            if queued and item is None:
                self.send_json({"error": "metadata_not_found"}, status=404)
                return
            if queued and item.get("type") not in {"movie", "episode"}:
                self.send_json({"error": "unsupported_media_type"}, status=400)
                return
            keys = update_play_queue(rating_key, queued)
            if item is not None:
                item["inMyList"] = rating_key in set(my_list_keys())
                item["inPlayQueue"] = queued
            self.send_json(
                {
                    "ok": True,
                    "ratingKey": rating_key,
                    "queued": queued,
                    "queueRatingKeys": keys,
                    "item": item,
                }
            )
            return
        if method not in {"GET", "HEAD"}:
            self.send_json({"error": "method_not_allowed"}, status=405)
            return
        keys = play_queue_keys()
        if one(query, "keysOnly", "").strip().lower() in {"1", "true", "yes", "on"}:
            self.send_json({"queueRatingKeys": keys, "totalSize": len(keys)})
            return
        section_key = one(query, "sectionKey", "").strip()
        if section_key and not re.fullmatch(r"\d+", section_key):
            self.send_json({"error": "invalid_section"}, status=400)
            return
        start = max(0, to_int(one(query, "start", "0")) or 0)
        limit = min(100, max(1, to_int(one(query, "limit", "48")) or 48))
        keys, items = play_queue_items(section_key)
        page = items[start : start + limit]
        self.send_json(
            {
                "queueRatingKeys": keys,
                "sectionKey": section_key or None,
                "start": start,
                "limit": limit,
                "size": len(page),
                "totalSize": len(items),
                "items": page,
            }
        )

    def collection_membership(self, rating_key: str) -> Dict[str, Any]:
        metadata_root = PLEX.xml(
            f"/library/metadata/{urllib.parse.quote(rating_key)}",
            params={"includeCollections": "1"},
        )
        movie_elem = next(iter(metadata_root), None)
        if movie_elem is None:
            raise LookupError("metadata_not_found")
        if movie_elem.get("type") != "movie":
            raise ValueError("unsupported_media_type")
        section_key = movie_elem.get("librarySectionID") or ""
        if not re.fullmatch(r"\d+", section_key):
            raise ValueError("invalid_library_section")

        collections_root = PLEX.xml(
            f"/library/sections/{section_key}/collections",
            params={
                "sort": "titleSort",
                "X-Plex-Container-Start": 0,
                "X-Plex-Container-Size": 500,
            },
        )
        member_titles = {
            child.get("tag")
            for child in movie_elem.findall("Collection")
            if child.get("tag")
        }
        collections = []
        for elem in list(collections_root):
            if elem.get("type") != "collection" or elem.get("subtype") not in {None, "movie"}:
                continue
            title = elem.get("title") or "Untitled collection"
            smart = elem.get("smart") in {"1", "true", "True"}
            collections.append(
                {
                    "ratingKey": elem.get("ratingKey"),
                    "title": title,
                    "smart": smart,
                    "editable": not smart,
                    "member": title in member_titles,
                    "childCount": to_int(elem.get("childCount")) or 0,
                }
            )
        collections.sort(key=lambda collection: collection["title"].casefold())
        item = item_from_xml(movie_elem)
        return {
            "ratingKey": rating_key,
            "librarySectionID": section_key,
            "item": item,
            "collections": collections,
            "memberCount": sum(1 for collection in collections if collection["member"]),
        }

    def api_collection_membership(self, method: str, query: Dict[str, List[str]]) -> None:
        if method == "GET":
            rating_key = one(query, "ratingKey", "").strip()
        elif method == "POST":
            payload = self.read_json()
            rating_key = str(payload.get("ratingKey", "")).strip()
        else:
            self.send_json({"error": "method_not_allowed"}, status=405)
            return
        if not re.fullmatch(r"\d+", rating_key):
            self.send_json({"error": "invalid_rating_key"}, status=400)
            return

        try:
            membership = self.collection_membership(rating_key)
        except LookupError as exc:
            self.send_json({"error": str(exc)}, status=404)
            return
        except ValueError as exc:
            self.send_json({"error": str(exc)}, status=400)
            return
        if method == "GET":
            self.send_json(membership)
            return

        collection_key = str(payload.get("collectionRatingKey", "")).strip()
        member = payload.get("member")
        if not re.fullmatch(r"\d+", collection_key):
            self.send_json({"error": "invalid_collection_rating_key"}, status=400)
            return
        if not isinstance(member, bool):
            self.send_json({"error": "invalid_member_state"}, status=400)
            return
        collection = next(
            (item for item in membership["collections"] if item["ratingKey"] == collection_key),
            None,
        )
        if collection is None:
            self.send_json({"error": "collection_not_found"}, status=404)
            return
        if not collection["editable"]:
            self.send_json({"error": "smart_collection_read_only"}, status=409)
            return

        if collection["member"] != member:
            collection_path = f"/library/collections/{collection_key}/items"
            if member:
                server_root = PLEX.xml("/")
                machine_id = server_root.get("machineIdentifier") or ""
                if not machine_id:
                    self.send_json({"error": "plex_machine_identifier_unavailable"}, status=502)
                    return
                uri = (
                    f"server://{machine_id}/com.plexapp.plugins.library"
                    f"/library/metadata/{rating_key}"
                )
                response = PLEX.open(collection_path, params={"uri": uri}, method="PUT")
                response.close()
            else:
                response = PLEX.open(f"{collection_path}/{rating_key}", method="DELETE")
                response.close()
            membership = self.collection_membership(rating_key)

        self.send_json({"ok": True, **membership})

    def api_collection_management(self, method: str) -> None:
        if method != "POST":
            self.send_json({"error": "method_not_allowed"}, status=405)
            return
        payload = self.read_json()
        action = str(payload.get("action", "")).strip().lower()
        if action not in {"create", "rename", "delete"}:
            self.send_json({"error": "invalid_collection_action"}, status=400)
            return
        rating_key = str(payload.get("ratingKey", "")).strip()
        section_key = str(payload.get("sectionKey", "")).strip()
        collection_key = str(payload.get("collectionRatingKey", "")).strip()
        if action == "delete" and not rating_key and section_key:
            if not re.fullmatch(r"\d+", section_key):
                self.send_json({"error": "invalid_section"}, status=400)
                return
            if not re.fullmatch(r"\d+", collection_key):
                self.send_json({"error": "invalid_collection_rating_key"}, status=400)
                return
            root = PLEX.xml(
                f"/library/sections/{section_key}/collections",
                params={"X-Plex-Container-Start": 0, "X-Plex-Container-Size": 500},
            )
            collection_elem = next(
                (elem for elem in root if elem.get("ratingKey") == collection_key),
                None,
            )
            if collection_elem is None:
                self.send_json({"error": "collection_not_found"}, status=404)
                return
            if str(collection_elem.get("smart") or "").lower() in {"1", "true"}:
                self.send_json({"error": "smart_collection_read_only"}, status=409)
                return
            response = PLEX.open(f"/library/collections/{collection_key}", method="DELETE")
            response.close()
            self.send_json(
                {
                    "ok": True,
                    "action": "delete",
                    "sectionKey": section_key,
                    "collectionRatingKey": collection_key,
                    "title": collection_elem.get("title") or "Collection",
                }
            )
            return
        if not re.fullmatch(r"\d+", rating_key):
            self.send_json({"error": "invalid_rating_key"}, status=400)
            return
        try:
            membership = self.collection_membership(rating_key)
        except LookupError as exc:
            self.send_json({"error": str(exc)}, status=404)
            return
        except ValueError as exc:
            self.send_json({"error": str(exc)}, status=400)
            return

        title = payload.get("title")
        if action in {"create", "rename"}:
            if not isinstance(title, str):
                self.send_json({"error": "invalid_collection_title"}, status=400)
                return
            title = title.strip()
            if not title or len(title) > 120 or any(ord(char) < 32 for char in title):
                self.send_json({"error": "invalid_collection_title"}, status=400)
                return

        collection = None
        if action in {"rename", "delete"}:
            if not re.fullmatch(r"\d+", collection_key):
                self.send_json({"error": "invalid_collection_rating_key"}, status=400)
                return
            collection = next(
                (item for item in membership["collections"] if item["ratingKey"] == collection_key),
                None,
            )
            if collection is None:
                self.send_json({"error": "collection_not_found"}, status=404)
                return
            if not collection["editable"]:
                self.send_json({"error": "smart_collection_read_only"}, status=409)
                return

        if action in {"create", "rename"}:
            duplicate = next(
                (
                    item
                    for item in membership["collections"]
                    if item["title"].casefold() == title.casefold()
                    and item["ratingKey"] != collection_key
                ),
                None,
            )
            if duplicate is not None:
                self.send_json({"error": "collection_title_already_exists"}, status=409)
                return

        section_key = membership["librarySectionID"]
        if action == "create":
            server_root = PLEX.xml("/")
            machine_id = server_root.get("machineIdentifier") or ""
            if not machine_id:
                self.send_json({"error": "plex_machine_identifier_unavailable"}, status=502)
                return
            uri = (
                f"server://{machine_id}/com.plexapp.plugins.library"
                f"/library/metadata/{rating_key}"
            )
            response = PLEX.open(
                "/library/collections",
                params={
                    "uri": uri,
                    "type": 1,
                    "title": title,
                    "smart": 0,
                    "sectionId": section_key,
                },
                method="POST",
            )
            response.close()
        elif action == "rename" and title != collection["title"]:
            response = PLEX.open(
                f"/library/sections/{section_key}/all",
                params={
                    "id": collection_key,
                    "type": 18,
                    "title.value": title,
                    "title.locked": 1,
                },
                method="PUT",
            )
            response.close()
        elif action == "delete":
            response = PLEX.open(f"/library/collections/{collection_key}", method="DELETE")
            response.close()

        refreshed = self.collection_membership(rating_key)
        self.send_json({"ok": True, "action": action, **refreshed})

    def api_library(self, path: str, query: Dict[str, List[str]]) -> None:
        section_key = path[len("/api/library/") :].strip("/").split("/", 1)[0]
        if not re.fullmatch(r"\d+", section_key):
            self.send_json({"error": "invalid_section"}, status=400)
            return
        try:
            payload = library_page_for_section(section_key, query)
        except ValueError as exc:
            self.send_json({"error": str(exc)}, status=400)
            return
        self.send_json(payload, cache_control=BROWSE_CACHE_CONTROL)

    def api_metadata(
        self,
        rating_key: str,
        query: Optional[Dict[str, List[str]]] = None,
    ) -> None:
        def load() -> Dict[str, Any]:
            root = PLEX.xml(
                f"/library/metadata/{urllib.parse.quote(rating_key)}",
                params={
                    "includeGuids": "1",
                    "includeCollections": "1",
                    "includeMarkers": "1",
                },
            )
            items = items_from_container(root, detailed=True)
            if not items and any(unavailable_video(elem) for elem in root):
                raise MediaUnavailable()
            for item in items:
                prepare_intro_analysis(item)
            return {"item": items[0] if items else None}

        refresh = one(query or {}, "refresh", "").strip().lower() in {"1", "true", "yes"}
        payload = load() if refresh else API_CACHE.get_or_load(
            f"metadata:{id(PLEX)}:{rating_key}",
            10.0,
            load,
        )
        self.send_json(payload, cache_control=BROWSE_CACHE_CONTROL)

    def api_metadata_batch(self, query: Dict[str, List[str]]) -> None:
        raw_keys = one(query, "ratingKeys", "").strip()
        rating_keys: List[str] = []
        seen = set()
        for value in raw_keys.split(","):
            key = value.strip()
            if not key:
                continue
            if not re.fullmatch(r"\d+", key):
                self.send_json({"error": "invalid_rating_key"}, status=400)
                return
            if key not in seen:
                seen.add(key)
                rating_keys.append(key)
        if not rating_keys or len(rating_keys) > 12:
            self.send_json({"error": "invalid_rating_keys"}, status=400)
            return

        def load() -> Dict[str, Any]:
            items = metadata_items_for_rating_keys(rating_keys, detailed=True)
            my_list = set(my_list_keys())
            queue = set(play_queue_keys())
            for item in items:
                rating_key = str(item.get("ratingKey") or "")
                item["inMyList"] = rating_key in my_list
                item["inPlayQueue"] = rating_key in queue
                prepare_intro_analysis(item)
            return {"ratingKeys": rating_keys, "items": items}

        cache_key = f"metadata-batch:{id(PLEX)}:{','.join(rating_keys)}"
        payload = API_CACHE.get_or_load(cache_key, 10.0, load)
        self.send_json(payload, cache_control=BROWSE_CACHE_CONTROL)

    def api_intro_marker(self, query: Dict[str, List[str]]) -> None:
        rating_key = one(query, "ratingKey", "").strip()
        season_key = one(query, "seasonKey", "").strip()
        if not re.fullmatch(r"\d+", rating_key):
            self.send_json({"error": "invalid_rating_key"}, status=400)
            return
        if season_key and not re.fullmatch(r"\d+", season_key):
            self.send_json({"error": "invalid_season_key"}, status=400)
            return

        status = intro_analysis_status(rating_key, season_key) if season_key else {"state": "idle"}
        marker = cached_intro_marker_for_episode(rating_key, season_key) if season_key else None
        if status.get("state") == "idle":
            root = PLEX.xml(
                f"/library/metadata/{urllib.parse.quote(rating_key)}",
                params={"includeMarkers": "1"},
            )
            items = items_from_container(root, detailed=True)
            item = items[0] if items else None
            if not item or item.get("type") != "episode":
                self.send_json({"error": "episode_not_found"}, status=404)
                return
            prepare_intro_analysis(item)
            season_key = str(item.get("parentRatingKey") or season_key)
            marker = item.get("introMarker")
            status = item.get("introAnalysis") or intro_analysis_status(rating_key, season_key)
        self.send_json(
            {
                "ratingKey": rating_key,
                "seasonKey": season_key or None,
                "introMarker": marker,
                "introAnalysis": status,
            },
            cache_control="no-store",
        )

    def api_media_match(self, method: str, query: Dict[str, List[str]]) -> None:
        if method not in {"GET", "POST"}:
            self.send_json({"error": "method_not_allowed"}, status=405)
            return
        payload = self.read_json() if method == "POST" else {}
        rating_key = str(
            payload.get("ratingKey") if method == "POST" else one(query, "ratingKey", "")
        ).strip()
        if not re.fullmatch(r"\d+", rating_key):
            self.send_json(
                {"error": "invalid_rating_key", "message": "Select a valid Plex item."},
                status=400,
            )
            return
        element = match_metadata(rating_key)
        if element is None:
            self.send_json(
                {"error": "not_found", "message": "This Plex entry changed or was removed. Reopen it from the library."},
                status=404,
            )
            return
        item = item_from_xml(element)
        if item.get("type") not in {"movie", "show"}:
            self.send_json(
                {
                    "error": "unsupported_media_type",
                    "message": "Fix Match is available for movies and TV shows.",
                },
                status=400,
            )
            return

        if method == "GET":
            title = one(query, "title", str(item.get("title") or "")).strip()
            if not title or len(title) > 200 or any(ord(char) < 32 for char in title):
                self.send_json(
                    {
                        "error": "invalid_title",
                        "message": "Enter a title or external ID up to 200 characters.",
                    },
                    status=400,
                )
                return
            try:
                year = normalize_match_year(one(query, "year", str(item.get("year") or "")))
                language = normalize_match_language(one(query, "language", ""))
            except ValueError as exc:
                message = (
                    "Enter a valid four-digit year."
                    if str(exc) == "invalid_year"
                    else "Select a valid metadata language."
                )
                self.send_json({"error": str(exc), "message": message}, status=400)
                return
            self.send_json(search_plex_matches(item, title, year, language))
            return

        guid = str(payload.get("guid") or "").strip()
        name = str(payload.get("name") or "").strip()
        guid_match = MATCH_GUID_PATTERN.fullmatch(guid)
        if not guid_match or guid_match.group(1) != item.get("type"):
            self.send_json(
                {"error": "invalid_match", "message": "Select a valid Plex match result."},
                status=400,
            )
            return
        if not name or len(name) > 300 or any(ord(char) < 32 for char in name):
            self.send_json(
                {"error": "invalid_match_name", "message": "The selected match has no valid title."},
                status=400,
            )
            return
        try:
            year = normalize_match_year(payload.get("year"))
        except ValueError:
            self.send_json(
                {"error": "invalid_year", "message": "The selected match has an invalid year."},
                status=400,
            )
            return

        params: Dict[str, Any] = {"guid": guid, "name": name}
        if year is not None:
            params["year"] = year
        response = PLEX.open(
            f"/library/metadata/{urllib.parse.quote(rating_key)}/match",
            params=params,
            method="PUT",
        )
        response.close()
        API_CACHE.clear()

        deadline = time.monotonic() + (3.0 if item.get("guid") != guid else 0.0)
        while True:
            current = match_metadata(rating_key)
            if current is None:
                current = merged_movie(item, guid)
            if (current is not None and current.get("guid") == guid) or time.monotonic() >= deadline:
                break
            time.sleep(0.25)
        if current is None:
            self.send_json(
                {"error": "match_unresolved", "message": "Plex accepted the match. Refresh the library to find the updated entry."},
                status=409,
            )
            return
        refreshed = item_from_xml(current)
        if refreshed.get("ratingKey") != rating_key:
            API_CACHE.clear()
        self.send_json(
            {
                "ok": True,
                "ratingKey": refreshed["ratingKey"],
                "guid": guid,
                "pending": refreshed.get("guid") != guid,
                "item": refreshed,
            }
        )

    def api_media_poster(self, method: str) -> None:
        if method != "POST":
            self.send_json({"error": "method_not_allowed"}, status=405)
            return
        payload = self.read_json()
        rating_key = str(payload.get("ratingKey") or "").strip()
        if not re.fullmatch(r"\d+", rating_key):
            self.send_json(
                {"error": "invalid_rating_key", "message": "Select a valid Plex item."},
                status=400,
            )
            return
        item = metadata_item_for_rating_key(rating_key)
        if item is None:
            self.send_json({"error": "not_found", "message": "Plex item was not found."}, status=404)
            return
        if item.get("type") not in {"movie", "show"}:
            self.send_json(
                {
                    "error": "unsupported_media_type",
                    "message": "Poster changes are available for movies and TV shows.",
                },
                status=400,
            )
            return

        raw_poster_url = str(payload.get("posterUrl") or "").strip()
        poster_url = match_poster_url(raw_poster_url)
        if not poster_url or poster_url != raw_poster_url:
            self.send_json(
                {
                    "error": "invalid_poster_url",
                    "message": "Select artwork supplied by Plex match results.",
                },
                status=400,
            )
            return

        previous_poster_url = item.get("posterUrl")
        response = PLEX.open(
            f"/library/metadata/{urllib.parse.quote(rating_key)}/posters",
            params={"url": poster_url},
            method="POST",
        )
        response.close()
        API_CACHE.clear()

        refreshed: Optional[Dict[str, Any]] = None
        deadline = time.monotonic() + 3.0
        while True:
            refreshed = metadata_item_for_rating_key(rating_key)
            if (
                refreshed is None
                or refreshed.get("posterUrl") != previous_poster_url
                or time.monotonic() >= deadline
            ):
                break
            time.sleep(0.25)
        self.send_json(
            {
                "ok": True,
                "ratingKey": rating_key,
                "pending": refreshed is None or refreshed.get("posterUrl") == previous_poster_url,
                "item": refreshed or item,
            }
        )

    def api_media_refresh(self, method: str) -> None:
        if method != "POST":
            self.send_json({"error": "method_not_allowed"}, status=405)
            return
        payload = self.read_json()
        rating_key = str(payload.get("ratingKey") or "").strip()
        if not re.fullmatch(r"\d+", rating_key):
            self.send_json(
                {"error": "invalid_rating_key", "message": "Select a valid Plex item."},
                status=400,
            )
            return
        item = metadata_item_for_rating_key(rating_key)
        if item is None:
            self.send_json({"error": "not_found", "message": "Plex item was not found."}, status=404)
            return
        if item.get("type") not in {"movie", "show"}:
            self.send_json(
                {
                    "error": "unsupported_media_type",
                    "message": "Metadata refresh is available for movies and TV shows.",
                },
                status=400,
            )
            return

        previous_signature = (
            item.get("updatedAt"),
            item.get("title"),
            item.get("summary"),
            item.get("posterUrl"),
        )
        response = PLEX.open(
            f"/library/metadata/{urllib.parse.quote(rating_key)}/refresh",
            method="PUT",
        )
        response.close()
        API_CACHE.clear()

        refreshed: Optional[Dict[str, Any]] = None
        changed = False
        deadline = time.monotonic() + 3.0
        while True:
            refreshed = metadata_item_for_rating_key(rating_key)
            if refreshed is None:
                break
            changed = (
                refreshed.get("updatedAt"),
                refreshed.get("title"),
                refreshed.get("summary"),
                refreshed.get("posterUrl"),
            ) != previous_signature
            if changed or time.monotonic() >= deadline:
                break
            time.sleep(0.25)
        self.send_json(
            {
                "ok": True,
                "ratingKey": rating_key,
                "pending": not changed,
                "item": refreshed or item,
            }
        )

    def api_children(self, rating_key: str) -> None:
        def load() -> Dict[str, Any]:
            root = PLEX.xml(f"/library/metadata/{urllib.parse.quote(rating_key)}/children")
            return {
                "parentTitle": root.get("parentTitle") or root.get("grandparentTitle"),
                "parentRatingKey": root.get("parentRatingKey"),
                "items": items_from_container(root),
            }

        self.send_json(
            API_CACHE.get_or_load(f"children:{id(PLEX)}:{rating_key}", 5.0, load),
            cache_control=BROWSE_CACHE_CONTROL,
        )

    def api_episode_neighbors(self, query: Dict[str, List[str]]) -> None:
        rating_key = one(query, "ratingKey", "").strip()
        if not re.fullmatch(r"\d+", rating_key):
            self.send_json({"error": "invalid_rating_key"}, status=400)
            return
        try:
            previous_item, next_item, position, total = episode_neighbors(rating_key)
        except ValueError as exc:
            self.send_json({"error": str(exc)}, status=400)
            return
        except LookupError as exc:
            self.send_json({"error": str(exc)}, status=404)
            return
        self.send_json(
            {
                "ratingKey": rating_key,
                "position": position,
                "totalSize": total,
                "previous": previous_item,
                "next": next_item,
            }
        )

    def api_search(self, query: Dict[str, List[str]]) -> None:
        search_query = one(query, "query", "").strip()
        if len(search_query) < 2:
            self.send_json({"items": []})
            return
        def load() -> Dict[str, Any]:
            root = PLEX.xml("/search", params={"query": search_query, "includeCollections": "1"})
            items = items_from_container(root, recursive=True)
            return {"query": search_query, "items": items[:150]}

        key = f"search:{id(PLEX)}:{search_query.casefold()}"
        self.send_json(
            API_CACHE.get_or_load(key, 5.0, load),
            cache_control=BROWSE_CACHE_CONTROL,
        )

    def handle_image(self, method: str, query: Dict[str, List[str]]) -> None:
        if method not in {"GET", "HEAD"}:
            self.send_json({"error": "method_not_allowed"}, status=405)
            return
        self.require_auth()
        raw_path = one(query, "path", "")
        plex_path, image_params = plex_image_upstream_request(raw_path)
        if not plex_path:
            self.send_json({"error": "bad_image_path"}, status=400)
            return
        with PLEX.open(
            plex_path,
            params=image_params,
            timeout=Settings.request_timeout,
            method=method,
        ) as response:
            self.send_response(response.status)
            self.send_header("Content-Type", response.headers.get("Content-Type", "image/jpeg"))
            self.send_header("Cache-Control", "private, max-age=2592000, immutable")
            self.send_header("X-Content-Type-Options", "nosniff")
            content_length = response.headers.get("Content-Length")
            if content_length:
                self.send_header("Content-Length", content_length)
            else:
                self.send_header("Connection", "close")
                self.close_connection = True
            self.end_headers()
            if method != "HEAD":
                try:
                    copy_stream(response, self.wfile, 128 * 1024)
                except (BrokenPipeError, ConnectionResetError):
                    return

    def handle_stream(self, method: str, query: Dict[str, List[str]]) -> None:
        if method not in {"GET", "HEAD"}:
            self.send_json({"error": "method_not_allowed"}, status=405)
            return
        self.require_auth()
        part_key = one(query, "partKey", "")
        plex_path = safe_plex_path(part_key, prefix="/library/parts/")
        if not plex_path:
            self.send_json({"error": "bad_part_key"}, status=400)
            return
        headers = {}
        if self.headers.get("Range"):
            headers["Range"] = self.headers["Range"]
        with PLEX.open(
            plex_path,
            params={"download": "1"},
            headers=headers,
            timeout=Settings.stream_timeout,
        ) as response:
            self.send_response(response.status)
            for header in [
                "Content-Type",
                "Content-Length",
                "Content-Range",
                "Accept-Ranges",
                "Last-Modified",
                "ETag",
            ]:
                value = response.headers.get(header)
                if value:
                    self.send_header(header, value)
            self.send_header("Cache-Control", "private, max-age=0")
            self.end_headers()
            if method == "HEAD":
                return
            try:
                copy_stream(response, self.wfile)
            except (BrokenPipeError, ConnectionResetError):
                return

    def handle_stream_compatible(self, method: str, query: Dict[str, List[str]]) -> None:
        if method not in {"GET", "HEAD"}:
            self.send_json({"error": "method_not_allowed"}, status=405)
            return
        self.require_auth()
        part_key = one(query, "partKey", "")
        plex_path = safe_plex_path(part_key, prefix="/library/parts/")
        if not plex_path:
            self.send_json({"error": "bad_part_key"}, status=400)
            return
        stream_format = one(query, "format", "").strip().lower()
        if stream_format == "hls":
            self.handle_hls_stream(method, plex_path, query)
            return
        if method == "HEAD":
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Cache-Control", "private, max-age=0")
            self.end_headers()
            return

        quality = one(query, "quality", "").strip().lower()
        remote_quality = quality in {"remote", "low", "480p"}
        video_mode = one(query, "video", "").strip().lower()
        transcode_video = video_mode in {"h264", "transcode"}
        command = compatible_stream_command(plex_path, remote_quality, transcode_video)
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
        )
        assert process.stdout is not None
        try:
            first_chunk = read_stream_chunk(process.stdout, TRANSCODE_STARTUP_CHUNK_SIZE)
            if not first_chunk:
                process.wait(timeout=3)
                self.send_json({"error": "transcode_failed"}, status=502)
                return
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Cache-Control", "private, max-age=0")
            self.send_header("Accept-Ranges", "none")
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header(
                "X-Playback-Mode",
                (
                    "remote-480p-h264-aac"
                    if remote_quality
                    else "video-transcode-h264-audio-transcode-aac"
                    if transcode_video
                    else "audio-transcode-aac"
                ),
            )
            self.end_headers()
            write_chunked(self.wfile, first_chunk)
            copy_chunked_stream(process.stdout, self.wfile)
            finish_chunked(self.wfile)
        except (BrokenPipeError, ConnectionResetError):
            return
        finally:
            if process.poll() is None:
                process.kill()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.terminate()

    def handle_hls_stream(
        self,
        method: str,
        part_key: str,
        query: Dict[str, List[str]],
    ) -> None:
        if method == "HEAD":
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.apple.mpegurl")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        quality = one(query, "quality", "").strip().lower()
        remote_quality = quality in {"remote", "low", "480p"}
        rating_key = one(query, "ratingKey", "").strip()
        if re.fullmatch(r"\d+", rating_key):
            item_elem = metadata_item_element(rating_key)
            indices = media_part_indices(item_elem, part_key) if item_elem is not None else None
            if item_elem is None or indices is None:
                self.send_json({"error": "invalid_hls_item"}, status=409)
                return
            session_id = one(query, "session", "").strip().lower() or secrets.token_hex(16)
            if not PLEX_HLS_SESSION_PATTERN.fullmatch(session_id):
                self.send_json({"error": "invalid_hls_session"}, status=400)
                return
            try:
                session = ensure_plex_hls_session(
                    session_id,
                    rating_key,
                    remote_quality,
                    *indices,
                )
                body = session["master"].encode("utf-8")
            except ValueError as exc:
                self.send_json({"error": str(exc)}, status=409)
                return
            except (ET.ParseError, UnicodeDecodeError, RuntimeError, urllib.error.URLError) as exc:
                self.send_json(
                    {"error": "plex_hls_start_failed", "message": str(exc)},
                    status=502,
                )
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.apple.mpegurl")
            self.send_header("Cache-Control", "no-store")
            self.send_header(
                "X-Playback-Mode",
                "plex-vod-480p-h264-aac" if remote_quality else "plex-vod-h264-aac",
            )
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        video_mode = one(query, "video", "").strip().lower()
        transcode_video = video_mode in {"h264", "transcode"}
        try:
            playback_id, _, raw_manifest = ensure_hls_stream(
                part_key,
                remote_quality,
                transcode_video,
            )
            body = hls_manifest_text(playback_id, raw_manifest).encode("utf-8")
        except TimeoutError as exc:
            self.send_json({"error": "hls_startup_timeout", "message": str(exc)}, status=504)
            return
        except RuntimeError as exc:
            self.send_json({"error": "hls_transcode_failed", "message": str(exc)}, status=502)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/vnd.apple.mpegurl")
        self.send_header("Cache-Control", "no-store")
        self.send_header(
            "X-Playback-Mode",
            (
                "hls-480p-h264-aac"
                if remote_quality
                else "hls-video-transcode-h264-aac"
                if transcode_video
                else "hls-audio-transcode-aac"
            ),
        )
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def handle_plex_hls_playlist(
        self,
        method: str,
        query: Dict[str, List[str]],
    ) -> None:
        if method not in {"GET", "HEAD"}:
            self.send_json({"error": "method_not_allowed"}, status=405)
            return
        self.require_auth()
        session_id = one(query, "id", "").strip().lower()
        variant = one(query, "variant", "").strip()
        session = active_plex_hls_session(session_id, variant)
        if not session:
            self.send_json({"error": "plex_hls_session_not_found"}, status=404)
            return
        if method == "HEAD":
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.apple.mpegurl")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        try:
            raw_manifest = fetch_plex_hls_playlist(session_id, variant, session)
            body = plex_hls_playlist_text(session_id, variant, raw_manifest).encode("utf-8")
        except (UnicodeDecodeError, ValueError, RuntimeError, urllib.error.URLError) as exc:
            self.send_json(
                {"error": "plex_hls_playlist_failed", "message": str(exc)},
                status=502,
            )
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/vnd.apple.mpegurl")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def handle_plex_hls_segment(
        self,
        method: str,
        query: Dict[str, List[str]],
    ) -> None:
        if method not in {"GET", "HEAD"}:
            self.send_json({"error": "method_not_allowed"}, status=405)
            return
        self.require_auth()
        session_id = one(query, "id", "").strip().lower()
        variant = one(query, "variant", "").strip()
        name = one(query, "name", "").strip()
        session = active_plex_hls_session(session_id, variant)
        if not session or not PLEX_HLS_SEGMENT_PATTERN.fullmatch(name):
            self.send_json({"error": "plex_hls_segment_not_found"}, status=404)
            return
        upstream_id = str(session.get("upstreamId") or session_id)
        path = f"/video/:/transcode/universal/session/{upstream_id}/{variant}/{name}"

        def segment_headers() -> Dict[str, str]:
            # Each playlist entry is already a complete MPEG-TS segment. Safari can
            # retain a byte range from an interrupted fetch and replay it against a
            # later request, which Plex rejects with 416. Serving the whole segment
            # is valid for a non-BYTERANGE HLS playlist and avoids poisoning playback.
            return plex_hls_headers(upstream_id)

        def open_segment(
            segment_path: Optional[str] = None,
            segment_method: str = method,
            retry_startup: bool = False,
        ) -> Any:
            requested_path = segment_path or path
            delays = (0.0, 0.15, 0.3, 0.6, 1.0, 1.5) if retry_startup else (0.0,)
            for attempt, delay in enumerate(delays):
                if delay:
                    time.sleep(delay)
                try:
                    return PLEX.open(
                        requested_path,
                        headers=segment_headers(),
                        timeout=Settings.stream_timeout,
                        method=segment_method,
                    )
                except urllib.error.HTTPError as exc:
                    if exc.code not in {404, 410, 416} or attempt == len(delays) - 1:
                        raise
                    exc.close()
            raise RuntimeError("Plex HLS segment did not become available")

        try:
            try:
                response = open_segment()
            except urllib.error.HTTPError as exc:
                if exc.code not in {404, 410, 416}:
                    raise
                exc.close()
                recovered = recover_plex_hls_session(session_id, session)
                if variant not in recovered.get("variants", set()):
                    raise RuntimeError("Recovered Plex HLS session changed variants")
                upstream_id = str(recovered.get("upstreamId") or session_id)
                path = (
                    f"/video/:/transcode/universal/session/{upstream_id}/"
                    f"{variant}/{name}"
                )
                recovered_playlist = fetch_plex_hls_playlist(
                    session_id,
                    variant,
                    recovered,
                )
                plex_hls_playlist_text(session_id, variant, recovered_playlist)
                if name != PLEX_HLS_WARMUP_SEGMENT:
                    warmup_path = (
                        f"/video/:/transcode/universal/session/{upstream_id}/"
                        f"{variant}/{PLEX_HLS_WARMUP_SEGMENT}"
                    )
                    with open_segment(warmup_path, "GET", True) as warmup:
                        while read_stream_chunk(warmup):
                            pass
                response = open_segment(retry_startup=True)
            with response:
                self.send_response(response.status)
                self.send_header("Content-Type", response.headers.get("Content-Type", "video/mp2t"))
                for header in ["Content-Length", "ETag"]:
                    value = response.headers.get(header)
                    if value:
                        self.send_header(header, value)
                self.send_header("Accept-Ranges", "none")
                self.send_header("Cache-Control", "private, max-age=14400, immutable")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                if method == "GET":
                    try:
                        copy_stream(response, self.wfile)
                    except (BrokenPipeError, ConnectionResetError):
                        return
        except urllib.error.HTTPError as exc:
            self.send_json({"error": "plex_hls_segment_failed"}, status=exc.code)
        except urllib.error.URLError as exc:
            self.send_json(
                {"error": "plex_hls_segment_failed", "message": str(exc)},
                status=502,
            )
        except (ET.ParseError, UnicodeDecodeError, ValueError, RuntimeError) as exc:
            self.send_json(
                {"error": "plex_hls_recovery_failed", "message": str(exc)},
                status=502,
            )

    def api_plex_hls_stop(self, method: str) -> None:
        if method != "POST":
            self.send_json({"error": "method_not_allowed"}, status=405)
            return
        self.require_auth()
        payload = self.read_json()
        session_id = str(payload.get("id") or "").strip().lower()
        if not PLEX_HLS_SESSION_PATTERN.fullmatch(session_id):
            self.send_json({"error": "invalid_hls_session"}, status=400)
            return
        if payload.get("defer") is True:
            requested_grace = payload.get("graceSeconds")
            if requested_grace is not None:
                try:
                    requested_grace = int(requested_grace)
                except (TypeError, ValueError):
                    self.send_json({"error": "invalid_hls_grace"}, status=400)
                    return
            effective_grace = plex_hls_background_idle_seconds(requested_grace)
            deferred = defer_plex_hls_session_stop(session_id, effective_grace)
            self.send_json(
                {
                    "ok": True,
                    "stopped": False,
                    "deferred": deferred,
                    "graceSeconds": effective_grace,
                }
            )
            return
        stopped = stop_plex_hls_session(session_id)
        self.send_json({"ok": True, "stopped": stopped, "deferred": False})

    def handle_hls_segment(self, method: str, query: Dict[str, List[str]]) -> None:
        if method not in {"GET", "HEAD"}:
            self.send_json({"error": "method_not_allowed"}, status=405)
            return
        playback_id = one(query, "id", "").strip().lower()
        name = one(query, "name", "").strip()
        if not re.fullmatch(r"[a-f0-9]{24}", playback_id) or not HLS_SEGMENT_PATTERN.fullmatch(name):
            self.send_json({"error": "bad_hls_segment"}, status=400)
            return
        session_dir = hls_session_dir(playback_id)
        segment_path = session_dir / name
        if not segment_path.is_file() or segment_path.is_symlink():
            self.send_json({"error": "hls_segment_not_found"}, status=404)
            return
        touch_hls_session(session_dir)
        size = segment_path.stat().st_size
        range_header = self.headers.get("Range")
        selected_range = parse_range_header(range_header, size)
        if range_header and selected_range is None:
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{size}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        start, end = selected_range or (0, size - 1)
        length = end - start + 1
        self.send_response(206 if selected_range else 200)
        self.send_header("Content-Type", "video/mp2t")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", "private, max-age=14400, immutable")
        self.send_header("Content-Length", str(length))
        if selected_range:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if method == "HEAD":
            return
        try:
            with segment_path.open("rb") as handle:
                handle.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = handle.read(min(STREAM_CHUNK_SIZE, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            return

    def api_saved_playback(self, method: str, query: Dict[str, List[str]]) -> None:
        if method not in {"GET", "HEAD", "POST"}:
            self.send_json({"error": "method_not_allowed"}, status=405)
            return
        payload: Dict[str, Any] = {}
        if method == "POST":
            payload = self.read_json()
            rating_key = str(payload.get("ratingKey") or "").strip()
        else:
            rating_key = one(query, "ratingKey", "").strip()
        if not rating_key:
            self.send_json({"error": "missing_rating_key"}, status=400)
            return
        item = metadata_item_for_rating_key(rating_key)
        if not item:
            self.send_json({"error": "not_found"}, status=404)
            return

        action = str(payload.get("action") or "save").strip().lower() if method == "POST" else "status"
        if method == "POST" and action == "delete":
            status = delete_saved_playback(item)
            if status.get("deleteBlocked"):
                self.send_json({"error": "save_in_progress", "savedPlayback": status}, status=409)
                return
        elif method == "POST":
            status = start_saved_playback(item)
        else:
            status = saved_playback_status(item.get("ratingKey"), item.get("partKey"), item.get("media"))
        item["savedPlayback"] = status
        self.send_json(
            {
                "savedPlayback": status,
                "item": {
                    "ratingKey": item.get("ratingKey"),
                    "title": item.get("title"),
                    "partKey": item.get("partKey"),
                    "media": item.get("media"),
                },
            }
        )

    def api_playback_progress(self, method: str) -> None:
        if method != "POST":
            self.send_json({"error": "method_not_allowed"}, status=405)
            return
        payload = self.read_json()
        rating_key = str(payload.get("ratingKey") or "").strip()
        time_ms = max(0, to_int(str(payload.get("timeMs") or "0")) or 0)
        duration_ms = max(0, to_int(str(payload.get("durationMs") or "0")) or 0)
        state = str(payload.get("state") or "stopped").strip().lower()
        if not rating_key:
            self.send_json({"error": "missing_rating_key"}, status=400)
            return
        if state not in {"playing", "paused", "stopped", "ended", "restarted"}:
            self.send_json({"error": "invalid_playback_state"}, status=400)
            return
        item_elem = metadata_item_element(rating_key)
        if item_elem is None:
            self.send_json({"error": "not_found"}, status=404)
            return

        restarted = state == "restarted"
        watched = not restarted and (state == "ended" or watched_threshold_reached(time_ms, duration_ms))
        progress_saved = False
        if restarted:
            reset_plex_progress(rating_key)
            record_playback_restart(
                rating_key,
                to_int(item_elem.get("viewOffset")) or 0,
            )
            API_CACHE.clear()
            progress_saved = True
        elif watched:
            mark_plex_watched(rating_key)
            clear_playback_restart(rating_key)
            API_CACHE.clear()
        elif time_ms >= 60000:
            update_plex_progress(rating_key, time_ms)
            clear_playback_restart(rating_key)
            API_CACHE.clear()
            progress_saved = True
        self.send_json(
            {
                "ok": True,
                "watched": watched,
                "progressSaved": progress_saved,
                "restarted": restarted,
                "timeMs": time_ms,
                "durationMs": duration_ms,
                "state": state,
            }
        )

    def handle_saved_stream(self, method: str, query: Dict[str, List[str]]) -> None:
        if method not in {"GET", "HEAD"}:
            self.send_json({"error": "method_not_allowed"}, status=405)
            return
        self.require_auth()
        playback_id = one(query, "id", "").strip().lower()
        if not re.fullmatch(r"[a-f0-9]{24}", playback_id):
            self.send_json({"error": "bad_saved_id"}, status=400)
            return
        final_path, _, _ = saved_playback_paths(playback_id)
        if not final_path.is_file():
            self.send_json({"error": "saved_playback_not_found"}, status=404)
            return
        size = final_path.stat().st_size
        range_header = self.headers.get("Range")
        selected_range = parse_range_header(range_header, size)
        if range_header and selected_range is None:
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{size}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        start, end = selected_range or (0, size - 1)
        length = end - start + 1
        self.send_response(206 if selected_range else 200)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", "private, max-age=0")
        self.send_header("Content-Length", str(length))
        if selected_range:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if method == "HEAD":
            return
        try:
            with final_path.open("rb") as handle:
                handle.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = handle.read(min(STREAM_CHUNK_SIZE, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            return

    def handle_original_download(self, method: str, query: Dict[str, List[str]]) -> None:
        if method not in {"GET", "HEAD"}:
            self.send_json({"error": "method_not_allowed"}, status=405)
            return
        self.require_auth()
        rating_key = one(query, "ratingKey", "").strip()
        if not rating_key:
            self.send_json({"error": "missing_rating_key"}, status=400)
            return
        elem = metadata_item_element(rating_key)
        if elem is None:
            self.send_json({"error": "metadata_not_found"}, status=404)
            return
        part = first_part_element(elem)
        media_path = Path(part.get("file", "")) if part is not None and part.get("file") else None
        if media_path is None or not media_path.is_absolute() or not media_path.is_file():
            self.send_json({"error": "media_file_unavailable"}, status=404)
            return

        subtitles = subtitles_for_part(rating_key, part)
        zip_name = safe_download_filename(f"{media_path.stem} + subtitles.zip", "media-with-subtitles.zip")
        self.send_response(200)
        self.send_header("Content-Type", "application/zip")
        self.send_header("Content-Disposition", content_disposition_attachment(zip_name))
        self.send_header("Cache-Control", "private, max-age=0")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        if method == "HEAD":
            return
        try:
            with zipfile.ZipFile(self.wfile, mode="w", compression=zipfile.ZIP_STORED, allowZip64=True) as archive:
                archive.write(media_path, arcname=safe_download_filename(media_path.name, "video"))
                for name, data in subtitle_download_entries(rating_key, media_path, subtitles):
                    info = zipfile.ZipInfo(name)
                    info.compress_type = zipfile.ZIP_DEFLATED
                    archive.writestr(info, data)
        except (BrokenPipeError, ConnectionResetError):
            return

    def handle_subtitle(self, method: str, query: Dict[str, List[str]]) -> None:
        if method not in {"GET", "HEAD"}:
            self.send_json({"error": "method_not_allowed"}, status=405)
            return
        self.require_auth()
        stream_key = one(query, "streamKey", "")
        codec = one(query, "codec", "srt").lower()
        plex_path = safe_plex_path(stream_key, prefix="/library/streams/")
        if not plex_path:
            self.send_json({"error": "bad_subtitle_key"}, status=400)
            return
        with PLEX.open(plex_path, timeout=Settings.request_timeout) as response:
            raw = b"" if method == "HEAD" else response.read(25 * 1024 * 1024)
        body = b"" if method == "HEAD" else subtitle_to_vtt(raw, codec)
        self.send_response(200)
        self.send_header("Content-Type", "text/vtt; charset=utf-8")
        self.send_header("Cache-Control", "private, max-age=3600")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if method != "HEAD":
            self.wfile.write(body)

    def handle_local_subtitle(self, method: str, query: Dict[str, List[str]]) -> None:
        if method not in {"GET", "HEAD"}:
            self.send_json({"error": "method_not_allowed"}, status=405)
            return
        self.require_auth()
        rating_key = one(query, "ratingKey", "")
        filename = one(query, "name", "")
        codec = one(query, "codec", Path(filename).suffix.lower().lstrip(".") or "srt").lower()
        _, subtitle_path = resolve_local_subtitle(rating_key, filename)
        if subtitle_path is None:
            self.send_json({"error": "bad_local_subtitle"}, status=400)
            return
        if subtitle_path.stat().st_size > 30 * 1024 * 1024:
            self.send_json({"error": "subtitle_too_large"}, status=413)
            return
        raw = b"" if method == "HEAD" else subtitle_path.read_bytes()
        body = b"" if method == "HEAD" else subtitle_to_vtt(raw, codec)
        self.send_response(200)
        self.send_header("Content-Type", "text/vtt; charset=utf-8")
        self.send_header("Cache-Control", "private, max-age=3600")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if method != "HEAD":
            self.wfile.write(body)

    def handle_embedded_subtitle(self, method: str, query: Dict[str, List[str]]) -> None:
        if method not in {"GET", "HEAD"}:
            self.send_json({"error": "method_not_allowed"}, status=405)
            return
        self.require_auth()
        rating_key = one(query, "ratingKey", "")
        part_id = one(query, "partId", "")
        stream_id = one(query, "streamId", "")
        stream_index = to_int(one(query, "streamIndex", ""))
        codec = one(query, "codec", "").lower()
        start_ms, window_ms = embedded_subtitle_window(
            to_int(one(query, "startMs", "")),
            to_int(one(query, "windowMs", "")),
        )
        resolved = resolve_embedded_subtitle(rating_key, part_id, stream_id, stream_index, codec)
        if resolved is None:
            self.send_json({"error": "bad_embedded_subtitle"}, status=400)
            return
        media_path, actual_index, _ = resolved
        try:
            body = b"" if method == "HEAD" else extract_embedded_subtitle(
                media_path,
                actual_index,
                start_ms,
                window_ms,
            )
        except FileNotFoundError:
            self.send_json({"error": "ffmpeg_unavailable"}, status=500)
            return
        except subprocess.TimeoutExpired:
            self.send_json({"error": "subtitle_extract_timeout"}, status=504)
            return
        except ValueError as exc:
            if str(exc) == "subtitle_too_large":
                self.send_json({"error": "subtitle_too_large"}, status=413)
                return
            raise
        except RuntimeError as exc:
            self.send_json({"error": "subtitle_extract_failed", "message": str(exc)[:500]}, status=502)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/vtt; charset=utf-8")
        self.send_header("Cache-Control", "private, max-age=3600")
        if start_ms is not None and window_ms is not None:
            self.send_header("X-Subtitle-Window-Start-Ms", str(start_ms))
            self.send_header("X-Subtitle-Window-Duration-Ms", str(window_ms))
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if method != "HEAD":
            self.wfile.write(body)

    def api_subtitle_search(self, method: str, query: Dict[str, List[str]]) -> None:
        if method not in {"GET", "HEAD"}:
            self.send_json({"error": "method_not_allowed"}, status=405)
            return
        configured, message = opensubtitles_configured(require_login=False)
        if not configured:
            self.send_json({"configured": False, "results": [], "message": message})
            return
        rating_key = one(query, "ratingKey", "").strip()
        if not rating_key:
            self.send_json({"error": "missing_rating_key"}, status=400)
            return
        elem = metadata_item_element(rating_key)
        if elem is None:
            self.send_json({"error": "metadata_not_found"}, status=404)
            return
        language = opensubtitles_language_code(one(query, "language", "el"), default="el")
        query_text = one(query, "query", "").strip()
        params = subtitle_search_params(elem, query_text, language)
        try:
            data = opensubtitles_json("GET", "/subtitles", params=params)
        except OpenSubtitlesError as exc:
            self.send_json(
                {
                    "configured": True,
                    "error": "opensubtitles_error",
                    "message": str(exc),
                    "upstreamStatus": exc.upstream_status,
                },
                status=exc.status,
            )
            return
        results = [
            result
            for result in (normalize_opensubtitles_result(entry) for entry in data.get("data", []))
            if result is not None
        ]
        self.send_json({"configured": True, "query": params, "results": results[:30]})

    def api_subtitle_download(self, method: str) -> None:
        if method != "POST":
            self.send_json({"error": "method_not_allowed"}, status=405)
            return
        configured, message = opensubtitles_configured(require_login=True)
        if not configured:
            self.send_json({"configured": False, "message": message}, status=400)
            return
        payload = self.read_json()
        rating_key = str(payload.get("ratingKey", "")).strip()
        file_id = payload.get("fileId")
        language = opensubtitles_language_code(str(payload.get("language") or "el"), default="el")
        if not rating_key or not file_id:
            self.send_json({"error": "missing_subtitle_download_fields"}, status=400)
            return
        elem = metadata_item_element(rating_key)
        if elem is None:
            self.send_json({"error": "metadata_not_found"}, status=404)
            return
        media_path = first_part_file(elem)
        if media_path is None or not media_path.is_absolute():
            self.send_json({"error": "media_path_unavailable"}, status=400)
            return
        try:
            subtitle_data, ext, source_name, download_meta = download_opensubtitles_file(file_id)
            target = subtitle_save_path(media_path, language, file_id, ext)
            target.write_bytes(subtitle_data)
        except OpenSubtitlesError as exc:
            self.send_json(
                {
                    "configured": True,
                    "error": "opensubtitles_error",
                    "message": str(exc),
                    "upstreamStatus": exc.upstream_status,
                },
                status=exc.status,
            )
            return
        except OSError as exc:
            self.send_json({"error": "subtitle_save_failed", "message": str(exc)}, status=500)
            return
        subtitle = local_subtitle_from_path(rating_key, media_path, target, selected=True)
        self.send_json(
            {
                "ok": True,
                "configured": True,
                "savedName": target.name,
                "sourceName": source_name,
                "remainingDownloads": download_meta.get("remaining"),
                "subtitle": subtitle,
            }
        )


class AuthError(Exception):
    pass


class ResponsiveThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False
    request_queue_size = 128
    allow_reuse_address = True

    def handle_error(self, request: Any, client_address: Any) -> None:
        if isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)):
            return
        super().handle_error(request, client_address)


def one(query: Dict[str, List[str]], key: str, default: str = "") -> str:
    values = query.get(key)
    if not values:
        return default
    return values[0]


def main() -> None:
    if not STATIC_DIR.exists():
        raise SystemExit(f"Missing static directory: {STATIC_DIR}")
    if not Settings.disable_auth and not Settings.app_password:
        print("Warning: APP_PASSWORD is not set. Login will fail until configured.", file=sys.stderr)
    if not Settings.plex_token:
        print("Warning: PLEX_TOKEN is not set and Preferences.xml was not readable.", file=sys.stderr)
    httpd = ResponsiveThreadingHTTPServer((Settings.host, Settings.port), AppHandler)
    print(f"Plex Open Web listening on http://{Settings.host}:{Settings.port}", flush=True)
    httpd.serve_forever()


if __name__ == "__main__":
    main()
