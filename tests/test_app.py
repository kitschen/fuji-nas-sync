"""The fuji_sync daemon against the fake camera over localhost."""

import asyncio
import os
from datetime import datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fujiautosave.fake import FakeCamera, FakeFile
from fujiautosave.ptp import Op
from fuji_sync import sync as sync_module
from fuji_sync.config import Config, ConfigStore, NasConfig, NasType
from fuji_sync.db import Database, default_name
from fuji_sync.nas import NasError, NasManager, NasStatus
from fuji_sync.sync import SyncService, destination
from fuji_sync.web import create_app

CAMERA_ID = "FUJIFILM-X-E2-TEST"


class StubNas(NasManager):
    def __init__(self) -> None:
        super().__init__("eth0", helper=Path("/nonexistent"))
        self.free_bytes: int | None = 10**12
        self.error: str | None = None

    async def preflight(self, nas: NasConfig) -> NasStatus:
        if self.error:
            raise NasError(self.error)
        return NasStatus(type="path", target_dir=str(nas.target_dir), mounted=True, writable=True,
                         free_bytes=self.free_bytes)


@pytest.fixture
def target(tmp_path: Path) -> Path:
    path = tmp_path / "nas"
    path.mkdir()
    return path


@pytest.fixture
def config(tmp_path: Path, target: Path) -> ConfigStore:
    store = ConfigStore(tmp_path / "config.toml")
    cfg = Config(nas=NasConfig(type=NasType.PATH, path=str(target)))
    cfg.camera.importer = "RPI-TEST"
    store.save(cfg)
    return store


@pytest.fixture
def db(tmp_path: Path) -> Database:
    return Database(tmp_path / "state.db")


@pytest.fixture
def nas() -> StubNas:
    return StubNas()


@pytest.fixture
async def service(config, db, nas, ports):
    svc = SyncService(config, db, nas, host="127.0.0.1", ports=ports)
    await svc.start()
    assert svc.listening, svc.listen_error
    yield svc
    await svc.stop()


async def autosave(service: SyncService, camera: FakeCamera):
    """One transfer from the fake camera; returns the camera's log and the finished job."""
    previous = service.last_job
    log = await camera.autosave(service.config.config.camera.importer)
    for _ in range(100):
        if service.job is None and service.last_job is not previous:
            return log, service.last_job
        await asyncio.sleep(0.05)
    raise AssertionError("job did not finish")


def nas_files(target: Path) -> dict[str, bytes]:
    return {p.relative_to(target).as_posix(): p.read_bytes() for p in target.rglob("*") if p.is_file()}


async def test_register_window(service, db, ports):
    async with FakeCamera([], ports=ports) as camera:
        with pytest.raises(asyncio.TimeoutError):
            await camera.register(timeout=0.5)
        service.open_registration(mark_existing=True)
        assert (await camera.register()).ok
        service.close_registration()
        with pytest.raises(asyncio.TimeoutError):
            await camera.register(timeout=0.5)
    cam = db.get_camera(CAMERA_ID)
    assert (cam.name, cam.model, cam.mark_existing, cam.enabled) == ("X-E2 TEST", "X-E2", True, True)
    assert service.registered == [{"camera_id": CAMERA_ID, "name": "X-E2 TEST", "model": "X-E2"}]


