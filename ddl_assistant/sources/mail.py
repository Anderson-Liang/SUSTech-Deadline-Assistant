import hashlib
import re
import imaplib
import ssl
from dataclasses import dataclass, field
from datetime import datetime
from email import policy
from email.parser import BytesParser
from email.utils import getaddresses, parsedate_to_datetime
from html.parser import HTMLParser

from ..config import course_matches, normalize
from ..ical import events, timestamp, value, unescape
from ..model import Candidate, Semester

KEYWORDS = {"midterm": r"期中(?:考试|考)|\bmid[ -]?term(?: exam)?\b",
            "final": r"期末(?:考试|考)|\bfinal exam(?:ination)?\b"}
NONEXAM = re.compile(r"模拟|模擬|复习|複習|成绩|成績|讲评|答案|补考|補考|\b(?:mock|practice|review|grades?|results?|make.up)\b",re.I)
UNCLEAR = re.compile(r"取消|分[为兩两多]?场|第[一二三123]场|暂定|备选|待定|报名|报名截止|截止报名|(?:提交|查分)截止|\b(?:cancel(?:led|ed)?|tentative|registration|sign.up|deadline|session\s*[ab12]|utc|gmt|pdt|pst|est|cet|edt)\b|(?:utc|gmt)\s*[+-]",re.I)
REVISION = re.compile(r"改期|延期|改为|调整至|提前至|\breschedul|\bpostpon|\bnew (?:date|time)\b",re.I)
DATE = re.compile(r"(?<!\d)(20\d\d)\s*(?:年|[-/.])\s*(\d{1,2})\s*(?:月|[-/.])\s*(\d{1,2})\s*日?")
TIME = re.compile(r"(?<![\d:])([01]?\d|2[0-3]):([0-5]\d)(?![\d:])")
RANGE = re.compile(r"\s*(?:-|–|~|至|到|\bto\b)\s*",re.I)

@dataclass
class MailResult:
    candidates: list[Candidate] = field(default_factory=list)
    review: list[str] = field(default_factory=list)
    ignored: int = 0

