"""Pydantic models for Tallanto v4_client API data.

Note: The current implementation works with raw dicts from the API.
These models are kept for reference and potential future use.
"""

from __future__ import annotations

from pydantic import BaseModel


class ClassSlot(BaseModel):
    """A scheduled class (tennis court time slot) from list_classes."""

    id: str
    name: str
    date_start: str  # "YYYY-MM-DD HH:MM:SS"
    date_finish: str
    status: str = "active"
    cost: float = 0
    subject_name: str | None = None
    cource_name: str | None = None
    number_seats: int = 0
    remaining_seats: int = 0
    most_class_employees: dict[str, str] = {}
    filial: dict[str, str] | None = None
    most_class_contacts_status: str | None = None


class Abonement(BaseModel):
    """User's subscription from list_abonements."""

    id: str
    template_name: str = ""
    finish_date: str = ""
    num_visit_left: float = 0
    num_visit_type_translated: str = ""