async def test_transfer_then_nothing_new(service, db, ports, files, target):
    async with FakeCamera(files, ports=ports) as camera:
        log, job = await autosave(service, camera)
        assert job.phase == "done", job.error
        assert (job.files_found, job.files_new, job.files_done) == (3, 3, 3)
        assert log.progress == ["0/3", "1/3", "2/3", "3/3"] and log.ended_by == "camera"
        assert nas_files(target) == {f"Fujifilm/X-E2 TEST/2026-10-31/{f.filename}": f.data for f in files}

        log, job = await autosave(service, camera)
        assert (job.phase, job.files_new, job.message) == ("done", 0, "No new files on X-E2 TEST")
        assert log.progress == ["0/0"]

        # A new photo, and a reused file number with another capture date
        files.append(FakeFile("DSCF2095.JPG", b"new", datetime(2026, 11, 1, 9, 0)))
        files.append(FakeFile("DSCF2090.JPG", b"reused number", datetime(2027, 5, 1, 9, 0)))
        log, job = await autosave(service, camera)
        assert job.files_done == 2 and log.progress == ["0/2", "1/2", "2/2"]
        assert nas_files(target)["Fujifilm/X-E2 TEST/2027-05-01/DSCF2090.JPG"] == b"reused number"
    assert db.list_transferred(CAMERA_ID)[1] == 5
    assert db.get_camera(CAMERA_ID).last_error is None


async def test_mark_existing_copies_nothing_the_first_time(service, db, ports, files, target):
    db.register_camera(CAMERA_ID, "X-E2", mark_existing=True)
    async with FakeCamera(files, ports=ports) as camera:
        log, job = await autosave(service, camera)
        assert job.phase == "done" and log.progress == ["0/0"]
        assert nas_files(target) == {}
        assert db.get_camera(CAMERA_ID).mark_existing is False
        assert all(f.nas_path == "" for f in db.list_transferred(CAMERA_ID)[0])

        files.append(FakeFile("DSCF2095.JPG", b"new", datetime(2026, 11, 1, 9, 0)))
        log, job = await autosave(service, camera)
        assert job.files_done == 1 and list(nas_files(target)) == ["Fujifilm/X-E2 TEST/2026-11-01/DSCF2095.JPG"]


async def test_unknown_camera_is_added_and_disabled_camera_copies_nothing(service, db, ports, files, target):
    async with FakeCamera(files, ports=ports, name="FUJIFILM-X-T2-0001", model="X-T2") as camera:
        await autosave(service, camera)
        cam = db.get_camera("FUJIFILM-X-T2-0001")
        assert cam is not None and cam.model == "X-T2"
        db.reset_transferred()
        db.update_camera(cam.camera_id, enabled=False)
        log, job = await autosave(service, camera)
        assert job.files_done == 0 and log.progress == ["0/0"] and log.ended_by == "camera"


async def test_nas_error_is_shown_on_the_camera(service, db, nas, ports, files, target):
    nas.error = "NAS share not mounted"
    async with FakeCamera(files, ports=ports) as camera:
        log, job = await autosave(service, camera)
    assert job.phase == "failed" and job.error == "NAS share not mounted"
    assert log.progress == ["0/0:ERR(-1)"] and log.ended_by == "client"
    assert db.get_camera(CAMERA_ID).last_error == "NAS share not mounted"


async def test_not_enough_space(service, nas, ports, files, target):
    nas.free_bytes = 1000
    async with FakeCamera(files, ports=ports) as camera:
        log, job = await autosave(service, camera)
    assert job.phase == "failed" and "Not enough space" in job.error
    assert nas_files(target) == {}


async def test_stop_then_start_the_file_over(service, db, ports, files, target, monkeypatch):
    class StopAfterFirstChunk(sync_module.FileProgress):
        def __setattr__(self, name, value):
            super().__setattr__(name, value)
            if name == "bytes_done" and self.filename == "DSCF2094.MOV" and value >= 0x100000:
                service.stop_transfer()

    monkeypatch.setattr(sync_module, "FileProgress", StopAfterFirstChunk)
    async with FakeCamera(files, ports=ports) as camera:
        log, job = await autosave(service, camera)
        assert job.phase == "stopped" and job.files_done == 2
        assert log.progress[-1].endswith(":ERR(-1)") and log.ended_by == "client"
        part = target / "Fujifilm/X-E2 TEST/2026-10-31/DSCF2094.MOV.20261031T153810.part"
        assert part.stat().st_size == 0x100000

        monkeypatch.setattr(sync_module, "FileProgress", sync_module.FileProgress.__mro__[1])
        log, job = await autosave(service, camera)
        assert job.phase == "done" and job.files_done == 1
        reads = [p for op, p in log.requests if op == Op.GET_PARTIAL_OBJECT]
        assert reads[0][1] == 0  # from the start: the X-E2 does not resume in the middle of a file
    assert nas_files(target)["Fujifilm/X-E2 TEST/2026-10-31/DSCF2094.MOV"] == files[2].data
    assert not part.exists()


