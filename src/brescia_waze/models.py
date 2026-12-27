"""Pydantic data models for Brescia Albo Pretorio extraction and Waze CIFS v2."""

from __future__ import annotations

from typing import Literal, Optional
from pydantic import BaseModel, Field, field_validator


DayName = Literal[
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
]

MeasureType = Literal["ROAD_CLOSED", "HAZARD"]
SubtypeName = Literal[
    "ROAD_CLOSED_CONSTRUCTION",
    "ROAD_CLOSED_EVENT",
    "HAZARD_ON_ROAD_CONSTRUCTION",
    "HAZARD_ON_ROAD_LANE_CLOSED",
    "HAZARD_ON_ROAD",
]
DirectionType = Literal["BOTH_DIRECTIONS", "ONE_DIRECTION"]
ActionType = Literal["NEW", "EXTENSION", "REVOCATION"]
EventStatus = Literal["active", "scheduled", "expired", "revoked"]


class RawAttachment(BaseModel):
    filename: str
    url: str
    signed: bool = False


class RawOrdinance(BaseModel):
    source_id: str
    act_number: str
    act_year: int
    act_date: Optional[str] = None
    pub_start: Optional[str] = None
    pub_end: Optional[str] = None
    category: str = ""
    title: str = ""
    detail_url: str = ""
    attachments: list[RawAttachment] = Field(default_factory=list)
    raw_text: str = ""


class DailySchedule(BaseModel):
    days: list[DayName] = Field(default_factory=list)
    start_hhmm: str = Field(description="Orario inizio giornaliero HH:MM, es. 08:30")
    end_hhmm: str = Field(description="Orario fine giornaliero HH:MM, es. 17:30")


class RoadMeasure(BaseModel):
    street_name: str = Field(
        description="Nome canonico della singola via/strada interessata, es. Via Solferino"
    )
    from_landmark: Optional[str] = Field(
        default=None,
        description="Incrocio o civico iniziale del tratto interessato, se specificato",
    )
    to_landmark: Optional[str] = Field(
        default=None,
        description="Incrocio o civico finale del tratto interessato, se specificato",
    )
    measure_type: MeasureType
    subtype: SubtypeName
    direction_hint: DirectionType = "BOTH_DIRECTIONS"
    direction_description: Optional[str] = Field(
        default=None,
        description="Eventuale indicazione della direzione di marcia interessata (es. da Via A verso Via B)",
    )
    start_datetime: str = Field(
        description="Data e ora di inizio in ISO-8601 con fuso Europe/Rome (es. 2026-12-18T08:30:00+01:00)"
    )
    end_datetime: Optional[str] = Field(
        default=None,
        description="Data e ora di fine in ISO-8601 con fuso Europe/Rome, se presente nell'ordinanza",
    )
    schedules: list[DailySchedule] = Field(default_factory=list)
    short_description: str = Field(
        description="Descrizione sintetica <= 40 caratteri con causale e numero ordinanza"
    )
    confidence: float = Field(ge=0.0, le=1.0)
    action_type: ActionType = "NEW"
    referenced_act_number: Optional[str] = Field(
        default=None,
        description="Numero ordinanza precedente se trattasi di proroga o revoca",
    )
    notes: str = ""

    @field_validator("short_description")
    @classmethod
    def _truncate_or_clean_desc(cls, v: str) -> str:
        return " ".join(v.strip().split())


class OrdinanceAnalysis(BaseModel):
    relevant: bool
    reason: str
    measures: list[RoadMeasure] = Field(default_factory=list)


class CifsEvent(BaseModel):
    id: str
    source_id: str
    act_number: str
    source_url: str
    pdf_url: Optional[str] = None
    creationtime: str
    updatetime: str
    description: str
    type: MeasureType
    subtype: str
    street: str
    polyline: str
    direction: DirectionType
    starttime: str
    endtime: str
    schedule: dict[str, list[str]] = Field(default_factory=dict)
    confidence: float = 1.0
    status: EventStatus = "scheduled"
    from_landmark: Optional[str] = None
    to_landmark: Optional[str] = None
    direction_description: Optional[str] = None
    notes: str = ""


class ReviewItem(BaseModel):
    source_id: str
    act_number: str
    title: str
    detail_url: str
    pdf_url: Optional[str] = None
    reason: str
    extracted_street: Optional[str] = None
    confidence: float = 0.0
    created_at: str = ""


class WmeDraftItem(BaseModel):
    id: str
    source_id: str
    act_number: str
    source_url: str = ""
    pdf_url: Optional[str] = None
    status: Literal["active", "scheduled", "review", "suppressed"]
    in_cifs_feed: bool = True
    type: Optional[MeasureType] = None
    subtype: Optional[str] = None
    street: str
    from_landmark: Optional[str] = None
    to_landmark: Optional[str] = None
    direction: Optional[DirectionType] = None
    direction_description: Optional[str] = None
    description: str = ""
    starttime: Optional[str] = None
    endtime: Optional[str] = None
    schedule: dict[str, list[str]] = Field(default_factory=dict)
    polyline: Optional[str] = None
    center: Optional[list[float]] = None
    confidence: float = 0.0
    reason: str = ""
    notes: str = ""


class PendingOrdinanceItem(BaseModel):
    ordinance: RawOrdinance
    pdf_url: Optional[str] = None


class ActiveEventSummary(BaseModel):
    id: str
    source_id: str
    act_number: str
    street: str
    type: MeasureType
    starttime: str
    endtime: str
    status: EventStatus
    description: str


class PendingBatch(BaseModel):
    fetched_at: str
    fetched_candidates: int
    albo_probe_summary: list[dict] = Field(default_factory=list)
    pending_items: list[PendingOrdinanceItem] = Field(default_factory=list)
    active_events: list[ActiveEventSummary] = Field(default_factory=list)

