"""One synthetic calendar event, never coursework or email."""
import argparse
import base64
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sys
import tomllib
import xml.etree.ElementTree as ET
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

UID = "ddl-assistant-sync-probe-20261202@example.invalid"
RESOURCE = "ddl-assistant-sync-probe-20261202.ics"
PROBE_SUMMARY = "【测试】机器人作业截止"
PROBE_DESCRIPTION = "仅为同步测试，不是真实作业。"
CHINA = timezone(timedelta(hours=8))
DATES = {"create": datetime(2026, 12, 4, 23, 59, tzinfo=CHINA),
         "reschedule": datetime(2026, 12, 6, 23, 59, tzinfo=CHINA)}

class CalendarError(Exception):
    pass

def stamp(value):
    return value.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

def event_bytes(phase):
    due = DATES[phase]
    return ("\r\n".join([
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//DDL Assistant//Sync Probe//EN",
        "BEGIN:VEVENT", f"UID:{UID}", f"DTSTAMP:{stamp(datetime.now(timezone.utc))}",
        f"DTSTART:{stamp(due)}", f"DTEND:{stamp(due + timedelta(minutes=1))}",
        f"SEQUENCE:{int(phase == 'reschedule')}",
        f"SUMMARY:{PROBE_SUMMARY}", f"DESCRIPTION:{PROBE_DESCRIPTION}",
        "TRANSP:TRANSPARENT", "END:VEVENT", "END:VCALENDAR", ""
    ])).encode("utf-8")

DAV = "{DAV:}"
CAL = "{urn:ietf:params:xml:ns:caldav}"


def qq_find_event(request, collection_url):
    query = ET.Element(CAL + "calendar-query")
    requested = ET.SubElement(query, DAV + "prop")
    ET.SubElement(requested, DAV + "getetag")
    ET.SubElement(requested, CAL + "calendar-data")
    filt = ET.SubElement(query, CAL + "filter")
    root = ET.SubElement(filt, CAL + "comp-filter", name="VCALENDAR")
    events = ET.SubElement(root, CAL + "comp-filter", name="VEVENT")
    ET.SubElement(events, CAL + "time-range",
                  start=stamp(DATES["create"] - timedelta(minutes=1)),
                  end=stamp(DATES["reschedule"] + timedelta(minutes=2)))
    status, _, body = request("REPORT", "", {"Depth": "1", "Content-Type": "application/xml; charset=utf-8"},
                              ET.tostring(query, encoding="utf-8"))
    if status != 207:
        raise CalendarError(f"QQ calendar query failed (HTTP {status}); no write.")
    try:
        listing = ET.fromstring(body)
    except ET.ParseError:
        raise CalendarError("QQ calendar query returned invalid XML; no write.") from None
    expected = urlsplit(collection_url).path.rstrip("/") + "/" + RESOURCE
    markers = {f"SUMMARY:{PROBE_SUMMARY}", f"DESCRIPTION:{PROBE_DESCRIPTION}"}
    matches = []
    for response in listing.findall(DAV + "response"):
        href = urlsplit(response.findtext(DAV + "href", default=""))
        if (href.path != expected or href.query or href.fragment
                or (href.scheme, href.netloc) not in (("", ""), ("https", "dav.qq.com"))):
            continue
        properties = {}
        for propstat in response.findall(DAV + "propstat"):
            if propstat.findtext(DAV + "status", default="").split()[1:2] == ["200"]:
                properties.update({p.tag: p.text or "" for p in propstat.findall(DAV + "prop/*")})
        data = re.sub(r"\r?\n[ \t]", "", properties.get(CAL + "calendar-data", ""))
        lines = data.splitlines()
        uids = [line[4:] for line in lines if line.startswith("UID:")]
        if (lines.count("BEGIN:VEVENT") != 1 or not markers <= set(lines)
                or len(uids) != 1 or not uids[0].strip()):
            raise CalendarError("QQ returned a different event at the test path; no write.")
        starts = [line[8:] for line in lines if line.startswith("DTSTART:")]
        matches.append((data, uids[0], starts, properties.get(DAV + "getetag", "").strip()))
    if len(matches) != 1:
        raise CalendarError("Could not uniquely confirm the original test event; no write.")
    return matches[0]


