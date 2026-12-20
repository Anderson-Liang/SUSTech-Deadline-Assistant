"""Edge Native Messaging entry point for Blackboard course capture."""
import json
import os
import struct
import subprocess
import sys
from contextlib import contextmanager
from http.client import HTTPException
from pathlib import Path
from tempfile import mkstemp
from urllib.parse import urlsplit

from .blackboard_course_map import (
    LOCAL_MAP, capture_courses, decode_message, encode_course_map, load_course_map, unique_course_names,
)
from .blackboard_publish import PUBLISH_MARKER, publish_course_map
from .config import load_semester
from .sources.blackboard import fetch_feed

ROOT = Path(__file__).resolve().parents[1]
MAX_MESSAGE_BYTES = 512_000


@contextmanager
def _lock(path):
    with path.with_suffix(".lock").open("a+b") as lock:
        lock.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        # Closing the underlying descriptor releases the lock on either platform.
        yield


def _replace_map(path, data):
    descriptor, name = mkstemp(prefix=".blackboard-map-", dir=path.parent)
    staging = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as pending:
            pending.write(data)
        staging.replace(path)
    finally:
        staging.unlink(missing_ok=True)


def save_capture(payload, raw, semester, path, publisher=None, *, now=None):
    result = capture_courses(payload, raw, semester, now=now)
    status = "disabled"
    additions, clashes = {}, set()
    if result.courses:
        with _lock(path):
            previous = load_course_map(path, semester)
            clashes = {key for key, label in result.courses.items()
                       if key in previous and previous[key] != label}
            additions = {key: label for key, label in result.courses.items() if key not in previous}
            if additions:
                _replace_map(path, encode_course_map(semester, previous | additions))
    else:
        previous = load_course_map(path, semester)
    saved = previous | additions
    conflicts = result.conflicting | clashes
    names = unique_course_names(semester)
    verified = {key: label for key, label in saved.items() if key not in conflicts and label in names}
    matches = len(result.courses) - len(clashes)
    if publisher is not None:
        status = "unchanged"
        if matches:
            try:
                status = publisher(verified)
            except (OSError, ValueError, subprocess.SubprocessError, HTTPException):
                status = "failed"
    return {
        "ok": True, "matched": matches, "unmatched": result.unmatched,
        "conflicts": len(conflicts), "saved": len(additions), "publish": status,
        "upcoming": len(result.upcoming), "covered": len(result.upcoming & verified.keys()),
    }


def _subscription(root):
    url = os.getenv("BLACKBOARD_ICS_URL", "")
    if not url:
        with (root / ".env.blackboard").open("rb") as source:
            url = source.read(8_193).decode("utf-8-sig").strip()
    if len(url) > 8_192 or any(char.isspace() for char in url):
        raise ValueError("Invalid Blackboard subscription")
    if url.startswith("webcal://"):
        url = "https://" + url[9:]
    parts = urlsplit(url)
    if parts.hostname != "bb.sustech.edu.cn" or parts.port not in (None, 443):
        raise ValueError("Unexpected Blackboard subscription host")
    return url


def _publishing_enabled(root):
    try:
        with (root / PUBLISH_MARKER).open("rb") as marker:
            return marker.read(32).strip() == b"enabled"
    except FileNotFoundError:
        return False


def handle_capture(payload):
    semester = load_semester(ROOT / "config/semester.local.toml")
    raw = fetch_feed(_subscription(ROOT))
    publisher = None
    if _publishing_enabled(ROOT):
        publisher = lambda courses: publish_course_map(ROOT, semester, courses)
    return save_capture(payload, raw, semester, ROOT / LOCAL_MAP, publisher)


def receive(source, output, handler=None):
    header = source.read(4)
    if not header:
        return
    try:
        size, = struct.unpack("<I", header)
        if not 0 < size <= MAX_MESSAGE_BYTES:
            raise ValueError("Invalid Native Messaging size")
        data = source.read(size)
        if len(data) != size:
            raise ValueError("Truncated Native Messaging frame")
        payload = decode_message(data)
    except (ValueError, RecursionError, struct.error):
        response = {"ok": False, "error": "invalid_request"}
    else:
        try:
            response = (handler or handle_capture)(payload)
        except Exception:
            # Error details can contain the private feed URL and must not go to Edge or stderr.
            response = {"ok": False, "error": "capture_failed"}
    message = json.dumps(response, separators=(",", ":")).encode("utf-8")
    output.write(struct.pack("<I", len(message)) + message)
    output.flush()


if __name__ == "__main__":
    receive(sys.stdin.buffer, sys.stdout.buffer)
