"""路由与应用装配。"""

from __future__ import annotations

import json
import secrets
import sqlite3
from contextlib import asynccontextmanager
from typing import Iterator

from fastapi import APIRouter, Depends, FastAPI, HTTPException

from .db import connect, init_db, read_snapshot, transaction
from .logic import build_items, build_metrics, parse_json_list, total_duration
from .models import (
    DispatchOut,
    PlaybackOut,
    PlaybackSessionOut,
    PlaylistCreate,
    PlaylistItemOut,
    PlaylistOut,
    RecallCreate,
    RecallOut,
    ReceiptIn,
    ReceiptOut,
    ReceiptSpan,
    RecordingCreate,
    RecordingOut,
)


def get_db() -> Iterator[sqlite3.Connection]:
    """每个请求独占一条连接；SQLite WAL + busy_timeout 负责跨连接串行写。"""
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="社区电台重播单编排服务",
    description=(
        "给播放器发放重播单：按顺序列出录音编号与要播的毫秒区间；"
        "编辑可撤播录音中的一段，确认撤播后取单会将每处重叠换成等长静音，"
        "后续片段仍按原定时间开播。已下发的单可凭下发单号回查当时内容。"
    ),
    version="1.0.0",
    lifespan=lifespan,
)

router = APIRouter(prefix="/api", tags=["replay"])


def _load_playlist_items(
    conn: sqlite3.Connection, playlist_id: int
) -> list[dict]:
    rows = conn.execute(
        """
        SELECT i.position, i.recording_id, i.start_ms, i.end_ms,
               r.title AS recording_title
        FROM playlist_items i
        JOIN recordings r ON r.id = i.recording_id
        WHERE i.playlist_id = ?
        ORDER BY i.position
        """,
        (playlist_id,),
    ).fetchall()
    return [dict(row) for row in rows]


def _confirmed_recall_spans(
    conn: sqlite3.Connection
) -> dict[str, list[tuple[int, int]]]:
    rows = conn.execute(
        "SELECT recording_id, start_ms, end_ms FROM recalls WHERE status='confirmed'"
    ).fetchall()
    spans: dict[str, list[tuple[int, int]]] = {}
    for row in rows:
        spans.setdefault(row["recording_id"], []).append(
            (row["start_ms"], row["end_ms"])
        )
    return spans


def _render_playlist(
    conn: sqlite3.Connection, playlist_row: sqlite3.Row
) -> PlaylistOut:
    items = build_items(
        _load_playlist_items(conn, playlist_row["id"]),
        _confirmed_recall_spans(conn),
    )
    return PlaylistOut(
        playlist_no=playlist_row["playlist_no"],
        title=playlist_row["title"],
        created_at=playlist_row["created_at"],
        total_duration_ms=total_duration(items),
        items=[PlaylistItemOut(**item) for item in items],
    )


@router.post("/recordings", response_model=RecordingOut, status_code=201)
def create_recording(
    body: RecordingCreate, conn: sqlite3.Connection = Depends(get_db)
):
    try:
        with transaction(conn) as tx:
            tx.execute(
                "INSERT INTO recordings (id, title, duration_ms) VALUES (?,?,?)",
                (body.id, body.title, body.duration_ms),
            )
    except sqlite3.IntegrityError as exc:
        raise HTTPException(status_code=409, detail=f"录音已存在或非法: {exc}") from exc
    return RecordingOut(**body.model_dump())


@router.get("/recordings", response_model=list[RecordingOut])
def list_recordings(conn: sqlite3.Connection = Depends(get_db)):
    rows = conn.execute(
        "SELECT id, title, duration_ms FROM recordings ORDER BY id"
    ).fetchall()
    return [RecordingOut(**dict(row)) for row in rows]


# ---- 撤播 ------------------------------------------------------------------


