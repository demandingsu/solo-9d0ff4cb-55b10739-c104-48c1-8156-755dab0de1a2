"""静音区间合并的纯函数测试。"""

from __future__ import annotations

from app.logic import item_mute_spans, merge_intervals


def test_merge_overlapping_and_adjacent():
    assert merge_intervals([(0, 10), (10, 20), (20, 20)]) == [(0, 20)]
    assert merge_intervals([(5, 8), (0, 3)]) == [(0, 3), (5, 8)]
    assert merge_intervals([]) == []


def test_item_mute_spans_clips_to_item():
    # 撤播跨条目边界时只截取相交部分
    assert item_mute_spans(1000, 5000, [(0, 2000), (4000, 9000)]) == [
        (1000, 2000),
        (4000, 5000),
    ]
    assert item_mute_spans(1000, 5000, [(0, 900)]) == []


def test_item_mute_spans_merges_adjacent_recalls():
    assert item_mute_spans(0, 1000, [(100, 300), (300, 500)]) == [(100, 500)]
