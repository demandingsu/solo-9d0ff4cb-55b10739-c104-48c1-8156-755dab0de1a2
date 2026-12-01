"""回执受理、整份更正、拒收与实播统计。"""

from __future__ import annotations

import threading

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_file = tmp_path / "test.db"
    monkeypatch.setenv("REPLAY_DB", str(db_file))
    import app.db as dbmod
    import app.main as mainmod

    dbmod.init_db(str(db_file))
    with TestClient(mainmod.app) as tc:
        yield tc


def _seed(client):
    assert client.post("/api/recordings", json={
        "id": "REC-A", "title": "访谈上", "duration_ms": 60000
    }).status_code == 201
    assert client.post("/api/recordings", json={
        "id": "REC-B", "title": "访谈下", "duration_ms": 40000
    }).status_code == 201
    assert client.post("/api/playlists", json={
        "playlist_no": "PL-1",
        "title": "第 42 期",
        "items": [
            {"recording_id": "REC-A", "start_ms": 1000, "end_ms": 11000},
            {"recording_id": "REC-B", "start_ms": 0, "end_ms": 40000},
            {"recording_id": "REC-A", "start_ms": 20000, "end_ms": 30000},
        ],
    }).status_code == 201


def _dispatch(client, playlist_no="PL-1"):
    resp = client.post(f"/api/playlists/{playlist_no}/dispatch")
    assert resp.status_code == 200, resp.text
    return resp.json()


def _receipt(client, session_no, delivery_no, receipt_no, spans, expect=202):
    resp = client.post("/api/receipts", json={
        "session_no": session_no,
        "delivery_no": delivery_no,
        "receipt_no": receipt_no,
        "spans": [{"start_ms": s, "end_ms": e} for s, e in spans],
    })
    assert resp.status_code == expect, resp.text
    return resp.json()


def _playback(client, recording_id):
    resp = client.get(f"/api/recordings/{recording_id}/playback")
    assert resp.status_code == 200, resp.text
    return resp.json()


def _sessions(playback):
    """(场次, 单内位置, 时间线起点) -> 实播毫秒；场次合计单独在 session_played。"""
    out = {}
    for session in playback["sessions"]:
        for pos in session["positions"]:
            out[(session["session_no"], pos["position"],
                 pos["timeline_start_ms"])] = pos["played_ms"]
    return out


def _session_played(playback):
    return {s["session_no"]: s["played_ms"] for s in playback["sessions"]}


# ---- 受理与统计 ------------------------------------------------------------


def test_receipt_attributes_played_ms_to_recording(client):
    _seed(client)
    d = _dispatch(client)
    # 时间线：A 第 0 段 [0,10000)、B [10000,50000)、A 第 2 段 [50000,60000)
    r = _receipt(client, "S-1", d["delivery_no"], "RCP-1", [
        (0, 5000), (12000, 20000), (52000, 57000),
    ])
    assert r["revision"] == 1
    assert [(s["start_ms"], s["end_ms"]) for s in r["spans"]] == [
        (0, 5000), (12000, 20000), (52000, 57000)
    ]

    a = _playback(client, "REC-A")
    assert _sessions(a) == {
        ("S-1", 0, 0): 5000,
        ("S-1", 2, 50000): 5000,
    }
    assert a["total_ms"] == 10000
    b = _playback(client, "REC-B")
    assert _sessions(b) == {("S-1", 1, 10000): 8000}
    assert b["total_ms"] == 8000


def test_no_receipt_means_zero(client):
    _seed(client)
    d = _dispatch(client)
    assert d["total_duration_ms"] == 60000
    out = _playback(client, "REC-A")
    assert out == {"recording_id": "REC-A", "sessions": [], "total_ms": 0}
    listing = client.get("/api/playback").json()
    assert [(x["recording_id"], x["total_ms"]) for x in listing] == [
        ("REC-A", 0), ("REC-B", 0)
    ]


def test_span_crossing_item_boundary_split_by_item(client):
    _seed(client)
    d = _dispatch(client)
    _receipt(client, "S-1", d["delivery_no"], "RCP-1", [(9000, 12000)])
    a = _playback(client, "REC-A")
    b = _playback(client, "REC-B")
    assert _sessions(a) == {("S-1", 0, 0): 1000}
    assert _sessions(b) == {("S-1", 1, 10000): 2000}


def test_muted_region_not_counted(client):
    _seed(client)
    rc = client.post("/api/recalls", json={
        "recording_id": "REC-A", "start_ms": 1000, "end_ms": 3000
    }).json()
    client.post(f"/api/recalls/{rc['id']}/confirm")
    d = _dispatch(client)
    # 该单第 0 段 [1000,11000) 的头 2000ms 已被撤播成静音，偏移 [0,2000)。
    it0 = d["items"][0]
    assert it0["mute_spans"][0]["offset_ms"] == 0
    assert it0["mute_spans"][0]["duration_ms"] == 2000
    _receipt(client, "S-1", d["delivery_no"], "RCP-1", [(0, 10000)])
    assert _sessions(_playback(client, "REC-A")) == {("S-1", 0, 0): 8000}


