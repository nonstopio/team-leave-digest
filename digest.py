"""Slack leave workflow -> monthly Sheets calendar -> Teams daily digest."""
import calendar
import json
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from urllib.parse import quote, urlparse
from zoneinfo import ZoneInfo


class DigestError(Exception):
    """Only fixed, non-sensitive error messages may reach public logs.

    kind selects the owners' alert wording: conflict, config, stale or delivery.
    detail names the offending record. It goes only to the owners' alert channel, never to logs.
    """

    def __init__(self, message, kind="config", detail=None):
        super().__init__(message)
        self.kind, self.detail = kind, detail


def required(key):
    value = os.getenv(key, "").strip()
    if not value:
        raise DigestError(f"Missing configuration: {key}")
    return value


def webhook_url(key):
    value = required(key)
    parsed = urlparse(value)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise DigestError(f"{key} must be an HTTPS webhook URL.")
    host = parsed.hostname.lower()
    if host == "outlook.office.com" or host.endswith(".webhook.office.com"):
        raise DigestError(f"{key} is a retired Office 365 connector URL; use a Teams Workflows webhook.")
    return value


def retrying(call, attempts=3):
    """Retry a read-only-or-idempotent HTTP call on network errors, 429 and 5xx (2s, 4s backoff).

    One Sheets/Slack hiccup at run time must not cost the whole day's digest.
    """
    for n in range(attempts):
        last = n == attempts - 1
        try:
            response = call()
        except Exception:
            if last:
                raise
            time.sleep(2 ** (n + 1))
            continue
        if getattr(response, "status_code", 200) in (429, 500, 502, 503, 504) and not last:
            time.sleep(2 ** (n + 1))
            continue
        return response


def cell(row, col):
    return row[col] if col < len(row) else ""


def column(index):
    result = ""
    while index:
        index, rem = divmod(index - 1, 26)
        result = chr(65 + rem) + result
    return result


def sheet_ref(title):
    return "'" + title.replace("'", "''") + "'"


def normalized(value):
    return " ".join(str(value).casefold().split())


def employee_mapping(rows):
    if not rows or rows[0][:2] != ["Slack User ID", "Tracker Name"]:
        raise DigestError("Employee Mapping must have Slack User ID and Tracker Name headers in A1:B1.")
    if len(rows) >= 5000:
        raise DigestError("Employee Mapping reached its row limit.")
    mapping, names = {}, set()
    for row in rows[1:]:
        user, name = str(cell(row, 0)).strip(), str(cell(row, 1)).strip()
        if name:  # Blank-ID placeholders count too: a duplicate could hide or swap a real employee.
            if normalized(name) in names:
                raise DigestError("Employee Mapping contains duplicate IDs or tracker names.")
            names.add(normalized(name))
        if not user:
            continue  # Prefilled roster names can be mapped gradually.
        if not re.fullmatch(r"[UW][A-Z0-9]+", user) or not name or name.startswith("="):
            raise DigestError("Employee Mapping contains an invalid ID or missing/invalid tracker name.")
        if user in mapping:
            raise DigestError("Employee Mapping contains duplicate IDs or tracker names.")
        mapping[user] = name
    return mapping


def shadow_names(rows):
    """Normalized tracker names whose Role (found by its header) contains 'shadow'; they stay out of the digest."""
    headers = [normalized(x) for x in rows[0]] if rows else []
    if "role" not in headers:  # Fail closed: without it Shadow people would silently appear in the digest.
        raise DigestError("Employee Mapping needs a Role column (header 'Role') so Shadow roles can be hidden.")
    role_col = headers.index("role")
    return frozenset(normalized(cell(row, 1)) for row in rows[1:]
                     if cell(row, 1) and "shadow" in str(cell(row, role_col)).casefold())


def team_labels(rows):
    """{normalized tracker name: Team value}, from the mapping's `Team` column (found by header)."""
    headers = [normalized(x) for x in rows[0]] if rows else []
    if "team" not in headers:
        return {}
    team_col = headers.index("team")
    return {normalized(cell(row, 1)): str(cell(row, team_col)).strip() for row in rows[1:]
            if cell(row, 1) and str(cell(row, team_col)).strip()}


@dataclass(frozen=True)
class Leave:
    user: str
    start: date
    end: date
    code: str


REQUEST = re.compile(
    r"<@([UW][A-Z0-9]+)(?:\|[^>]+)?>\s+applied a\s+"
    r"Unplanned\s*[-–]\s*Sick/Emergency Leave\s+from\s+"
    r"(\d{4}-\d{2}-\d{2})\s+to\s+(\d{4}-\d{2}-\d{2})\.\s*"
    r"(Full Day|Half Day)(?=\s|$|[.,])", re.I,
)


# Recognised Slack leave types that are not sick/emergency leave and never reach the calendar.
IGNORED = re.compile(r"applied a\s+Unplanned\s*[-–]\s*Personal Work\b", re.I)

