"""slskd webhook, settle check, and sweep.

A DownloadDirectoryComplete POST is queued. The folder is sorted only once its files have
stopped changing. An album that is missing tracks inside a disc it does have waits, and
retries, before it is sent to review.
"""

from __future__ import annotations

import hmac
import json
import os
import signal
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .apply import Result
from .cli import _commit, _match_list, _scan_group
from .config import AUDIO_EXTS
from .group import disc_folder_number
from .identify import API_ERROR, missing_within_disc
from .plan import HELD, REVIEW

TOKEN_HEADER = "X-Seeksorter-Token"
EVENT = "DownloadDirectoryComplete"


def _log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


@dataclass
class Settings:
    downloads: Path
    downloads_prefix: str
    library: Path
    review: Path
    db: Path
    mb_cache: Path
    user_agent: str
    token: str
    settle_minutes: float = 2
    retry_minutes: float = 30
    give_up_hours: float = 24
    sweep_minutes: float = 30
    cover_cache: Path | None = None
    host: str = "0.0.0.0"
    port: int = 8123

    @property
    def settle(self) -> timedelta:
        return timedelta(minutes=self.settle_minutes)

    @property
    def retry(self) -> timedelta:
        return timedelta(minutes=self.retry_minutes)

    @property
    def give_up(self) -> timedelta:
        return timedelta(hours=self.give_up_hours)

    @property
    def sweep_every(self) -> timedelta:
        return timedelta(minutes=self.sweep_minutes)


def map_download(local_name: str, prefix: str, root: Path) -> Path | None:
    # Map a slskd download path to a local path.
    name = local_name.replace("\\", "/").rstrip("/")
    prefix = prefix.replace("\\", "/").rstrip("/") or "/"
    if name != prefix and not name.startswith(prefix + "/"):
        return None
    rel = name[len(prefix):].lstrip("/")
    if not rel or ".." in Path(rel).parts:
        return None
    dest = (root / rel).resolve()
    if not dest.is_relative_to(root.resolve()):
        return None
    return dest


def _latest_mtime(folder: Path) -> float:
    latest = folder.stat().st_mtime
    for dirpath, _, names in os.walk(folder):
        for name in names:
            try:
                latest = max(latest, (Path(dirpath) / name).stat().st_mtime)
            except OSError:
                continue
    return latest


def album_folders(root: Path) -> list[Path]:
    # Folders under root that hold audio. A disc subfolder counts as its parent album.
    found: set[Path] = set()
    root = root.resolve()
    for dirpath, _, names in os.walk(root):
        if not any(Path(name).suffix.lower().lstrip(".") in AUDIO_EXTS for name in names):
            continue
        folder = Path(dirpath)
        if folder != root and disc_folder_number(folder.name) is not None:
            folder = folder.parent
        if folder != root:
            found.add(folder)
    return sorted(found)


class Jobs:
    # Folders waiting to be sorted
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.rows: list[dict] = []
        self._next = 1

    def enqueue(self, path: Path, event_id: str | None, now: datetime) -> tuple[dict, bool]:
        # Queue a folder
        with self._lock:
            if event_id:
                for row in self.rows:
                    if row["event_id"] == event_id:
                        return row, False
            for row in self.rows:
                if row["path"] == str(path) and row["status"] in ("queued", "waiting"):
                    return row, False
            row = {
                "id": self._next,
                "path": str(path),
                "event_id": event_id,
                "status": "queued",
                "reason": "",
                "created_at": now,
                "updated_at": now,
                "next_attempt_at": None,
                "attempts": 0,
            }
            self._next += 1
            self.rows.append(row)
            return row, True

    def due(self, now: datetime) -> list[dict]:
        with self._lock:
            return [
                row for row in self.rows
                if row["status"] in ("queued", "waiting")
                and (row["next_attempt_at"] is None or row["next_attempt_at"] <= now)
            ]

    def update(
        self,
        job_id: int,
        *,
        status: str,
        reason: str = "",
        now: datetime,
        next_attempt: datetime | None = None,
        attempts: int | None = None,
    ) -> None:
        with self._lock:
            for row in self.rows:
                if row["id"] != job_id:
                    continue
                row["status"] = status
                row["reason"] = reason
                row["updated_at"] = now
                row["next_attempt_at"] = next_attempt
                if attempts is not None:
                    row["attempts"] = attempts
                return