def test_same_recording_in_two_positions_counted_separately(client):
    _seed(client)
    d = _dispatch(client)
    _receipt(client, "S-1", d["delivery_no"], "RCP-1", [(0, 9000), (50000, 60000)])
    a = _playback(client, "REC-A")
    assert a["total_ms"] == sum(s["played_ms"] for s in a["sessions"])
    assert [p["played_ms"] for p in a["sessions"][0]["positions"]] == [9000, 10000]
    assert a["total_ms"] == 19000


def test_same_recording_in_another_session_timed_separately(client):
    _seed(client)
    d1 = _dispatch(client)
    d2 = _dispatch(client)
    _receipt(client, "S-1", d1["delivery_no"], "RCP-1", [(0, 5000)])
    _receipt(client, "S-2", d2["delivery_no"], "RCP-2", [(0, 3000)])
    a = _playback(client, "REC-A")
    assert _sessions(a) == {
        ("S-1", 0, 0): 5000,
        ("S-2", 0, 0): 3000,
    }
    assert _session_played(a) == {"S-1": 5000, "S-2": 3000}
    assert a["total_ms"] == 8000


# ---- 场内首单 / 换单拒收 ----------------------------------------------------


def test_session_accepts_only_first_delivery(client):
    _seed(client)
    d1 = _dispatch(client)
    d2 = _dispatch(client)
    assert d1["delivery_no"] != d2["delivery_no"]
    _receipt(client, "S-1", d1["delivery_no"], "RCP-1", [(0, 5000)])
    # 换单报送 -> 退回，原回执与统计原样
    body = _receipt(client, "S-1", d2["delivery_no"], "RCP-2", [(0, 5000)], expect=409)
    assert "不接受换单" in body["detail"]
    # 同一回执号改成新下发单也不行
    _receipt(client, "S-1", d2["delivery_no"], "RCP-1", [(0, 5000)], expect=409)
    assert _sessions(_playback(client, "REC-A")) == {("S-1", 0, 0): 5000}
    # 另开场次可以用另一张单
    _receipt(client, "S-2", d2["delivery_no"], "RCP-9", [(0, 5000)])
    assert _sessions(_playback(client, "REC-A")) == {
        ("S-1", 0, 0): 5000, ("S-2", 0, 0): 5000,
    }


def test_correction_cannot_move_receipt_to_other_session(client):
    _seed(client)
    d1 = _dispatch(client)
    _receipt(client, "S-1", d1["delivery_no"], "RCP-1", [(0, 5000)])
    body = _receipt(client, "S-2", d1["delivery_no"], "RCP-1", [(0, 5000)], expect=409)
    assert "原回执照旧" in body["detail"]
    # S-2 尚未绑定，仍可正常使用
    _receipt(client, "S-2", d1["delivery_no"], "RCP-2", [(0, 5000)])
    assert _sessions(_playback(client, "REC-A")) == {
        ("S-1", 0, 0): 5000, ("S-2", 0, 0): 5000,
    }


# ---- 整份更正 --------------------------------------------------------------


def test_correction_replaces_spans_wholesale(client):
    _seed(client)
    d = _dispatch(client)
    _receipt(client, "S-1", d["delivery_no"], "RCP-1", [
        (0, 5000), (12000, 20000), (52000, 57000),
    ])
    assert _playback(client, "REC-B")["total_ms"] == 8000

    # 同回执号重报：整份换成两段，B 的 8 秒被更正掉；多报一段时长也不累加。
    r = _receipt(client, "S-1", d["delivery_no"], "RCP-1", [
        (0, 5000), (52000, 57000),
    ])
    assert r["revision"] == 2
    assert [(s["start_ms"], s["end_ms"]) for s in r["spans"]] == [
        (0, 5000), (52000, 57000)
    ]
    assert _playback(client, "REC-B")["total_ms"] == 0
    a = _playback(client, "REC-A")
    assert a["total_ms"] == 10000

    # 再更正一次：区间变长，旧值不该残留
    _receipt(client, "S-1", d["delivery_no"], "RCP-1", [(0, 9000)])
    assert _playback(client, "REC-A")["total_ms"] == 9000


def test_correction_with_empty_spans_clears_playback(client):
    _seed(client)
    d = _dispatch(client)
    _receipt(client, "S-1", d["delivery_no"], "RCP-1", [(0, 5000)])
    r = _receipt(client, "S-1", d["delivery_no"], "RCP-1", [])
    assert r["revision"] == 2
    assert r["spans"] == []
    assert _playback(client, "REC-A")["total_ms"] == 0