RANGE = re.compile(r"\bfrom\s+(\d{4}-\d{2}-\d{2})\s+to\s+(\d{4}-\d{2}-\d{2})\b", re.I)


def ended(text, today):
    """True only if the text has exactly one 'from <date> to <date>' clause, both dates are
    valid, and both are before today. Any other date in the text is deliberately ignored, so a
    stray past date (e.g. 'applied on ...') can never hide a current leave."""
    ranges = RANGE.findall(text)
    if today is None or len(ranges) != 1:
        return False
    try:
        return max(date.fromisoformat(d) for d in ranges[0]) < today
    except ValueError:
        return False


def parse_request(message, today=None):
    # Workflow messages are bot-authored; the mentioned employee is the applicant.
    if not message.get("bot_id"):
        return None
    text = message.get("text", "").replace("*", "")
    ts = message.get("ts", "?")

    def reject(problem, detail):
        # A request we cannot read but whose dates are all in the past cannot affect the
        # calendar or the digest, so it must not block the run. Anything else fails closed.
        if ended(text, today):
            return None
        raise DigestError(f"{problem} (Slack message ts {ts}); inspect Slack privately.", "conflict", detail)

    match = REQUEST.search(text)
    if not match:
        if IGNORED.search(text):
            return None
        if "unplanned" in text.casefold() and "applied a" in text.casefold():
            return reject("A leave workflow request has an unsupported format",
                          f"Slack message ts {ts}, user {message.get('user', '?')}")
        return None
    user, start, end, duration = match.groups()
    try:
        start, end = date.fromisoformat(start), date.fromisoformat(end)
    except ValueError:
        return reject("A Slack request contains an invalid date", f"Slack user {user}: {start} to {end}")
    if end < start or (end - start).days > 366:
        return reject("A Slack request has an invalid date range", f"Slack user {user}: {start} to {end}")
    return Leave(user, start, end, "SL" if duration.casefold() == "full day" else "HD")


class Month:
    def __init__(self, title, rows, year, month, evaluated=None):
        self.title, self.rows = title, rows
        if not rows:
            raise DigestError("A required monthly calendar is empty.")
        headers = [normalized(x) for x in rows[0]]
        if headers.count("name") != 1:
            raise DigestError("A calendar must have exactly one Name header in row 1.")
        self.name_col = headers.index("name")
        self.dates = {}
        for c, value in enumerate(rows[0]):
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                try:
                    d = date(1899, 12, 30) + timedelta(days=int(value))
                except (OverflowError, ValueError):
                    raise DigestError("Calendar date headers are missing or not real spreadsheet dates.") from None
                if (d.year, d.month) == (year, month):
                    if d in self.dates:
                        raise DigestError("Duplicate calendar date headers.")
                    self.dates[d] = c
        if len(self.dates) != calendar.monthrange(year, month)[1]:
            raise DigestError("Calendar date headers are missing or not real spreadsheet dates.")
        self.people = {}
        for r, row in enumerate(rows[1:], 1):
            if str(cell(row, self.name_col)).startswith("="):
                if evaluated is None or r >= len(evaluated):
                    raise DigestError("Formula-derived names require evaluated spreadsheet values.")
                name_value = cell(evaluated[r], self.name_col)
                if (not isinstance(name_value, str) or not name_value.strip()
                        or name_value.startswith(("#", "=")) or name_value == "MISSING IN MASTER"):
                    raise DigestError("A formula-derived calendar name is blank or invalid; check the master mapping.")
                row[self.name_col] = name_value
            name = normalized(cell(row, self.name_col))
            if not name:
                continue
            if name in self.people:
                raise DigestError("Duplicate employee names in a monthly calendar.")
            if name.startswith("=") or any(str(cell(row, c)).startswith("=") for c in self.dates.values()):
                raise DigestError("Formula-driven leave cells are unsupported; use literal leave codes.")
            self.people[name] = r

    def code(self, row, day):
        return str(cell(self.rows[row], self.dates[day])).strip().upper()

    def plan(self, leave, name, today, last_day):
        start, end = max(leave.start, today), min(leave.end, last_day)
        # Weekend cells may be blank in the tracker; never invent leave on them.
        days = [d for d in self.dates if start <= d <= end and d.weekday() < 5]
        if not days:
            return []
        r = self.people.get(normalized(name))
        if r is None:
            raise DigestError("A mapped employee is missing from the calendar; check Employee Mapping privately.", "conflict",
                              f"Tracker name '{name}' not found in {self.title}")
        writes = []
        for day in days:
            old = self.code(r, day)
            # A full-day SL already covers a half-day request for the same day.
            if old in ("WK", "HL") or old == leave.code or (old == "SL" and leave.code == "HD"):
                continue
            if old and not (old == "HD" and leave.code == "SL"):  # a later full-day request upgrades a half day
                raise DigestError("Leave conflicts with an existing calendar entry; resolve it privately before retrying.",
                                  "conflict", f"{name}, {day:%d %b %Y}: tracker has {old}, Slack requested {leave.code}")
            c = self.dates[day]
            writes.append({"range": f"{sheet_ref(self.title)}!{column(c+1)}{r+1}", "values": [[leave.code]]})
            while len(self.rows[r]) <= c:
                self.rows[r].append("")
            self.rows[r][c] = leave.code
        return writes


