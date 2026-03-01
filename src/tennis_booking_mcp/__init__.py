"""Tennis court booking MCP server via Tallanto API."""

from tennis_booking_mcp.server import mcp


def main():
    """Entry point for the tennis-booking-mcp command."""
    mcp.run(transport="stdio")
