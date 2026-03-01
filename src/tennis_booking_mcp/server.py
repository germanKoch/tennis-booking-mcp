"""MCP server for tennis court booking via Tallanto API."""

from __future__ import annotations

import logging
import os
import sys
from datetime import date, datetime, timedelta

from mcp.server.fastmcp import FastMCP

from tennis_booking_mcp.models import BookingStatus
from tennis_booking_mcp.tallanto import TallantoClient, TallantoError

# All logging to stderr (critical for stdio transport)
logging.basicConfig(
    level=logging.INFO,
    stream=sys.stderr,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

mcp = FastMCP("tennis-booking")

# Singleton client — initialized lazily on first tool call
_client: TallantoClient | None = None


def _get_client() -> TallantoClient:
    global _client
    if _client is None:
        base_url = os.environ.get("TALLANTO_BASE_URL", "")
        username = os.environ.get("TALLANTO_USERNAME", "")
        password_hash = os.environ.get("TALLANTO_PASSWORD_HASH", "")
        if not base_url or not username or not password_hash:
            raise TallantoError(
                "Missing TALLANTO_BASE_URL, TALLANTO_USERNAME, "
                "or TALLANTO_PASSWORD_HASH environment variables."
            )
        _client = TallantoClient(base_url, username, password_hash)
    return _client


# ------------------------------------------------------------------
# US1: list_available_slots
# ------------------------------------------------------------------


@mcp.tool()
async def list_available_slots(date_str: str = "", days: int = 7) -> str:
    """List available tennis court slots for a date range.

    Args:
        date_str: Start date in YYYY-MM-DD format (default: today).
        days: Number of days to search, 1-14 (default: 7).
    """
    # Validate inputs
    if days < 1 or days > 14:
        return "Error: days must be between 1 and 14."

    try:
        if date_str:
            start = date.fromisoformat(date_str)
        else:
            start = date.today()
    except ValueError:
        return f"Error: Invalid date format '{date_str}'. Use YYYY-MM-DD."

    if start > date.today() + timedelta(days=14):
        return (
            f"Error: Slots are only available for the next 14 days. "
            f"Requested date {start.isoformat()} is beyond the booking window."
        )

    end = start + timedelta(days=days - 1)

    try:
        client = _get_client()
        slots = await client.get_schedule_classes(start, end)
    except TallantoError as e:
        return f"Error: {e}"
    except Exception:
        logger.exception("Failed to list slots")
        return "Error: Could not connect to booking system. Please try again later."

    available = [s for s in slots if s.available]
    if not available:
        return f"No available slots found for {start.isoformat()} to {end.isoformat()}."

    # Group by day
    days_map: dict[date, list] = {}
    for slot in available:
        days_map.setdefault(slot.date, []).append(slot)

    lines = [f"Available slots for {start.isoformat()} to {end.isoformat()}:\n"]
    for day in sorted(days_map):
        day_name = day.strftime("%a %Y-%m-%d")
        lines.append(f"{day_name}:")
        for s in sorted(days_map[day], key=lambda x: (x.start_time, x.court_name)):
            t = f"  {s.start_time.strftime('%H:%M')}-{s.end_time.strftime('%H:%M')}"
            lines.append(
                f"{t} | {s.court_name} | Свободно ({s.booked_count}/{s.capacity}) [ID: {s.id}]"
            )
        lines.append("")

    lines.append(f"Total: {len(available)} available slots found.")
    return "\n".join(lines)


# ------------------------------------------------------------------
# US2: book_court
# ------------------------------------------------------------------


@mcp.tool()
async def book_court(slot_id: str) -> str:
    """Book a specific court time slot.

    Args:
        slot_id: The court slot ID (from list_available_slots output).
    """
    try:
        client = _get_client()
        booking = await client.create_visit(slot_id)
    except TallantoError as e:
        error_msg = str(e)
        # Try to suggest alternatives if slot is unavailable
        if "no longer available" in error_msg.lower():
            try:
                slot = await client._get_slot_by_id(slot_id)
                if slot:
                    alts = await client.get_schedule_classes(slot.date, slot.date)
                    alt_available = [s for s in alts if s.available and s.id != slot_id]
                    if alt_available:
                        alt_lines = [
                            f"\nAlternative slots on {slot.date.strftime('%a %Y-%m-%d')}:"
                        ]
                        for a in alt_available:
                            alt_lines.append(
                                f"  {a.start_time.strftime('%H:%M')}-"
                                f"{a.end_time.strftime('%H:%M')} | "
                                f"{a.court_name} [ID: {a.id}]"
                            )
                        return f"Error: {e}" + "\n".join(alt_lines)
            except Exception:
                pass
        return f"Error: {e}"
    except Exception:
        logger.exception("Failed to book court")
        return "Error: Could not connect to booking system. Please try again later."

    # Get updated ticket info
    ticket = await client.get_user_ticket()
    ticket_info = ""
    if ticket:
        ticket_info = f"\n  Subscription: {ticket.name} (осталось {ticket.num_visit_left} посещений)"

    return (
        f"Booking confirmed:\n"
        f"  ID: {booking.id}\n"
        f"  Date: {booking.date.strftime('%a %Y-%m-%d')}\n"
        f"  Time: {booking.start_time.strftime('%H:%M')}-"
        f"{booking.end_time.strftime('%H:%M')}\n"
        f"  Court: {booking.court_name}"
        f"{ticket_info}"
    )


# ------------------------------------------------------------------
# US3: cancel_booking
# ------------------------------------------------------------------


@mcp.tool()
async def cancel_booking(booking_id: str) -> str:
    """Cancel an existing court booking.

    Args:
        booking_id: The booking ID (from get_my_bookings output).
    """
    try:
        client = _get_client()
        booking = await client.cancel_visit(booking_id)
    except TallantoError as e:
        return f"Error: {e}"
    except Exception:
        logger.exception("Failed to cancel booking")
        return "Error: Could not connect to booking system. Please try again later."

    ticket = await client.get_user_ticket()
    ticket_info = ""
    if ticket:
        ticket_info = (
            f"\n  Subscription visit restored "
            f"(теперь осталось {ticket.num_visit_left} посещений)"
        )

    return (
        f"Booking cancelled:\n"
        f"  ID: {booking.id}\n"
        f"  Date: {booking.date.strftime('%a %Y-%m-%d')}\n"
        f"  Time: {booking.start_time.strftime('%H:%M')}-"
        f"{booking.end_time.strftime('%H:%M')}\n"
        f"  Court: {booking.court_name}"
        f"{ticket_info}"
    )


# ------------------------------------------------------------------
# US4: get_my_bookings
# ------------------------------------------------------------------


@mcp.tool()
async def get_my_bookings(include_past: bool = False) -> str:
    """List your upcoming tennis court bookings.

    Args:
        include_past: Include past bookings from the last 7 days (default: false).
    """
    try:
        client = _get_client()
        bookings = await client.get_user_visits(include_past=include_past)
    except TallantoError as e:
        return f"Error: {e}"
    except Exception:
        logger.exception("Failed to get bookings")
        return "Error: Could not connect to booking system. Please try again later."

    ticket = await client.get_user_ticket()
    ticket_info = ""
    if ticket:
        ticket_info = (
            f"\nSubscription: {ticket.name} "
            f"(осталось {ticket.num_visit_left} посещений, "
            f"действует до {ticket.date_finish.isoformat()})"
        )

    if not bookings:
        return f"No upcoming bookings found.{ticket_info}"

    lines = ["Your upcoming bookings:\n"]
    for i, b in enumerate(bookings, 1):
        lines.append(
            f"{i}. [ID: {b.id}] "
            f"{b.date.strftime('%a %Y-%m-%d')} "
            f"{b.start_time.strftime('%H:%M')}-{b.end_time.strftime('%H:%M')} | "
            f"{b.court_name}"
        )
    lines.append(ticket_info)
    return "\n".join(lines)