def qq_reschedule(request, collection_url):
    data, uid, starts, etag = qq_find_event(request, collection_url)
    old = DATES["create"]
    new = DATES["reschedule"]
    if starts == [stamp(new)]:
        return "unchanged"
    if starts != [stamp(old)]:
        raise CalendarError("Test event has an unexpected date; no write.")
    if re.fullmatch(r"[A-Za-z0-9_.:-]+", etag):
        etag = '"' + etag + '"'
    if not re.fullmatch(r'"[!\x23-\x7e]+"', etag):
        raise CalendarError("No safe version tag for the test event; no write.")

    def set_field(lines, field, value, required=True):
        prefix = field + ":"
        indices = [i for i, line in enumerate(lines) if line.startswith(prefix)]
        if len(indices) > 1 or (required and not indices):
            raise CalendarError("Unexpected test event layout; no write.")
        if indices:
            lines[indices[0]] = prefix + value
        else:
            lines.insert(lines.index("END:VEVENT"), prefix + value)

    lines = data.splitlines()
    if lines.count("END:VEVENT") != 1 or lines.count("BEGIN:VALARM") or any(
            line.split(":", 1)[0].split(";", 1)[0] in {"RRULE", "RDATE", "EXDATE", "RECURRENCE-ID", "DURATION"}
            for line in lines):
        raise CalendarError("Test event has unsupported fields; no write.")
    set_field(lines, "DTSTART", stamp(new))
    endings = [line for line in lines if line.startswith("DTEND:")]
    if endings and endings != ["DTEND:" + stamp(old + timedelta(minutes=1))]:
        raise CalendarError("Test event has an unexpected duration; no write.")
    set_field(lines, "DTEND", stamp(new + timedelta(minutes=1)))
    set_field(lines, "DTSTAMP", stamp(datetime.now(timezone.utc)), required=False)
    seq = [line[9:] for line in lines if line.startswith("SEQUENCE:")]
    if seq and not re.fullmatch(r"[0-9]{1,9}", seq[0]):
        raise CalendarError("Test event has an invalid sequence; no write.")
    set_field(lines, "SEQUENCE", str(int(seq[0]) + 1 if seq else 1), required=False)
    status, _, _ = request("PUT", RESOURCE, {"If-Match": etag}, ("\r\n".join(lines) + "\r\n").encode("utf-8"))
    if status not in (200, 204):
        raise CalendarError(f"QQ did not confirm an in-place update (HTTP {status}); do not retry yet.")
    try:
        _, after_uid, after_starts, _ = qq_find_event(request, collection_url)
    except CalendarError:
        raise CalendarError("QQ accepted the update but readback failed; check the calendar before retrying.") from None
    if (after_uid, after_starts) != (uid, [stamp(new)]):
        raise CalendarError("QQ did not confirm the same event at the new time; check before retrying.")
    return "updated"


def sync(request, phase, collection_url=None):
    status, headers, body = request("GET", RESOURCE)
    if status == 404:
        if (phase == "reschedule" and collection_url
                and re.fullmatch(r"https://dav[.]qq[.]com/calendar/[A-Za-z0-9_-]+/?", collection_url)):
            return qq_reschedule(request, collection_url)
        if phase != "create":
            raise CalendarError("Test event not found at its original URL; run diagnose before retrying.")
        guards = {"If-None-Match": "*"}
        outcome = "created"
    elif status == 200:
        try:
            body = re.sub(r"\r?\n[ \t]", "", body.decode("utf-8"))
        except UnicodeError:
            raise CalendarError("Unexpected response format; no write.") from None
        if re.findall(r"^UID:([^\r\n]+)", body, re.M) != [UID]:
            raise CalendarError("Resource belongs to another event; no write.")
        start = re.findall(r"^DTSTART:([^\r\n]+)", body, re.M)
        expected = [stamp(DATES[phase])]
        if start == expected or (phase == "create" and start == [stamp(DATES["reschedule"])]):
            return "unchanged"
        if phase != "reschedule" or start != [stamp(DATES["create"])]:
            raise CalendarError("Test event changed unexpectedly; no write.")
        etag = headers.get("ETag")
        if not etag or etag.startswith("W/"):
            raise CalendarError("Server did not send a strong ETag; no update.")
        guards = {"If-Match": etag}
        outcome = "updated"
    else:
        raise CalendarError(f"CalDAV GET failed (HTTP {status}); no write.")
    status, _, _ = request("PUT", RESOURCE, guards, event_bytes(phase))
    if status not in (200, 201, 204):
        raise CalendarError(f"CalDAV PUT failed (HTTP {status}).")
    return outcome

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None

