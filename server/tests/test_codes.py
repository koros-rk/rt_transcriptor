"""Short codes of recordings: every recording has one (older ones get one at start), people send
it to the bot and agents find the recording by it; only the owner's recordings are found."""
import sqlite3

import pytest

from rt_server import recordings as R
from rt_server.recordings import RecError, RecordingStore


def test_new_and_older_recordings_get_codes(tmp_path):
    db = tmp_path / "jobs.sqlite"
    s = RecordingStore(db, tmp_path / "recs")
    a = s.create_upload("ann@example.com", "a")
    b = s.create("ann@example.com", "meet", None, {}, {})
    assert R.norm_code(a["code"]) == a["code"] and a["code"] != b["code"]
    with sqlite3.connect(db) as c:  # as before the codes: a recording without one
        c.execute("update recordings set code=null where id=?", (a["id"],))
    again = RecordingStore(db, tmp_path / "recs")
    code = again.get(a["id"])["code"]
    assert R.norm_code(code) == code and code != b["code"] and again.get(b["id"])["code"] == b["code"]


def test_lookup_forgives_case_hash_and_dash_but_not_owners(tmp_path):
    s = RecordingStore(tmp_path / "jobs.sqlite", tmp_path / "recs")
    rec = s.create_upload("ann@example.com", "a")
    code = rec["code"]
    for spelled in (code, code.lower(), "#" + code, f"{code[:3]}-{code[3:]}"):
        assert s.by_code(spelled, "ann@example.com")["id"] == rec["id"]
    for user, spelled in (("bob@example.com", code), ("ann@example.com", "ZZZZZZ"), ("ann@example.com", "x"),
                          ("ann@example.com", "OOOOOO")):  # O is not a code letter
        with pytest.raises(RecError) as e:
            s.by_code(spelled, user)
        assert e.value.status == 404
    s.mark_deleting(rec["id"])
    with pytest.raises(RecError):
        s.by_code(code, "ann@example.com")


def test_codes_avoid_look_alike_characters():
    assert not set("01ILO") & set(R.CODE_CHARS)
    assert R.norm_code("k7q-2mx") == "K7Q2MX" and R.norm_code("K7Q2M") is None
