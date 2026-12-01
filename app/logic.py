"""撤播静音计算（纯函数，方便单测）。

时间口径：
- 每个条目给出录音内的半开区间 [start_ms, end_ms)。
- 确认撤播的区间也在录音坐标下。
- 条目只把与之相交的部分换成等长静音；条目本身时长不变，
  因此后面片段在节目时间线上的开播时间不变。
"""

from __future__ import annotations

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