async def test_camera_cancel(service, ports, files):
    async with FakeCamera(files, ports=ports, cancel_after_requests=9) as camera:
        log, job = await autosave(service, camera)
    assert job.phase == "ended" and "camera ended the transfer" in job.error and log.ended_by == "cancel"


def test_destination_layout(db):
    from fujiautosave import ObjectInfo

    cam = db.register_camera(CAMERA_ID, "X-E2")
    db.update_camera(CAMERA_ID, name="My/Fuji")
    cam = db.get_camera(CAMERA_ID)
    obj = ObjectInfo(1, "DSCF0001.JPG", 1, 0x3801, datetime(2026, 1, 2, 3, 4, 5))
    assert destination(Path("/nas"), "{camera}/{year}/{month}", cam, obj) == Path("/nas/My_Fuji/2026/01/DSCF0001.JPG")
    assert destination(Path("/nas"), "../{date}", cam, obj) == Path("/nas/2026-01-02/DSCF0001.JPG")
    undated = ObjectInfo(1, "DSCF0001.JPG", 1, 0x3801, None)
    assert destination(Path("/nas"), "{date}", cam, undated) == Path("/nas/unknown-date/DSCF0001.JPG")


def test_default_name():
    assert default_name("FUJIFILM-X-E2-BD35", "X-E2") == "X-E2 BD35"
    assert default_name("FUJIFILM-X-E2-BD35", "") == "X-E2-BD35"
    assert default_name("Camera", "X-T5") == "X-T5"


# Web API


@pytest.fixture
def client(config, db, nas, ports):
    svc = SyncService(config, db, nas, host="127.0.0.1", ports=ports)
    with TestClient(create_app(config, db, svc, nas)) as c:
        yield c


def test_status_and_registration_endpoints(client):
    assert client.get("/").status_code == 200
    status = client.get("/api/status").json()
    assert status["listening"] and status["importer"] == "RPI-TEST" and not status["registration"]["open"]
    assert client.post("/api/cameras/register", json={"mark_existing": True}).status_code == 200
    reg = client.get("/api/status").json()["registration"]
    assert reg["open"] and reg["mark_existing"] and 290 < reg["seconds_left"] <= 300
    assert client.delete("/api/cameras/register").status_code == 200
    assert not client.get("/api/status").json()["registration"]["open"]
    assert client.post("/api/transfer/stop").status_code == 409


def test_camera_and_history_endpoints(client, db):
    db.register_camera(CAMERA_ID, "X-E2")
    db.add_transferred(CAMERA_ID, "DSCF0001.JPG", "2026-01-01T00:00:00", 10, "/nas/a")
    db.add_transferred(CAMERA_ID, "DSCF0002.JPG", "2026-01-01T00:00:01", 10, "/nas/b")
    cams = client.get("/api/cameras").json()["cameras"]
    assert cams[0]["name"] == "X-E2 TEST"
    assert client.patch(f"/api/cameras/{CAMERA_ID}", json={"name": "Street", "mark_existing": True}).status_code == 200
    assert db.get_camera(CAMERA_ID).name == "Street" and db.get_camera(CAMERA_ID).mark_existing
    items = client.get("/api/transferred", params={"search": "0002"}).json()["items"]
    assert [i["filename"] for i in items] == ["DSCF0002.JPG"]
    assert client.delete(f"/api/transferred/{items[0]['id']}").status_code == 200
    assert client.delete("/api/transferred").json()["deleted"] == 1
    assert client.delete(f"/api/cameras/{CAMERA_ID}").status_code == 200
    assert client.patch(f"/api/cameras/{CAMERA_ID}", json={"name": "x"}).status_code == 404