def ordinal(n):
    suffix = "th" if 11 <= n % 100 <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def date_list(days):
    """Compress only genuinely consecutive dates ("19-30th Oct"); never invent leave on a holiday."""
    groups = []
    for d in sorted(set(days)):
        if groups and d == groups[-1][-1] + timedelta(days=1):
            groups[-1].append(d)
        else:
            groups.append([d])
    out = []
    for g in groups:
        a, b = g[0], g[-1]
        if a == b:
            out.append(f"{ordinal(a.day)} {a:%b}")
        elif (a.year, a.month) == (b.year, b.month):
            out.append(f"{ordinal(a.day)}-{ordinal(b.day)} {b:%b}")
        else:
            out.append(f"{ordinal(a.day)} {a:%b}-{ordinal(b.day)} {b:%b}")
    return ", ".join(out)


KNOWN_CODES = {"SL", "HD", "PL", "HL", "WK", "CPL"}
MAX_ITEMS = 50  # rows per card table; digest_card lowers it until the card fits MAX_CARD_BYTES
MAX_CARD_BYTES = 24000  # Teams Workflows webhooks reject messages of roughly 28 KB and over.
WINDOW = 5  # Upcoming Leaves shows two windows of this many working days each


def holidays(months, hidden=frozenset()):
    """Company holidays: days every visible roster row marks HL (the rule SKIP_HOLIDAYS uses).

    A lone HL (e.g. one person's regional holiday) must not turn the day off for everyone and hide their leave.
    """
    out = set()
    for m in months:
        rows = [r for name, r in m.people.items() if name not in hidden]
        out |= {d for d in m.dates if rows and all(m.code(r, d) == "HL" for r in rows)}
    return out


def working_days(months, today, hidden=frozenset()):
    """The next 2*WINDOW weekdays after today that are not holidays, within the loaded tabs.

    Fewer than 2*WINDOW means the loaded tabs end first (the caller loads more, or the next tab is missing).
    """
    off = holidays(months, hidden)
    return sorted(d for m in months for d in m.dates if d > today and d.weekday() < 5 and d not in off)[:2 * WINDOW]


def make_digest(months, today, hidden=frozenset(), teams=None):
    """Structured digest: person rows are (name, team, detail); team is "" when unknown.

    Upcoming Leaves lists only PL on working days of each window, so a PL on a weekend or holiday is ignored.
    """
    days = working_days(months, today, hidden)
    windows = [days[:WINDOW], days[WINDOW:]]
    end = days[-1] if len(days) == 2 * WINDOW else max(d for m in months for d in m.dates)
    sections = {"Sick/Emergency Leaves": [], "Half-day Leaves": [], "Planned Leaves": [], "Other Entries": []}
    upcoming = [{}, {}]
    for month in months:
        for name, r in month.people.items():
            if name in hidden:
                continue
            person = (" ".join(str(cell(month.rows[r], month.name_col)).split()),  # a stray newline must not split the card
                      (teams or {}).get(name, ""))
            for day in month.dates:
                code = month.code(r, day)
                if day == today:
                    if code == "SL":
                        sections["Sick/Emergency Leaves"].append((*person, "Sick/Emergency leave"))
                    elif code == "HD":
                        # HD alone does not encode whether the leave was planned.
                        sections["Half-day Leaves"].append((*person, "Half day (type unspecified in tracker)"))
                    elif code == "PL":
                        sections["Planned Leaves"].append((*person, f"{ordinal(day.day)} {day:%b}"))
                    elif code and code not in KNOWN_CODES:
                        # Never drop an entry leadership might need; show it unclassified.
                        # Show only a short code; free text in a cell (e.g. a private note) must not reach leadership.
                        shown = code if re.fullmatch(r"[A-Z]{1,6}", code) else "unrecognized entry"
                        sections["Other Entries"].append((*person, f"{shown} (unrecognized code)"))
                if code == "PL":
                    for planned, window in zip(upcoming, windows):
                        if day in window:
                            planned.setdefault(person, []).append(day)
    if not sections["Other Entries"]:
        del sections["Other Entries"]
    return {"title": f"Leaves: {ordinal(today.day)} {today:%B %Y}",
            "holidays": [f"{d:%A, %B} {d.day}, {d.year}" for d in sorted(holidays(months, hidden)) if today < d <= end],
            "sections": [(title, sorted(rows)) for title, rows in sections.items()],
            "windows": [(window, [(*person, date_list(ds)) for person, ds in sorted(planned.items())])
                        for window, planned in zip(windows, upcoming)],
            "end": end}


