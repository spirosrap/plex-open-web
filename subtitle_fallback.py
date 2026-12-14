#!/usr/bin/env python3
"""Recover failed Apple TV OpenSubtitles requests on a local Plex host."""

from __future__ import annotations

import collections
import errno
import ipaddress
import os
import re
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import server


# Plex accepts the PUT before its background download finishes. The PUT's
# local stream key is NOT the OpenSubtitles file ID; only the provider URL is.
REQUEST = re.compile(
    r"DEBUG - Request: \[(\S+):\d+(?: \([^\]]*\))?\] PUT /library/metadata/(\d+)/subtitles\?(\S+) "
    r"[^#]*#([0-9a-f]+)\b.* Signed-in Token\b"
)
FAILED = re.compile(
    r"\[Req#([0-9a-f]+)/RemoteAssetFetcher\] Fetch of "
    r"https://metadata\.provider\.plex\.tv/library/streams/([1-9]\d{0,11})(?:\?\S*)?"
    r" failed with code (?:5\d\d|0)\b"
)
FINISHED = re.compile(r"\[Req#([0-9a-f]+)\] Got a subtitle of (\d+) bytes\b")


@dataclass(frozen=True)
class Request:
    address: str
    rating_key: str
    language: str
    flags: str


@dataclass(frozen=True)
class Failure:
    request: Request
    file_id: str


class Parser:
    def __init__(self):
        self.pending = collections.OrderedDict()

    def feed(self, line: str) -> Optional[Failure]:
        if "subtitle" not in line and "RemoteAssetFetcher" not in line:
            return None
        now = time.monotonic()
        while self.pending and next(iter(self.pending.values()))[0] < now - 120:
            self.pending.popitem(last=False)
        match = REQUEST.search(line)
        if match:
            addr, key, query, req = match.groups()
            self.pending.pop(req, None)
            fields = urllib.parse.parse_qs(query)
            if fields.get("providerTitle") != ["OpenSubtitles"]:
                return None
            language = server.language_code(fields.get("language", [""])[0])
            if not re.fullmatch(r"[a-z]{2,3}", language) or language == "und":
                return None
            flags = ".forced" if fields.get("forced") == ["1"] else ""
            if fields.get("hearingImpaired") == ["1"]:
                flags += ".sdh"
            if len(self.pending) >= 128:
                self.pending.popitem(last=False)
            self.pending[req] = (now, Request(addr.strip("[]"), key, language, flags), None)
            return None
        match = FAILED.search(line)
        if match and match[1] in self.pending:
            start, request, _ = self.pending[match[1]]
            self.pending[match[1]] = (start, request, match[2])
        match = FINISHED.search(line)
        if match:
            pending = self.pending.pop(match[1], None)
            if pending and match[2] == "0" and pending[2]:
                return Failure(pending[1], pending[2])
        return None


def apple_tv_part(request: Request) -> Optional[str]:
    parts = []
    for video in server.PLEX.xml("/status/sessions").findall("Video"):
        player = video.find("Player")
        if video.get("ratingKey") != request.rating_key or player is None:
            continue
        if player.get("platform") != "tvOS" or player.get("product") != "Plex for Apple TV":
            continue
        if player.get("userID") != "1" or player.get("local") != "1" or player.get("relayed") == "1":
            continue
        if ipaddress.ip_address(player.get("address", "")) != ipaddress.ip_address(request.address):
            continue
        parts.extend(p.get("id") for p in video.findall("Media/Part") if p.get("selected") == "1")
    return parts[0] if len(parts) == 1 else None


@dataclass(frozen=True)
class Source:
    section: str
    part_id: str
    path: Path
    identity: tuple


def source_for(key: str, part_id: str) -> Optional[Source]:
    video = server.metadata_item_element(key)
    if video is None or video.get("ratingKey") != key or video.get("type") not in {"movie", "episode"}:
        return None
    section = video.get("librarySectionID", "")
    if not section.isdigit():
        return None
    part = next((p for _, p in server.available_parts(video) if p.get("id") == part_id), None)
    if part is None:
        return None
    path = Path(part.get("file", ""))
    if not path.is_absolute() or not path.is_file() or path.resolve() != path:
        return None
    roots = [
        Path(location.get("path")).resolve()
        for library in server.PLEX.xml("/library/sections").findall("Directory")
        if library.get("key") == section
        for location in library.findall("Location")
        if location.get("path", "").startswith("/") and location.get("path") != "/"
    ]
    info = path.stat()
    if not server.approved_media_root(path, roots) or info.st_size != server.to_int(part.get("size")):
        return None
    return Source(section, part_id, path, (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns))


def valid_srt(data: bytes, language: str) -> bool:
    if not data or len(data) > 8 * 1024 * 1024 or b"\0" in data:
        return False
    text = data.decode("utf-8-sig").replace("\r", "").strip()
    if not re.match(r"(?:\d+\s+)?\d{1,2}:\d\d:\d\d[,.]\d{3}\s+-->\s+\d{1,2}:\d\d:\d\d[,.]\d{3}\s*\n\S", text):
        return False
    return language != "el" or bool(re.search(r"[\u0370-\u03ff]", text))


