import unittest
import xml.etree.ElementTree as ET

from discover_qq import CalendarError, list_calendars, safe_url

class DiscoveryTest(unittest.TestCase):
    def test_only_calendar_collections_are_returned(self):
        responses = [
          '<d:current-user-principal><d:href>/me/</d:href></d:current-user-principal>',
          '<c:calendar-home-set><d:href>/cal/</d:href></c:calendar-home-set>',
          '<d:response><d:href>/cal/ddl/</d:href><d:propstat><d:prop>'
          '<d:displayname>DDL</d:displayname><d:resourcetype><c:calendar/></d:resourcetype>'
          '</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>'
          '<d:response><d:href>/cal/notes/</d:href><d:propstat><d:prop>'
          '<d:resourcetype><d:collection/></d:resourcetype>'
          '</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>'
        ]
        remaining = iter(zip(["/.well-known/caldav", "/me/", "/cal/"], [0, 0, 1], responses))
        def propfind(path, fields, depth):
            expected_path, expected_depth, xml = next(remaining)
            self.assertEqual((path, depth), (expected_path, expected_depth))
            return ET.fromstring('<d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
                                 + xml + '</d:multistatus>')
        self.assertEqual(list_calendars(propfind), [{"calendar": "DDL", "url": "https://dav.qq.com/cal/ddl/"}])

    def test_credentials_are_not_forwarded_to_another_host(self):
        for url in ["https://example.invalid/", "//example.invalid/", "http://dav.qq.com/"]:
            with self.subTest(url=url), self.assertRaises(CalendarError):
                safe_url(url)