WINDOW_TITLES = (f"Upcoming Leaves · next {WINDOW} working days", f"Following {WINDOW} working days")


def span(days, end):
    """'Wed 4 Nov – Wed 11 Nov'. A short window means the calendar ran out (next month's tab is missing);
    leadership sees a neutral note, the owners get the heads-up alert."""
    note = f"leaves after {end.day} {end:%b} not available yet"
    if not days:
        return note[0].upper() + note[1:]
    text = " – ".join(f"{d:%a} {d.day} {d:%b}" for d in (days[0], days[-1]))
    return text if len(days) == WINDOW else f"{text} · {note}"


def digest_text(digest):
    """Plain-text rendering of the same digest, for the private preview file."""
    def listing(items):
        return [f"{i}. {item}" for i, item in enumerate(items, 1)] or ["None"]

    def people(rows):
        return listing(f"{name} ({team}): {detail}" if team else f"{name}: {detail}" for name, team, detail in rows)

    lines = [digest["title"], "", "Upcoming Holidays:", *listing(digest["holidays"])]
    for title, rows in digest["sections"]:
        lines += ["", title + ":", *people(rows)]
    for title, (days, rows) in zip(WINDOW_TITLES, digest["windows"]):
        lines += ["", f"{title} ({span(days, digest['end'])}):", *people(rows)]
    return "\n".join(lines)


class Sheets:
    def __init__(self):
        from google.oauth2 import service_account
        from google.auth.transport.requests import AuthorizedSession
        credentials = service_account.Credentials.from_service_account_info(
            json.loads(required("GOOGLE_CREDENTIALS_JSON")),
            scopes=["https://www.googleapis.com/auth/spreadsheets"])
        self.http = AuthorizedSession(credentials)
        self.base = "https://sheets.googleapis.com/v4/spreadsheets/" + quote(required("SPREADSHEET_ID"), safe="")
        self.titles = {s["properties"]["title"] for s in self.request("GET", "", params={"fields": "sheets.properties.title"})["sheets"]}

    def request(self, method, path, **kwargs):
        try:
            response = retrying(lambda: self.http.request(method, self.base + path, timeout=45, **kwargs))
        except Exception:
            raise DigestError("Google Sheets API could not be reached; check connectivity and try again.", "sheets") from None
        if not response.ok:
            raise DigestError("Google Sheets API failed; check sharing, credentials, and calendar configuration.", "sheets")
        return response.json()

    def read(self, title, area, render="FORMULA"):
        if title not in self.titles:
            raise DigestError("A required sheet tab is missing.")
        return self.request("GET", "/values/" + quote(f"{sheet_ref(title)}!{area}", safe=""),
                            params={"valueRenderOption": render, "dateTimeRenderOption": "SERIAL_NUMBER"}).get("values", [])

    def write(self, writes):
        if writes:
            self.request("POST", "/values:batchUpdate", json={"valueInputOption": "RAW", "data": writes})

    def state(self, today):
        title = "Digest State"
        if title not in self.titles:
            return None, 2
        rows = self.read(title, "A1:B5000")
        if rows and rows[0] != ["Date", "Status"]:
            raise DigestError("Digest State tab has unexpected headers.")
        if len(rows) >= 5000:
            raise DigestError("Digest State is full; archive older records privately.")
        for r, row in enumerate(rows[1:], 2):
            if cell(row, 0) == today.isoformat():
                return cell(row, 1), r
        return None, max(2, len(rows) + 1)

    def claim(self, today, row, status):
        if "Digest State" not in self.titles:
            self.request("POST", ":batchUpdate", json={"requests": [{"addSheet": {"properties": {"title": "Digest State"}}}]})
            self.titles.add("Digest State")
        self.write([{"range": "'Digest State'!A1:B1", "values": [["Date", "Status"]]},
                    {"range": f"'Digest State'!A{row}:B{row}", "values": [[today.isoformat(), status]]}])


