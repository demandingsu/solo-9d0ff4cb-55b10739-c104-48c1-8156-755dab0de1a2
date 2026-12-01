"""撤播静音与回执实播计算（纯函数，方便单测）。

时间口径：
- 每个条目给出录音内的半开区间 [start_ms, end_ms)。
- 确认撤播的区间也在录音坐标下。
- 条目只把与之相交的部分换成等长静音；条目本身时长不变，
  因此后面片段在节目时间线上的开播时间不变。
- 回执的已播区间按节目时间线下发的计划条目计时：条目内被静音或超出
  条目时长的部分不算实播；同一场次内多份回执的区间先取并集，
  重叠时段只计一次，再按单内播出位置归到各录音。
"""

from __future__ import annotations

import json
from typing import Iterable


Span = tuple[int, int]


def merge_intervals(intervals: Iterable[Span]) -> list[Span]:
    """合并重叠或相邻的区间。"""
    ordered = sorted(intervals)
    merged: list[Span] = []
    for start, end in ordered:
        if start >= end:
            continue
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def audible_spans(
    item_spans: Iterable[Span], mute_spans: Iterable[Span], duration_ms: int
) -> list[Span]:
    """条目内可播部分：落在 [0, duration_ms) 内且不在静音区间中的节目时间线段。"""
    kept: list[Span] = []
    mute = merge_intervals(mute_spans)
    for start, end in merge_intervals(item_spans):
        start = max(start, 0)
        end = min(end, duration_ms)
        if start >= end:
            continue
        cursor = start
        for mute_start, mute_end in mute:
            if mute_end <= cursor:
                continue
            if mute_start >= end:
                break
            if mute_start > cursor:
                kept.append((cursor, mute_start))
            cursor = max(cursor, mute_end)
        if cursor < end:
            kept.append((cursor, end))
    return kept


def parse_json_list(raw: str | None) -> list:
    """解析数据库里存的 JSON 数组文本。"""
    if not raw:
        return []
    return json.loads(raw)


def item_mute_spans(
    item_start: int, item_end: int, recalls: Iterable[Span]
) -> list[Span]:
    """条目区间与撤播区间相交的部分，裁剪并合并。"""
    clipped = [
        (max(item_start, recall_start), min(item_end, recall_end))
        for recall_start, recall_end in recalls
    ]
    return merge_intervals(
        span for span in clipped if span[0] < span[1]
    )


def _item_bound(item: dict) -> Span:
    lo = int(item["timeline_start_ms"])
    return lo, lo + int(item["duration_ms"])


def compute_playback(
    spans_by_session: dict[str, list[Span]],
    items_by_delivery: dict[str, list[dict]],
    delivery_by_session: dict[str, str],
) -> list[dict]:
    """按场次汇总每张下发单内各条目的实播毫秒数。

    一个场次内把该场所有有效回执的节目时间线区间先合并：重叠时段只计
    一次（整份更正后旧回执已被替换，这里剩下的是更正后的回执并集）。
    再按首次受理的下发单逐条目裁出可播部分，静音段不计。

    明细的划分口径是“录音 + 场次 + 单内播出位置”，因此：
    - 同一条录音在一场里只播一处 -> 一条明细；
    - 同一条录音在同一张单里出现两处 -> 两条明细，分别计时；
    - 同一条录音在另一场播出 -> 另一场单独一条明细。

    - spans_by_session: 场次 -> 该场有效回执的节目时间线区间
    - items_by_delivery: 下发单号 -> 计划条目（含 timeline_start_ms /
      duration_ms / mute_spans / recording_id / position）
    - delivery_by_session: 场次 -> 首次受理的下发单号
    """
    rows: list[dict] = []
    for session_no, session_spans in spans_by_session.items():
        delivery_no = delivery_by_session[session_no]
        merged = merge_intervals(session_spans)
        for item in items_by_delivery[delivery_no]:
            lo, hi = _item_bound(item)
            duration_ms = hi - lo
            # 换算成条目内偏移：先裁到 [lo, hi)，再平移 lo。
            item_spans = [
                (max(span_start, lo) - lo, min(span_end, hi) - lo)
                for span_start, span_end in merged
                if max(span_start, lo) < min(span_end, hi)
            ]
            # 静音段以条目内偏移给出；落在静音里的回执时间不计实播。
            mute_offsets = [
                (int(m["offset_ms"]), int(m["offset_ms"]) + int(m["duration_ms"]))
                for m in (item.get("mute_spans") or [])
            ]
            kept = audible_spans(item_spans, mute_offsets, duration_ms)
            played = sum(end - start for start, end in kept)
            if played <= 0:
                continue
            rows.append(
                {
                    "recording_id": item["recording_id"],
                    "session_no": session_no,
                    "delivery_no": delivery_no,
                    "position": int(item["position"]),
                    "timeline_start_ms": lo,
                    "played_ms": played,
                }
            )
    rows.sort(
        key=lambda r: (r["recording_id"], r["session_no"],
                       r["timeline_start_ms"], r["position"])
    )
    return rows


