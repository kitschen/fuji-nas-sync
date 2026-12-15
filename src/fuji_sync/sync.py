"""Transfer service: listens for cameras starting PC AutoSave and copies their new files to the NAS.

The camera starts every transfer, so there is no "sync now": the service keeps the PC AutoSave listener
running and turns each camera connection into a job that the web UI can follow and stop.
"""

from __future__ import annotations

import asyncio
import errno
import logging
import os
import re
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path

from fujiautosave import AutoSaveServer, AutoSaveSession, CameraInfo, ObjectInfo, Ports, SessionEnded
from fujiautosave.server import default_guid

from fuji_sync.config import ConfigStore
from fuji_sync.db import Camera, Database, FileKey
from fuji_sync.nas import NasError, NasManager

logger = logging.getLogger(__name__)

QUICK_SCAN_LIMIT = 400  # newest files a quick scan reads looking for a copied one (about 100 s) before it gives up
KEEPALIVE_EVERY = 20  # PC AutoSave polls the events list now and then while reading object infos
SKIP_AFTER = 3  # sessions in a row the camera stopped answering on the same file before it is skipped


class Busy(RuntimeError):
    pass


@dataclass
class FileProgress:
    filename: str
    nas_path: str
    bytes_done: int = 0
    bytes_total: int | None = None
    started_at: float = field(default_factory=time.time)
    resumed_from: int = 0

    @property
    def speed(self) -> float:
        elapsed = time.time() - self.started_at
        return (self.bytes_done - self.resumed_from) / elapsed if elapsed > 0 else 0.0


STEP_LABELS = {
    "nas": "Check NAS",
    "list": "Read file list",
    "mark": "Mark files as copied",
    "transfer": "Transfer files",
    "skip": "Camera disabled",
    "finish": "End session on the camera",
}


@dataclass
class Step:
    key: str
    label: str
    detail: str = ""
    state: str = "running"  # running | done | failed | stopped
    error: str | None = None
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None


@dataclass
class Job:
    id: str
    camera_id: str
    camera_name: str
    address: str
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    phase: str = "starting"
    message: str = ""
    list_done: int = 0
    list_total: int = 0
    scan: str = ""  # quick | full
    scan_note: str = ""  # why the whole card was read
    files_found: int = 0
    files_new: int = 0
    files_done: int = 0
    bytes_done: int = 0
    queue_index: int = 0
    current: FileProgress | None = None
    current_key: str = ""  # the file being copied, to notice a file the camera cannot send
    skipped: list[str] = field(default_factory=list)  # files skipped in this session
    steps: list[Step] = field(default_factory=list)
    error: str | None = None

    def step(self, key: str, detail: str = "") -> None:
        """Enter step `key` (finishing the running one), or update the running step's detail."""
        running = self._running()
        if running is None or running.key != key:
            if running is not None:
                running.state, running.finished_at = "done", time.time()
            self.steps.append(Step(key=key, label=STEP_LABELS.get(key, key)))
            running = self.steps[-1]
        if detail:
            running.detail = self.message = detail

    def end_step(self, error: BaseException | None = None) -> None:
        if (running := self._running()) is None:
            return
        running.finished_at = time.time()
        if error is None:
            running.state = "done"
        elif isinstance(error, asyncio.CancelledError):
            running.state = "stopped"
        else:
            running.state, running.error = "failed", str(error) or repr(error)

    def _running(self) -> Step | None:
        return self.steps[-1] if self.steps and self.steps[-1].state == "running" else None

    def snapshot(self) -> dict:
        data = asdict(self)
        if self.current:
            data["current"]["speed"] = self.current.speed
            remaining = (self.current.bytes_total or 0) - self.current.bytes_done
            data["current"]["eta"] = remaining / self.current.speed if self.current.speed and remaining > 0 else None
        now = time.time()
        for step in data["steps"]:
            step["elapsed"] = (step["finished_at"] or now) - step["started_at"]
        return data


_SAFE = re.compile(r"[^A-Za-z0-9._ ()\-]+")


def safe_name(value: str) -> str:
    return _SAFE.sub("_", value).strip(" .") or "camera"


def file_key(obj: ObjectInfo) -> FileKey:
    return obj.filename, obj.captured.isoformat() if obj.captured else "", obj.size


def cursor_key(obj: ObjectInfo) -> str:
    return "|".join(map(str, file_key(obj)))


