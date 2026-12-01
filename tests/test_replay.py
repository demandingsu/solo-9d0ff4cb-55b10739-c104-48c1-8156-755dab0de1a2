"""自测：部分撤播、时间线保持、快照回查、并发一致性。"""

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
    # lifespan 会用同一 REPLAY_DB 再执行一次建表（幂等），各请求自开连接。
    with TestClient(mainmod.app) as tc:
        yield tc


def _seed(client):
    assert client.post("/api/recordings", json={
        "id": "REC-A", "title": "访谈上", "duration_ms": 60000
    }).status_code == 201
    assert client.post("/api/recordings", json={
        "id": "REC-B", "title": "访谈下", "duration_ms": 40000
    }).status_code == 201


def _make_playlist(client, no="PL-1"):
    return client.post("/api/playlists", json={
        "playlist_no": no,
        "title": "第 42 期",
        "items": [
            # 同一段录音在单内出现两次
            {"recording_id": "REC-A", "start_ms": 1000, "end_ms": 11000},
            {"recording_id": "REC-B", "start_ms": 0, "end_ms": 40000},
            {"recording_id": "REC-A", "start_ms": 20000, "end_ms": 30000},
        ],
    })


def test_invalid_inputs_rejected(client):
    _seed(client)
    # 区间越界 / 倒置 / 未知录音
    assert client.post("/api/recalls", json={
        "recording_id": "REC-A", "start_ms": 1000, "end_ms": 70000
    }).status_code == 422
    assert client.post("/api/recalls", json={
        "recording_id": "REC-A", "start_ms": 5000, "end_ms": 5000
    }).status_code == 422
    assert client.post("/api/recalls", json={
        "recording_id": "NOPE", "start_ms": 0, "end_ms": 1000
    }).status_code == 404
    assert client.post("/api/playlists", json={
        "playlist_no": "PL-X", "title": "x",
        "items": [{"recording_id": "NOPE", "start_ms": 0, "end_ms": 1000}],
    }).status_code == 422
    # 单号冲突
    _make_playlist(client)
    assert _make_playlist(client).status_code == 409
    # 重复确认 / 未知单号
    rc = client.post("/api/recalls", json={
        "recording_id": "REC-A", "start_ms": 0, "end_ms": 1000
    }).json()
    assert client.post(f"/api/recalls/{rc['id']}/confirm").status_code == 200
    assert client.post(f"/api/recalls/{rc['id']}/confirm").status_code == 409
    assert client.get("/api/dispatches/NOPE").status_code == 404
    assert client.post("/api/playlists/NOPE/dispatch").status_code == 404


def test_pending_recall_does_not_affect_dispatch(client):
    _seed(client)
    _make_playlist(client)
    rc = client.post("/api/recalls", json={
        "recording_id": "REC-A", "start_ms": 1000, "end_ms": 5000
    }).json()
    d = client.post("/api/playlists/PL-1/dispatch").json()
    assert d["items"][0]["muted"] is False  # 未确认不生效


def test_partial_recall_mutes_only_overlap(client):
    _seed(client)
    resp = _make_playlist(client)
    assert resp.status_code == 201, resp.text
    playlist = resp.json()
    # 撤播前取单：无静音，时间线连续
    d0 = client.post("/api/playlists/PL-1/dispatch").json()
    assert all(not it["muted"] for it in d0["items"])
    assert [it["timeline_start_ms"] for it in d0["items"]] == [0, 10000, 50000]
    assert d0["total_duration_ms"] == 60000

    # 撤播 REC-A 的 [5000, 7000)：与第 0 项相交 5000..7000，第 2 项(20000起)不相交
    rc = client.post("/api/recalls", json={
        "recording_id": "REC-A", "start_ms": 5000, "end_ms": 7000,
        "reason": "口误"
    })
    assert rc.status_code == 202, rc.text
    recall_id = rc.json()["id"]
    assert rc.json()["status"] == "pending"
    # 确认前，播放单仍是撤播前
    before = client.get("/api/playlists/PL-1").json()
    assert all(not it["muted"] for it in before["items"])

    assert client.post(f"/api/recalls/{recall_id}/confirm").status_code == 200

    after = client.get("/api/playlists/PL-1").json()
    it0 = after["items"][0]
    assert it0["muted"] is True
    assert it0["mute_spans"] == [
        {"start_ms": 5000, "end_ms": 7000, "offset_ms": 4000, "duration_ms": 2000}
    ]
    assert it0["duration_ms"] == 10000
    assert after["items"][2]["muted"] is False
    # 后续片段仍按原定时间开播：条目时长一律不变
    assert [it["timeline_start_ms"] for it in after["items"]] == [0, 10000, 50000]
    assert after["total_duration_ms"] == 60000
    assert all(it["duration_ms"] == it["end_ms"] - it["start_ms"]
               for it in after["items"])