def build_metrics(
    spans_by_session: dict[str, list[Span]],
    items_by_delivery: dict[str, list[dict]],
    delivery_by_session: dict[str, str],
) -> dict[str, dict]:
    """录音号 -> 该录音的各场明细与合计。

    场次明细按 (录音, 场次) 合并；场内的两处播出放在 positions 里分别给出。
    """
    by_recording: dict[str, dict] = {}
    for row in compute_playback(spans_by_session, items_by_delivery, delivery_by_session):
        entry = by_recording.setdefault(
            row["recording_id"],
            {"recording_id": row["recording_id"], "sessions": [], "total_ms": 0},
        )
        session = next(
            (s for s in entry["sessions"] if s["session_no"] == row["session_no"]),
            None,
        )
        if session is None:
            session = {
                "session_no": row["session_no"],
                "delivery_no": row["delivery_no"],
                "played_ms": 0,
                "positions": [],
            }
            entry["sessions"].append(session)
        session["positions"].append(
            {
                "position": row["position"],
                "timeline_start_ms": row["timeline_start_ms"],
                "played_ms": row["played_ms"],
            }
        )
        session["played_ms"] += row["played_ms"]
        entry["total_ms"] += row["played_ms"]
    return by_recording


def build_items(
    items: list[dict], recalls_by_recording: dict[str, list[Span]]
) -> list[dict]:
    """按原顺序生成播放单条目，保持节目时间线。

    items 中每项至少含 position / recording_id / recording_title /
    start_ms / end_ms。
    """
    timeline_offset = 0
    built: list[dict] = []
    for item in items:
        start_ms = int(item["start_ms"])
        end_ms = int(item["end_ms"])
        duration_ms = end_ms - start_ms
        spans = item_mute_spans(
            start_ms, end_ms, recalls_by_recording.get(item["recording_id"], [])
        )
        mute_spans = [
            {
                "start_ms": span_start,
                "end_ms": span_end,
                "offset_ms": span_start - start_ms,
                "duration_ms": span_end - span_start,
            }
            for span_start, span_end in spans
        ]
        built.append(
            {
                "position": int(item["position"]),
                "recording_id": item["recording_id"],
                "recording_title": item["recording_title"],
                "start_ms": start_ms,
                "end_ms": end_ms,
                "timeline_start_ms": timeline_offset,
                "duration_ms": duration_ms,
                "muted": bool(mute_spans),
                "fully_muted": sum(s["duration_ms"] for s in mute_spans)
                == duration_ms,
                "mute_spans": mute_spans,
            }
        )
        # 静音与录音等长替换，条目时长不变 -> 后续片段开播时间不变。
        timeline_offset += duration_ms
    return built


def total_duration(items) -> int:
    """条目可为 dict 或带 duration_ms 属性的对象。"""
    total = 0
    for item in items:
        total += int(item["duration_ms"] if isinstance(item, dict) else item.duration_ms)
    return total
