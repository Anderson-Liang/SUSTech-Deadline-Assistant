"""Read-only QQ CalDAV calendar discovery; credential is prompted and never saved."""
import base64
import getpass
import json
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import Request, build_opener
import xml.etree.ElementTree as ET

from sync_demo import CalendarError, NoRedirect

BASE = "https://dav.qq.com"
DAV = "{DAV:}"
CAL = "{urn:ietf:params:xml:ns:caldav}"

def safe_url(path):
    url = urljoin(BASE + "/", path)
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.netloc != "dav.qq.com" or parsed.query or parsed.fragment:
        raise CalendarError("QQ returned an unexpected destination; no credentials forwarded.")
    return url

def list_calendars(propfind):
    root = propfind("/.well-known/caldav", "<d:current-user-principal/>", 0)
    principal = root.findtext(f".//{DAV}current-user-principal/{DAV}href")
    if not principal:
        raise CalendarError("QQ did not provide a user principal.")
    home_doc = propfind(principal, "<c:calendar-home-set/>", 0)
    home = home_doc.findtext(f".//{CAL}calendar-home-set/{DAV}href")
    if not home:
        raise CalendarError("QQ did not provide a calendar home.")
    collections = propfind(home, "<d:displayname/><d:resourcetype/>", 1)
    results = []
    for item in collections.findall(f"{DAV}response"):
        for propstat in item.findall(f"{DAV}propstat"):
            if " 200 " not in (propstat.findtext(f"{DAV}status") or "") + " ":
                continue
            prop = propstat.find(f"{DAV}prop")
            href = item.findtext(f"{DAV}href")
            if (prop is not None and href
                and prop.find(f"{DAV}resourcetype/{CAL}calendar") is not None):
                results.append({"calendar": prop.findtext(f"{DAV}displayname") or "", "url": safe_url(href)})
    if not results:
        raise CalendarError("No calendars found. Verify that CalDAV is enabled for the test account.")
    return results

def main():
    username = input("Dedicated QQ email address: ").strip()
    if not username.lower().endswith("@qq.com") or ":" in username:
        raise CalendarError("Use the dedicated @qq.com account.")
    if not sys.stdin.isatty():
        raise CalendarError("Enter the app password interactively in a terminal.")
    secret = getpass.getpass("QQ CalDAV app password: ")
    if not secret:
        raise CalendarError("App password is required.")
    auth = base64.b64encode(f"{username}:{secret}".encode()).decode("ascii")
    opener = build_opener(NoRedirect())
    def propfind(path, fields, depth):
        xml = f'<d:propfind xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav"><d:prop>{fields}</d:prop></d:propfind>'
        headers = {"Authorization": "Basic " + auth, "Depth": str(depth), "Content-Type": "application/xml"}
        url = safe_url(path)
        for _ in range(3):
            try:
                with opener.open(Request(url, data=xml.encode(), headers=headers, method="PROPFIND"), timeout=20) as res:
                    data = res.read(262145)
                    if res.status != 207 or len(data) > 262144 or b"<!DOCTYPE" in data.upper():
                        raise CalendarError("Unexpected CalDAV discovery response.")
                    return ET.fromstring(data)
            except HTTPError as err:
                location = err.headers.get("Location")
                err.close()
                if err.code in {301, 302, 303, 307, 308} and location:
                    url = safe_url(urljoin(url, location))
                    continue
                raise CalendarError(f"CalDAV discovery failed at {urlsplit(url).path} (HTTP {err.code}).") from None
            except (URLError, TimeoutError, OSError, ET.ParseError):
                raise CalendarError("Could not read QQ CalDAV discovery response.") from None
        raise CalendarError("Too many CalDAV redirects.")
    print(json.dumps(list_calendars(propfind), ensure_ascii=False, indent=2))

if __name__ == "__main__":
    try:
        main()
    except (CalendarError, EOFError, KeyboardInterrupt) as error:
        print(str(error) or "Discovery cancelled.", file=sys.stderr)
        sys.exit(1)
