"""Shared v2 rules. Only public time intervals cross the relay boundary."""
import re
from datetime import date, datetime, timedelta

PROTOCOL_V = 2
SLOT_DEFAULT_TIME = {
    "morning": ("09:00", "11:30"), "noon": ("11:30", "14:00"),
    "aft": ("14:00", "17:00"), "eve": ("19:00", "21:00"), "night": ("21:00", "23:00"),
}
SLOT_ENUM = set(SLOT_DEFAULT_TIME)
_CLOCK = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")


def window(item):
    """Return a lexically sortable interval (day, start, end, label) or None."""
    if not isinstance(item, dict):
        return None
    day, label = item.get("date"), item.get("slot")
    if not isinstance(label, str) or label not in SLOT_ENUM:
        return None
    try:
        if date.fromisoformat(day).isoformat() != day:
            return None
    except (ValueError, TypeError):
        return None
    start, end = SLOT_DEFAULT_TIME[label]
    start, end = item.get("start_time", start), item.get("end_time", end)
    if not all(isinstance(t, str) and _CLOCK.fullmatch(t) for t in (start, end)) or start >= end:
        return None
    return day, start, end, label


def public_slot(w):
    day, start, end, label = w
    return dict(date=day, start_time=start, end_time=end, slot=label)


def upcoming(w, now=None):
    now = now or datetime.now()
    return bool(w and (w[0], w[1]) > (now.date().isoformat(), now.strftime("%H:%M")))


def overlaps(a, b):
    """An empty input means unrestricted time. Invalid entries never widen it."""
    left = [w for item in a if (w := window(item))]
    right = [w for item in b if (w := window(item))]
    if not a or not b:
        return sorted(set(left + right))
    return sorted({(day, max(start, s), min(end, e), label)
                   for day, start, end, label in left for d, s, e, _ in right
                   if day == d and max(start, s) < min(end, e)})


def allows(proposal, slots):
    w = window(proposal)
    if not upcoming(w):
        return False
    return not slots or any(p and p[0] == w[0] and p[1] <= w[1] and w[2] <= p[2]
                            for p in map(window, slots))


def default_window(today, offset=3):
    return ((today + timedelta(days=offset)).isoformat(), *SLOT_DEFAULT_TIME["eve"], "eve")