def slack_requests(today, last_day):
    import requests
    lookback = int(os.getenv("SLACK_LOOKBACK_DAYS", "90"))
    if not 1 <= lookback <= 366:
        raise DigestError("SLACK_LOOKBACK_DAYS must be between 1 and 366.")
    zone = ZoneInfo(os.getenv("TIMEZONE", "Asia/Kolkata"))
    oldest = datetime.combine(today - timedelta(days=lookback), datetime.min.time(), zone).timestamp()
    params = {"channel": required("SLACK_CHANNEL_ID"), "oldest": str(oldest), "limit": 100}
    results, ignored = [], 0
    for _ in range(100):
        try:
            response = retrying(lambda: requests.get(
                "https://slack.com/api/conversations.history", params=params,
                headers={"Authorization": "Bearer " + required("SLACK_BOT_TOKEN")}, timeout=45))
        except DigestError:
            raise
        except Exception:
            raise DigestError("Slack could not be reached; check connectivity and try again.") from None
        if not response.ok:
            raise DigestError("Slack history request failed or was rate limited; retry later.")
        data = response.json()
        if not data.get("ok"):
            raise DigestError("Slack denied channel history access; check bot token, scopes, and membership.")
        for message in data.get("messages", []):
            source = os.getenv("SLACK_LEAVE_BOT_ID", "")
            if source and message.get("bot_id") != source:
                if message.get("bot_id") and REQUEST.search(message.get("text", "").replace("*", "")):
                    raise DigestError("A leave request came from an unexpected bot; check SLACK_LEAVE_BOT_ID "
                                      "(the workflow app may have been reinstalled).", "config",
                                      f"Slack message ts {message.get('ts', '?')}, bot {message.get('bot_id')}")
                continue
            leave = parse_request(message, today)
            if leave is None and message.get("bot_id"):
                ignored += 1
            if leave and leave.end >= today and leave.start <= last_day:
                results.append(leave)
        cursor = data.get("response_metadata", {}).get("next_cursor", "")
        if not cursor:
            if data.get("has_more"):
                raise DigestError("Slack history pagination was incomplete; no changes were made.")
            if ignored:  # Count only; a reworded workflow template would otherwise be invisible.
                print(f"{ignored} bot messages in the lookback window were not recognised as leave requests.")
            return results
        params["cursor"] = cursor
    raise DigestError("Slack history exceeded the scan limit; narrow the lookback.")


def build_card(title, style, text, link=None):
    """Adaptive Card for a Teams Workflows webhook (same envelope as the Azure pipelines).

    Card text is markdown, where a single newline collapses to a space, so every
    line becomes its own paragraph and every blank-line-separated group its own block.
    """
    if style:
        body = [{"type": "Container", "style": style, "bleed": True, "items": [
            {"type": "TextBlock", "text": title, "weight": "Bolder", "size": "Medium", "wrap": True}]}]
    else:  # leadership digest: plain text, same look as the previously hand-posted message
        body = [{"type": "TextBlock", "text": title, "wrap": True}]
    for group in text.split("\n\n"):
        lines = [line for line in group.split("\n") if line.strip()]
        if lines:
            body.append({"type": "TextBlock", "text": "\n\n".join(lines), "wrap": True, "spacing": "Medium"})
    card = {"$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
            "type": "AdaptiveCard", "version": "1.4", "body": body}
    if link:
        card["actions"] = [{"type": "Action.OpenUrl", "title": "View run", "url": link}]
    return {"type": "message", "attachments": [{"contentType": "application/vnd.microsoft.card.adaptive",
                                                "contentUrl": None, "content": card}]}


def text_block(text, **extra):
    return {"type": "TextBlock", "text": text, "wrap": True, **extra}


def heading(title, count):
    return text_block(f"{title} ({count})" if count else title, weight="Bolder", size="Medium",
                      separator=True, spacing="Large")


NONE = text_block("None", isSubtle=True, spacing="Small")


def table_cell(text, **extra):
    return {"type": "TableCell", "items": [{"type": "TextBlock", "text": text, **extra}]}


def grouped_table(rows, last, cap):
    """Rows (name, team, detail) grouped by team: biggest team first, 'No team' last, numbering continuous.

    At most `cap` people are listed; the rest are summarised in a final '...and N more' row.
    Every row has exactly three cells, matching the three columns. Cells stay lean: rows dominate card size.
    """
    groups = {}
    for name, team, detail in rows:
        groups.setdefault(team or "No team", []).append((name, detail))
    out, n = [{"type": "TableRow", "style": "emphasis",
               "cells": [table_cell(h, weight="Bolder") for h in ("#", "Name", last)]}], 0
    for team in sorted(groups, key=lambda t: (t == "No team", -len(groups[t]), t)):
        if n == cap:
            break
        out.append({"type": "TableRow", "style": "accent", "cells": [
            table_cell(""), table_cell(f"{team} ({len(groups[team])})", weight="Bolder", wrap=True), table_cell("")]})
        for name, detail in sorted(groups[team])[:cap - n]:
            n += 1
            out.append({"type": "TableRow", "cells": [
                table_cell(str(n), isSubtle=True), table_cell(name, wrap=True), table_cell(detail, wrap=True)]})
    if n < len(rows):
        out.append({"type": "TableRow", "cells": [
            table_cell(""), table_cell(f"...and {len(rows) - n} more", isSubtle=True, wrap=True), table_cell("")]})
    return {"type": "Table", "columns": [{"width": "36px"}, {"width": 3}, {"width": 3}],
            "firstRowAsHeader": True, "showGridLines": True, "spacing": "Small", "rows": out}