def test_settings_rename_restarts_listener(client, config):
    assert client.put("/api/settings", json={"importer": "has space"}).status_code == 400
    assert client.put("/api/settings", json={"importer": ""}).status_code == 400
    r = client.put("/api/settings", json={"importer": "FUJI-NAS", "lan_interface": ""}).json()
    assert r["restarted"] and r["listen_error"] is None
    assert config.config.camera.importer == "FUJI-NAS" and config.config.network.lan_interface == ""
    assert client.get("/api/status").json()["importer"] == "FUJI-NAS"
    assert client.get("/api/settings").json()["port"] == 8081


def test_token_required_for_changes(client, config):
    cfg = config.config.model_copy(deep=True)
    cfg.server.api_token = "abc"
    config.save(cfg)
    assert client.post("/api/cameras/register").status_code == 401
    assert client.post("/api/cameras/register", headers={"Authorization": "Bearer abc"}).status_code == 200
    assert client.get("/api/cameras").status_code == 200


def test_port_in_use_is_reported(config, db, nas, ports):
    import socket

    blocker = socket.socket(type=socket.SOCK_DGRAM)
    blocker.bind(("127.0.0.1", ports.connect))
    try:
        svc = SyncService(config, db, nas, host="127.0.0.1", ports=ports)
        with TestClient(create_app(config, db, svc, nas)) as c:
            status = c.get("/api/status").json()
        assert not status["listening"] and "Cannot listen" in status["listen_error"]
    finally:
        blocker.close()


# Quick scan


def card(n: int, size: int = 1000) -> list[FakeFile]:
    return [FakeFile(f"DSCF{i:04d}.JPG", os.urandom(size), datetime(2026, 10, 1, 12, 0, i % 60)) for i in range(n)]


def info_reads(log) -> int:
    """ObjectInfo reads: each file on the card costs one, so they show how much of the card was walked."""
    return sum(op == Op.GET_OBJECT_INFO for op, _ in log.requests)


async def test_quick_scan_reads_only_the_newest_files(service, db, ports, target):
    files = card(100)
    async with FakeCamera(files, ports=ports) as camera:
        log, job = await autosave(service, camera)
        assert (job.scan, job.scan_note, job.files_done, info_reads(log)) == ("full", "first transfer", 100, 100)

        files += [FakeFile(f"DSCF01{i:02d}.JPG", b"new", datetime(2026, 10, 2)) for i in range(2)]
        log, job = await autosave(service, camera)
        assert (job.scan, job.files_new, job.files_done) == ("quick", 2, 2)
        assert info_reads(log) == 1 + 2  # the file at the cursor, then the new ones

        log, job = await autosave(service, camera)
        assert (job.scan, job.files_new, info_reads(log)) == ("quick", 0, 1)
        assert log.progress == ["0/0"]


async def test_deleting_in_the_middle_needs_no_full_scan(service, db, ports, target):
    """The camera adds new files at the end, also after deleting others (seen on an X-E2, firmware 4.11)."""
    files = card(50)
    async with FakeCamera(files, ports=ports) as camera:
        await autosave(service, camera)
        del files[10], files[20]
        files.append(FakeFile("DSCF0050.JPG", b"new", datetime(2026, 10, 2)))
        log, job = await autosave(service, camera)
    assert (job.scan, job.files_done, info_reads(log)) == ("quick", 1, 2)


