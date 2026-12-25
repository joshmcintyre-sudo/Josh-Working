"""Screens' server rules, boards shared between stations, past photos and the phone page."""
import io
import json
import re

import cv2
import numpy as np
import pytest

from pokayoke import demo
from pokayoke.app import create_app
from pokayoke.board import BoardLibrary
from pokayoke.config import hash_pin
from pokayoke.phone import Phone
from pokayoke.shared import Shared

from test_station import BARE, make

NS = "https://1234567.app.netsuite.com"


def jpg(img):
    return cv2.imencode(".jpg", img, [1, 93])[1].tobytes()


def hand(img, seed=1, w=1920, h=1080, shrink=0.0):
    """The board as a phone sees it: at an angle, off centre, on a bench."""
    r = np.random.default_rng(seed)
    H, W = img.shape[:2]
    b = np.float32([[250, 130], [w - 230, 110], [w - 200, h - 90], [230, h - 120]]) + r.normal(0, 14, (4, 2)).astype(np.float32)
    M = cv2.getPerspectiveTransform(np.float32([[0, 0], [W, 0], [W, H], [0, H]]), b)
    bg = np.full((h, w, 3), (70, 78, 84), np.uint8)
    k = cv2.warpPerspective(np.full((H, W), 255, np.uint8), M, (w, h))
    bg[k > 0] = cv2.warpPerspective(img, M, (w, h))[k > 0]
    return bg, b


@pytest.fixture()
def web(tmp_path):
    st, cam = make(tmp_path, launch_origins={"https://*.app.netsuite.com": "Production Controls"})
    yield st, cam, create_app(st, Shared(st), Phone(st)).test_client()
    st.cancel()


# ---------------------------------------------------------------- who may drive the station
def test_other_web_pages_and_hosts_are_refused(web):
    st, cam, c = web
    r = c.post("/api/cancel", json={}, headers={"Origin": "https://evil.example"})
    assert r.status_code == 403 and "another web page" in r.get_json()["error"]
    assert c.get("/api/status", headers={"Host": "evil.example"}).status_code == 403
    assert c.post("/api/cancel", json={}, headers={"Origin": "http://localhost"}).status_code == 200


def test_pin_guards_teaching_but_not_checking(web):
    st, cam, c = web
    st.s["engineer_pin"] = hash_pin("4321")
    for call in (lambda: c.post("/api/learn/start", json={"code": "X-1"}), lambda: c.post("/api/setup", json={"station_name": "Z"}),
                 lambda: c.delete("/api/boards/DEMO-HILUX-01/refs"), lambda: c.post("/api/boards", json={"board_id": "Q"}),
                 lambda: c.post("/api/setup/key", json={"key": "k"})):
        r = call()
        assert r.status_code == 401 and r.get_json()["need"] == "pin"
    assert c.post("/api/start", json={"board_id": "DEMO-HILUX-01", "order_ref": "W234566"}).status_code == 200
    c.post("/api/cancel", json={})
    for _ in range(5):
        assert c.post("/api/engineer", json={"name": "JM", "pin": "0"}).status_code == 403
    r = c.post("/api/engineer", json={"name": "JM", "pin": "4321"})
    assert r.status_code == 429 and "Try again in" in r.get_json()["error"]


def test_changes_are_in_the_audit_log(web):
    st, cam, c = web
    c.post("/api/setup", json={"station_name": "LID-2"})
    c.post("/api/boards", json={"board_id": "NEW-9", "name": "New"})
    acts = json.dumps(c.get("/api/audit").get_json())
    assert "LID-2" in acts and "NEW-9" in acts


def test_ingest_key_is_never_shown_or_logged(web):
    st, cam, c = web
    st.s["export"]["webhook"]["url"] = "https://127.0.0.1:9/x"
    c.post("/api/setup/key", json={"key": "SECRET-KEY-123"})
    seen = b"".join(c.get(u).data for u in ("/api/setup", "/api/health", "/api/audit", "/setup", "/api/status"))
    assert b"SECRET-KEY-123" not in seen
    assert "SECRET-KEY-123" not in "".join(p.read_text(errors="ignore") for p in st.results_dir.parent.rglob("*.json*"))