def destination(target_dir: Path, layout: str, camera: Camera, obj: ObjectInfo) -> Path:
    captured = obj.captured
    rel = layout.format(
        camera=safe_name(camera.name),
        date=captured.strftime("%Y-%m-%d") if captured else "unknown-date",
        year=captured.strftime("%Y") if captured else "unknown-year",
        month=captured.strftime("%m") if captured else "unknown-month",
    )
    parts = [safe_name(p) for p in Path(rel).parts if p not in ("", ".", "..", "/", "\\")]
    return target_dir.joinpath(*parts, safe_name(obj.filename))


def same_content(a: Path, b: Path, chunk: int = 1024 * 1024) -> bool:
    if a.stat().st_size != b.stat().st_size:
        return False
    with a.open("rb") as fa, b.open("rb") as fb:
        while True:
            block = fa.read(chunk)
            if block != fb.read(chunk):
                return False
            if not block:
                return True


def place(part: Path, dest: Path) -> Path:
    """Move a finished download to `dest`, never over a different file: file numbers repeat (FRAME NO. RENEW, after
    DSCF9999, a new card), so two photos can share a name and folder. Then the new one becomes DSCF0001_2.JPG etc.
    If the same photo is there already (copied before, then "Copy again"), it is kept and the download dropped."""
    candidate, n = dest, 1
    while candidate.exists():
        if same_content(part, candidate):
            part.unlink()
            return candidate
        n += 1
        candidate = dest.with_name(f"{dest.stem}_{n}{dest.suffix}")
    os.replace(part, candidate)
    return candidate