class PlainHTML(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.skip, self.out = 0, []
    def handle_starttag(self, tag, attrs):
        if tag in ("script","style","blockquote"):
            self.skip += 1
        elif not self.skip and tag in ("div","p","br","tr","li"):
            self.out.append("\n")
        elif not self.skip and tag in ("td","th"):
            self.out.append(" ")
    def handle_endtag(self, tag):
        if self.skip and tag in ("script","style","blockquote"):
            self.skip -= 1
        elif not self.skip and tag in ("tr","p","div","li"):
            self.out.append("\n")
    def handle_data(self, data):
        if not self.skip:
            self.out.append(data)

def exam_kinds(text):
    return [k for k, pattern in KEYWORDS.items() if re.search(pattern,text,re.I)]

def body_lines(msg):
    part = msg.get_body(preferencelist=("plain","html"))
    if part is None:
        return []
    body = part.get_content()
    if part.get_content_type() == "text/html":
        parser = PlainHTML()
        parser.feed(body)
        body = "".join(parser.out)
    lines = []
    for line in body.splitlines():
        line = line.strip()
        if re.match(r"^(?:-{2,}|原始邮件|转发邮件|发件人\s*[:：]|from:|on .+ wrote:)",line,re.I):
            break
        if line and not line.startswith(">"):
            lines.append(line)
    return lines

def details(text, semester):
    text = normalize(text)
    dates, times = list(DATE.finditer(text)), list(TIME.finditer(text))
    if len(dates) != 1 or len(times) not in (1,2) or UNCLEAR.search(text):
        return None
    if times[0].start() < dates[0].end() or re.search(r"\b(?:am|pm)\b",text):
        return None
    if len(times) == 2 and not RANGE.fullmatch(text[times[0].end():times[1].start()]):
        return None
    try:
        dt = [datetime(*map(int,(*dates[0].groups(),*t.groups())),tzinfo=semester.tz) for t in times]
    except ValueError:
        return None
    if len(dt)==2 and dt[1] <= dt[0]:
        return None
    room = re.search(r"(?:地点|考场|location|room)\s*[:：]\s*([^\r\n，,;；]{1,100})",text,re.I)
    return dt[0], dt[1] if len(dt)==2 else None, room[1].strip() if room else None

def extract_exams(raw: bytes, semester: Semester) -> MailResult:
    if not raw or len(raw) > 2_000_000:
        raise ValueError("Invalid mail size")
    msg = BytesParser(policy=policy.default).parsebytes(raw)
    subject = str(msg.get("Subject",""))
    result = MailResult()
    senders = getaddresses(msg.get_all("From", []))
    sender = senders[0][1].lower() if len(senders)==1 else ""
    try:
        source_at = parsedate_to_datetime(str(msg.get("Date","")))
        if source_at.tzinfo is None:
            source_at = None
    except (ValueError, TypeError, OverflowError):
        source_at = None
    source_id = hashlib.sha256(str(msg.get("Message-ID") or hashlib.sha256(raw).hexdigest()).encode()).hexdigest()
    if re.match(r"^\s*(?:fw[d]?\s*:|转发\s*[:：])",subject,re.I):
        result.ignored = 1
        return result
    lines = body_lines(msg)
    explicit = [(line, course_matches(line,semester)) for line in lines if exam_kinds(line)]
    rows = [(line, cs) for line,cs in explicit if cs]
    attachments = []
    for part in msg.walk():
        if part.get_content_type() == "text/calendar" or (part.get_filename() or "").lower().endswith(".ics"):
            payload = part.get_payload(decode=True)
            if payload:
                try:
                    attachments.extend(events(payload))
                except ValueError:
                    result.review.append("invalid_calendar_attachment")
    def add(evidence, courses, info, kinds, revision_text):
        if len(courses)!=1 or len(kinds)!=1 or info is None:
            result.review.append("ambiguous_exam")
            return
        course, kind = courses[0], kinds[0]
        begin,end,room = info
        if not semester.includes(begin):
            result.ignored += 1
            return
        if sender not in course.allowed_sender_addresses:
            result.review.append("unverified_sender")
            return
        label = "期中考试" if kind=="midterm" else "期末考试"
        result.candidates.append(Candidate(f"exam:{semester.semester_id}:{course.code}:{kind}",kind,course.code,
                                           f"{course.name} {label}",begin,end,room,source_id,source_at,
                                           bool(source_at and REVISION.search(revision_text))))
    if attachments:
        for ev in attachments:
            summary = unescape(value(ev,"SUMMARY"))
            evidence = summary or subject
            courses = course_matches(evidence,semester) or course_matches(subject,semester)
            kinds = exam_kinds(evidence) or exam_kinds(subject)
            if not kinds or NONEXAM.search(evidence) or NONEXAM.search(subject):
                result.ignored+=1
                continue
            if any(k in ev for k in ("RRULE","RECURRENCE-ID")) or value(ev,"STATUS").upper()=="CANCELLED" or UNCLEAR.search(evidence) or UNCLEAR.search(subject):
                result.review.append("ambiguous_calendar_attachment")
                continue
            try:
                start = timestamp(ev,"DTSTART",semester.tz)
                end = timestamp(ev,"DTEND",semester.tz)
            except (ValueError, KeyError):
                result.review.append("invalid_calendar_time")
                continue
            info = (start,end,unescape(value(ev,"LOCATION")) or None) if start and (not end or end>start) else None
            add(evidence,courses,info,kinds,subject+" "+evidence)
    elif rows:
        for line,courses in rows:
            if NONEXAM.search(line) or NONEXAM.search(subject):
                result.ignored+=1
                continue
            add(line,courses,None if UNCLEAR.search(subject) else details(line,semester),exam_kinds(line),subject+" "+line)
    elif exam_kinds(subject) and not NONEXAM.search(subject):
        courses = course_matches(subject,semester)
        if courses:
            # A line mentioning another course must not be treated as the subject's exam date.
            usable = [line for line in lines if not NONEXAM.search(line)]
            body = "\n".join(usable)
            blob = subject+"\n"+body
            other_codes = set(re.findall(r"(?i)(?<![a-z0-9])[a-z]{2,5}\d{3,5}(?![a-z0-9])",body))
            other_courses = {c.code for c in course_matches(body,semester)} - {c.code for c in courses}
            expected_codes = {c.code for c in courses}
            info = None if other_courses or ({v.upper() for v in other_codes}-expected_codes) else details(blob,semester)
            add(blob,courses,info,exam_kinds(subject),blob)
        else:
            result.ignored+=1
    if not (result.review or result.candidates or result.ignored):
        result.ignored = 1
    return result

def read_recent(host: str, username: str, secret: str, folder: str, since: datetime):
    """Read only one explicitly configured IMAP folder, without setting Seen."""
    if not all((host,username,secret,folder)) or any(c in folder for c in '\r\n"\\'):
        raise ValueError("Invalid IMAP configuration")
    with imaplib.IMAP4_SSL(host, ssl_context=ssl.create_default_context(), timeout=25) as conn:
        conn.login(username,secret)
        if conn.select(f'"{folder}"',readonly=True)[0] != "OK":
            raise ValueError("Could not select configured folder")
        months = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
        date = f"{since.day:02d}-{months[since.month-1]}-{since.year}"
        status, rows = conn.uid("SEARCH",None,"SINCE",date)
        if status != "OK":
            raise ValueError("Mail search failed")
        ids = (rows[0] or b"").split()
        if len(ids)>200:
            raise ValueError("Mail window exceeds 200 messages; use a dedicated course folder")
        for uid in ids:
            status, sizes = conn.uid("FETCH",uid,"(RFC822.SIZE)")
            match = re.search(rb"RFC822.SIZE\s+(\d+)",b" ".join(s for s in sizes if isinstance(s,bytes)),re.I)
            if status != "OK" or not match or int(match[1])>2_000_000:
                raise ValueError("Could not safely fetch course mail")
            status, parts = conn.uid("FETCH",uid,"(BODY.PEEK[])")
            if status != "OK":
                raise ValueError("Mail fetch failed")
            raw = next((x[1] for x in parts if isinstance(x,tuple) and isinstance(x[1],bytes)),None)
            if raw is None:
                raise ValueError("Mail disappeared during collection")
            yield raw