@router.post("/recalls", response_model=RecallOut, status_code=202)
def create_recall(body: RecallCreate, conn: sqlite3.Connection = Depends(get_db)):
    """编辑发起撤播申请；需再调用确认接口才生效。"""
    row = conn.execute(
        "SELECT id, title, duration_ms FROM recordings WHERE id=?",
        (body.recording_id,),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="录音不存在")
    if body.end_ms > row["duration_ms"]:
        raise HTTPException(
            status_code=422,
            detail=f"撤播区间超出录音时长 {row['duration_ms']}ms",
        )
    with transaction(conn) as tx:
        cur = tx.execute(
            "INSERT INTO recalls (recording_id, start_ms, end_ms, reason, status)"
            " VALUES (?,?,?,?,'pending')",
            (body.recording_id, body.start_ms, body.end_ms, body.reason),
        )
    created = conn.execute(
        "SELECT * FROM recalls WHERE id=?", (cur.lastrowid,)
    ).fetchone()
    return RecallOut(**dict(created))


@router.post("/recalls/{recall_id}/confirm", response_model=RecallOut)
def confirm_recall(recall_id: int, conn: sqlite3.Connection = Depends(get_db)):
    """撤播确认。确认后所有后续取单都按该录音的撤播区间生成静音。"""
    with transaction(conn) as tx:
        row = tx.execute(
            "SELECT * FROM recalls WHERE id=?", (recall_id,)
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="撤播申请不存在")
        if row["status"] != "pending":
            raise HTTPException(
                status_code=409,
                detail=f"撤播申请当前状态为 {row['status']}，不能确认",
            )
        tx.execute(
            "UPDATE recalls SET status='confirmed',"
            " confirmed_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=?",
            (recall_id,),
        )
        updated = tx.execute(
            "SELECT * FROM recalls WHERE id=?", (recall_id,)
        ).fetchone()
    return RecallOut(**dict(updated))


@router.get("/recalls", response_model=list[RecallOut])
def list_recalls(conn: sqlite3.Connection = Depends(get_db)):
    rows = conn.execute("SELECT * FROM recalls ORDER BY id").fetchall()
    return [RecallOut(**dict(row)) for row in rows]


# ---- 播放单 ----------------------------------------------------------------


@router.post("/playlists", response_model=PlaylistOut, status_code=201)
def create_playlist(body: PlaylistCreate, conn: sqlite3.Connection = Depends(get_db)):
    """编排一张重播单：原标题 + 按序片段。"""
    try:
        with transaction(conn) as tx:
            known = {
                r["id"]: r["duration_ms"]
                for r in tx.execute(
                    "SELECT id, duration_ms FROM recordings"
                ).fetchall()
            }
            for idx, item in enumerate(body.items):
                if item.recording_id not in known:
                    raise HTTPException(
                        status_code=422,
                        detail=f"第 {idx} 项录音 {item.recording_id} 不存在",
                    )
                if item.end_ms > known[item.recording_id]:
                    raise HTTPException(
                        status_code=422,
                        detail=(
                            f"第 {idx} 项区间超出录音时长 "
                            f"{known[item.recording_id]}ms"
                        ),
                    )
            cur = tx.execute(
                "INSERT INTO playlists (playlist_no, title) VALUES (?,?)",
                (body.playlist_no, body.title),
            )
            playlist_id = cur.lastrowid
            for idx, item in enumerate(body.items):
                tx.execute(
                    """
                    INSERT INTO playlist_items
                        (playlist_id, position, recording_id, start_ms, end_ms)
                    VALUES (?,?,?,?,?)
                    """,
                    (playlist_id, idx, item.recording_id, item.start_ms, item.end_ms),
                )
    except sqlite3.IntegrityError as exc:
        raise HTTPException(status_code=409, detail=f"单号冲突或内容非法: {exc}") from exc

    with read_snapshot(conn) as tx:
        row = tx.execute(
            "SELECT * FROM playlists WHERE id=?", (playlist_id,)
        ).fetchone()
        return _render_playlist(tx, row)


@router.get("/playlists", response_model=list[dict])
def list_playlists(conn: sqlite3.Connection = Depends(get_db)):
    rows = conn.execute(
        "SELECT playlist_no, title, created_at FROM playlists ORDER BY id"
    ).fetchall()
    return [dict(row) for row in rows]