def test_full_recall_and_shared_recording(client):
    _seed(client)
    _make_playlist(client)
    rc = client.post("/api/recalls", json={
        "recording_id": "REC-B", "start_ms": 0, "end_ms": 40000
    })
    client.post(f"/api/recalls/{rc.json()['id']}/confirm")
    out = client.get("/api/playlists/PL-1").json()
    it1 = out["items"][1]
    assert it1["fully_muted"] is True
    assert it1["duration_ms"] == 40000
    # 时间线不变
    assert [it["timeline_start_ms"] for it in out["items"]] == [0, 10000, 50000]


def test_dispatch_snapshot_unchanged_after_recall(client):
    _seed(client)
    _make_playlist(client)
    d = client.post("/api/playlists/PL-1/dispatch").json()
    assert d["items"][0]["muted"] is False
    rc = client.post("/api/recalls", json={
        "recording_id": "REC-A", "start_ms": 1000, "end_ms": 3000
    })
    client.post(f"/api/recalls/{rc.json()['id']}/confirm")
    again = client.get(f"/api/dispatches/{d['delivery_no']}")
    assert again.status_code == 200
    assert again.json() == d  # 已下发内容不随后续撤播变化
    # 新取单则是撤播后状态
    d2 = client.post("/api/playlists/PL-1/dispatch").json()
    assert d2["items"][0]["muted"] is True
    assert d2["delivery_no"] != d["delivery_no"]


def test_concurrent_dispatch_and_confirm(client):
    """并发撤播确认与取单：每张单须整体为撤播前或撤播后状态。

    撤播区间同时压到 REC-A 的第 0、第 2 项，因此撤播前状态为
    [False, False, False]，撤播后为 [True, False, True]；
    若整单混入半旧半新（如 [True, False, False]）即判失败。
    """
    _seed(client)
    _make_playlist(client)
    rc = client.post("/api/recalls", json={
        "recording_id": "REC-A", "start_ms": 5000, "end_ms": 22000
    })
    recall_id = rc.json()["id"]

    dispatch_count = 8
    barrier = threading.Barrier(dispatch_count + 1)
    results: list[dict] = []
    errors: list[Exception] = []

    def do_dispatch():
        barrier.wait()
        try:
            r = client.post("/api/playlists/PL-1/dispatch")
            assert r.status_code == 200, r.text
            results.append(r.json())
        except Exception as exc:  # pragma: no cover - 用于定位失败
            errors.append(exc)

    def do_confirm():
        barrier.wait()
        try:
            r = client.post(f"/api/recalls/{recall_id}/confirm")
            assert r.status_code == 200, r.text
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=do_dispatch)
               for _ in range(dispatch_count)]
    threads.append(threading.Thread(target=do_confirm))
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    assert len(results) == dispatch_count
    for d in results:
        muted_flags = [it["muted"] for it in d["items"]]
        assert muted_flags in ([False, False, False], [True, False, True]), d
        # 不论哪种状态，时间线都必须保持原定开播时间
        assert [it["timeline_start_ms"] for it in d["items"]] == [0, 10000, 50000]
        # 全静音条目时长不变
        assert all(it["duration_ms"] == it["end_ms"] - it["start_ms"]
                   for it in d["items"])
        # 回查快照与当时下发一致
        assert client.get(f"/api/dispatches/{d['delivery_no']}").json() == d
    # 最后再来一张单，必为撤播后
    final = client.post("/api/playlists/PL-1/dispatch").json()
    assert [it["muted"] for it in final["items"]] == [True, False, True]