def transport(url, username, secret):
    parts = urlsplit(url)
    if (parts.scheme != "https" or not parts.hostname or parts.username or parts.password
        or parts.query or parts.fragment or parts.path in ("", "/") or ":" in username):
        raise CalendarError("Use an HTTPS calendar collection URL without credentials or query parameters.")
    auth = base64.b64encode(f"{username}:{secret}".encode()).decode("ascii")
    opener = build_opener(NoRedirect())
    def request(method, key, headers=None, body=None):
        req = Request(url.rstrip("/") + "/" + key, method=method, data=body,
                      headers={"Authorization": "Basic " + auth,
                               "Accept": "text/calendar",
                               **({"Content-Type": "text/calendar; charset=utf-8"} if body else {}),
                               **(headers or {})})
        try:
            with opener.open(req, timeout=20) as response:
                return response.status, response.headers, response.read(262145)
        except HTTPError as error:
            error.close()
            return error.code, {}, b""
        except (URLError, TimeoutError, OSError):
            raise CalendarError("CalDAV connection failed; check the confirmed URL, TLS and network.") from None
    return request

LOCAL_CONFIG = Path(__file__).resolve().parent / "config" / "qq.local.toml"
KEYS = ("CALDAV_COLLECTION_URL", "CALDAV_USERNAME", "CALDAV_APP_PASSWORD")


def credentials(path, env):
    explicit = [env.get(key) for key in KEYS]
    if all(explicit):
        return explicit
    try:
        values = tomllib.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        raise CalendarError("Open config/qq.local.toml and check the local settings.") from None
    result = [values.get(key) for key in ("calendar_url", "username", "app_password")]
    if not all(isinstance(item, str) and item.strip() for item in result):
        raise CalendarError("Set app_password in config/qq.local.toml before connecting.")
    url, username, password = [item.strip() for item in result]
    if not re.fullmatch(r"https://dav[.]qq[.]com/calendar/[A-Za-z0-9_-]+/?", url):
        raise CalendarError("The local URL must point to a dedicated calendar on dav.qq.com.")
    return [url, username, password]


def diagnose(request):
    original_status, _, _ = request("GET", RESOURCE)
    collection_status, _, body = request("PROPFIND", "", {"Depth": "1"})
    result = {"get": original_status, "propfind": collection_status}
    if collection_status == 207:
        try:
            hrefs = {
                (node.text or "").strip()
                for node in ET.fromstring(body).findall("./{DAV:}response/{DAV:}href")
            }
        except ET.ParseError:
            raise CalendarError("QQ returned an unreadable calendar list; no write.") from None
        names = {urlsplit(href).path.rsplit("/", 1)[-1] for href in hrefs}
        result.update(ics_files=sum(name.lower().endswith(".ics") for name in names),
                      original_name_listed=RESOURCE in names)
    return result


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("phase", choices=(*DATES, "diagnose"))
    cli.add_argument("--apply", action="store_true", help="Write to the dedicated test calendar")
    args = cli.parse_args()
    if args.phase == "diagnose" and args.apply:
        cli.error("diagnose is read-only; omit --apply")
    if args.phase != "diagnose" and not args.apply:
        print(f"DRY RUN {args.phase}: {DATES[args.phase].isoformat()} (no network or calendar write)")
        return 0
    try:
        values = credentials(LOCAL_CONFIG, os.environ)
        request = transport(*values)
        if args.phase == "diagnose":
            print(json.dumps(diagnose(request), sort_keys=True))
        else:
            print(sync(request, args.phase, values[0]))
        return 0
    except (CalendarError, ValueError) as error:
        print(str(error) if isinstance(error, CalendarError) else "Invalid CalDAV configuration.", file=sys.stderr)
        return 1

if __name__ == "__main__":
    sys.exit(main())
