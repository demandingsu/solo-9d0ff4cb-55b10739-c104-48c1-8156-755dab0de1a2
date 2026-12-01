"""路由与应用装配。"""

from __future__ import annotations

import json
import secrets
import sqlite3
from contextlib import asynccontextmanager
from typing import Iterator

from fastapi import APIRouter, Depends, FastAPI, HTTPException

from .db import connect, init_db, read_snapshot, transaction
from .logic import build_items, total_duration
from .models import (
    DispatchOut,
    PlaylistCreate,
    PlaylistItemOut,
    PlaylistOut,
    RecallCreate,
    RecallOut,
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
        row = tx.execute(
            "SELECT * FROM dispatches WHERE delivery_no=?", (delivery_no,)
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="下发单号不存在")
        items_rows = tx.execute(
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
            mute_spans=json.loads(item["mute_spans"]),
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


app.include_router(router)


@app.get("/healthz", tags=["meta"])
def healthz():
    return {"status": "ok"}