class SyncService:
    def __init__(self, config: ConfigStore, db: Database, nas: NasManager, *, host: str = "0.0.0.0",
                 ports: Ports = Ports()) -> None:
        self.config = config
        self.db = db
        self.nas = nas
        self._host = host
        self._ports = ports
        self._server: AutoSaveServer | None = None
        self.listen_error: str | None = None
        self._task: asyncio.Task | None = None
        self.job: Job | None = None
        self.last_job: Job | None = None
        self.registration_until: float | None = None
        self._registration_mark_existing = False
        self._registration_timer: asyncio.TimerHandle | None = None
        self.registered: list[dict] = []  # cameras registered during the current / last window

    # Listener

    async def start(self) -> None:
        importer = self.config.config.camera.importer
        server = AutoSaveServer(importer, self._on_session, self._on_register, guid=default_guid(importer),
                                host=self._host, ports=self._ports)
        try:
            await server.start()
        except OSError as e:
            busy = getattr(e, "winerror", None) == 10048 or e.errno in (errno.EADDRINUSE, errno.EACCES)
            self.listen_error = (
                f"Cannot listen on the PC AutoSave ports {self._ports.connect}/{self._ports.register}: {e}."
                + (" Is another PC AutoSave receiver running on this machine?" if busy else "")
            )
            logger.error(self.listen_error)
            return
        self.listen_error = None
        self._server = server

    async def stop(self) -> None:
        self.close_registration()
        if self._server:
            await self._server.stop()
            self._server = None

    async def restart(self) -> None:
        """Apply a changed destination name. Refused while a transfer is running."""
        if self.busy:
            raise Busy("A transfer is running")
        await self.stop()
        await self.start()

    @property
    def listening(self) -> bool:
        return self._server is not None

    @property
    def busy(self) -> bool:
        return self.job is not None

    def status(self) -> dict:
        now = time.time()
        return {
            "busy": self.busy,
            "listening": self.listening,
            "listen_error": self.listen_error,
            "importer": self.config.config.camera.importer,
            "registration": {
                "open": self.registration_until is not None,
                "seconds_left": max(0.0, self.registration_until - now) if self.registration_until else 0,
                "mark_existing": self._registration_mark_existing,
                "registered": self.registered,
            },
            "job": self.job.snapshot() if self.job else None,
            "last_job": self.last_job.snapshot() if self.last_job else None,
        }

    # Registration

    def open_registration(self, mark_existing: bool = False, minutes: float | None = None) -> float:
        if not self._server:
            raise RuntimeError(self.listen_error or "The PC AutoSave listener is not running")
        minutes = minutes or self.config.config.camera.registration_minutes
        self.close_registration()
        self._server.registration_open = True
        self._registration_mark_existing = mark_existing
        self.registration_until = time.time() + minutes * 60
        self.registered = []
        self._registration_timer = asyncio.get_running_loop().call_later(minutes * 60, self.close_registration)
        logger.info("registration open for %.0f minute(s)", minutes)
        return self.registration_until

    def close_registration(self) -> None:
        if self._registration_timer:
            self._registration_timer.cancel()
            self._registration_timer = None
        if self._server:
            self._server.registration_open = False
        self.registration_until = None

    def _on_register(self, info: CameraInfo) -> None:
        camera = self.db.register_camera(info.name, info.model, self._registration_mark_existing)
        self.registered.append({"camera_id": camera.camera_id, "name": camera.name, "model": camera.model})

    # Transfers

    def stop_transfer(self) -> bool:
        """Cancel the running transfer. Copied files stay recorded; the partial file is resumed next time."""
        if self.job is None or self._task is None or self._task.done():
            return False
        self.job.message = "Stopping..."
        self._task.cancel()
        return True

    async def _on_session(self, session: AutoSaveSession) -> None:
        if self.job is not None:  # the library already allows only one session; be defensive
            raise Busy("A transfer is already running")
        camera = self.db.register_camera(session.camera.name, session.model)
        self.db.record_camera_seen(camera.camera_id)
        job = self.job = Job(id=uuid.uuid4().hex[:12], camera_id=camera.camera_id, camera_name=camera.name,
                             address=session.camera.address)
        self._task = asyncio.current_task()
        logger.info("transfer from %s (%s) at %s", camera.name, camera.camera_id, session.camera.address)
        try:
            await self._run(job, session, camera)
            job.end_step()
            job.phase = "done"
        except asyncio.CancelledError as e:
            job.end_step(e)
            job.phase = "stopped"
            job.message = f"Stopped by user after {job.files_done} file(s). The next transfer continues."
            self.db.record_camera_sync(camera.camera_id, "Stopped by user")
            await asyncio.shield(self._end_with_error(session))
            raise
        except SessionEnded as e:
            job.end_step(e)
            job.phase = "ended"
            job.error = (f"The camera ended the transfer after {job.files_done} file(s) "
                         "(cancelled on the camera, or the connection was lost). The next transfer continues.")
        except (TimeoutError, ConnectionError) as e:
            minutes = (time.time() - job.started_at) / 60
            logger.warning("camera %s stopped answering %.1f minutes into the session: %r", camera.name, minutes, e)
            job.end_step(e)
            job.phase = "ended"
            job.error = (f"The camera stopped answering after {job.files_done} file(s), {minutes:.0f} minutes into "
                         "the session. The next transfer continues where this one stopped.")
            if job.current_key:
                filename = job.current_key.split("|")[0]
                times = self.db.record_stuck(camera.camera_id, job.current_key)
                logger.warning("camera %s stopped answering while sending %s (%d time(s) in a row)",
                               camera.name, filename, times)
                if times >= SKIP_AFTER:
                    job.error += f" It failed on {filename} {times} times in a row, so the next transfer skips it."
                else:
                    job.error += f" The next transfer copies {filename} again from the start."
        except Exception as e:
            logger.exception("transfer from %s failed", camera.name)
            job.end_step(e)
            job.phase = "failed"
            job.error = str(e) or repr(e)
            await self._end_with_error(session)
        finally:
            job.current = None
            job.finished_at = time.time()
            if job.phase != "stopped":
                self.db.record_camera_sync(camera.camera_id, job.error)
            self.last_job, self.job, self._task = job, None, None

    @staticmethod
    async def _end_with_error(session: AutoSaveSession) -> None:
        """Show the error on the camera and end the session, as PC AutoSave does."""
        if session.ended:
            return
        try:
            await asyncio.wait_for(session.set_progress(0, 0, error=True), 10)
            await asyncio.wait_for(session.finish(), 10)
        except Exception as e:
            logger.warning("could not end the session cleanly: %r", e)

    async def _finish(self, job: Job, session: AutoSaveSession, done: int, total: int) -> None:
        job.phase = "finishing"
        job.step("finish", f"Showing {done}/{total} on the camera")
        await session.set_progress(done, total)
        await session.finish()

    async def _run(self, job: Job, session: AutoSaveSession, camera: Camera) -> None:
        """Walk the card from a start handle to the newest file, copying (or marking) each new file right away.

        After every file a cursor is saved: the camera may end the session at any time (the X-E2 stopped answering
        about 12 minutes in), and the next transfer then continues there instead of reading the card again.
        """
        cfg = self.config.config
        if not camera.enabled:
            job.step("skip", f"{camera.name} is disabled; nothing is copied")
            await self._finish(job, session, 0, 0)
            job.message = f"{camera.name} is disabled; nothing was copied."
            return

        job.phase = "preflight"
        job.step("nas", f"Checking {cfg.nas.target_dir}...")
        nas_status = await self.nas.preflight(cfg.nas)
        if nas_status.free_bytes is not None:
            job.step("nas", f"{cfg.nas.target_dir} is writable, {nas_status.free_bytes / 1024**3:.1f} GB free")

        job.phase = "listing"
        count = job.files_found = session.object_count
        first, full, read = await self._start(job, session, camera)
        mark = camera.mark_existing
        total = count - first + 1
        done_keys = self.db.transferred_keys(camera.camera_id)
        skipped = set(camera.skipped_keys)
        stuck_key, stuck_count = camera.stuck_key, camera.stuck_count
        job.list_total, job.list_done = total, 0

        job.phase = "marking" if mark else "transferring"
        step = "mark" if mark else "transfer"
        job.step(step, f"Checking {total} file(s), from file {first} of {count} on" if total else "No new files")
        since_poll = 0
        for index, handle in enumerate(range(first, count + 1), start=1):
            obj = read.pop(handle, None) or await session.object_info(handle)
            since_poll += 1
            key = file_key(obj)
            ckey = cursor_key(obj)
            if ckey in skipped:
                pass
            elif not mark and ckey == stuck_key and stuck_count >= SKIP_AFTER:
                logger.warning("skipping %s: the camera stopped answering on it %d times", obj.filename, stuck_count)
                self.db.add_skipped(camera.camera_id, ckey)
                skipped.add(ckey)
                job.skipped.append(obj.filename)
            elif key not in done_keys:
                job.files_new += 1
                if mark:
                    self.db.add_transferred_many(camera.camera_id, [key])
                else:
                    free = nas_status.free_bytes
                    if free is not None and job.bytes_done + obj.size > free:
                        raise NasError(f"Not enough space on the NAS for {obj.filename}: "
                                       f"{(free - job.bytes_done) / 1024**3:.1f} GB free")
                    job.queue_index = index
                    job.step(step, f"File {index} of {total}: {obj.filename}")
                    await session.set_progress(index - 1, total)  # as PC AutoSave: before each file
                    dest = destination(cfg.nas.target_dir, cfg.storage.layout, camera, obj)
                    job.current_key = ckey
                    # The camera stopped answering on this file last time: start it over instead of resuming the
                    # partial download at an offset
                    dest = await self._transfer(job, session, obj, dest, fresh=ckey == stuck_key)
                    job.current_key = ""
                    if stuck_key == ckey:
                        self.db.clear_stuck(camera.camera_id)
                        stuck_key = None
                    self.db.add_transferred(camera.camera_id, *key, str(dest))
                    job.files_done += 1
                    job.bytes_done += obj.size
                    since_poll = 0
                done_keys.add(key)
            self.db.set_cursor(camera.camera_id, handle, ckey, full)
            job.list_done = index
            if mark:
                job.step(step, f"{index} of {total} checked, {job.files_new} marked as copied")
            if since_poll >= KEEPALIVE_EVERY:
                await session.poll_events()
                since_poll = 0
        job.current = None

        if full:
            # Only now: a file in the middle of the card that was not copied would be missed by a quick scan
            self.db.record_full_scan(camera.camera_id)
            cam = self.db.get_camera(camera.camera_id)
            if cam and cam.cursor_handle is not None:
                self.db.set_cursor(camera.camera_id, cam.cursor_handle, cam.cursor_key or "", False)
        if mark:
            self.db.update_camera(camera.camera_id, mark_existing=False)
            await self._finish(job, session, 0, 0)
            job.message = (f"Marked {job.files_new} file(s) on {camera.name} as copied. "
                           "From now on only new photos are transferred.")
            return
        await self._finish(job, session, total, total)
        job.message = f"Transferred {job.files_done} file(s) from {camera.name}" if job.files_done else \
            f"No new files on {camera.name}"
        if job.skipped:
            job.message += (f". Skipped {', '.join(job.skipped)}: the camera stopped answering every time it sent "
                            "it (Full scan in the Cameras tab tries again)")

    def _full_scan_reason(self, camera: Camera) -> str | None:
        """Why the card must be walked from the first file, or None for a quick scan."""
        scan = self.config.config.scan
        if not scan.quick:
            return "quick scan is off"
        if camera.mark_existing:
            return "marking the card as copied"
        if camera.last_full_scan_at is None:
            return "first transfer"
        if camera.full_scan:
            return "requested"
        if scan.full_every_days and time.time() - camera.last_full_scan_at > scan.full_every_days * 86400:
            return f"no full scan for {scan.full_every_days} days"
        return None

    async def _start(self, job: Job, session: AutoSaveSession, camera: Camera) -> tuple[int, bool, dict]:
        """The first handle to look at, whether this is a full scan, and the ObjectInfos read on the way.

        1. A full scan from file 1 when one is due (_full_scan_reason), or the rest of one that was cut off.
        2. The cursor from the last transfer, if the file there is still the same: the camera adds new files at the
           end, also after photos were deleted elsewhere (docs/protocol.md), so everything after it is new.
        3. Otherwise (photos before the cursor were deleted) a quick scan: read backwards from the newest file to
           the first `stop_after` already copied ones. If none turns up among the newest QUICK_SCAN_LIMIT, walk the
           whole card instead of spending the session on reading.
        """
        scan = self.config.config.scan
        count = session.object_count
        reason = self._full_scan_reason(camera)
        read: dict[int, ObjectInfo] = {}
        handle = camera.cursor_handle
        cursor_ok = False
        if reason and not camera.cursor_full:
            handle = None  # start again at file 1; no need to check the cursor
        if handle is not None and 0 < handle <= count and camera.cursor_key:
            job.step("list", f"Checking where the last transfer stopped (file {handle} of {count})")
            cursor_ok = cursor_key(await session.object_info(handle)) == camera.cursor_key

        if reason:
            if cursor_ok and camera.cursor_full:
                job.scan, job.scan_note = "full", f"{reason}, continued at file {handle + 1}"
                job.step("list", f"Full scan ({reason}): continuing at file {handle + 1} of {count}")
                return handle + 1, True, read
            job.scan, job.scan_note = "full", reason
            job.step("list", f"Full scan of {count} file(s): {reason}")
            return 1, True, read
        if cursor_ok:
            job.scan = "full" if camera.cursor_full else "quick"
            job.scan_note = f"continued at file {handle + 1}" if camera.cursor_full else ""
            job.step("list", f"{count - handle} new file(s) after file {handle}")
            return handle + 1, camera.cursor_full, read

        done_keys = self.db.transferred_keys(camera.camera_id)
        job.list_total = min(count, QUICK_SCAN_LIMIT)
        job.step("list", f"Reading the newest of {count} file(s)...")
        in_a_row = 0
        first = None
        for h in range(count, max(0, count - QUICK_SCAN_LIMIT), -1):
            obj = read[h] = await session.object_info(h)
            job.list_done = len(read)
            if file_key(obj) in done_keys:
                in_a_row += 1
                if in_a_row >= scan.stop_after:
                    first = h + in_a_row
                    break
            else:
                in_a_row = 0
            if len(read) % KEEPALIVE_EVERY == 0:
                await session.poll_events()
            job.step("list", f"Reading the newest files: {len(read)} read")
        if first is None and len(read) == count:
            first = 1  # every file is new
        if first is None:
            note = f"no copied file among the newest {QUICK_SCAN_LIMIT}"
            job.scan, job.scan_note = "full", note
            job.step("list", f"Full scan of {count} file(s): {note}")
            return 1, True, read
        job.scan, job.scan_note = "quick", ""
        job.step("list", f"{len(read)} newest file(s) read, {count - first + 1} new")
        return first, first == 1, read

    async def _transfer(self, job: Job, session: AutoSaveSession, obj: ObjectInfo, dest: Path,
                        fresh: bool = False) -> Path:
        """Copy into a .part file, resuming one left by an interrupted transfer, then rename it to `dest`, or to a
        free name if a different file is there already. Returns where the file ended up."""
        dest.parent.mkdir(parents=True, exist_ok=True)
        # Named after the capture time too: two photos with the same file name must not resume into each other
        stamp = obj.captured.strftime("%Y%m%dT%H%M%S") if obj.captured else "undated"
        part = dest.with_name(f"{dest.name}.{stamp}.part")
        offset = part.stat().st_size if part.exists() and not fresh else 0
        if offset > obj.size:
            offset = 0
        progress = job.current = FileProgress(obj.filename, str(dest), offset, obj.size, resumed_from=offset)
        with part.open("r+b" if offset else "wb") as fp:
            fp.seek(offset)
            fp.truncate()
            try:
                async for chunk in session.download(obj, offset, check=False):
                    await asyncio.to_thread(fp.write, chunk)
                    progress.bytes_done += len(chunk)
            finally:
                await asyncio.to_thread(fp.flush)
                await asyncio.to_thread(os.fsync, fp.fileno())
        if progress.bytes_done != obj.size:
            raise IOError(f"{obj.filename}: got {progress.bytes_done} of {obj.size} bytes")
        return await asyncio.to_thread(place, part, dest)
