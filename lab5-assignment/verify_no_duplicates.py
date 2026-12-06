"""Check that the Room Booking Service has no duplicate booking IDs."""
import os
from collections import Counter
import httpx

url = os.getenv("ROOM_BOOKING_URL", "http://127.0.0.1:8000").rstrip("/")
response = httpx.get(url + "/bookings", timeout=5.0)
response.raise_for_status()
bookings = response.json()
counts = Counter(item["id"] for item in bookings)
duplicates = {booking_id: count for booking_id, count in counts.items() if count > 1}
print(f"Total bookings: {len(bookings)}")
print(f"Unique booking IDs: {len(counts)}")
print(f"Duplicate booking IDs: {duplicates if duplicates else 'none'}")
raise SystemExit(1 if duplicates else 0)