def test_overlapping_receipts_in_same_session_counted_once(client):
    _seed(client)
    d = _dispatch(client)
    _receipt(client, "S-1", d["delivery_no"], "RCP-1", [(0, 5000)])
    _receipt(client, "S-1", d["delivery_no"], "RCP-2", [(3000, 6000)])
    # 并集 [0,6000)，不是 5000+3000
    a = _playback(client, "REC-A")
    assert _sessions(a) == {("S-1", 0, 0): 6000}
    assert _session_played(a) == {"S-1": 6000}
    assert a["total_ms"] == 6000

    # 更正其中一份为不相交区间后，并集变小
    _receipt(client, "S-1", d["delivery_no"], "RCP-2", [(6000, 7000)])
    assert _sessions(_playback(client, "REC-A")) == {("S-1", 0, 0): 6000}
    _receipt(client, "S-1", d["delivery_no"], "RCP-2", [(5000, 6000)])
    assert _sessions(_playback(client, "REC-A")) == {("S-1", 0, 0): 6000}
    _receipt(client, "S-1", d["delivery_no"], "RCP-1", [(0, 2000)])
    assert _sessions(_playback(client, "REC-A")) == {("S-1", 0, 0): 3000}


# ---- 拒收 -----------------------------------------------------------------


def test_out_of_range_span_rejected_and_original_kept(client):
    _seed(client)
    d = _dispatch(client)  # 总时长 60000
    _receipt(client, "S-1", d["delivery_no"], "RCP-1", [(0, 5000)])
    body = _receipt(
        client, "S-1", d["delivery_no"], "RCP-1", [(0, 61000)], expect=409
    )
    assert "超出下发单总时长 60000ms" in body["detail"]
    # 原回执照旧：统计不变（没有单条回执查询接口，用实播数间接核对）
    assert _playback(client, "REC-A")["total_ms"] == 5000
    # 随后的合法更正生效，revision 只按被受理的报送递增
    r = _receipt(client, "S-1", d["delivery_no"], "RCP-1", [(0, 5000)])
    assert r["revision"] == 2
    assert r["spans"] == [{"start_ms": 0, "end_ms": 5000}]


def test_bad_span_shape_rejected_by_validation(client):
    _seed(client)
    d = _dispatch(client)
    for bad in ([(5000, 5000)], [(-1, 1000)]):
        resp = client.post("/api/receipts", json={
            "session_no": "S-1", "delivery_no": d["delivery_no"],
            "receipt_no": "RCP-1",
            "spans": [{"start_ms": s, "end_ms": e} for s, e in bad],
        })
        assert resp.status_code == 422, resp.text
    assert _playback(client, "REC-A")["total_ms"] == 0
    # 未知下发单
    resp = client.post("/api/receipts", json={
        "session_no": "S-1", "delivery_no": "NOPE", "receipt_no": "RCP-1",
        "spans": [],
    })
    assert resp.status_code == 404


# ---- 更正期间查询的整份一致 ------------------------------------------------


def test_metrics_total_matches_detail_sum(client):
    _seed(client)
    d = _dispatch(client)
    _receipt(client, "S-1", d["delivery_no"], "RCP-1", [(0, 5000), (12000, 20000)])
    for rid in ("REC-A", "REC-B"):
        out = _playback(client, rid)
        assert out["total_ms"] == sum(s["played_ms"] for s in out["sessions"])
    listing = client.get("/api/playback").json()
    for out in listing:
        assert out["total_ms"] == sum(s["played_ms"] for s in out["sessions"])


def test_query_during_correction_sees_whole_old_or_new_state(client):
    """更正与查询并发：结果只能是整份旧值或整份新值。"""
    _seed(client)
    d = _dispatch(client)
    old = [(0, 5000)]
    new = [(0, 9000), (52000, 57000)]
    _receipt(client, "S-1", d["delivery_no"], "RCP-1", old)

    stop = threading.Event()
    errors: list[Exception] = []

    def correct():
        toggle = False
        try:
            while not stop.is_set():
                _receipt(
                    client, "S-1", d["delivery_no"], "RCP-1",
                    new if toggle else old,
                )
                toggle = not toggle
        except Exception as exc:  # pragma: no cover - 用于定位失败
            errors.append(exc)

    reader_results: list[dict] = []

    def read():
        try:
            for _ in range(60):
                reader_results.append(_playback(client, "REC-A"))
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    t_correct = threading.Thread(target=correct)
    threads = [threading.Thread(target=read) for _ in range(4)]
    t_correct.start()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    stop.set()
    t_correct.join()

    assert not errors
    allowed_totals = {5000, 14000}
    for out in reader_results:
        assert out["total_ms"] == sum(s["played_ms"] for s in out["sessions"])
        assert out["total_ms"] in allowed_totals, out
        if out["total_ms"] == 5000:
            assert _sessions(out) == {("S-1", 0, 0): 5000}
        else:
            assert _sessions(out) == {
                ("S-1", 0, 0): 9000, ("S-1", 2, 50000): 5000,
            }