class Service:
    def __init__(self, settings: Settings, jobs: Jobs | None = None):
        self.settings = settings
        self.jobs = jobs or Jobs()
        self._last_sweep: datetime | None = None
        self.stopping = threading.Event()  # set on SIGTERM/SIGINT: finish the current job, then stop

    def handle(self, body: bytes, headers, now: datetime | None = None) -> tuple[int, dict]:
        # Parse the incoming webhook request
        now = now or datetime.now(timezone.utc).astimezone()
        token = headers.get(TOKEN_HEADER) if headers else None
        if not token or not hmac.compare_digest(token, self.settings.token):
            _log("webhook rejected: bad token")
            return 401, {"error": "bad token"}
        try:
            payload = json.loads(body)
        except (json.JSONDecodeError, UnicodeError):
            _log("webhook rejected: body is not JSON")
            return 400, {"error": "body is not JSON"}
        if not isinstance(payload, dict):
            _log("webhook rejected: body is not JSON")
            return 400, {"error": "body is not JSON"}
        if payload.get("type") != EVENT:
            _log(f"webhook ignored: {payload.get('type')}")
            return 204, {}
        local = payload.get("localDirectoryName") or payload.get("LocalDirectoryName")
        if not isinstance(local, str) or not local:
            _log("webhook rejected: missing localDirectoryName")
            return 400, {"error": "missing localDirectoryName"}
        folder = map_download(local, self.settings.downloads_prefix, self.settings.downloads)
        if folder is None:
            _log(f"webhook rejected: {local} is outside the downloads folder")
            return 400, {"error": "path is outside the downloads folder"}
        event_id = payload.get("id") or payload.get("Id")
        row, created = self.jobs.enqueue(folder, str(event_id) if event_id else None, now)
        state = "" if created else " (already queued)"
        _log(f"received job {row['id']}: {row['path']}{state}")
        return 202, {"id": row["id"], "path": row["path"], "created": created}

    def settled(self, folder: Path, now: datetime) -> tuple[bool, datetime]:
        # A missing folder is not ready yet
        later = now + self.settings.retry
        if not folder.is_dir():
            return False, later
        quiet_at = datetime.fromtimestamp(_latest_mtime(folder), now.tzinfo) + self.settings.settle
        if now < quiet_at:
            return False, quiet_at
        return True, now

    def sweep(self, now: datetime) -> int:
        # Queues download folders that never get a webhook.
        root = self.settings.downloads
        if not root.is_dir():
            _log(f"sweep: {root} is not a directory")
            return 0
        added = 0
        folders = album_folders(root)
        for folder in folders:
            _, created = self.jobs.enqueue(folder, None, now)
            added += created
            state = "" if created else " (already queued)"
            _log(f"sweep: {folder}{state}")
        if not folders:
            _log(f"sweep: no album folders in {root}")
        self._last_sweep = now
        return added

    def tick(self, now: datetime | None = None) -> None:
        now = now or datetime.now(timezone.utc).astimezone()
        if self._last_sweep is None or now - self._last_sweep >= self.settings.sweep_every:
            self.sweep(now)
        for job in self.jobs.due(now):
            if self.stopping.is_set():
                return
            self._process(job, now)

    def _process(self, job, now: datetime) -> None:
        folder = Path(job["path"])
        ready, again = self.settled(folder, now)
        if not ready:
            self.jobs.update(job["id"], status="waiting", reason="settling", now=now, next_attempt=again,
                             attempts=job["attempts"])
            if not folder.is_dir():
                _log(f"job {job['id']}: {folder} is missing, retrying at {_when(again)}")
            else:
                _log(f"job {job['id']}: {folder} settling until {_when(again)}")
            return
        _log(f"job {job['id']}: sorting {folder}")
        try:
            outcome, reason = self._sort(folder, job["created_at"], now)
        except Exception as exc:  # one bad folder must not stop the service
            _log(f"error: {folder}: {exc!r}")
            self.jobs.update(job["id"], status="waiting", reason=str(exc), now=now,
                             next_attempt=now + self.settings.retry, attempts=job["attempts"] + 1)
            return
        status = {"waiting": "waiting", "held": "waiting", "review": "review"}.get(outcome, "done")
        nxt = now + self.settings.retry if status == "waiting" else None
        self.jobs.update(job["id"], status=status, reason=reason, now=now, next_attempt=nxt,
                         attempts=job["attempts"] + 1)
        detail = f" ({reason})" if reason else ""
        _log(f"job {job['id']}: {status}{detail}")

    def _sort(self, folder: Path, created: datetime, now: datetime) -> tuple[str, str]:
        # done, review, waiting, or held.
        _result, grouping, _config = _scan_group(folder)
        if not grouping.albums and not grouping.unassigned:
            return "done", "empty"
        matches = _match_albums(grouping.albums, self.settings)
        short = {id(album) for album in grouping.albums
                 if (match := matches.get(id(album))) and missing_within_disc(match)}
        if short and now < created + self.settings.give_up:
            return "waiting", "incomplete"
        applied, plan, _tagged, _failed, _roots = _commit(
            folder, self.settings.library, self.settings.review, self.settings.db,
            self.settings.mb_cache, self.settings.user_agent, grouping, matches, skip=short,
            cover_cache=self.settings.cover_cache,
        )
        _remove_if_empty(folder, self.settings.downloads)
        # Same text stored on the journal note, so the log says why it went to review.
        reason = _review_reason(plan)
        if reason or applied.moved["review"]:
            return "review", reason
        if _held(plan) and not _moved(applied):
            return "held", "api_error" if any(
                a.match and a.match.status == API_ERROR for a in plan.albums
            ) else "held"
        return "done", ""

    def server(self) -> ThreadingHTTPServer:
        service = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                if self.path.split("?", 1)[0] != "/hook":
                    self.send_error(404)
                    return
                length = int(self.headers.get("Content-Length") or 0)
                if length > 1_000_000:
                    self.send_error(400, "body too large")
                    return
                body = self.rfile.read(length) if length else b""
                status, payload = service.handle(body, self.headers)
                data = b"" if status == 204 else json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                if data:
                    self.wfile.write(data)

            def log_message(self, fmt, *args):
                return

        httpd = ThreadingHTTPServer((self.settings.host, self.settings.port), Handler)
        return httpd

    def serve(self) -> None:
        httpd = self.server()
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        for sig in (signal.SIGTERM, signal.SIGINT):  # `docker stop` sends SIGTERM
            signal.signal(sig, lambda *_: self.stopping.set())
        try:
            while not self.stopping.is_set():
                self.tick()
                self.stopping.wait(min(15.0, self.settings.settle.total_seconds() or 15.0))
        finally:
            httpd.shutdown()


def _when(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%d %H:%M")


def _match_albums(albums, settings: Settings) -> dict:
    return _match_list(albums, settings.mb_cache, settings.user_agent)


def _remove_if_empty(folder: Path, stop: Path) -> None:
    while folder != stop and folder.is_relative_to(stop):
        try:
            folder.rmdir()
        except OSError:
            break
        folder = folder.parent


def _review_reason(plan) -> str:
    notes: list[str] = []
    for album in plan.albums:
        if album.status != REVIEW:
            continue
        note = "; ".join(album.issues)
        if note and note not in notes:
            notes.append(note)
    for move in plan.unassigned:
        if move.note and move.note not in notes:
            notes.append(move.note)
    return "; ".join(notes)


def _held(plan) -> bool:
    return any(album.status == HELD for album in plan.albums)


def _moved(applied: Result) -> bool:
    return bool(applied.moved["library"] or applied.moved["review"])
