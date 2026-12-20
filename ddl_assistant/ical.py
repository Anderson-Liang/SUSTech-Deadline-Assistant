"""A deliberately narrow decoder for non-recurring VEVENT feeds."""
import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from sync_demo import CHINA

SINGLE_PROPERTIES = {"UID", "DTSTART", "DTEND", "DUE", "DTSTAMP", "LAST-MODIFIED", "CREATED",
                     "SUMMARY", "STATUS", "RECURRENCE-ID", "RRULE", "DURATION", "SEQUENCE",
                     "LOCATION", "DESCRIPTION", "TRANSP", "ORGANIZER"}


class CalendarEvent(dict):
    def __init__(self):
        super().__init__()
        self.duplicates = {}


def _split_unquoted(text, separator, *, first_only=False):
    """Delimiters inside quoted property parameters are literal characters."""
    parts = []
    start = 0
    quoted = False
    for index, char in enumerate(text):
        if char == '"':
            quoted = not quoted
        elif char == separator and not quoted:
            parts.append(text[start:index])
            start = index + 1
            if first_only:
                break
    parts.append(text[start:])
    return parts


def events(raw, *, collect_duplicates=False):
    if not raw or len(raw) > 2_000_000:
        raise ValueError("Invalid calendar size")
    text = re.sub(rb"\r?\n[ \t]", b"", raw).decode("utf-8-sig")
    lines = text.strip().splitlines()
    if not lines or lines[0].upper() != "BEGIN:VCALENDAR" or lines[-1].upper() != "END:VCALENDAR":
        raise ValueError("Not an iCalendar response")
    result, stack, current = [], [], None
    for line in lines:
        parts = _split_unquoted(line, ":", first_only=True)
        if len(parts) != 2:
            continue
        field, value = parts
        name = field.split(";",1)[0].upper()
        if name == "BEGIN":
            stack.append(value.upper())
            if stack == ["VCALENDAR","VEVENT"]:
                current = CalendarEvent()
        elif name == "END":
            if not stack or stack.pop() != value.upper():
                raise ValueError("Invalid calendar structure")
            if value.upper() == "VEVENT" and current is not None:
                result.append(current)
                current = None
        elif current is not None and stack == ["VCALENDAR","VEVENT"]:
            if name in current and name in SINGLE_PROPERTIES:
                if not collect_duplicates:
                    raise ValueError("Ambiguous calendar property")
                current.duplicates.setdefault(name, [current[name]]).append((field, value))
            else:
                current[name] = (field, value)
    if stack:
        raise ValueError("Unclosed calendar")
    return result

def value(ev, key):
    return ev.get(key, ("",""))[1]

def timestamp(ev, key, default_tz):
    field, val = ev.get(key, ("",""))
    if not re.fullmatch(r"\d{8}T\d{6}Z?", val):
        return None
    if val.endswith("Z"):
        return datetime.strptime(val,"%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    tz = default_tz
    for parameter in _split_unquoted(field, ";")[1:]:
        name, _, zone = parameter.partition("=")
        if name.upper() == "TZID":
            zone = zone.strip('"')
            tz = CHINA if zone in {"Asia/Shanghai", "China Standard Time"} else ZoneInfo(zone)
            break
    return datetime.strptime(val,"%Y%m%dT%H%M%S").replace(tzinfo=tz)

def unescape(text):
    return re.sub(r"\\([nN,;\\])",lambda m: "\n" if m[1].lower()=="n" else m[1],text)
