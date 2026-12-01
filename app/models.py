"""请求/响应模型。"""

from __future__ import annotations

from pydantic import BaseModel, Field, model_validator


class RecordingCreate(BaseModel):
    id: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=200)
    duration_ms: int = Field(ge=0)


class RecordingOut(RecordingCreate):
    pass


class RecallCreate(BaseModel):
    recording_id: str = Field(min_length=1)
    start_ms: int = Field(ge=0)
    end_ms: int = Field(gt=0)
    reason: str | None = None

    @model_validator(mode="after")
    def _check_span(self) -> "RecallCreate":
        if self.end_ms <= self.start_ms:
            raise ValueError("end_ms 必须大于 start_ms")
        return self


class RecallOut(BaseModel):
    id: int
    recording_id: str
    start_ms: int
    end_ms: int
    reason: str | None = None
    status: str
    created_at: str
    confirmed_at: str | None = None


class ItemIn(BaseModel):
    recording_id: str = Field(min_length=1)
    start_ms: int = Field(ge=0)
    end_ms: int = Field(gt=0)

    @model_validator(mode="after")
    def _check_span(self) -> "ItemIn":
        if self.end_ms <= self.start_ms:
            raise ValueError("end_ms 必须大于 start_ms")
        return self


class PlaylistCreate(BaseModel):
    playlist_no: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=200)
    items: list[ItemIn] = Field(min_length=1)


class MuteSpan(BaseModel):
    start_ms: int
    end_ms: int
    offset_ms: int
    duration_ms: int


class PlaylistItemOut(BaseModel):
    position: int
    recording_id: str
    recording_title: str
    start_ms: int
    end_ms: int
    timeline_start_ms: int
    duration_ms: int
    muted: bool
    fully_muted: bool
    mute_spans: list[MuteSpan]


class PlaylistOut(BaseModel):
    playlist_no: str
    title: str
    created_at: str
    total_duration_ms: int
    items: list[PlaylistItemOut]


class DispatchOut(BaseModel):
    """取单返回：一张已冻结的播放单。"""

    delivery_no: str
    playlist_no: str
    playlist_title: str
    generated_at: str
    total_duration_ms: int
    items: list[PlaylistItemOut]