def test_launch_from_production_controls_without_launch_id(web):
    st, cam, c = web
    html = c.get(f"/launch?order=W234566&model=DEMO-HILUX-01&operator=JM&return={NS}/app/site/hosting/scriptlet.nl%3Fscript%3D6078").data
    L = json.loads(re.search(rb"const LAUNCH = (.*?);\n", html).group(1))
    assert L["source"] == "Production Controls" and L["return_url"].startswith(NS)
    for bad in ("https://evil.app.netsuite.com.example/x", "javascript:alert(1)", "http://1234567.app.netsuite.com/x"):
        html = c.get("/launch", query_string={"order": "W234566", "return": bad}).data
        assert json.loads(re.search(rb"const LAUNCH = (.*?);\n", html).group(1))["return_url"] == ""


def test_placeholder_model_is_ignored_and_explained(web):
    st, cam, c = web
    st.s["no_model_values"] = ["No WO entered"]
    html = c.get("/launch?order=W234566&model=No+WO+entered").data
    L = json.loads(re.search(rb"const LAUNCH = (.*?);\n", html).group(1))
    assert L["model"] == "" and L["note"]


@pytest.mark.parametrize("url", ["/", "/teach", "/log", "/setup", "/label/DEMO-HILUX-01"])
def test_pages_open(web, url):
    st, cam, c = web
    r = c.get(url)
    assert r.status_code == 200 and b"Utemaster_Wordmark_Primary_White.svg" in r.data


def test_health_explains_what_isnt_right(web):
    st, cam, c = web
    cam.lost = True
    c.post("/api/preview", json={"on": True})
    rows = c.get("/api/health").get_json()["checks"]
    bad = [r for r in rows if r["ok"] is False]
    assert bad and all(r["why"] and r["do"] for r in bad)


# ---------------------------------------------------------------- boards on every station
def test_board_taught_on_one_station_reaches_the_other(tmp_path):
    share = tmp_path / "share"
    share.mkdir()
    a, _ = make(tmp_path, "S1")
    b, _ = make(tmp_path / "b" if (tmp_path / "b").mkdir() is None else tmp_path, "S2")
    b.s["boards_dir"] = str(tmp_path / "empty")
    (tmp_path / "empty").mkdir()
    b.lib = BoardLibrary(tmp_path / "empty")
    a.s["shared_dir"] = b.s["shared_dir"] = str(share)
    sa, sb = Shared(a), Shared(b)
    assert sa.sync()["out"] == 1 and sb.sync()["in"] == 1
    assert b.lib.get("DEMO-HILUX-01").taught
    bd = b.lib.get("DEMO-HILUX-01"); bd.name = "Renamed on S2"; bd.save("AB")
    assert sb.sync()["out"] == 1 and sa.sync()["in"] == 1
    assert a.lib.get("DEMO-HILUX-01").name == "Renamed on S2"
    assert sa.sync() == {"in": 0, "out": 0} and list((tmp_path / "boards" / "DEMO-HILUX-01" / "history").glob("*.json"))
    z = sa.backup()
    import zipfile
    names = zipfile.ZipFile(z).namelist()
    assert "results/order_log.db" in names and "boards/DEMO-HILUX-01/board.json" in names


def test_missing_share_is_explained_and_harmless(tmp_path):
    st, _ = make(tmp_path, shared_dir=str(tmp_path / "gone"))
    s = Shared(st)
    assert s.sync() == {"in": 0, "out": 0} and "can't be reached" in s.error


