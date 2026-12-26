"""Step 4: send 20 bookings for the same room and hour at once, then read back.
Correct result: exactly one 201, and only one booking id over all reads."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import sys
import time

import httpx

URL = "http://room-booking:8000"
day = sys.argv[1] if len(sys.argv) > 1 else "2027-09-01"
tag = str(int(time.time()))[-6:]


def book(i: int) -> int:
    body = {"room_id": "D410", "day": day, "start_hour": 10, "end_hour": 12, "purpose": "stress test"}
    return httpx.put(f"{URL}/bookings/exam-EXAM-{tag}{i:02d}", json=body, timeout=20).status_code


with ThreadPoolExecutor(20) as pool:
    print("PUT results:", dict(Counter(pool.map(book, range(20)))))
ids = set()
for _ in range(30):  # each request may reach a different copy
    ids.update(b["id"] for b in httpx.get(f"{URL}/bookings", params={"day": day}, timeout=10).json())
print(f"different bookings seen over 30 reads: {len(ids)} {sorted(ids)}")