async def test_photo_in_a_gap_needs_a_full_scan(service, db, ports, target):
    """Relying on the camera adding at the end: a file in the middle is only found by a full scan."""
    files = card(30)
    async with FakeCamera(files, ports=ports) as camera:
        await autosave(service, camera)
        files[5] = FakeFile("DSCF0030.JPG", b"gap", datetime(2026, 10, 2))
        log, job = await autosave(service, camera)
        assert (job.scan, job.files_new) == ("quick", 0)

        db.update_camera(CAMERA_ID, full_scan=True)  # the "Full scan" button
        log, job = await autosave(service, camera)
        assert (job.scan, job.scan_note, job.files_done) == ("full", "requested", 1)
        assert db.get_camera(CAMERA_ID).full_scan is False


async def test_copy_again_requests_a_full_scan(service, db, ports, target):
    files = card(20)
    async with FakeCamera(files, ports=ports) as camera:
        await autosave(service, camera)
        entry = next(f for f in db.list_transferred(CAMERA_ID)[0] if f.filename == "DSCF0005.JPG")
        db.delete_transferred(entry.id)
        assert db.get_camera(CAMERA_ID).full_scan
        log, job = await autosave(service, camera)
        assert (job.scan, job.scan_note, job.files_done) == ("full", "requested", 1)

        db.reset_transferred(CAMERA_ID)
        log, job = await autosave(service, camera)
        assert (job.scan, job.files_done) == ("full", 20)


async def test_failed_full_scan_is_repeated(service, db, nas, ports, target, monkeypatch):
    """A file found in the middle and not copied would be missed by a quick scan, so the next scan is full again."""
    files = card(20)
    async with FakeCamera(files, ports=ports) as camera:
        await autosave(service, camera)
        db.update_camera(CAMERA_ID, full_scan=True)
        files[3] = FakeFile("DSCF0020.JPG", b"gap", datetime(2026, 10, 2))

        async def broken(*args):
            raise IOError("NAS write failed")

        monkeypatch.setattr(service, "_transfer", broken)
        log, job = await autosave(service, camera)
        assert job.phase == "failed" and db.get_camera(CAMERA_ID).full_scan

        monkeypatch.undo()
        log, job = await autosave(service, camera)
        assert (job.scan, job.files_done) == ("full", 1)


async def test_periodic_full_scan_and_quick_scan_off(service, db, config, ports, target):
    files = card(10)
    async with FakeCamera(files, ports=ports) as camera:
        await autosave(service, camera)
        db._execute("UPDATE cameras SET last_full_scan_at = 1")
        log, job = await autosave(service, camera)
        assert job.scan == "full" and job.scan_note == "no full scan for 30 days"
        log, job = await autosave(service, camera)
        assert job.scan == "quick"

        cfg = config.config.model_copy(deep=True)
        cfg.scan.quick = False
        config.save(cfg)
        log, job = await autosave(service, camera)
        assert (job.scan, job.scan_note, info_reads(log)) == ("full", "quick scan is off", 10)


# Sessions cut short: the X-E2 stopped answering about 12 minutes into a session on a card with 4595 files


async def test_cut_off_transfer_continues_at_the_cursor(service, db, ports, target):
    files = card(20)
    async with FakeCamera(files, ports=ports, cancel_after_requests=40) as camera:
        log, job = await autosave(service, camera)
        assert job.phase == "ended" and 0 < job.files_done < 20
        cam = db.get_camera(CAMERA_ID)
        assert cam.cursor_full and cam.last_full_scan_at is None
        assert cam.cursor_handle == job.files_done  # every file is new, so each handled one was copied

        camera.cancel_after_requests = None
        log, job = await autosave(service, camera)
        assert (job.phase, job.scan) == ("done", "full") and "continued at file" in job.scan_note
        assert job.files_done == 20 - cam.cursor_handle
        assert info_reads(log) == 1 + job.files_done  # the cursor, then only the rest of the card
        assert db.get_camera(CAMERA_ID).last_full_scan_at is not None
    assert len(nas_files(target)) == 20