# ---------------------------------------------------------------- past photos
def test_archive_lists_and_tries_past_photos(web, tmp_path):
    st, cam, c = web
    r = c.get("/api/archive")
    assert r.status_code == 400 and "Setup" in r.get_json()["error"]     # no folder picked yet: says where to pick it
    r = c.post("/api/boards/DEMO-HILUX-01/try", data={"photo": [
        (io.BytesIO(jpg(hand(demo.kitted(BARE))[0])), "good.jpg"), (io.BytesIO(jpg(hand(demo.kitted(BARE, seal=False), 2)[0])), "bad.jpg"),
        (io.BytesIO(jpg(hand(demo.kitted(demo.bare_board(99)), 3)[0])), "other.jpg")]}).get_json()
    assert [x["passed"] for x in r["rows"]] == [True, False, False] and r["passed"] == 1
    assert "Door" in r["rows"][1]["reasons"][0]["what"] or "seal" in r["rows"][1]["reasons"][0]["what"]
    assert all(x["reasons"][0]["why"] for x in r["rows"][1:])
    assert st.log.query() == []                                    # nothing recorded
    assert c.get("/api/archive/photo?p=../../station.json").status_code in (400, 403, 404)


def test_board_from_a_squared_up_phone_photo(web):
    st, cam, c = web
    c.post("/api/boards", json={"board_id": "PHONE-1"})
    for kind, img in (("empty", BARE), ("ref", demo.kitted(BARE))):
        photo, corners = hand(img, 4)
        r = c.post("/api/boards/PHONE-1/from-photo", data={"photo": (io.BytesIO(jpg(photo)), "p.jpg"), "kind": kind,
                                                           "corners": ";".join(f"{x},{y}" for x, y in corners)})
        assert r.status_code == 200, r.get_json()
    b = st.lib.get("PHONE-1")
    assert b.empty_image and len(b.reference_images) == 1


# ---------------------------------------------------------------- phone
@pytest.fixture()
def phone(tmp_path):
    st, cam = make(tmp_path)
    ph = Phone(st)
    c = ph.app().test_client()
    yield st, ph, c
    st.cancel()


BASE = {"base_url": "https://192.168.1.20:8443"}


def test_phone_must_be_paired(phone):
    st, ph, c = phone
    assert c.get("/", **BASE).status_code == 401 and c.get("/api/boards", **BASE).status_code == 401
    assert c.get("/p/wrong-token", **BASE).status_code == 401
    c.get(f"/p/{ph.token()}", **BASE)
    assert c.get("/api/boards", **BASE).status_code == 200
    ph.token(new=True)
    assert c.get("/api/boards", **BASE).status_code == 401


def test_phone_photo_pass_fail_and_why(phone):
    st, ph, c = phone
    c.get(f"/p/{ph.token()}", **BASE)

    def check(img, **f):
        return c.post("/api/check", data={"order": "W234566", "operator": "JM", "photo": (io.BytesIO(jpg(img)), "p.jpg"), **f}, **BASE)
    ok = check(hand(demo.kitted(BARE), 5)[0]).get_json()
    assert ok["passed"] and ok["board_id"] == "DEMO-HILUX-01" and ok["record_id"]
    no = check(hand(demo.kitted(BARE, seal=False, bolts=4), 6)[0]).get_json()
    assert not no["passed"] and all(r["what"] and r["why"] and r["do"] for r in no["reasons"]) and len(no["reasons"]) == 2
    junk = check(np.full((1080, 1920, 3), 90, np.uint8))
    assert junk.status_code == 400 and "corners" in junk.get_json()["error"]
    assert check(hand(demo.kitted(BARE), 5)[0], order="hello").status_code == 400
    assert {r["station"] for r in st.log.query()} == {"CANOPY-1-PHONE"} and len(st.log.query()) == 2


def test_phone_live_view_needs_several_pictures(phone):
    st, ph, c = phone
    c.get(f"/p/{ph.token()}", **BASE)
    got = []
    for i in range(8):
        r = c.post("/api/live", data={"order": "W234566", "operator": "JM", "board_id": "DEMO-HILUX-01", "session": "s1", "auto": "1",
                                      "photo": (io.BytesIO(jpg(hand(demo.kitted(BARE), 20 + i, 1280, 720)[0])), "l.jpg")}, **BASE).get_json()
        got.append(r)
        if r.get("record_id"):
            break
    assert len(got) >= 2 and got[-1]["passed"] and got[-1]["record_id"] and len(st.log.query()) == 1