@router.get("/playlists/{playlist_no}", response_model=PlaylistOut)
def get_playlist(playlist_no: str, conn: sqlite3.Connection = Depends(get_db)):
    with read_snapshot(conn) as tx:
        row = tx.execute(
            "SELECT * FROM playlists WHERE playlist_no=?", (playlist_no,)
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="播放单不存在")
        return _render_playlist(tx, row)


# ---- 取单 / 回查 ------------------------------------------------------------


@router.post("/playlists/{playlist_no}/dispatch", response_model=DispatchOut)
def dispatch_playlist(playlist_no: str, conn: sqlite3.Connection = Depends(get_db)):
    """取单：在单个写事务内冻结整单内容，下发后凭单号可回查。

    事务用 BEGIN IMMEDIATE，与撤播确认串行化：整张单只会是撤播前
    或撤播后的同一状态，不会出现半旧半新的混合快照。
    """
    try:
        with transaction(conn) as tx:
            row = tx.execute(
                "SELECT * FROM playlists WHERE playlist_no=?", (playlist_no,)
            ).fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="播放单不存在")
            items = build_items(
                _load_playlist_items(tx, row["id"]),
                _confirmed_recall_spans(tx),
            )
            delivery_no = "DLV-" + secrets.token_hex(8).upper()
            cur = tx.execute(
                """
                INSERT INTO dispatches
                    (delivery_no, playlist_id, playlist_no, playlist_title)
                VALUES (?,?,?,?)
                """,
                (delivery_no, row["id"], row["playlist_no"], row["title"]),
            )
            dispatch_id = cur.lastrowid
            for item in items:
                tx.execute(
                    """
                    INSERT INTO dispatch_items
                        (dispatch_id, position, recording_id, recording_title,
                         start_ms, end_ms, timeline_start_ms, duration_ms,
                         muted, fully_muted, mute_spans)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        dispatch_id,
                        item["position"],
                        item["recording_id"],
                        item["recording_title"],
                        item["start_ms"],
                        item["end_ms"],
                        item["timeline_start_ms"],
                        item["duration_ms"],
                        int(item["muted"]),
                        int(item["fully_muted"]),
                        json.dumps(item["mute_spans"], ensure_ascii=False),
                    ),
                )
    except HTTPException:
        raise
    except sqlite3.IntegrityError as exc:
        raise HTTPException(status_code=409, detail=f"取单失败: {exc}") from exc

    return get_dispatch(delivery_no, conn)


@router.get("/dispatches/{delivery_no}", response_model=DispatchOut)
def get_dispatch(delivery_no: str, conn: sqlite3.Connection = Depends(get_db)):
    """凭下发单号回查当时下发的整单内容（快照，不随之后撤播变化）。"""
    with read_snapshot(conn) as tx:
        return _load_dispatch(tx, delivery_no)


def _load_dispatch(conn: sqlite3.Connection, delivery_no: str) -> DispatchOut:
    row = conn.execute(
        "SELECT * FROM dispatches WHERE delivery_no=?", (delivery_no,)
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="下发单号不存在")
    items_rows = conn.execute(
        "SELECT * FROM dispatch_items WHERE dispatch_id=? ORDER BY position",
        (row["id"],),
    ).fetchall()
    items = [
        PlaylistItemOut(
            position=item["position"],
            recording_id=item["recording_id"],
            recording_title=item["recording_title"],
            start_ms=item["start_ms"],
            end_ms=item["end_ms"],
            timeline_start_ms=item["timeline_start_ms"],
            duration_ms=item["duration_ms"],
            muted=bool(item["muted"]),
            fully_muted=bool(item["fully_muted"]),
            mute_spans=parse_json_list(item["mute_spans"]),
        )
        for item in items_rows
    ]
    return DispatchOut(
        delivery_no=row["delivery_no"],
        playlist_no=row["playlist_no"],
        playlist_title=row["playlist_title"],
        generated_at=row["generated_at"],
        total_duration_ms=total_duration(items),
        items=items,
    )


# ---- 播放器回执 ------------------------------------------------------------


def _receipt_out(conn: sqlite3.Connection, receipt_no: str) -> ReceiptOut:
    row = conn.execute(
        "SELECT * FROM playback_receipts WHERE receipt_no=?", (receipt_no,)
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="回执不存在")
    spans = conn.execute(
        "SELECT start_ms, end_ms FROM receipt_spans WHERE receipt_no=?"
        " ORDER BY start_ms, end_ms",
        (receipt_no,),
    ).fetchall()
    return ReceiptOut(
        receipt_no=row["receipt_no"],
        session_no=row["session_no"],
        delivery_no=row["delivery_no"],
        revision=row["revision"],
        received_at=row["received_at"],
        updated_at=row["updated_at"],
        spans=[ReceiptSpan(**dict(span)) for span in spans],
    )


def _validate_receipt_spans(
    conn: sqlite3.Connection, delivery_no: str, spans: list[ReceiptSpan]
) -> None:
    dispatch = _load_dispatch(conn, delivery_no)
    total = dispatch.total_duration_ms
    for idx, span in enumerate(spans):
        if span.end_ms > total:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"第 {idx} 段区间 [{span.start_ms},{span.end_ms}) 超出下发单"
                    f"总时长 {total}ms，回执退回"
                ),
            )


@router.post("/receipts", response_model=ReceiptOut, status_code=202)
def submit_receipt(body: ReceiptIn, conn: sqlite3.Connection = Depends(get_db)):
    """接收播放器回执。

    - 同一场次只认首次受理的下发单；之后换单报送整份退回（409）。
    - 同一回执号再次报送即整份更正：用新区间整份替换旧区间，revision+1；
      换单、换场次或区间越界同样退回，原回执照旧。
    - 一次报送的单事务写入，更正前后的读取只会看到整份旧值或整份新值。
    """
    try:
        with transaction(conn) as tx:
            _validate_receipt_spans(tx, body.delivery_no, body.spans)

            bound = tx.execute(
                "SELECT delivery_no FROM session_dispatches WHERE session_no=?",
                (body.session_no,),
            ).fetchone()
            if bound is not None and bound["delivery_no"] != body.delivery_no:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"场次 {body.session_no} 已受理下发单 "
                        f"{bound['delivery_no']}，不接受换单 {body.delivery_no}"
                    ),
                )

            existing = tx.execute(
                "SELECT * FROM playback_receipts WHERE receipt_no=?",
                (body.receipt_no,),
            ).fetchone()
            if existing is not None:
                if (
                    existing["session_no"] != body.session_no
                    or existing["delivery_no"] != body.delivery_no
                ):
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            f"回执号 {body.receipt_no} 已属于场次 "
                            f"{existing['session_no']}/下发单 {existing['delivery_no']}，"
                            "不能改到别的场次或下发单，原回执照旧"
                        ),
                    )
                tx.execute(
                    "UPDATE playback_receipts SET revision=revision+1,"
                    " updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')"
                    " WHERE receipt_no=?",
                    (body.receipt_no,),
                )
                tx.execute(
                    "DELETE FROM receipt_spans WHERE receipt_no=?",
                    (body.receipt_no,),
                )
                revision = existing["revision"] + 1
            else:
                tx.execute(
                    "INSERT INTO playback_receipts"
                    " (receipt_no, session_no, delivery_no)"
                    " VALUES (?,?,?)",
                    (body.receipt_no, body.session_no, body.delivery_no),
                )
                if bound is None:
                    tx.execute(
                        "INSERT INTO session_dispatches (session_no, delivery_no)"
                        " VALUES (?,?)",
                        (body.session_no, body.delivery_no),
                    )
                revision = 1
            for span in body.spans:
                tx.execute(
                    "INSERT INTO receipt_spans (receipt_no, start_ms, end_ms)"
                    " VALUES (?,?,?)",
                    (body.receipt_no, span.start_ms, span.end_ms),
                )
            out = _receipt_out(tx, body.receipt_no)
    except HTTPException:
        raise
    except sqlite3.IntegrityError as exc:
        raise HTTPException(status_code=409, detail=f"回执非法: {exc}") from exc

    return out


# ---- 实播统计 --------------------------------------------------------------


def _load_metrics(
    conn: sqlite3.Connection,
) -> dict[str, dict]:
    """读取一张一致的已提交快照，算出全部录音的各场实播明细与合计。"""
    delivery_by_session = {
        row["session_no"]: row["delivery_no"]
        for row in conn.execute(
            "SELECT session_no, delivery_no FROM session_dispatches"
        ).fetchall()
    }
    receipt_rows = conn.execute(
        "SELECT receipt_no, session_no FROM playback_receipts"
    ).fetchall()
    session_by_receipt = {
        row["receipt_no"]: row["session_no"] for row in receipt_rows
    }
    spans_by_session: dict[str, list[tuple[int, int]]] = {}
    for row in conn.execute(
        "SELECT receipt_no, start_ms, end_ms FROM receipt_spans"
        " ORDER BY receipt_no, start_ms"
    ).fetchall():
        spans_by_session.setdefault(
            session_by_receipt[row["receipt_no"]], []
        ).append((row["start_ms"], row["end_ms"]))

    items_by_delivery: dict[str, list[dict]] = {}
    for delivery_no in delivery_by_session.values():
        if delivery_no in items_by_delivery:
            continue
        dispatch_row = conn.execute(
            "SELECT id FROM dispatches WHERE delivery_no=?", (delivery_no,)
        ).fetchone()
        items_by_delivery[delivery_no] = [
            {
                "position": item["position"],
                "recording_id": item["recording_id"],
                "timeline_start_ms": item["timeline_start_ms"],
                "duration_ms": item["duration_ms"],
                "mute_spans": parse_json_list(item["mute_spans"]),
            }
            for item in conn.execute(
                "SELECT * FROM dispatch_items WHERE dispatch_id=?"
                " ORDER BY position",
                (dispatch_row["id"],),
            ).fetchall()
        ]
    return build_metrics(
        spans_by_session, items_by_delivery, delivery_by_session
    )


def _playback_out(metrics: dict[str, dict], recording_id: str) -> PlaybackOut:
    entry = metrics.get(
        recording_id, {"sessions": [], "total_ms": 0}
    )
    return PlaybackOut(
        recording_id=recording_id,
        sessions=[PlaybackSessionOut(**s) for s in entry["sessions"]],
        total_ms=entry["total_ms"],
    )


@router.get("/recordings/{recording_id}/playback", response_model=PlaybackOut)
def get_playback(recording_id: str, conn: sqlite3.Connection = Depends(get_db)):
    """编辑按录音号查各场实播毫秒数与合计。

    明细与合计读自同一只读事务的同一 WAL 快照：更正提交前看到整份旧值，
    提交后看到整份新值，不会把两份状态拼在一起。
    """
    with read_snapshot(conn) as tx:
        rec = tx.execute(
            "SELECT id FROM recordings WHERE id=?", (recording_id,)
        ).fetchone()
        if rec is None:
            raise HTTPException(status_code=404, detail="录音不存在")
        metrics = _load_metrics(tx)
        return _playback_out(metrics, recording_id)


@router.get("/playback", response_model=list[PlaybackOut])
def list_playback(conn: sqlite3.Connection = Depends(get_db)):
    """全部录音的实播汇总（无回执的录音合计为 0）。"""
    with read_snapshot(conn) as tx:
        metrics = _load_metrics(tx)
        ids = [
            row["id"]
            for row in tx.execute(
                "SELECT id FROM recordings ORDER BY id"
            ).fetchall()
        ]
        return [_playback_out(metrics, recording_id) for recording_id in ids]


app.include_router(router)


@app.get("/healthz", tags=["meta"])
def healthz():
    return {"status": "ok"}
