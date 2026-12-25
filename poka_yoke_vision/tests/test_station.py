"""The line-side rules: one check at a time, written exactly once, never a PASS without fresh pictures, and
always a reason."""
import csv
import json
import sqlite3
import threading
import time

import numpy as np
import pytest

from pokayoke import demo
from pokayoke.app import create_app
from pokayoke.camera import Camera, CameraError, FileCamera
from pokayoke.config import DEFAULTS, load_settings, merge, save_local
from pokayoke.export import SendError
from pokayoke.orderlog import OrderLog
from pokayoke.station import Busy, Station

BARE = demo.bare_board()


def make(tmp_path, name="CANOPY-1", **over):
    if not (tmp_path / "boards").exists():
        demo.build(tmp_path / "boards", tmp_path / "imgs")
    cam = FileCamera("x")
    cam.frame = demo.kitted(BARE)
    s = merge(DEFAULTS, {"boards_dir": str(tmp_path / "boards"), "results_dir": str(tmp_path / name / "results"),
                         "data_dir": str(tmp_path / name), "station_name": name, "fps": 20, "stable_frames": 2,
                         "auto_stop_pass_seconds": 0, "export": {"webhook": {"enabled": False}}, **over})
    return Station(s, cam), cam


@pytest.fixture()
def rig(tmp_path):
    st, cam = make(tmp_path)
    yield st, cam, create_app(st).test_client()
    st.cancel()


def wait(cond, secs=6):
    t0 = time.time()
    while time.time() - t0 < secs:
        if cond():
            return True
        time.sleep(0.02)
    return False


def explained(reasons):
    return bool(reasons) and all(r["what"] and r["why"] and r["do"] for r in reasons)


# ---------------------------------------------------------------- every non-pass says what, why, do
@pytest.mark.parametrize("picture,code", [
    (demo.kitted(BARE, seal=False, bolts=4), None), (demo.kitted(demo.bare_board(99)), "WRONG_BOARD"),
    ((demo.kitted(BARE) * 0.03).astype(np.uint8), "LIGHTING"), (np.full_like(BARE, 128), None), (BARE, None)])
def test_every_fail_says_what_why_and_what_to_do(rig, picture, code):
    st, cam, c = rig
    cam.frame = picture
    c.post("/api/start", json={"board_id": "DEMO-HILUX-01", "order_ref": "W234566", "operator": "JM"})
    assert wait(lambda: st.settled)
    rec = c.post("/api/stop", json={}).get_json()
    assert rec["result"] in ("FAIL", "NO_RESULT") and explained(rec["reasons"])
    if code:
        assert rec["reasons"][0]["code"] == code
    row = c.get("/api/log").get_json()[0]
    assert explained(row["reasons"]) and row["problems"]


def test_stopped_before_any_picture_is_no_result_with_a_reason(rig):
    st, cam, c = rig
    st._process = lambda f: time.sleep(0.05)
    c.post("/api/start", json={"board_id": "DEMO-HILUX-01", "order_ref": "W234566"})
    rec = c.post("/api/stop", json={}).get_json()
    assert rec["result"] == "NO_RESULT" and explained(rec["reasons"])


def test_unplugged_camera_drops_the_pass(rig):
    st, cam, c = rig
    c.post("/api/start", json={"board_id": "DEMO-HILUX-01", "order_ref": "W234566"})
    assert wait(lambda: st.settled and st.latest.passed)
    cam.lost = True
    assert wait(lambda: st.latest.code == "CAMERA")
    rec = c.post("/api/stop", json={}).get_json()
    assert rec["result"] == "NO_RESULT" and "USB plug" in rec["reasons"][0]["why"]


def test_unsaved_result_is_reported_not_lost(rig, monkeypatch):
    st, cam, c = rig
    c.post("/api/start", json={"board_id": "DEMO-HILUX-01", "order_ref": "W234566"})
    assert wait(lambda: st.settled)
    monkeypatch.setattr(st, "write_record", lambda *a, **k: (_ for _ in ()).throw(OSError("No space left on device")))
    r = c.post("/api/stop", json={})
    assert r.status_code == 400 and "couldn't be saved" in r.get_json()["error"]
    s = c.get("/api/status").get_json()
    assert s["mode"] == "idle" and "No space left" in s["error"]


# ---------------------------------------------------------------- more than one screen, more than one station
def test_second_person_is_told_who_is_checking(rig):
    st, cam, c = rig
    c.post("/api/start", json={"board_id": "DEMO-HILUX-01", "order_ref": "W234566", "operator": "JM"})
    r = c.post("/api/start", json={"board_id": "DEMO-HILUX-01", "order_ref": "W234567", "operator": "ZZ"})
    assert r.status_code == 409 and r.get_json()["code"] == "BUSY" and "JM is checking W234566" in r.get_json()["error"]
    assert c.post("/api/stop", json={"session_id": "someone-else"}).status_code == 409
    assert c.post("/api/cancel", json={"session_id": "someone-else"}).status_code == 409
    assert c.post("/api/stop", json={"session_id": st.job["session_id"]}).get_json()["order_ref"] == "W234566"