def digest_card(digest):
    """Leadership card: shaded title band, holidays as a numbered list, people as team-grouped tables.

    The following-window table starts hidden behind a Show/Hide toggle. Each table lists at most MAX_ITEMS
    people, lowered one at a time until the card fits MAX_CARD_BYTES, so a worst-case roster still posts.
    """
    for cap in range(MAX_ITEMS, 0, -1):  # the largest per-table cap that fits; small tables are unaffected
        body = [{"type": "Container", "style": "emphasis", "bleed": True, "items": [
            text_block(digest["title"], weight="Bolder", size="Large")]}]
        items = digest["holidays"]
        body += [heading("Upcoming Holidays", len(items)),
                 text_block("\n".join(f"{i}. {h}" for i, h in enumerate(items, 1)), spacing="Small") if items else NONE]
        for title, rows in digest["sections"]:
            body += [heading(title, len(rows)), grouped_table(rows, "Details", cap) if rows else NONE]
        (days, rows), (later_days, later) = digest["windows"]
        body += [heading(WINDOW_TITLES[0], len(rows)), text_block(span(days, digest["end"]), isSubtle=True, spacing="None"),
                 grouped_table(rows, "Dates", cap) if rows else NONE]
        later_title = text_block(span(later_days, digest["end"]), isSubtle=True, spacing="None")
        if later:
            ids = ["following-table", "following-show", "following-hide"]
            body += [{"type": "Container", "separator": True, "spacing": "Large",
                      "selectAction": {"type": "Action.ToggleVisibility", "targetElements": ids},
                      "items": [{"type": "ColumnSet", "columns": [
                          {"type": "Column", "width": "stretch", "items": [
                              text_block(f"{WINDOW_TITLES[1]} ({len(later)})", weight="Bolder", size="Medium"), later_title]},
                          {"type": "Column", "width": "auto", "verticalContentAlignment": "Center", "items": [
                              text_block("Show ▾", id=ids[1], color="Accent", weight="Bolder"),
                              text_block("Hide ▴", id=ids[2], color="Accent", weight="Bolder", isVisible=False,
                                         spacing="None")]}]}]},
                     {**grouped_table(later, "Dates", cap), "id": ids[0], "isVisible": False}]
        else:
            body += [heading(WINDOW_TITLES[1], 0), later_title, NONE]
        card = {"type": "message", "attachments": [{"contentType": "application/vnd.microsoft.card.adaptive",
                "contentUrl": None, "content": {"$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
                                                "type": "AdaptiveCard", "version": "1.5", "body": body}}]}
        if len(json.dumps(card)) <= MAX_CARD_BYTES:
            break
    return card


ALERT_NEXT = {
    "conflict": "Needs a manual data fix in Slack or the tracker; then re-run.",
    "config": "Fix the configuration or access problem; then re-run.",
    "sheets": "Google Sheets was unreachable or refused access. Check sharing and credentials, then re-run.",
    "stale": "The tracker changed during the run. Safe to re-run.",
    "delivery": "Delivery to leadership is uncertain. Check the leadership channel and Power Automate run history BEFORE clearing today's Digest State row.",
    "unexpected": "Unexpected failure. Check the Actions run.",
    "notice": "Heads-up only: today's digest ran normally.",
    "missing": "Check the Actions run history. If today's run did not start or failed, fix the cause and run live manually, "
               "but first check the leadership channel in case it was delivered.",
}


def send_alert(kind, message, detail=None):
    """Tell the owners' channel the digest was not sent. Never raises; never masks the real error."""
    if os.getenv("RUN_MODE") not in ("live", "verify"):
        return
    try:
        import requests
        server, repo, run_id = (os.getenv(k, "") for k in ("GITHUB_SERVER_URL", "GITHUB_REPOSITORY", "GITHUB_RUN_ID"))
        link = f"{server}/{repo}/actions/runs/{run_id}" if server and repo and run_id else None
        title = {"delivery": "Leave digest delivery needs review",
                 "notice": "Leave digest heads-up"}.get(kind, "Leave digest NOT sent")
        target = webhook_url("ALERT_WEBHOOK_URL")
        if target == os.getenv("TEAMS_WEBHOOK_URL"):
            detail = None  # same channel as the digest: never put employee details there
        text = f"{message}\n\n{detail}\n\n{ALERT_NEXT[kind]}" if detail else f"{message}\n\n{ALERT_NEXT[kind]}"
        card = build_card(title, "attention", text, link)
        response = requests.post(target, json=card, timeout=15, allow_redirects=False)
        if not 200 <= response.status_code < 300:
            raise ValueError
        if kind != "notice" and os.getenv("GITHUB_OUTPUT"):  # a heads-up must not silence the early-failure backstop
            with open(os.environ["GITHUB_OUTPUT"], "a") as out:
                out.write("alerted=true\n")
    except Exception:
        print("Owner alert could not be delivered; check the Actions run.", file=sys.stderr)


def skipped(reason):
    """A clean skip is not a failure: say so loudly, so a green run with no Teams post is not a mystery."""
    message = f"SKIPPED: {reason}. Nothing was written to the sheet or posted to Teams."
    print(message)
    if os.getenv("GITHUB_ACTIONS") == "true":
        print(f"::notice title=Digest skipped::{message}")
        if os.getenv("GITHUB_STEP_SUMMARY"):
            with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as out:
                out.write(f"### Digest skipped\n{message}\n")


