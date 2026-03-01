"""Tallanto CRM API client (SugarCRM v4.1 REST API)."""

from __future__ import annotations

import json
import logging
import time as time_mod
from datetime import date, datetime, time, timedelta

import httpx

from tennis_booking_mcp.models import Booking, BookingStatus, CourtSlot, Ticket

logger = logging.getLogger(__name__)

# Session expires after ~30 min of inactivity in SugarCRM
SESSION_TTL_SECONDS = 25 * 60  # Re-auth 5 min before expected expiry


class TallantoError(Exception):
    """Base error for Tallanto API issues."""


class TallantoAuthError(TallantoError):
    """Authentication failed."""


class TallantoClient:
    """Async client for Tallanto CRM SugarCRM v4.1 REST API."""

    def __init__(self, base_url: str, username: str, password_hash: str) -> None:
        self.base_url = base_url
        self.username = username
        self.password_hash = password_hash
        self._session_id: str | None = None
        self._session_created: float = 0
        self._contact_id: str | None = None
        self._ticket: Ticket | None = None
        self._http = httpx.AsyncClient(timeout=30)

    async def _ensure_session(self) -> str:
        """Return a valid session_id, logging in if needed."""
        now = time_mod.monotonic()
        if self._session_id and (now - self._session_created) < SESSION_TTL_SECONDS:
            return self._session_id
        return await self._login()

    async def _login(self) -> str:
        """Authenticate with Tallanto and return session_id."""
        rest_data = json.dumps({
            "user_auth": {
                "user_name": self.username,
                "password": self.password_hash,
            },
            "application_name": "tennis-booking-mcp",
        })
        resp = await self._raw_request("login", rest_data)
        session_id = resp.get("id", "")
        if not session_id or session_id == "-1":
            raise TallantoAuthError(
                f"Login failed: {resp.get('description', 'unknown error')}"
            )
        self._session_id = session_id
        self._session_created = time_mod.monotonic()
        logger.info("Authenticated with Tallanto as %s", self.username)
        return session_id

    async def _raw_request(self, method: str, rest_data: str) -> dict:
        """Send a raw POST to the SugarCRM v4.1 REST endpoint."""
        resp = await self._http.post(
            self.base_url,
            data={
                "method": method,
                "input_type": "JSON",
                "response_type": "JSON",
                "rest_data": rest_data,
            },
        )
        resp.raise_for_status()
        result = resp.json()
        # SugarCRM returns errors as {"name": "...", "number": ..., "description": "..."}
        if isinstance(result, dict) and result.get("name") == "Invalid Session ID":
            self._session_id = None
            raise TallantoError("Session expired")
        return result

    async def _request(self, method: str, params: dict) -> dict:
        """Send an authenticated request. Auto re-auth on session expiry."""
        session_id = await self._ensure_session()
        rest_data = json.dumps({"session": session_id, **params})
        try:
            return await self._raw_request(method, rest_data)
        except TallantoError:
            # Session expired — re-login and retry once
            session_id = await self._login()
            rest_data = json.dumps({"session": session_id, **params})
            return await self._raw_request(method, rest_data)

    # ------------------------------------------------------------------
    # Discovery helpers
    # ------------------------------------------------------------------

    async def get_available_modules(self) -> list[dict]:
        """List all available CRM modules (for API discovery)."""
        resp = await self._request("get_available_modules", {"filter": "default"})
        return resp.get("modules", [])

    async def get_module_fields(self, module: str) -> dict:
        """Get field definitions for a module (for API discovery)."""
        return await self._request("get_module_fields", {"module_name": module})

    # ------------------------------------------------------------------
    # US1: List available court slots
    # ------------------------------------------------------------------

    async def get_schedule_classes(
        self, date_from: date, date_to: date
    ) -> list[CourtSlot]:
        """Query schedule classes (available court slots) for a date range."""
        # Format dates for SugarCRM WHERE clause (UTC)
        from_str = date_from.strftime("%Y-%m-%d 00:00:00")
        to_str = date_to.strftime("%Y-%m-%d 23:59:59")

        # Query ScheduleClassEntity — module name may vary per instance
        # Common names: "ScheduleClass", "schedule_ScheduleClass", "SC_Schedule"
        # We try the most likely first
        module = await self._find_schedule_module()
        if not module:
            raise TallantoError(
                "Could not find schedule module. "
                "Available modules may differ from expected."
            )

        query = (
            f"{module.lower()}.date_start >= '{from_str}' "
            f"AND {module.lower()}.date_start <= '{to_str}'"
        )

        resp = await self._request(
            "get_entry_list",
            {
                "module_name": module,
                "query": query,
                "order_by": "date_start ASC",
                "offset": 0,
                "select_fields": [
                    "id",
                    "name",
                    "date_start",
                    "date_finish",
                    "signup_open",
                    "allow_self_signup",
                ],
                "max_results": 200,
            },
        )

        entries = resp.get("entry_list", [])
        slots: list[CourtSlot] = []
        for entry in entries:
            fields = self._extract_fields(entry)
            signup_open = fields.get("signup_open", "0") == "1"
            allow_self = fields.get("allow_self_signup", "0") == "1"

            dt_start = self._parse_datetime(fields.get("date_start", ""))
            dt_end = self._parse_datetime(fields.get("date_finish", ""))
            if not dt_start or not dt_end:
                continue

            slots.append(
                CourtSlot(
                    id=fields.get("id", ""),
                    date=dt_start.date(),
                    start_time=dt_start.time(),
                    end_time=dt_end.time(),
                    court_name=fields.get("name", "Court"),
                    court_id=fields.get("id", ""),
                    available=signup_open and allow_self,
                    capacity=0,  # Will be refined after API discovery
                    booked_count=0,
                    subject=fields.get("name", ""),
                )
            )

        return slots

    _schedule_module_cache: str | None = None

    async def _find_schedule_module(self) -> str | None:
        """Discover the schedule module name in this Tallanto instance."""
        if self._schedule_module_cache:
            return self._schedule_module_cache

        modules = await self.get_available_modules()
        module_names = [m.get("module_key", "") for m in modules]

        # Try common schedule module names
        candidates = [
            "SC_Schedule",
            "ScheduleClass",
            "schedule_ScheduleClass",
            "Meetings",
        ]
        for candidate in candidates:
            if candidate in module_names:
                self._schedule_module_cache = candidate
                logger.info("Found schedule module: %s", candidate)
                return candidate

        # Fallback: look for anything with "schedule" in the name
        for name in module_names:
            if "schedule" in name.lower() or "class" in name.lower():
                self._schedule_module_cache = name
                logger.info("Found schedule module (heuristic): %s", name)
                return name

        logger.warning(
            "No schedule module found. Available: %s",
            ", ".join(module_names[:20]),
        )
        return None

    # ------------------------------------------------------------------
    # US2: Book a court slot
    # ------------------------------------------------------------------

    async def get_user_ticket(self) -> Ticket | None:
        """Discover user's contact_id and active subscription ticket."""
        if self._ticket and self._ticket.is_valid:
            return self._ticket

        # First, find our contact_id by querying Contacts for our username
        if not self._contact_id:
            self._contact_id = await self._find_contact_id()

        if not self._contact_id:
            return None

        # Find active tickets for this contact
        # Module name for tickets may vary: "KTCK_Ticket", "Ticket", etc.
        ticket_module = await self._find_ticket_module()
        if not ticket_module:
            return None

        today = date.today().strftime("%Y-%m-%d")
        resp = await self._request(
            "get_entry_list",
            {
                "module_name": ticket_module,
                "query": (
                    f"{ticket_module.lower()}.contact_id = '{self._contact_id}' "
                    f"AND {ticket_module.lower()}.date_finish >= '{today}' "
                    f"AND {ticket_module.lower()}.manual_closed != '1'"
                ),
                "order_by": "date_finish DESC",
                "offset": 0,
                "select_fields": [
                    "id",
                    "name",
                    "date_start",
                    "date_finish",
                    "num_visit",
                    "num_visit_left",
                    "manual_closed",
                ],
                "max_results": 5,
            },
        )

        entries = resp.get("entry_list", [])
        for entry in entries:
            fields = self._extract_fields(entry)
            visits_left = int(fields.get("num_visit_left", "0"))
            if visits_left > 0:
                dt_finish = fields.get("date_finish", "")
                try:
                    finish_date = datetime.strptime(dt_finish[:10], "%Y-%m-%d").date()
                except (ValueError, TypeError):
                    continue

                self._ticket = Ticket(
                    id=fields["id"],
                    name=fields.get("name", "Subscription"),
                    date_finish=finish_date,
                    num_visit_left=visits_left,
                    is_valid=True,
                )
                logger.info(
                    "Found ticket: %s (%d visits left)",
                    self._ticket.name,
                    visits_left,
                )
                return self._ticket

        return None

    async def create_visit(self, slot_id: str) -> Booking:
        """Create a Visit record (booking) for the given slot."""
        if not self._contact_id:
            await self.get_user_ticket()
        if not self._contact_id:
            raise TallantoError("Could not determine user contact_id.")

        ticket = await self.get_user_ticket()
        if not ticket:
            raise TallantoError("No active subscription found. Remaining visits: 0.")

        # Get the slot details first
        slot = await self._get_slot_by_id(slot_id)
        if not slot:
            raise TallantoError("Slot not found. It may have expired or been removed.")
        if not slot.available:
            raise TallantoError("Slot is no longer available.")

        # Find the Visit module
        visit_module = await self._find_visit_module()
        if not visit_module:
            raise TallantoError("Could not find visit/booking module.")

        # Create the Visit record
        resp = await self._request(
            "set_entry",
            {
                "module_name": visit_module,
                "name_value_list": [
                    {"name": "class_id", "value": slot_id},
                    {"name": "contact_id", "value": self._contact_id},
                    {"name": "ticket_id", "value": ticket.id},
                    {"name": "status", "value": "confirmed"},
                    {"name": "self_service", "value": "1"},
                ],
            },
        )

        booking_id = resp.get("id", "")
        if not booking_id:
            raise TallantoError(
                f"Booking creation failed: {resp.get('description', 'unknown error')}"
            )

        # Refresh ticket info (visit count changed)
        self._ticket = None

        return Booking(
            id=booking_id,
            slot_id=slot_id,
            status=BookingStatus.CONFIRMED,
            date=slot.date,
            start_time=slot.start_time,
            end_time=slot.end_time,
            court_name=slot.court_name,
            created_at=datetime.now(),
        )

    # ------------------------------------------------------------------
    # US3: Cancel a booking
    # ------------------------------------------------------------------

    async def cancel_visit(self, booking_id: str) -> Booking:
        """Cancel an existing booking (Visit record)."""
        visit_module = await self._find_visit_module()
        if not visit_module:
            raise TallantoError("Could not find visit/booking module.")

        # Get current booking details
        resp = await self._request(
            "get_entry",
            {
                "module_name": visit_module,
                "id": booking_id,
                "select_fields": [
                    "id",
                    "class_id",
                    "status",
                    "date_entered",
                ],
            },
        )

        entry_list = resp.get("entry_list", [])
        if not entry_list:
            raise TallantoError(
                "Booking not found. It may have already been cancelled."
            )

        fields = self._extract_fields(entry_list[0])
        if fields.get("status") == "cancelled":
            raise TallantoError(
                "Booking not found. It may have already been cancelled."
            )

        slot_id = fields.get("class_id", "")
        slot = await self._get_slot_by_id(slot_id) if slot_id else None

        # Update status to cancelled
        await self._request(
            "set_entry",
            {
                "module_name": visit_module,
                "name_value_list": [
                    {"name": "id", "value": booking_id},
                    {"name": "status", "value": "cancelled"},
                ],
            },
        )

        # Refresh ticket info (visit count restored)
        self._ticket = None

        return Booking(
            id=booking_id,
            slot_id=slot_id,
            status=BookingStatus.CANCELLED,
            date=slot.date if slot else date.today(),
            start_time=slot.start_time if slot else time(0, 0),
            end_time=slot.end_time if slot else time(0, 0),
            court_name=slot.court_name if slot else "Unknown",
        )

    # ------------------------------------------------------------------
    # US4: View my bookings
    # ------------------------------------------------------------------

    async def get_user_visits(self, include_past: bool = False) -> list[Booking]:
        """Get user's bookings (Visit records)."""
        if not self._contact_id:
            await self.get_user_ticket()
        if not self._contact_id:
            return []

        visit_module = await self._find_visit_module()
        if not visit_module:
            return []

        query = (
            f"{visit_module.lower()}.contact_id = '{self._contact_id}' "
            f"AND {visit_module.lower()}.status = 'confirmed'"
        )

        resp = await self._request(
            "get_entry_list",
            {
                "module_name": visit_module,
                "query": query,
                "order_by": "date_entered DESC",
                "offset": 0,
                "select_fields": [
                    "id",
                    "class_id",
                    "status",
                    "date_entered",
                ],
                "max_results": 50,
            },
        )

        entries = resp.get("entry_list", [])
        bookings: list[Booking] = []

        for entry in entries:
            fields = self._extract_fields(entry)
            slot_id = fields.get("class_id", "")
            slot = await self._get_slot_by_id(slot_id) if slot_id else None

            if slot and not include_past and slot.date < date.today():
                continue

            created = self._parse_datetime(fields.get("date_entered", ""))

            bookings.append(
                Booking(
                    id=fields.get("id", ""),
                    slot_id=slot_id,
                    status=BookingStatus.CONFIRMED,
                    date=slot.date if slot else date.today(),
                    start_time=slot.start_time if slot else time(0, 0),
                    end_time=slot.end_time if slot else time(0, 0),
                    court_name=slot.court_name if slot else "Unknown",
                    created_at=created,
                )
            )

        return bookings

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    async def _find_contact_id(self) -> str | None:
        """Find the Contact record for the logged-in user."""
        resp = await self._request(
            "get_entry_list",
            {
                "module_name": "Contacts",
                "query": f"contacts.email1 = '{self.username}'",
                "offset": 0,
                "select_fields": ["id", "first_name", "last_name", "email1"],
                "max_results": 1,
            },
        )
        entries = resp.get("entry_list", [])
        if entries:
            fields = self._extract_fields(entries[0])
            contact_id = fields.get("id")
            logger.info("Found contact: %s", contact_id)
            return contact_id
        logger.warning("No contact found for %s", self.username)
        return None

    _visit_module_cache: str | None = None

    async def _find_visit_module(self) -> str | None:
        """Discover the Visit module name."""
        if self._visit_module_cache:
            return self._visit_module_cache

        modules = await self.get_available_modules()
        module_names = [m.get("module_key", "") for m in modules]

        candidates = ["KVS_Visit", "Visit", "Visits", "schedule_Visit"]
        for candidate in candidates:
            if candidate in module_names:
                self._visit_module_cache = candidate
                return candidate

        for name in module_names:
            if "visit" in name.lower():
                self._visit_module_cache = name
                return name

        return None

    _ticket_module_cache: str | None = None

    async def _find_ticket_module(self) -> str | None:
        """Discover the Ticket module name."""
        if self._ticket_module_cache:
            return self._ticket_module_cache

        modules = await self.get_available_modules()
        module_names = [m.get("module_key", "") for m in modules]

        candidates = ["KTCK_Ticket", "Ticket", "Tickets"]
        for candidate in candidates:
            if candidate in module_names:
                self._ticket_module_cache = candidate
                return candidate

        for name in module_names:
            if "ticket" in name.lower():
                self._ticket_module_cache = name
                return name

        return None

    async def _get_slot_by_id(self, slot_id: str) -> CourtSlot | None:
        """Fetch a single schedule class by ID."""
        module = await self._find_schedule_module()
        if not module:
            return None

        resp = await self._request(
            "get_entry",
            {
                "module_name": module,
                "id": slot_id,
                "select_fields": [
                    "id",
                    "name",
                    "date_start",
                    "date_finish",
                    "signup_open",
                    "allow_self_signup",
                ],
            },
        )

        entries = resp.get("entry_list", [])
        if not entries:
            return None

        fields = self._extract_fields(entries[0])
        dt_start = self._parse_datetime(fields.get("date_start", ""))
        dt_end = self._parse_datetime(fields.get("date_finish", ""))
        if not dt_start or not dt_end:
            return None

        return CourtSlot(
            id=fields.get("id", ""),
            date=dt_start.date(),
            start_time=dt_start.time(),
            end_time=dt_end.time(),
            court_name=fields.get("name", "Court"),
            court_id=fields.get("id", ""),
            available=(
                fields.get("signup_open", "0") == "1"
                and fields.get("allow_self_signup", "0") == "1"
            ),
            capacity=0,
            booked_count=0,
        )

    @staticmethod
    def _extract_fields(entry: dict) -> dict[str, str]:
        """Extract flat field dict from SugarCRM entry_list item."""
        # SugarCRM returns: {"name_value_list": {"field": {"name": ..., "value": ...}}}
        nvl = entry.get("name_value_list", {})
        if isinstance(nvl, dict):
            return {k: v.get("value", "") for k, v in nvl.items()}
        if isinstance(nvl, list):
            return {item["name"]: item.get("value", "") for item in nvl}
        return {}

    @staticmethod
    def _parse_datetime(value: str) -> datetime | None:
        """Parse SugarCRM datetime string."""
        if not value:
            return None
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
            try:
                return datetime.strptime(value, fmt)
            except ValueError:
                continue
        return None

    async def close(self) -> None:
        """Close the HTTP client."""
        await self._http.aclose()