async def test_camera_that_stops_answering(service, db, ports, target, monkeypatch):
    files = card(5)
    original = sync_module.SyncService._transfer
    calls = 0

    async def silent_after_two(self, job, session, obj, dest, **kw):
        nonlocal calls
        calls += 1
        if calls == 3:
            raise TimeoutError()
        return await original(self, job, session, obj, dest, **kw)

    monkeypatch.setattr(sync_module.SyncService, "_transfer", silent_after_two)
    async with FakeCamera(files, ports=ports) as camera:
        log, job = await autosave(service, camera)
        assert job.phase == "ended" and "stopped answering after 2 file(s)" in job.error
        assert "continues where this one stopped" in job.error
        log, job = await autosave(service, camera)
    assert (job.phase, job.files_done) == ("done", 3)
    assert len(nas_files(target)) == 5


async def test_big_unknown_card_is_walked_from_the_start(service, db, ports, target, monkeypatch):
    """Only the oldest files copied: the quick scan gives up after QUICK_SCAN_LIMIT and copies while it reads."""
    monkeypatch.setattr(sync_module, "QUICK_SCAN_LIMIT", 5)
    files = card(20)
    db.register_camera(CAMERA_ID, "X-E2")
    db.record_full_scan(CAMERA_ID)
    for f in files[:2]:
        db.add_transferred(CAMERA_ID, f.filename, f.captured.isoformat(), len(f.data), "")
    async with FakeCamera(files, ports=ports) as camera:
        log, job = await autosave(service, camera)
    assert (job.scan, job.scan_note) == ("full", "no copied file among the newest 5")
    assert (job.files_new, job.files_done) == (18, 18)
    assert info_reads(log) == 20  # the newest five are not read twice


async def test_photos_deleted_before_the_cursor(service, db, ports, target):
    files = card(30)
    async with FakeCamera(files, ports=ports) as camera:
        await autosave(service, camera)
        del files[-1]  # the file at the cursor
        files.append(FakeFile("DSCF0100.JPG", b"new", datetime(2026, 10, 2)))
        log, job = await autosave(service, camera)
    assert (job.scan, job.files_done) == ("quick", 1)
    assert info_reads(log) == 1 + 2  # the cursor (now another file), then backwards to the first copied one


async def test_skip_card_continues_after_a_cut(service, db, ports, target):
    files = card(30)
    db.register_camera(CAMERA_ID, "X-E2", mark_existing=True)
    async with FakeCamera(files, ports=ports, cancel_after_requests=20) as camera:
        log, job = await autosave(service, camera)
        assert job.phase == "ended" and db.get_camera(CAMERA_ID).mark_existing
        marked = db.list_transferred(CAMERA_ID)[1]
        assert 0 < marked < 30

        camera.cancel_after_requests = None
        log, job = await autosave(service, camera)
        assert job.phase == "done" and job.files_new == 30 - marked
        assert info_reads(log) == 1 + 30 - marked
    cam = db.get_camera(CAMERA_ID)
    assert not cam.mark_existing and cam.last_full_scan_at is not None
    assert db.list_transferred(CAMERA_ID)[1] == 30 and nas_files(target) == {}


