"""Pydantic models for Tallanto API data."""

from __future__ import annotations

from datetime import date, datetime, time
from enum import Enum

from pydantic import BaseModel


class BookingStatus(str, Enum):
    CONFIRMED = "confirmed"
    CANCELLED = "cancelled"
    PENDING = "pending"


class CourtSlot(BaseModel):
    """A bookable time window on a specific court."""

    id: str
    date: date
    start_time: time
    end_time: time
    court_name: str
    court_id: str
    available: bool
    capacity: int
    booked_count: int
    teacher_name: str | None = None
    subject: str | None = None


class Booking(BaseModel):
    """A confirmed reservation linking user to a court slot."""

    id: str
    slot_id: str
    status: BookingStatus
    date: date
    start_time: time
    end_time: time
    court_name: str
    created_at: datetime | None = None


class Ticket(BaseModel):
    """User's subscription/pass (read-only)."""

    id: str
    name: str
    date_finish: date
    num_visit_left: int
    is_valid: bool