def indexed(source: Source, key: str, data: bytes) -> bool:
    video = server.metadata_item_element(key)
    if video is None:
        return False
    for _, part in server.available_parts(video):
        if part.get("id") != source.part_id:
            continue
        for stream in part.findall("Stream"):
            path = stream.get("key", "")
            if stream.get("streamType") != "3" or not re.fullmatch(r"/library/streams/\d+", path):
                continue
            try:
                with server.PLEX.open(path, timeout=5) as response:
                    if response.read(len(data) + 1) == data:
                        return True
            except urllib.error.HTTPError as error:
                if error.code not in (404, 410):
                    raise
    return False


def publish(target: Path, data: bytes) -> bool:
    # Stage beside the movie so Plex never scans an incomplete SRT. GNU mv -n
    # also works on exFAT where publishing via a hard link is not possible.
    with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".subtitle-", delete=False) as tmp:
        staging = Path(tmp.name)
        try:
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
            if not os.fstat(tmp.fileno()).st_mode & 0o004:
                os.fchmod(tmp.fileno(), 0o644)
            try:
                os.link(staging, target)
                return True
            except FileExistsError:
                return False
            except OSError as exc:
                if exc.errno not in (errno.EPERM, errno.EOPNOTSUPP, errno.ENOSYS):
                    raise
                subprocess.run(["mv", "-nT", "--", str(staging), str(target)], check=True)
                return not staging.exists()
        finally:
            staging.unlink(missing_ok=True)


def ensure_indexed(source: Source, key: str, data: bytes) -> str:
    # Let the normal filesystem watcher work first. Rescan just this directory
    # once if needed, never the whole library or a destructive trash operation.
    for attempt in range(7):
        if indexed(source, key, data):
            return "indexed"
        if attempt == 2:
            server.PLEX.open(
                f"/library/sections/{source.section}/refresh",
                params={"path": str(source.path.parent)},
            ).close()
        time.sleep(2)
    return "index pending"


class Fallback:
    def __init__(self):
        self.attempts = collections.deque()

    def recover(self, failure: Failure) -> str:
        request, file_id = failure.request, failure.file_id
        part_id = apple_tv_part(request)
        if not part_id:
            return "skipped: no matching local Apple TV playback"
        source = source_for(request.rating_key, part_id)
        if not source:
            return "skipped: missing or unverified video"
        target = server.subtitle_save_path(source.path, request.language, file_id, "srt")
        if request.flags:
            target = target.with_suffix(request.flags + ".srt")
        if os.path.lexists(target):
            return "already saved"
        if not os.access(target.parent, os.W_OK):
            return "skipped: read-only library"

        now = time.monotonic()
        while self.attempts and self.attempts[0][0] <= now - 3600:
            self.attempts.popleft()
        if len(self.attempts) >= 10 or any(t > now - 90 and path == target for t, path in self.attempts):
            return "skipped: rate limit"
        self.attempts.append((now, target))
        data, ext, _, _ = server.download_opensubtitles_file(file_id)
        if ext != "srt" or not valid_srt(data, request.language):
            return "skipped: invalid subtitle"
        if source_for(request.rating_key, part_id) != source:
            return "skipped: video changed"
        if not publish(target, data):
            return "already saved"
        print(f"Saved item={request.rating_key} part={part_id} language={request.language}", flush=True)
        return ensure_indexed(source, request.rating_key, data)


def watch(log: Path) -> None:
    if not server.opensubtitles_configured(require_login=True)[0] or not server.PLEX.token:
        raise SystemExit("Missing Plex or OpenSubtitles configuration")
    if not os.access(log, os.R_OK):
        raise SystemExit("Plex log is not readable")
    server.Settings.stream_timeout = 30
    parser = Parser()
    fallback = Fallback()
    # GNU tail follows rotation. Never replay prior requests on startup.
    with subprocess.Popen(
        ["tail", "-n", "0", "-F", "-s", "0.5", "--", str(log)],
        stdout=subprocess.PIPE, text=True, errors="replace",
    ) as tail:
        print("Watching new Apple TV subtitle failures", flush=True)
        try:
            for line in tail.stdout:
                try:
                    failure = parser.feed(line)
                    if failure:
                        status = fallback.recover(failure)
                        print(f"Item={failure.request.rating_key} {status}", flush=True)
                except Exception as exc:
                    # Upstream exceptions and raw Plex log lines may contain tokens.
                    print(f"Fallback error: {type(exc).__name__}", flush=True)
        finally:
            tail.terminate()
    raise SystemExit("Plex log follower stopped")


if __name__ == "__main__":
    watch(Path(server.Settings.plex_preferences_path).parent / "Logs" / "Plex Media Server.log")