async def test_file_the_camera_cannot_send_is_skipped(service, db, ports, target, monkeypatch):
    """Seen on the X-E2: it went silent on DSCF0856.JPG in three sessions in a row, so the card got stuck there."""
    files = card(5)
    original = sync_module.SyncService._transfer

    async def silent_on_the_third(self, job, session, obj, dest, **kw):
        if obj.filename == "DSCF0002.JPG":
            raise TimeoutError()
        return await original(self, job, session, obj, dest, **kw)

    monkeypatch.setattr(sync_module.SyncService, "_transfer", silent_on_the_third)
    async with FakeCamera(files, ports=ports) as camera:
        log, job = await autosave(service, camera)
        assert job.phase == "ended" and job.files_done == 2 and "skips it" not in job.error
        assert "copies DSCF0002.JPG again from the start" in job.error
        log, job = await autosave(service, camera)
        assert job.phase == "ended" and job.files_done == 0
        log, job = await autosave(service, camera)
        assert "failed on DSCF0002.JPG 3 times in a row, so the next transfer skips it" in job.error

        log, job = await autosave(service, camera)
        assert (job.phase, job.files_done, job.skipped) == ("done", 2, ["DSCF0002.JPG"])
        assert "Skipped DSCF0002.JPG" in job.message
        cam = db.get_camera(CAMERA_ID)
        assert [k.split("|")[0] for k in cam.skipped_keys] == ["DSCF0002.JPG"] and cam.stuck_key is None

        log, job = await autosave(service, camera)  # stays skipped, nothing new
        assert (job.files_done, job.skipped) == (0, [])

        monkeypatch.undo()
        db.update_camera(CAMERA_ID, full_scan=True)  # the "Full scan" button tries skipped files again
        log, job = await autosave(service, camera)
        assert (job.phase, job.files_done) == ("done", 1)
        assert db.get_camera(CAMERA_ID).skipped == ""
    assert len(nas_files(target)) == 5


async def test_a_single_failure_is_retried(service, db, ports, target, monkeypatch):
    files = card(3)
    original = sync_module.SyncService._transfer
    fail = True

    async def once(self, job, session, obj, dest, **kw):
        nonlocal fail
        if obj.filename == "DSCF0001.JPG" and fail:
            fail = False
            raise TimeoutError()
        return await original(self, job, session, obj, dest, **kw)

    monkeypatch.setattr(sync_module.SyncService, "_transfer", once)
    async with FakeCamera(files, ports=ports) as camera:
        await autosave(service, camera)
        assert db.get_camera(CAMERA_ID).stuck_count == 1
        log, job = await autosave(service, camera)
    assert (job.files_done, job.skipped) == (2, [])
    assert db.get_camera(CAMERA_ID).stuck_key is None


async def test_failed_file_starts_over(service, db, ports, files, target):
    """After the camera went silent on a file, its partial download is not resumed but started again."""
    folder = target / "Fujifilm/X-E2 TEST/2026-10-31"
    folder.mkdir(parents=True)
    part = folder / "DSCF2094.MOV.20261031T153810.part"
    part.write_bytes(b"x" * 0x100000)  # left by the session that failed
    db.register_camera(CAMERA_ID, "X-E2")
    for f in files[:2]:
        db.add_transferred(CAMERA_ID, f.filename, f.captured.isoformat(), len(f.data), "")
    db.record_full_scan(CAMERA_ID)
    mov = files[2]
    db.record_stuck(CAMERA_ID, f"{mov.filename}|{mov.captured.isoformat()}|{len(mov.data)}")
    async with FakeCamera(files, ports=ports) as camera:
        log, job = await autosave(service, camera)
    assert (job.phase, job.files_done) == ("done", 1)
    reads = [p for op, p in log.requests if op == Op.GET_PARTIAL_OBJECT]
    assert reads[0][1] == 0
    assert (folder / "DSCF2094.MOV").read_bytes() == mov.data and not part.exists()
    assert db.get_camera(CAMERA_ID).stuck_key is None


def test_buttons_reset_the_cursor(db):
    db.register_camera(CAMERA_ID, "X-E2")
    db.set_cursor(CAMERA_ID, 10, "x", False)
    db.update_camera(CAMERA_ID, full_scan=True)
    assert db.get_camera(CAMERA_ID).cursor_handle is None
    db.set_cursor(CAMERA_ID, 10, "x", False)
    db.reset_transferred()
    assert db.get_camera(CAMERA_ID).cursor_handle is None