def run():
    mode = os.getenv("RUN_MODE", "preview")
    if mode not in ("preview", "live", "verify"):
        raise DigestError("RUN_MODE must be preview, live or verify.")
    now = datetime.now(ZoneInfo(os.getenv("TIMEZONE", "Asia/Kolkata")))
    today = now.date()
    # GitHub sometimes starts a scheduled run many hours late; one that lands after midnight would post the
    # NEXT day's digest in the middle of the night. Scheduled runs only act in the late-morning window.
    if os.getenv("GITHUB_EVENT_NAME") == "schedule" and not 11 <= now.hour < 15:
        skipped(f"this scheduled run started at {now:%H:%M}, outside the 11:00-15:00 window (GitHub ran it late)")
        return
    if os.getenv("SKIP_WEEKENDS", "true").lower() == "true" and today.weekday() >= 5:
        skipped("today is a weekend (SKIP_WEEKENDS is on)")
        return
    if mode == "verify":
        webhook_url("ALERT_WEBHOOK_URL")  # read-only check; it can only alert the owners
    if mode == "live":
        # Fail before touching the sheet if the leadership/alert targets are unsafe or missing.
        webhook = webhook_url("TEAMS_WEBHOOK_URL")
        if webhook_url("ALERT_WEBHOOK_URL") == webhook:
            print("WARNING: ALERT_WEBHOOK_URL equals TEAMS_WEBHOOK_URL; failure alerts, which name employees, "
                  "go to the same channel as the digest. Use a private owners' channel for alerts.")
        required("SLACK_LEAVE_BOT_ID")
    month_end = today.replace(day=calendar.monthrange(today.year, today.month)[1])
    sheets = Sheets()
    mapping_rows = sheets.read("Employee Mapping", "A1:Z5000")
    mapping, hidden, teams = employee_mapping(mapping_rows), shadow_names(mapping_rows), team_labels(mapping_rows)
    months, originals, current = [], {}, today.replace(day=1)
    max_rows = int(os.getenv("CALENDAR_MAX_ROWS", "500"))
    if not 2 <= max_rows <= 5000:
        raise DigestError("CALENDAR_MAX_ROWS must be 2–5000.")
    # Load monthly tabs until they cover the 2*WINDOW working days the digest shows (holidays can push this
    # past month or year end). Tabs after the current month are optional: if one is missing or invalid the
    # windows stop at the last loaded day and the owners get a heads-up.
    while not months or len(working_days(months, today, hidden)) < 2 * WINDOW:
        title = current.strftime("%B %Y")
        try:
            rows = sheets.read(title, f"A1:AZ{max_rows}")
            originals[title] = json.loads(json.dumps(rows))
            if len(rows) >= max_rows:
                raise DigestError("Calendar row limit reached; increase CALENDAR_MAX_ROWS.")
            headers = [normalized(x) for x in rows[0]] if rows else []
            name_col = headers.index("name") if "name" in headers else None
            evaluated = None
            if name_col is not None and any(str(cell(row, name_col)).startswith("=") for row in rows[1:]):
                evaluated = sheets.read(title, f"A1:AZ{max_rows}", render="UNFORMATTED_VALUE")
            months.append(Month(title, rows, current.year, current.month, evaluated=evaluated))
        except DigestError as exc:
            if not months or exc.kind == "sheets":  # only a later tab may truncate the window, never an outage
                raise
            originals.pop(title, None)
            note = (f"The '{title}' calendar could not be used ({exc}) so this digest only covers through "
                    f"{current - timedelta(days=1):%d %b}. Create or fix the tab.")
            print(note)
            send_alert("notice", note)
            break
        current = (current.replace(day=28) + timedelta(days=4)).replace(day=1)
    days = working_days(months, today, hidden)
    # Write window: never shorter than month end, and covers every day the digest shows.
    last_day = max(month_end, days[-1]) if len(days) == 2 * WINDOW else max(months[-1].dates)
    this_month = months[0]
    missing = (set(n for n in map(normalized, mapping.values())) | set(hidden)) - set(this_month.people)
    if missing:  # Count only. A typo here would show a Shadow person in the digest or drop leave writes.
        print(f"{len(missing)} Employee Mapping name(s) were not found in the {this_month.title} calendar "
              f"({len(missing & set(hidden))} marked Shadow); check spelling against the calendar.")
    if os.getenv("SKIP_HOLIDAYS", "true").lower() == "true":
        codes = [this_month.code(r, today) for r in this_month.people.values()]
        if codes and all(c == "HL" for c in codes):
            skipped("today is a company holiday (every roster row is HL)")
            return
    status, state_row = sheets.state(today)
    if mode == "verify":
        # Dead-man check: the 11:30 run may never have started (GitHub drops or disables schedules).
        if status == "accepted":
            print("Verified: today's digest was accepted by Teams.")
            return
        raise DigestError("No accepted digest is recorded for today. The scheduled run may not have started, "
                          "or it failed or is still running.", "missing")
    if mode == "live" and status == "accepted":
        skipped("today's digest was already sent. To send it again, delete today's row in the "
                "Digest State tab and run live again")
        return
    if mode == "live" and status and status != "failed":
        # pending, or a hand-typed value: delivery is unverified. Alert instead of exiting quietly.
        raise DigestError("Today's digest is awaiting delivery verification (state is not accepted or failed); nothing was sent.",
                          "delivery")
    writes = []
    leaves = slack_requests(today, last_day)
    # Full-day SL first, so a same-day half-day request is covered by it instead of conflicting.
    # The channel covers people outside this team: only mapped applicants are processed.
    ignored = {leave.user for leave in leaves if leave.user not in mapping}
    if ignored:
        print(f"{len(ignored)} Slack applicant(s) with active requests are not in Employee Mapping and were ignored.")
    leaves = [leave for leave in leaves if leave.user in mapping]
    for leave in sorted(leaves, key=lambda l: l.code != "SL"):
        for month in months:
            writes.extend(month.plan(leave, mapping[leave.user], today, last_day))
    digest = make_digest(months, today, hidden, teams)
    card = digest_card(digest)
    if len(json.dumps(card)) > MAX_CARD_BYTES:
        raise DigestError("The digest card is too large for a Teams webhook even with its tables capped.")
    if mode == "preview":
        # Never print HR data or upload it as a public Actions artifact.
        private_path = os.getenv("PRIVATE_PREVIEW_PATH", "")
        if private_path:
            if os.getenv("GITHUB_ACTIONS") == "true":
                raise DigestError("Private preview files are only supported outside GitHub Actions.")
            fd = os.open(private_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as out:
                out.write(digest_text(digest))
        print(f"Preview passed: {len(leaves)} active requests; {len(writes)} calendar updates. No writes or Teams post.")
        return
    import requests
    # Refetch before writes to detect intervening edits. Sheets has no conditional cell write.
    for month in months:
        if sheets.read(month.title, f"A1:AZ{max_rows}") != originals[month.title]:
            raise DigestError("Calendar changed during the run; retry after reviewing privately.", "stale")
    latest = sheets.read("Employee Mapping", "A1:Z5000")
    if (employee_mapping(latest), shadow_names(latest), team_labels(latest)) != (mapping, hidden, teams):
        raise DigestError("Employee Mapping changed during the run; retry after reviewing privately.", "stale")
    sheets.write(writes)
    # Reserve before POST. An ambiguous timeout must not cause an automatic duplicate.
    sheets.claim(today, state_row, "pending")
    try:
        response = requests.post(webhook, json=card, timeout=45, allow_redirects=False)
        if response.status_code == 429:
            time.sleep(5)  # rate-limited means nothing was accepted, so one retry cannot duplicate
            response = requests.post(webhook, json=card, timeout=45, allow_redirects=False)
    except requests.RequestException:
        # Ambiguous: the message may have arrived. State stays pending to block an automatic duplicate.
        raise DigestError("Teams delivery outcome is unknown; verify delivery privately before clearing pending state.",
                          "delivery") from None
    if response.status_code >= 500:
        # A gateway error can arrive after the flow already ran, so it is ambiguous like a timeout: stay pending.
        raise DigestError("Teams returned a server error and may or may not have delivered; verify delivery "
                          "privately before clearing pending state.", "delivery")
    if not 200 <= response.status_code < 300:
        # Definite rejection: nothing was posted. 'failed' lets a manual same-day live re-run retry.
        try:
            sheets.claim(today, state_row, "failed")
        except DigestError:
            raise DigestError("Teams rejected the webhook request and the failed state could not be recorded; "
                              "state stays pending.", "delivery") from None
        raise DigestError("Teams rejected the webhook request; nothing was posted. Fix the webhook, then re-run today's live job manually.")
    try:
        sheets.claim(today, state_row, "accepted")
    except DigestError:
        raise DigestError("Digest was posted but its accepted state could not be recorded; state stays pending.",
                          "delivery") from None
    print("Calendar updated; Teams webhook accepted. Verify delivery in Teams/Power Automate run history.")


def main():
    try:
        run()
    except DigestError as exc:
        send_alert(exc.kind, str(exc), exc.detail)
        raise
    except Exception:
        send_alert("unexpected", "The digest job failed unexpectedly.")
        raise


if __name__ == "__main__":
    try:
        main()
    except DigestError as exc:
        print(str(exc), file=sys.stderr)
        if exc.detail and os.getenv("GITHUB_ACTIONS") != "true":
            print("Detail (local run only):", exc.detail, file=sys.stderr)  # never in public Actions logs
        sys.exit(1)
    except Exception:
        # Exception strings and tracebacks can contain webhook URLs, names, or API bodies.
        print("Run failed. Check credentials, configuration and private source data; no response bodies were logged.", file=sys.stderr)
        sys.exit(1)