def test_two_screens_confirming_together_write_one_record(rig):
    st, cam, c = rig
    st.start("DEMO-HILUX-01", "W234566", "JM")
    assert wait(lambda: st.settled)
    sid, out = st.job["session_id"], []
    ts = [threading.Thread(target=lambda: out.append(st.stop(sid))) for _ in range(6)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len({r["record_id"] for r in out}) == 1 and len(st.log.query()) == 1
    assert len(list(st.results_dir.glob("20*/*.json"))) == 1


def test_two_stations_same_order_same_second_dont_collide(tmp_path):
    a, _ = make(tmp_path, "CANOPY-1")
    b, _ = make(tmp_path, "CANOPY-2")
    ids = set()
    for st in (a, b):
        st.start("DEMO-HILUX-01", "W234566", "JM")
        assert wait(lambda: st.settled)
        ids.add(st.stop()["record_id"])
    assert len(ids) == 2 and any("CANOPY-1" in i for i in ids) and any("CANOPY-2" in i for i in ids)


def test_learning_and_checking_dont_mix(rig):
    st, cam, c = rig
    cam.frame = BARE
    assert c.post("/api/learn/start", json={"code": "NEW-1"}).status_code == 200
    r = c.post("/api/start", json={"board_id": "DEMO-HILUX-01", "order_ref": "W234566"})
    assert r.status_code == 409 and "being taught" in r.get_json()["error"]


def test_auto_confirm_then_button_gives_the_same_record(tmp_path):
    st, cam = make(tmp_path, auto_stop_pass_seconds=0.2)
    st.start("DEMO-HILUX-01", "W234566", "JM")
    sid = st.job["session_id"]
    assert wait(lambda: st.last_record is not None)
    assert st.stop(sid)["record_id"] == st.last_record["record_id"] and st.stop("other") is None


# ---------------------------------------------------------------- the camera itself
class FakeCap:
    def __init__(self, frames):
        self.frames, self.i, self.dead = frames, 0, False

    def read(self):
        time.sleep(0.01)
        if self.dead or not self.frames:
            return False, None
        self.i += 1
        return True, self.frames[self.i % len(self.frames)]

    def release(self):
        pass

    def get(self, _):
        return 40.0


def noisy(n=5):
    r = np.random.default_rng(0)
    return [r.integers(0, 255, (48, 64, 3), dtype=np.uint8) for _ in range(n)]


def test_camera_says_when_its_not_there():
    cam = Camera(3, opener=lambda *a: None)
    with pytest.raises(CameraError, match="Camera 3 isn't there"):
        cam.open()


def test_camera_goes_stale_and_reconnects_by_itself():
    caps = [FakeCap(noisy())]
    cam = Camera(0, stale=0.3, opener=lambda *a: caps[-1])
    cam.open()
    assert cam.read() is not None
    caps[0].dead = True
    assert wait(lambda: cam.read() is None, 2) and "Lost the camera" in cam.reason
    caps.append(FakeCap(noisy()))                                  # plugged back in
    assert wait(lambda: cam.read() is not None, 6) and cam.reason == ""
    cam.close()


def test_frozen_picture_is_not_trusted():
    cam = Camera(0, stale=0.2, opener=lambda *a: FakeCap(noisy(1)))
    cam.open()
    assert wait(lambda: cam.read() is None, 6) and "frozen" in cam.reason
    cam.close()


# ---------------------------------------------------------------- QC, records, spreadsheet
def fail_one(c, st, cam, order="W234566"):
    cam.frame = demo.kitted(BARE, seal=False)
    c.post("/api/start", json={"board_id": "DEMO-HILUX-01", "order_ref": order, "operator": "JM"})
    assert wait(lambda: st.settled)
    return c.post("/api/stop", json={}).get_json()


def test_qc_from_the_log_after_a_restart(tmp_path):
    st, cam = make(tmp_path)
    rec = fail_one(create_app(st).test_client(), st, cam)
    again, _ = make(tmp_path)                                      # program restarted
    c = create_app(again).test_client()
    r = c.post("/api/qc", json={"qc_by": "AB", "note": "counted", "record_id": rec["record_id"]})
    assert r.get_json()["result"] == "QC_CONFIRMED"
    assert c.post("/api/qc", json={"qc_by": "CD", "record_id": rec["record_id"]}).get_json()["error"].startswith("Already confirmed by AB")
    row = c.get("/api/log").get_json()[0]
    assert row["final_result"] == "QC_CONFIRMED" and row["vision_result"] == "FAIL" and row["qc_by"] == "AB"
    assert any(a["action"] == "qc confirmed" for a in again.audit.tail())


def test_operator_cant_qc_their_own_board(rig):
    st, cam, c = rig
    fail_one(c, st, cam)
    assert "different person" in c.post("/api/qc", json={"qc_by": "jm "}).get_json()["error"]


def test_excel_open_or_formula_text_never_stops_a_check(rig, monkeypatch):
    st, cam, c = rig
    st._csv(["=cmd()", "ok"])
    path = st.results_dir / "inspections.csv"
    assert list(csv.reader(path.open(encoding="utf-8-sig")))[1][0] == "'=cmd()"
    real = type(path).open

    def locked(self, *a, **k):
        if self.name == "inspections.csv" and a and a[0] == "a":
            raise PermissionError("open in Excel")
        return real(self, *a, **k)
    monkeypatch.setattr(type(path), "open", locked)
    assert fail_one(c, st, cam)["result"] == "FAIL"
    assert path.with_name("inspections_while_open.csv").exists()


def test_old_order_log_keeps_its_rows(tmp_path):
    p = tmp_path / "order_log.db"
    db = sqlite3.connect(p)
    db.execute("CREATE TABLE records (record_id TEXT PRIMARY KEY, finished TEXT, order_ref TEXT, final_result TEXT)")
    db.execute("INSERT INTO records VALUES ('a', '2026-09-01', 'W1', 'PASS')")
    db.commit(); db.close()
    assert OrderLog(p).get("a")["order_ref"] == "W1" and OrderLog(p).get("a")["reasons"] is None


# ---------------------------------------------------------------- sending to Ops Hub
def outbox(tmp_path, send):
    st, cam = make(tmp_path, export={"retry_seconds": 600, "webhook": {"enabled": True, "url": "https://x.invalid", "token": "k"}})
    st.exporter._send = send
    return st, cam


def drain(st):
    with st.exporter._flush_lock:                                  # the background sender reads these files too
        for f in (st.exporter.dir / "pending").glob("*.json"):
            j = json.loads(f.read_text())
            f.write_text(json.dumps({**j, "next_try": 0}))
    st.exporter.flush()


def test_events_arrive_in_order_after_an_outage(tmp_path):
    got, down = [], [True]

    def send(target, job):
        if down[0]:
            raise OSError("[Errno 11001] getaddrinfo failed")
        got.append(json.loads(open(job["json"]).read())["event"])
    st, cam = outbox(tmp_path, send)
    st.start("DEMO-HILUX-01", "W234566", "JM")
    assert wait(lambda: st.settled)
    st.stop(); drain(st)
    assert "no internet" in st.log.query()[0]["export_status"]
    down[0] = False
    drain(st)
    assert got == ["started", "completed"] and st.log.query()[0]["export_status"].startswith("sent")


def test_refused_record_is_parked_with_the_reason_and_can_be_sent_again(tmp_path):
    ok = [False]

    def send(target, job):
        if not ok[0]:
            raise SendError("the ingest key was refused (401). Enter the key again on the Setup page.", True)
    st, cam = outbox(tmp_path, send)
    st.start("DEMO-HILUX-01", "W234566", "JM")
    assert wait(lambda: st.settled)
    st.stop()
    for _ in range(20):
        drain(st)
    assert st.exporter.health()["failed"] and "key was refused" in st.log.query()[0]["export_status"]
    ok[0] = True
    r = create_app(st).test_client().post("/api/export/flush", json={})
    assert r.status_code == 200
    drain(st)
    assert st.exporter.health()["failed"] == 0 and st.log.query()[0]["export_status"].startswith("sent")


def test_damaged_queue_file_is_set_aside(tmp_path):
    st, cam = outbox(tmp_path, lambda t, j: None)
    (st.exporter.dir / "pending" / "broken.json").write_text("{half")
    st.start("DEMO-HILUX-01", "W234566", "JM")
    assert wait(lambda: st.settled)
    st.stop(); drain(st)
    assert st.log.query()[0]["export_status"].startswith("sent")
    assert (st.exporter.dir / "failed" / "broken.json.damaged").exists()


# ---------------------------------------------------------------- settings
def test_folder_names_with_accents_and_spaces(tmp_path):
    d = tmp_path / "Poka Yoke Pānui ü"
    d.mkdir()
    st, cam = make(d)
    st.start("DEMO-HILUX-01", "W234566", "JM")
    assert wait(lambda: st.settled)
    assert st.stop()["result"] == "PASS" and list(st.results_dir.glob("20*/*.jpg"))


def test_damaged_station_file_doesnt_stop_the_program(tmp_path):
    (tmp_path / "station.json").write_text("{oops")
    s = load_settings(tmp_path / "none.json", tmp_path)
    assert s["config_problems"] and s["fps"] == DEFAULTS["fps"]
    save_local(s, {"station_name": "LID-1"})
    (tmp_path / "station.json").write_text("{oops")
    s = load_settings(tmp_path / "none.json", tmp_path)
    assert s["station_name"] == "LID-1" and "last good copy" in s["config_problems"][0]


def test_busy_is_a_plain_sentence():
    assert issubclass(Busy, RuntimeError)