def test_old_databases_are_upgraded(tmp_path):
    """Before quick scan (no scan columns), and from the first quick scan version (count columns, now unused)."""
    import sqlite3

    for extra in ("", ", full_scan INTEGER NOT NULL DEFAULT 0, last_full_scan_at REAL, card_known INTEGER, "
                      "card_free INTEGER"):
        path = tmp_path / f"old{len(extra)}.db"
        with sqlite3.connect(path) as conn:
            conn.execute(f"""CREATE TABLE cameras (camera_id TEXT PRIMARY KEY, name TEXT NOT NULL,
                model TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1, mark_existing INTEGER NOT NULL DEFAULT 0,
                registered_at REAL NOT NULL, last_seen_at REAL, last_sync_at REAL, last_error TEXT{extra})""")
            conn.execute("INSERT INTO cameras (camera_id, name, model, registered_at) VALUES ('C', 'Cam', 'X-E2', 0)")
        cam = Database(path).get_camera("C")
        assert (cam.name, cam.full_scan, cam.last_full_scan_at) == ("Cam", False, None)


def test_scan_settings_and_full_scan_flag(client, config, db):
    assert client.get("/api/settings").json()["scan_quick"] is True
    assert client.put("/api/settings", json={"scan_stop_after": 0}).status_code == 400
    r = client.put("/api/settings", json={"scan_quick": False, "scan_stop_after": 5, "scan_full_every_days": 0})
    assert r.status_code == 200
    assert config.config.scan.model_dump() == {"quick": False, "stop_after": 5, "full_every_days": 0}
    db.register_camera(CAMERA_ID, "X-E2")
    assert client.patch(f"/api/cameras/{CAMERA_ID}", json={"full_scan": True}).status_code == 200
    assert client.get("/api/cameras").json()["cameras"][0]["full_scan"] is True


# Same file name twice


async def test_two_photos_with_the_same_name_are_both_kept(service, db, ports, target):
    """Repeated file numbers (FRAME NO. RENEW, after DSCF9999): the second photo must not overwrite the first."""
    first = FakeFile("DSCF0001.JPG", b"first photo", datetime(2026, 11, 1, 9, 0))
    second = FakeFile("DSCF0001.JPG", b"second photo", datetime(2026, 11, 1, 17, 0))
    async with FakeCamera([first], ports=ports) as camera:
        await autosave(service, camera)
        camera.files[:] = [second]
        log, job = await autosave(service, camera)
    folder = "Fujifilm/X-E2 TEST/2026-11-01"
    assert nas_files(target) == {f"{folder}/DSCF0001.JPG": b"first photo", f"{folder}/DSCF0001_2.JPG": b"second photo"}
    paths = sorted(Path(f.nas_path).name for f in db.list_transferred(CAMERA_ID)[0])
    assert paths == ["DSCF0001.JPG", "DSCF0001_2.JPG"]


async def test_copy_again_does_not_duplicate(service, db, ports, files, target):
    async with FakeCamera(files, ports=ports) as camera:
        await autosave(service, camera)
        entry = next(f for f in db.list_transferred(CAMERA_ID)[0] if f.filename == "DSCF2090.JPG")
        db.delete_transferred(entry.id)
        log, job = await autosave(service, camera)
    assert job.files_done == 1 and len(nas_files(target)) == 3
    assert db.list_transferred(CAMERA_ID, search="DSCF2090")[0][0].nas_path == entry.nas_path


def test_place_finds_a_free_name_or_the_same_file(tmp_path):
    from fuji_sync.sync import place

    (tmp_path / "A.JPG").write_bytes(b"other")
    (tmp_path / "A_2.JPG").write_bytes(b"other too")
    (tmp_path / "x.part").write_bytes(b"new")
    assert place(tmp_path / "x.part", tmp_path / "A.JPG") == tmp_path / "A_3.JPG"
    (tmp_path / "y.part").write_bytes(b"other too")
    assert place(tmp_path / "y.part", tmp_path / "A.JPG") == tmp_path / "A_2.JPG"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["A.JPG", "A_2.JPG", "A_3.JPG"]
