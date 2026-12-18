import re
import logging
import socket
import time
from itertools import count
from datetime import UTC, date, datetime, timedelta
from urllib.parse import quote, urlencode
from zoneinfo import ZoneInfo

from google.auth.transport.requests import AuthorizedSession
from google.oauth2.credentials import Credentials as UserCredentials
from google.oauth2.service_account import Credentials

from .model import HEADERS, sheet_row


LOG = logging.getLogger("tender-search")

# A Sheets outage must not monopolise the single Tender Search lock for several
# minutes.  Scheduled tasks retry on their next interval; these bounded retries
# are enough for ordinary transient connection resets.
# The production route occasionally blackholes an individual request.  Short,
# independently routed attempts recover far more often than waiting a minute on
# one dead Google frontend, while still putting a finite bound on a run.
SHEETS_REQUEST_ATTEMPTS = 8
SHEETS_REQUEST_TIMEOUT_SECONDS = 8


class SheetsError(RuntimeError):
    pass


AI_ANALYSIS_HEADERS = [
    "ID TenderLand",
    "Объект закупки",
    "Окончание подачи заявок",
    "Цена",
    "Ссылка TenderLand",
    "Ссылка на первоисточник",
    "Решение менеджера",
    "Менеджер",
    "Решение AI",
    "Комментарий",
    "Комментарий руководителя",
    "Место исполнения",
    "Срок исполнения",
    "Наши работы",
    "Цена и сроки",
    "Риски",
    "Недостающие документы",
    "Вопросы заказчику",
    "Доказательства и ссылки",
    "Категории",
    "Нужен ручной доступ",
]

MANAGER_ACCEPTED = "Подходит"
MANAGER_PROSPECTIVE = "Перспективный"
MANAGER_REJECTION_REASONS = [
    "Далеко и дешево",
    "Нецелевой",
    "Не проходим по цене",
    "Дубль",
]
MANAGER_DECISIONS = [MANAGER_ACCEPTED, MANAGER_PROSPECTIVE, *MANAGER_REJECTION_REASONS]
MANAGER_VISIBLE_AI_DECISIONS = {"интересен, нужны уточнения", "нужна ручная проверка"}
PERSPECTIVE_SHEET_TITLE = "Перспективные"
CRM_HISTORY_SHEET_TITLE = "История того, что подошло"

MANAGER_NAMES = [
    "Ораева Алина",
    "Сметанин Олег",
    "Колесникова Анастасия",
    "Колесников Данил",
    "Прокопьев Александр",
]
CRM_STATUS_HEADER = "Статус CRM"
MOSCOW = ZoneInfo("Europe/Moscow")
URL_PATTERN = re.compile(r"https?://[^\s<>'\"]+", re.I)


# One DNS address currently returned for Sheets API is unreachable from the
# production network, while these verified Google frontends answer normally.
# Pin only the two Google API hosts used by this module; TLS still validates
# their original hostnames and TenderLand/other hosts are unaffected.
_ORIGINAL_GETADDRINFO = socket.getaddrinfo
# These addresses were individually verified from production.  Rotating them
# matters: a single Google frontend can accept a TCP connection but stall on a
# Sheets response.  Never include 172.217.118.4 here: it does not connect from
# the production host.
_GOOGLE_API_IPV4 = {
    "sheets.googleapis.com": (
        "172.217.112.4", "172.217.113.4", "172.217.114.4",
        "172.217.115.4", "172.217.116.4", "172.217.117.4",
        "172.217.119.4",
    ),
    "oauth2.googleapis.com": "74.125.131.95",
}
_GOOGLE_API_IPV4_CYCLE = count()


def _sheets_ipv4_first(host, *args, **kwargs):
    targets = _GOOGLE_API_IPV4.get(str(host).lower())
    if not targets:
        return _ORIGINAL_GETADDRINFO(host, *args, **kwargs)
    target = (
        targets[next(_GOOGLE_API_IPV4_CYCLE) % len(targets)]
        if isinstance(targets, tuple) else targets
    )
    addresses = _ORIGINAL_GETADDRINFO(target, *args, **kwargs)
    ipv4 = [item for item in addresses if item[0] == socket.AF_INET]
    return ipv4 or _ORIGINAL_GETADDRINFO(host, *args, **kwargs)


socket.getaddrinfo = _sheets_ipv4_first


def missing_manager_ai_fields(source_row, manager_row):
    """Return AI-owned values for a manager row that missed its AI result.

    Manager decisions, assignees, and leader comments are deliberately not
    represented here. A non-empty manager AI decision is treated as an
    already delivered historical result and is never overwritten.
    """
    source = list(source_row) + [""] * (len(AI_ANALYSIS_HEADERS) - len(source_row))
    manager = list(manager_row) + [""] * (len(AI_ANALYSIS_HEADERS) - len(manager_row))
    if not str(source[8]).strip() or str(manager[8]).strip():
        return None
    return source[8:10], source[13:18], source[20]


def price_as_number(value):
    """Keep price cells numeric so a Sheets number format can group thousands."""
    text = str(value or "").strip().replace("\u00a0", "").replace(" ", "")
    if re.fullmatch(r"-?\d+(?:[.,]\d+)?", text):
        return float(text.replace(",", "."))
    return value


def compact_link_text(value):
    """Replace visible long URLs with individually clickable short labels."""
    source = str(value or "")
    parts, runs, position = [], [], 0
    cursor = 0
    for match in URL_PATTERN.finditer(source):
        parts.append(source[cursor:match.start()])
        raw_url = match.group()
        url = raw_url.rstrip(".,;:)")
        trailing = raw_url[len(url):]
        label = "↗ Открыть"
        parts.append(label)
        if url:
            runs.extend([
                {"startIndex": position + match.start() - cursor, "format": {"link": {"uri": url}}},
                {"startIndex": position + match.start() - cursor + len(label), "format": {}},
            ])
        parts.append(trailing)
        position += len(source[cursor:match.start()]) + len(label) + len(trailing)
        cursor = match.end()
    parts.append(source[cursor:])
    text = "".join(parts)
    return text, [run for run in runs if run["startIndex"] < len(text)]


def submission_deadline_is_today_or_past(value, today=None):
    """True only for a known deadline on the current/past Moscow date.

    Blank and malformed dates must remain visible: hiding an ambiguous tender is
    worse than showing one extra row to a manager.
    """
    value = str(value or "").strip()
    if not value:
        return False
    today = today or datetime.now(MOSCOW).date()
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        for pattern in ("%d.%m.%Y %H:%M:%S", "%d.%m.%Y %H:%M", "%d.%m.%Y"):
            try:
                moment = datetime.strptime(value, pattern)
                break
            except ValueError:
                moment = None
        if moment is None:
            try:
                return date.fromisoformat(value) <= today
            except ValueError:
                return False
    if moment.tzinfo is not None:
        moment = moment.astimezone(MOSCOW)
    return moment.date() <= today


def submission_deadline_has_required_time(value, minimum_hours=24, current_time=None):
    """Keep unknown deadlines; reject only known deadlines inside the time window."""
    value = str(value or "").strip()
    if not value:
        return True
    try:
        deadline = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return True
    if deadline.tzinfo is None:
        deadline = deadline.replace(tzinfo=MOSCOW)
    current_time = current_time or datetime.now(UTC)
    return deadline.astimezone(UTC) > current_time.astimezone(UTC) + timedelta(hours=minimum_hours)


class GoogleSheets:
    def __init__(self, settings, session=None, spreadsheet_id=None):
        self.settings = settings
        self.spreadsheet_id = spreadsheet_id or settings.spreadsheet_id
        if not self.spreadsheet_id:
            raise SheetsError("GOOGLE_SPREADSHEET_ID is missing")
        if session is None:
            # Sheets must use the dedicated service identity.  Drive OAuth is
            # intentionally separate: an owner refresh token can intermittently
            # require a second Google endpoint before every Sheets request,
            # turning a temporary token timeout into a blocked daily queue.
            # The service account has explicit access to both workbooks and is
            # designed for unattended server jobs.
            try:
                credentials = Credentials.from_service_account_file(
                    str(settings.google_credentials_file), scopes=["https://www.googleapis.com/auth/spreadsheets"]
                )
            except OSError:
                # Local developer installations may only have the owner OAuth
                # token; retain that documented fallback without using it in
                # production where the service identity is configured.
                credentials = UserCredentials.from_authorized_user_file(
                    str(settings.google_drive_oauth_token_file),
                    scopes=["https://www.googleapis.com/auth/drive"],
                )
            session = AuthorizedSession(credentials)
        self.session = session
        self.base = "https://sheets.googleapis.com/v4/spreadsheets/" + self.spreadsheet_id
        self._manager_names_cache = None

    def request(self, path="", method="GET", data=None, retry=True):
        attempts = SHEETS_REQUEST_ATTEMPTS if retry else 1
        for attempt in range(attempts):
            # Do not reuse a connection that was routed to a Google frontend
            # which has already stalled.  A close also makes the rotating DNS
            # shim above take effect for the next retry.
            if attempt:
                closer = getattr(self.session, "close", None)
                if callable(closer):
                    closer()
            try:
                request_args = {
                    "json": data,
                    "timeout": SHEETS_REQUEST_TIMEOUT_SECONDS,
                }
                # The small in-memory transport used in unit tests purposely
                # implements only the public arguments we need.  Real
                # requests/AuthorizedSession instances have ``headers``.
                if hasattr(self.session, "headers"):
                    request_args["headers"] = {"Connection": "close"}
                response = self.session.request(method, self.base + path, **request_args)
            except Exception as error:
                if not retry or attempt == attempts - 1:
                    raise SheetsError("Google Sheets network/auth error") from error
                time.sleep(min(2**attempt, 8))
                continue
            if response.status_code < 400:
                return response.json()
            if response.status_code == 429 or response.status_code >= 500:
                if retry and attempt < attempts - 1:
                    time.sleep(2**attempt)
                    continue
            detail = response.text[:500].replace("\n", " ")
            raise SheetsError(f"Google Sheets HTTP {response.status_code}: {detail}")
        raise SheetsError("Google Sheets retry limit exceeded")

    def metadata(self):
        return self.request("?fields=spreadsheetId,sheets.properties")

    def values(self, a1):
        return self.request("/values/" + quote(a1, safe="")).get("values", [])

    def column_values(self, sheet_prefix, column, start_row=1, end_row=500, chunk_size=75):
        """Read an ID column in small, independently retryable pages.

        Some production Google frontends time out on a 500-row range request
        even though the same small range succeeds.  IDs are the only data
        needed to keep the AI register in sync, so page them rather than
        letting one oversized read block the entire daily workflow.
        """
        result = []
        for first in range(start_row, end_row + 1, chunk_size):
            last = min(first + chunk_size - 1, end_row)
            rows = self.values(f"{sheet_prefix}!{column}{first}:{column}{last}")
            result.extend(rows)
            if len(rows) < last - first + 1:
                # Values API omits only trailing empty cells.  There cannot be
                # another populated ID after that point in operating sheets.
                break
        return result

    def paged_values(self, sheet_prefix, first_column, last_column, max_rows=500, chunk_size=50):
        """Read a working register in short pages, retaining row alignment.

        A complete rich-text AI register can make Google's API stall on a
        single 500-row request.  The pages are independent, so an otherwise
        healthy sync is not lost to that transport limitation.
        """
        result = []
        for first in range(1, max_rows + 1, chunk_size):
            last = min(first + chunk_size - 1, max_rows)
            rows = self.values(f"{sheet_prefix}!{first_column}{first}:{last_column}{last}")
            result.extend(rows)
            if len(rows) < last - first + 1:
                break
        return result

    def populated_row_count(self, sheet_prefix, max_rows=1000):
        """Return the last row with a TenderLand ID in column A.

        Reading a whole 1,000-row, 21-column register is unnecessarily heavy
        once the sheet accumulates rich text and links.  A tiny ID-column read
        lets callers request only the used portion of the operating registers.
        """
        rows = self.values(f"{sheet_prefix}!A1:A{max_rows}")
        return max(
            (number for number, row in enumerate(rows, start=1)
             if row and str(row[0]).strip()),
            default=1,
        )

    def populated_values(self, sheet_prefix, last_column, max_rows=500):
        """Read one bounded operating register request, without its grid tail.

        One small response is more reliable than a preliminary ID-column read
        followed by a second request: Google Sheets can temporarily time out
        either request, while values.get naturally omits trailing empty rows.
        """
        rows = self.values(f"{sheet_prefix}!A1:{last_column}{max_rows}")
        if len(rows) == max_rows and rows[-1] and str(rows[-1][0]).strip():
            raise SheetsError(
                f"{sheet_prefix} reached the safe {max_rows}-row sync limit; increase the limit explicitly"
            )
        return rows

    def manager_ai_rows(self):
        """Read the manager-sync fields without evidence/link payloads.

        Column S can contain many full Google Drive URLs.  It is deliberately
        sourced from «Документы» during sync, so fetching it from every source
        AI row is redundant and makes a normal manager refresh unreliable.
        """
        rows = self.paged_values("'AI-анализ'", "A", "I")
        if not rows or rows[0] != AI_ANALYSIS_HEADERS[:9]:
            raise SheetsError("AI analysis headers differ; refusing manager sync")
        last_row = len(rows)
        details = self.paged_values("'AI-анализ'", "J", "R", max_rows=last_row)
        categories = self.paged_values("'AI-анализ'", "T", "T", max_rows=last_row)
        access = self.paged_values("'AI-анализ'", "U", "U", max_rows=last_row)
        merged = []
        for index, core in enumerate(rows):
            tail = details[index] if index < len(details) else []
            category = categories[index][0] if index < len(categories) and categories[index] else ""
            manual_access = access[index][0] if index < len(access) and access[index] else ""
            merged.append(list(core) + list(tail) + ["", category, manual_access])
        merged[0] = AI_ANALYSIS_HEADERS
        return merged

    def manager_names(self):
        """Read the editable manager list from the reference tab.

        The list deliberately lives beside search keys and filters: changing it
        there changes both the primary AI sheet and its manager copy on their
        next refresh.  The built-in list is only a safe fallback for an older
        workbook which does not yet have the section.
        """
        if self._manager_names_cache is not None:
            return self._manager_names_cache
        try:
            if not self.target_sheet("Справочник", create=False):
                self._manager_names_cache = MANAGER_NAMES
                return self._manager_names_cache
            rows = self.values("'Справочник'!H1:H100")
        except SheetsError as error:
            # The choices are part of the deployed business configuration too.
            # A transient read timeout in the editable reference tab must not
            # stop the daily tender queue or manager-copy synchronization.
            LOG.warning("Manager reference unavailable; using configured fallback: %s", error)
            self._manager_names_cache = MANAGER_NAMES
            return self._manager_names_cache
        heading = next(
            (index for index, row in enumerate(rows) if row and str(row[0]).strip() == "Менеджеры"),
            None,
        )
        if heading is None:
            return MANAGER_NAMES
        names = []
        for row in rows[heading + 1 :]:
            name = str(row[0]).strip() if row else ""
            if not name:
                break
            names.append(name)
        if not names:
            raise SheetsError("Reference manager list is empty")
        self._manager_names_cache = list(dict.fromkeys(names))
        return self._manager_names_cache

    def sync_manager_ai_analysis(self):
        """Append new AI results to the manager workbook without touching its work.

        The manager workbook is intentionally append-only.  A TenderLand ID is
        its stable key: human checkboxes, assignees, notes, colours and row order
        are never overwritten or sorted by the automation.
        """
        target_id = self.settings.manager_spreadsheet_id
        if not target_id:
            return {"enabled": False, "appended": 0, "existing": 0}
        # Apply the current manager dropdown choices to the source sheet too;
        # its header may predate a newly introduced decision.
        self.ensure_ai_analysis()
        source_rows = self.manager_ai_rows()
        self.ensure_prospective_format()
        # This is a permanent shortlist, not another operating queue.  Capture
        # the selection before the normal visibility logic hides expired rows.
        source_perspectives = self.sync_perspective_register(source_rows)
        manager_names = self.manager_names()
        target = GoogleSheets(self.settings, session=self.session, spreadsheet_id=target_id)
        target._ensure_manager_ai_layout(manager_names)
        target.ensure_crm_status_column()
        target_rows = target.paged_values("'AI-анализ'", "A", "I")
        if not target_rows or target_rows[0] != AI_ANALYSIS_HEADERS[:9]:
            raise SheetsError("Manager AI analysis headers differ; refusing manager sync")
        # The manager workbook is deliberately narrower: it contains only
        # tenders worth a human decision on their first arrival.  Existing
        # rows are never deleted: a manager's decision, assignee, comments and
        # manual colours are work records, not cache data.
        allowed_source = [
            row for row in source_rows[1:]
            if row and len(row) > 8 and str(row[0]).strip()
            and str(row[8]).strip() in MANAGER_VISIBLE_AI_DECISIONS
            and submission_deadline_has_required_time(row[2] if len(row) > 2 else "")
        ]
        existing_ids = {
            str(row[0]).strip() for row in target_rows[1:] if row and str(row[0]).strip()
        }
        additions = []
        for source in allowed_source:
            if not source or not str(source[0]).strip() or str(source[0]).strip() in existing_ids:
                continue
            row = list(source[: len(AI_ANALYSIS_HEADERS)])
            row += [""] * (len(AI_ANALYSIS_HEADERS) - len(row))
            tender_id = str(row[0]).strip()
            url = f"https://tenderland.ru/Entity/Tender?id={tender_id}"
            row[4] = f'=HYPERLINK("{url}";"{url}")'
            row[3] = price_as_number(row[3])
            row[6] = ""  # manager decision is deliberately blank on arrival
            row[7] = ""  # manager assignment is human-only
            additions.append(row)
        # Refresh procurement facts in B:F, L:M and T. G:H and K are
        # manager-owned, and V is reserved for CRM status. AI fields are
        # normally immutable after append, except for historic rows that were
        # copied before their AI result was available.
        # AI column S is rendered as rich text and therefore its displayed
        # value only contains “↗ Открыть”.  The document registry retains the
        # canonical URLs, which are what the manager copy and Bitrix need.
        document_links = {
            str(row[0]).strip(): (row[5] if len(row) > 5 else "")
            for row in self.values("'Документы'!A2:F10000")
            if row and str(row[0]).strip()
        }
        source_metadata = {
            str(row[0]).strip(): (
                row[1] if len(row) > 1 else "",
                row[2] if len(row) > 2 else "",
                price_as_number(row[3]) if len(row) > 3 else "",
                row[4] if len(row) > 4 else "",
                row[5] if len(row) > 5 else "",
                row[11] if len(row) > 11 else "",
                row[12] if len(row) > 12 else "",
                document_links.get(str(row[0]).strip(), ""),
                row[19] if len(row) > 19 else "",
            )
            for row in source_rows[1:]
            if row and len(row) > 6 and str(row[0]).strip()
        }
        source_by_id = {
            str(row[0]).strip(): row
            for row in source_rows[1:]
            if row and str(row[0]).strip()
        }
        source_metadata_updates = []
        ai_backfilled = 0
        for row_number, target_row in enumerate(target_rows[1:], start=2):
            if not target_row or not str(target_row[0]).strip():
                continue
            metadata = source_metadata.get(str(target_row[0]).strip())
            if metadata:
                object_name, end_at, price, tenderland_url, source_url, place, execution_term, evidence, category = metadata
                source_metadata_updates.extend([
                    {
                        "range": f"'AI-анализ'!B{row_number}:D{row_number}",
                        "values": [[object_name, end_at, price]],
                    },
                    {
                        "range": f"'AI-анализ'!E{row_number}:F{row_number}",
                        "values": [[
                            f'=HYPERLINK("{tenderland_url}";"{tenderland_url}")' if tenderland_url else "",
                            f'=HYPERLINK("{source_url}";"{source_url}")' if source_url else "",
                        ]],
                    },
                    {
                        "range": f"'AI-анализ'!L{row_number}:M{row_number}",
                        "values": [[place, execution_term]],
                    },
                    {"range": f"'AI-анализ'!S{row_number}", "values": [[evidence]]},
                    {"range": f"'AI-анализ'!T{row_number}", "values": [[category]]},
                ])
            source_row = source_by_id.get(str(target_row[0]).strip())
            missing_ai = missing_manager_ai_fields(source_row, target_row) if source_row else None
            if missing_ai:
                decision_and_comment, analysis_fields, manual_access = missing_ai
                source_metadata_updates.extend([
                    {
                        "range": f"'AI-анализ'!I{row_number}:J{row_number}",
                        "values": [decision_and_comment],
                    },
                    {
                        "range": f"'AI-анализ'!N{row_number}:R{row_number}",
                        "values": [analysis_fields],
                    },
                    {"range": f"'AI-анализ'!U{row_number}", "values": [[manual_access]]},
                ])
                ai_backfilled += 1
        if source_metadata_updates:
            target.request(
                "/values:batchUpdate",
                "POST",
                {"valueInputOption": "USER_ENTERED", "data": source_metadata_updates},
            )
        if additions:
            # Values API can retain trailing empty rows after historic manual
            # edits. Append after the last real TenderLand ID, never after an
            # accidental gap at the bottom of the grid.
            last_real_row = max(
                (row_number for row_number, row in enumerate(target_rows[1:], start=2)
                 if row and str(row[0]).strip()),
                default=1,
            )
            start = last_real_row + 1
            end = start + len(additions) - 1
            manager_sheet = target.target_sheet("AI-анализ")
            # Deleting manager rows above deliberately contracts the sheet's
            # grid.  Grow it back before appending new eligible tenders,
            # otherwise a mixed "remove non-targets + add targets" sync can
            # attempt to write just beyond the new grid boundary.
            row_count = manager_sheet.get("gridProperties", {}).get("rowCount", 0)
            if end > row_count:
                target.request(
                    ":batchUpdate",
                    "POST",
                    {
                        "requests": [
                            {
                                "updateSheetProperties": {
                                    "properties": {
                                        "sheetId": manager_sheet["sheetId"],
                                        "gridProperties": {"rowCount": end + 100},
                                    },
                                    "fields": "gridProperties.rowCount",
                                }
                            }
                        ]
                    },
                )
            target.request(
                "/values:batchUpdate",
                "POST",
                {
                    "valueInputOption": "USER_ENTERED",
                    "data": [{"range": f"'AI-анализ'!A{start}:U{end}", "values": additions}],
                },
            )
        # New and refreshed rows above already receive numeric prices.  Do
        # not rescan 1,000 manager rows on every scheduled sync merely to
        # repair legacy text prices: that read can time out and previously
        # prevented new AI decisions from reaching managers.
        target.format_ai_price_column()
        target.format_ai_document_links()
        target_perspectives = target.sync_perspective_register()
        visibility = target.sync_manager_ai_visibility(source_rows)
        crm_history = self.sync_crm_success_history(target)
        return {
            "enabled": True,
            "appended": len(additions),
            "existing": len(existing_ids),
            "ai_backfilled": ai_backfilled,
            "perspectives": {
                "source": source_perspectives,
                "manager_copy": target_perspectives,
            },
            "visibility": visibility,
            "crm_history": crm_history,
        }

    def sync_manager_from_tenders(self):
        """Temporarily feed the manager copy directly from ``Тендеры``.

        This is deliberately append-only.  It is useful while AI analysis is
        paused: a manager receives the procurement facts and any already
        published document links, but no invented AI conclusion.  Columns G,
        H and K remain human-owned and AI columns I:J, N:R and U are blank for
        a new row.  Existing manager rows are never modified.
        """
        target_id = self.settings.manager_spreadsheet_id
        if not target_id:
            return {"enabled": False, "appended": 0, "existing": 0}

        tender_rows = self.populated_values("'Тендеры'", "T", max_rows=500)
        if not tender_rows or tender_rows[0] != HEADERS[:20]:
            raise SheetsError("Tender headers differ; refusing direct manager sync")

        # The document registry is optional during the temporary no-AI mode.
        # A missing/empty registry must not prevent managers seeing a tender.
        try:
            document_links = {
                str(row[0]).strip(): (row[5] if len(row) > 5 else "")
                for row in self.values("'Документы'!A2:F10000")
                if row and str(row[0]).strip()
            }
        except SheetsError:
            document_links = {}

        manager_names = self.manager_names()
        target = GoogleSheets(self.settings, session=self.session, spreadsheet_id=target_id)
        target._ensure_manager_ai_layout(manager_names)
        target.ensure_crm_status_column()
        target_rows = target.paged_values("'AI-анализ'", "A", "A")
        existing_ids = {
            str(row[0]).strip() for row in target_rows[1:]
            if row and str(row[0]).strip()
        }

        additions = []
        active_ids = set()
        for source in tender_rows[1:]:
            source = list(source) + [""] * (20 - len(source))
            tender_id = str(source[0]).strip()
            if not tender_id or not submission_deadline_has_required_time(source[18]):
                continue
            active_ids.add(tender_id)
            if tender_id in existing_ids:
                continue
            row = [""] * len(AI_ANALYSIS_HEADERS)
            row[0] = tender_id
            row[1] = source[1]      # Название
            row[2] = source[18]     # Окончание подачи
            row[3] = price_as_number(source[13])
            tenderland_url = source[4] or f"https://tenderland.ru/Entity/Tender?id={tender_id}"
            row[4] = f'=HYPERLINK("{tenderland_url}";"{tenderland_url}")'
            source_url = source[5]
            row[5] = f'=HYPERLINK("{source_url}";"{source_url}")' if source_url else ""
            row[11] = source[15]    # Место исполнения
            row[12] = source[19]    # Срок исполнения
            row[18] = document_links.get(tender_id, "")
            row[19] = source[6]     # Категории
            additions.append(row)
            existing_ids.add(tender_id)

        if additions:
            last_real_row = max(
                (number for number, row in enumerate(target_rows[1:], start=2)
                 if row and str(row[0]).strip()),
                default=1,
            )
            start, end = last_real_row + 1, last_real_row + len(additions)
            target.request(
                "/values:batchUpdate", "POST",
                {"valueInputOption": "USER_ENTERED", "data": [
                    {"range": f"'AI-анализ'!A{start}:U{end}", "values": additions}
                ]},
            )
        target.format_ai_price_column()
        target.format_ai_document_links()
        visibility = target._set_tab_visibility("AI-анализ", active_ids, max_rows=1000)
        return {
            "enabled": True,
            "appended": len(additions),
            "existing": len(existing_ids) - len(additions),
            "active": len(active_ids),
            "visibility": visibility,
        }

    def sync_crm_success_history(self, manager_sheet=None):
        """Append each confirmed manager-CRM transfer to a permanent main-sheet log."""
        manager_sheet = manager_sheet or GoogleSheets(
            self.settings, session=self.session, spreadsheet_id=self.settings.manager_spreadsheet_id
        )
        rows = manager_sheet.values("'AI-анализ'!A1:V10000")
        expected = AI_ANALYSIS_HEADERS + [CRM_STATUS_HEADER]
        if not rows or rows[0][:len(expected)] != expected:
            raise SheetsError("Manager AI/CRM headers differ; refusing CRM history sync")
        selected = []
        for row in rows[1:]:
            tender_id = str(row[0]).strip() if row else ""
            status = str(row[21]).strip() if len(row) > 21 else ""
            if tender_id and status.startswith("В CRM:"):
                selected.append((tender_id, (list(row[:22]) + [""] * 22)[:22]))

        sheet = self.target_sheet(CRM_HISTORY_SHEET_TITLE, create=True)
        prefix = "'" + CRM_HISTORY_SHEET_TITLE.replace("'", "''") + "'"
        existing = self.values(prefix + "!A1:V10000")
        if existing and any(existing[0]) and existing[0][:len(expected)] != expected:
            raise SheetsError("CRM history headers differ; refusing to overwrite")
        if not existing or not any(existing[0]):
            self.request("/values:batchUpdate", "POST", {"valueInputOption": "RAW", "data": [
                {"range": prefix + "!A1:V1", "values": [expected]},
            ]})
            self.request(":batchUpdate", "POST", {"requests": [
                {"updateSheetProperties": {"properties": {"sheetId": sheet["sheetId"], "gridProperties": {
                    "frozenRowCount": 1, "frozenColumnCount": 4}},
                 "fields": "gridProperties.frozenRowCount,gridProperties.frozenColumnCount"}},
                {"repeatCell": {"range": {"sheetId": sheet["sheetId"], "startRowIndex": 0, "endRowIndex": 1,
                                               "startColumnIndex": 0, "endColumnIndex": 22},
                                "cell": {"userEnteredFormat": {"backgroundColor": {"red": 0.85, "green": 0.94, "blue": 0.85},
                                                                 "textFormat": {"bold": True}, "wrapStrategy": "WRAP"}},
                                "fields": "userEnteredFormat"}},
                {"setBasicFilter": {"filter": {"range": {"sheetId": sheet["sheetId"], "startRowIndex": 0,
                                                            "startColumnIndex": 0, "endColumnIndex": 22}}}},
            ]})
            existing = [expected]
        existing_ids = {str(row[0]).strip() for row in existing[1:] if row and str(row[0]).strip()}
        additions = [row for tender_id, row in selected if tender_id not in existing_ids]
        if additions:
            start = max((number for number, row in enumerate(existing[1:], 2) if row and str(row[0]).strip()), default=1) + 1
            end = start + len(additions) - 1
            self.request("/values:batchUpdate", "POST", {"valueInputOption": "USER_ENTERED", "data": [
                {"range": f"{prefix}!A{start}:V{end}", "values": additions},
            ]})
        return {"added": len(additions), "stored": len(existing_ids) + len(additions)}

    def sync_manager_ai_visibility(self, source_rows=None):
        """Hide stale manager rows without deleting any human work.

        Google Sheets keeps cell notes, dropdowns, checkboxes and manual
        formatting on a hidden row.  This is deliberately preferable to
        moving a tender into an archive sheet, where those artefacts could be
        lost or become detached from its TenderLand ID.
        """
        if source_rows is None:
            source_rows = self.populated_values("'AI-анализ'", "U")
        if not source_rows or source_rows[0] != AI_ANALYSIS_HEADERS:
            raise SheetsError("Source AI analysis headers differ; refusing manager visibility sync")
        target_id = self.settings.manager_spreadsheet_id
        if not target_id:
            return {"enabled": False, "hidden": 0, "shown": 0, "unchanged": 0}
        target = self if self.spreadsheet_id == target_id else GoogleSheets(
            self.settings, session=self.session, spreadsheet_id=target_id
        )
        sheet = target.target_sheet("AI-анализ", create=False)
        if not sheet:
            raise SheetsError("Manager workbook has no AI-анализ sheet")
        target_rows = target.populated_values("'AI-анализ'", "U")
        if not target_rows or target_rows[0] != AI_ANALYSIS_HEADERS:
            raise SheetsError("Manager AI analysis headers differ; refusing visibility sync")
        source_by_id = {
            str(row[0]).strip(): row
            for row in source_rows[1:]
            if row and str(row[0]).strip()
        }
        hide, show = [], []
        for row_number, row in enumerate(target_rows[1:], start=2):
            if not row or not str(row[0]).strip():
                continue
            source = source_by_id.get(str(row[0]).strip())
            ai_decision = str(source[8]).strip() if source and len(source) > 8 else ""
            deadline = source[2] if source and len(source) > 2 else (row[2] if len(row) > 2 else "")
            should_hide = (
                ai_decision not in MANAGER_VISIBLE_AI_DECISIONS
                or not submission_deadline_has_required_time(deadline)
            )
            (hide if should_hide else show).append(row_number)

        def requests_for(rows, hidden):
            return [
                {"updateDimensionProperties": {"range": {
                    "sheetId": sheet["sheetId"], "dimension": "ROWS",
                    "startIndex": row_number - 1, "endIndex": row_number,
                }, "properties": {"hiddenByUser": hidden}, "fields": "hiddenByUser"}}
                for row_number in rows
            ]

        # Keep requests modest for Sheets API reliability on a long-lived
        # manager register.
        for rows, hidden in ((hide, True), (show, False)):
            for offset in range(0, len(rows), 200):
                requests = requests_for(rows[offset: offset + 200], hidden)
                if requests:
                    target.request(":batchUpdate", "POST", {"requests": requests})
        return {"enabled": True, "hidden": len(hide), "shown": len(show), "unchanged": 0}

    def sync_perspective_register(self, source_rows=None):
        """Append manager-selected prospects to a permanent, visible shortlist.

        A prospect is deliberately copied only once and is never removed or
        hidden afterwards.  It represents a tender worth remembering even if
        its live submission deadline expires or it disappears from the working
        AI queue.  The source AI sheet remains the place where managers make
        their decisions; this tab is a read-only historical collection.
        """
        source_rows = source_rows or self.populated_values("'AI-анализ'", "U")
        if not source_rows or source_rows[0] != AI_ANALYSIS_HEADERS:
            raise SheetsError("AI analysis headers differ; refusing prospect sync")

        sheet = self.target_sheet(PERSPECTIVE_SHEET_TITLE, create=True)
        prefix = "'" + PERSPECTIVE_SHEET_TITLE.replace("'", "''") + "'"
        current_rows = self.populated_values(prefix, "U")
        is_new = not current_rows or not any(current_rows[0])
        if not is_new and current_rows[0] != AI_ANALYSIS_HEADERS:
            raise SheetsError("Prospect register headers differ; refusing to overwrite")
        if is_new:
            self.request(
                "/values:batchUpdate",
                "POST",
                {
                    "valueInputOption": "RAW",
                    "data": [{"range": prefix + "!A1:U1", "values": [AI_ANALYSIS_HEADERS]}],
                },
            )
            manager_names = self.manager_names()
            self.request(
                ":batchUpdate",
                "POST",
                {
                    "requests": [
                        {
                            "updateSheetProperties": {
                                "properties": {
                                    "sheetId": sheet["sheetId"],
                                    "gridProperties": {"frozenRowCount": 1, "frozenColumnCount": 4},
                                },
                                "fields": "gridProperties.frozenRowCount,gridProperties.frozenColumnCount",
                            }
                        },
                        {
                            "repeatCell": {
                                "range": {"sheetId": sheet["sheetId"], "startRowIndex": 0, "endRowIndex": 1,
                                          "startColumnIndex": 0, "endColumnIndex": len(AI_ANALYSIS_HEADERS)},
                                "cell": {"userEnteredFormat": {
                                    "backgroundColor": {"red": 0.93, "green": 0.93, "blue": 0.93},
                                    "textFormat": {"bold": True}, "wrapStrategy": "WRAP",
                                }},
                                "fields": "userEnteredFormat",
                            }
                        },
                        {
                            "setBasicFilter": {
                                "filter": {"range": {"sheetId": sheet["sheetId"], "startRowIndex": 0,
                                                      "startColumnIndex": 0, "endColumnIndex": len(AI_ANALYSIS_HEADERS)}}
                            }
                        },
                        {
                            "setDataValidation": {
                                "range": {"sheetId": sheet["sheetId"], "startRowIndex": 1, "endRowIndex": 1000,
                                          "startColumnIndex": 6, "endColumnIndex": 7},
                                "rule": {"condition": {"type": "ONE_OF_LIST", "values": [
                                    {"userEnteredValue": item} for item in MANAGER_DECISIONS
                                ]}, "strict": True, "showCustomUi": True},
                            }
                        },
                        {
                            "setDataValidation": {
                                "range": {"sheetId": sheet["sheetId"], "startRowIndex": 1, "endRowIndex": 1000,
                                          "startColumnIndex": 7, "endColumnIndex": 8},
                                "rule": {"condition": {"type": "ONE_OF_LIST", "values": [
                                    {"userEnteredValue": name} for name in manager_names
                                ]}, "strict": True, "showCustomUi": True},
                            }
                        },
                    ]
                },
            )
            current_rows = [AI_ANALYSIS_HEADERS]

        existing_ids = {
            str(row[0]).strip() for row in current_rows[1:]
            if row and str(row[0]).strip()
        }
        additions = []
        for source in source_rows[1:]:
            if not source or not str(source[0]).strip():
                continue
            row = list(source[:len(AI_ANALYSIS_HEADERS)])
            row += [""] * (len(AI_ANALYSIS_HEADERS) - len(row))
            tender_id = str(row[0]).strip()
            if row[6] == MANAGER_PROSPECTIVE and tender_id not in existing_ids:
                additions.append(row)
                existing_ids.add(tender_id)
        if additions:
            last_real_row = max(
                (number for number, row in enumerate(current_rows[1:], start=2)
                 if row and str(row[0]).strip()),
                default=1,
            )
            start = last_real_row + 1
            end = start + len(additions) - 1
            self.request(
                "/values:batchUpdate",
                "POST",
                {"valueInputOption": "USER_ENTERED",
                 "data": [{"range": f"{prefix}!A{start}:U{end}", "values": additions}]},
            )
            self.request(
                ":batchUpdate",
                "POST",
                {"requests": [
                    {"repeatCell": {
                        "range": {"sheetId": sheet["sheetId"], "startRowIndex": start - 1, "endRowIndex": end,
                                  "startColumnIndex": 0, "endColumnIndex": len(AI_ANALYSIS_HEADERS)},
                        "cell": {"userEnteredFormat": {
                            "backgroundColor": {"red": 1, "green": 0.95, "blue": 0.6},
                            "wrapStrategy": "WRAP", "verticalAlignment": "TOP",
                        }},
                        "fields": "userEnteredFormat.backgroundColor,userEnteredFormat.wrapStrategy,userEnteredFormat.verticalAlignment",
                    }}
                ]},
            )
        return {"added": len(additions), "stored": len(existing_ids)}

    def _ensure_manager_ai_layout(self, manager_names=None):
        """Normalise the manager copy once, without changing any tender rows."""
        sheet = self.target_sheet("AI-анализ", create=False)
        if not sheet:
            raise SheetsError("Manager workbook has no AI-анализ sheet")
        header = (self.values("'AI-анализ'!A1:U1") or [[]])[0]
        legacy = [item for item in AI_ANALYSIS_HEADERS if item != "Менеджер"]
        if header == legacy:
            self.request(
                ":batchUpdate",
                "POST",
                {
                    "requests": [
                        {
                            "insertDimension": {
                                "range": {
                                    "sheetId": sheet["sheetId"], "dimension": "COLUMNS",
                                    "startIndex": 4, "endIndex": 5,
                                },
                                "inheritFromBefore": True,
                            }
                        },
                        {
                            "updateCells": {
                                "range": {"sheetId": sheet["sheetId"], "startRowIndex": 0, "endRowIndex": 1, "startColumnIndex": 4, "endColumnIndex": 5},
                                "rows": [{"values": [{"userEnteredValue": {"stringValue": "Менеджер"}}]}],
                                "fields": "userEnteredValue",
                            }
                        },
                        {
                            "repeatCell": {
                                "range": {"sheetId": sheet["sheetId"], "startRowIndex": 1, "endRowIndex": 1000, "startColumnIndex": 4, "endColumnIndex": 5},
                                "cell": {}, "fields": "userEnteredValue",
                            }
                        },
                    ]
                },
            )
        elif header != AI_ANALYSIS_HEADERS:
            raise SheetsError("Manager AI analysis headers differ; refusing to overwrite")
        manager_names = manager_names or MANAGER_NAMES
        self.request(
            ":batchUpdate",
            "POST",
            {
                "requests": [
                    {
                        "updateSheetProperties": {
                            "properties": {"sheetId": sheet["sheetId"], "gridProperties": {"frozenRowCount": 1, "frozenColumnCount": 4}},
                            "fields": "gridProperties.frozenRowCount,gridProperties.frozenColumnCount",
                        }
                    },
                    {
                        "setDataValidation": {
                            "range": {"sheetId": sheet["sheetId"], "startRowIndex": 1, "endRowIndex": 1000, "startColumnIndex": 6, "endColumnIndex": 7},
                            "rule": {
                                "condition": {"type": "ONE_OF_LIST", "values": [{"userEnteredValue": item} for item in MANAGER_DECISIONS]},
                                "strict": True,
                                "showCustomUi": True,
                            },
                        }
                    },
                    {
                        "setDataValidation": {
                            "range": {"sheetId": sheet["sheetId"], "startRowIndex": 1, "endRowIndex": 1000, "startColumnIndex": 7, "endColumnIndex": 8},
                            "rule": {"condition": {"type": "ONE_OF_LIST", "values": [{"userEnteredValue": name} for name in manager_names]}, "strict": True, "showCustomUi": True},
                        }
                    },
                ]
            },
        )
        # Keep controls current on an existing sheet as well as a newly created
        # one.  The source workbook can predate a later decision category.
        self.request(
            ":batchUpdate",
            "POST",
            {"requests": [
                {"setDataValidation": {
                    "range": {"sheetId": sheet["sheetId"], "startRowIndex": 1, "endRowIndex": 1000,
                              "startColumnIndex": 6, "endColumnIndex": 7},
                    "rule": {"condition": {"type": "ONE_OF_LIST", "values": [
                        {"userEnteredValue": item} for item in MANAGER_DECISIONS
                    ]}, "strict": True, "showCustomUi": True},
                }},
                {"setDataValidation": {
                    "range": {"sheetId": sheet["sheetId"], "startRowIndex": 1, "endRowIndex": 1000,
                              "startColumnIndex": 7, "endColumnIndex": 8},
                    "rule": {"condition": {"type": "ONE_OF_LIST", "values": [
                        {"userEnteredValue": name} for name in manager_names
                    ]}, "strict": True, "showCustomUi": True},
                }},
            ]},
        )
        self.format_ai_price_column(sheet)
        self.ensure_prospective_format(sheet)

    def ensure_prospective_format(self, sheet=None):
        """Colour a selected prospect yellow without duplicating sheet rules."""
        sheet = sheet or self.target_sheet("AI-анализ", create=False)
        if not sheet:
            return
        formula = '=AND($G2="Перспективный")'
        metadata = self.metadata()
        current = next(
            (item for item in metadata.get("sheets", [])
             if item.get("properties", {}).get("sheetId") == sheet["sheetId"]),
            {},
        ).get("conditionalFormats", [])
        for rule in current:
            values = rule.get("booleanRule", {}).get("condition", {}).get("values", [])
            if any(value.get("userEnteredValue") == formula for value in values):
                return
        self.request(
            ":batchUpdate",
            "POST",
            {
                "requests": [{
                    "addConditionalFormatRule": {
                        "index": len(current),
                        "rule": {
                            "ranges": [{
                                "sheetId": sheet["sheetId"], "startRowIndex": 1,
                                "endRowIndex": sheet.get("gridProperties", {}).get("rowCount", 1000),
                                "startColumnIndex": 0, "endColumnIndex": len(AI_ANALYSIS_HEADERS),
                            }],
                            "booleanRule": {
                                "condition": {"type": "CUSTOM_FORMULA", "values": [
                                    {"userEnteredValue": formula}
                                ]},
                                "format": {"backgroundColor": {"red": 1, "green": 0.95, "blue": 0.6}},
                            },
                        },
                    }
                }]
            },
        )

    def format_ai_price_column(self, sheet=None):
        """Show numeric tender prices with readable thousands separators."""
        sheet = sheet or self.target_sheet("AI-анализ", create=False)
        if not sheet:
            return
        # Formatting an entire column is equivalent to formatting every
        # occupied price cell, but avoids a slow 1,000-row read on each queue
        # refresh.  That read was the most frequent source of a transient
        # Sheets timeout after the daily search.
        self.request(":batchUpdate", "POST", {"requests": [{"repeatCell": {
            "range": {"sheetId": sheet["sheetId"], "startRowIndex": 1,
                      "endRowIndex": 1000, "startColumnIndex": 3, "endColumnIndex": 4},
            "cell": {"userEnteredFormat": {
                "numberFormat": {"type": "NUMBER", "pattern": "#,##0.##"},
            }},
            "fields": "userEnteredFormat.numberFormat",
        }}]})

    def normalize_ai_price_values(self):
        """Convert legacy text prices in the manager copy without touching formulas."""
        sheet = self.target_sheet("AI-анализ", create=False)
        if not sheet:
            return
        writes = []
        for row_number, row in enumerate(self.values("'AI-анализ'!D2:D1000"), start=2):
            value = row[0] if row else ""
            numeric = price_as_number(value)
            if isinstance(numeric, float) and str(value).strip() != "":
                writes.append({"range": f"'AI-анализ'!D{row_number}", "values": [[numeric]]})
        for offset in range(0, len(writes), 100):
            self.request(
                "/values:batchUpdate", "POST",
                {"valueInputOption": "USER_ENTERED", "data": writes[offset:offset + 100]},
            )
        self.format_ai_price_column(sheet)

    def ensure_crm_status_column(self):
        """Reserve V for the CRM result without modifying manager decisions."""
        sheet = self.target_sheet("AI-анализ", create=False)
        if not sheet:
            raise SheetsError("Manager workbook has no AI-анализ sheet")
        current = self.values("'AI-анализ'!V1:V1")
        if current and current[0] and current[0][0] not in ("", CRM_STATUS_HEADER):
            raise SheetsError("Column V is already in use")
        if sheet["gridProperties"]["columnCount"] < 22:
            self.request(":batchUpdate", "POST", {"requests": [{"updateSheetProperties": {
                                "properties": {"sheetId": sheet["sheetId"], "gridProperties": {"columnCount": 22}},
                "fields": "gridProperties.columnCount",
            }}]})
        if not current or not current[0] or not current[0][0]:
            self.request("/values/" + quote("'AI-анализ'!V1", safe="") + "?valueInputOption=RAW", "PUT", {
                "range": "'AI-анализ'!V1", "majorDimension": "ROWS", "values": [[CRM_STATUS_HEADER]]
            })

    def target_sheet(self, title=None, create=False):
        title = title or self.settings.sheet_title
        sheets = [x["properties"] for x in self.metadata().get("sheets", [])]
        existing = next((x for x in sheets if x["title"] == title), None)
        if existing or not create:
            return existing
        if len(sheets) == 1 and sheets[0]["title"] in {"Лист1", "Sheet1"}:
            initial = sheets[0]
            prefix = "'" + initial["title"].replace("'", "''") + "'"
            if not self.values(prefix + "!A1:AA2"):
                self.request(
                    ":batchUpdate",
                    "POST",
                    {
                        "requests": [
                            {
                                "updateSheetProperties": {
                                    "properties": {
                                        "sheetId": initial["sheetId"],
                                        "title": title,
                                    },
                                    "fields": "title",
                                }
                            }
                        ]
                    },
                )
                return self.target_sheet(title)
        # addSheet is not idempotent. On ambiguous failure inspect the resulting state.
        try:
            self.request(
                ":batchUpdate",
                "POST",
                {
                    "requests": [
                        {
                            "addSheet": {
                                "properties": {
                                    "title": title,
                                    "gridProperties": {"rowCount": 1000, "columnCount": len(HEADERS)},
                                }
                            }
                        }
                    ]
                },
                retry=False,
            )
        except SheetsError:
            existing = self.target_sheet(title)
            if not existing:
                raise
            return existing
        return self.target_sheet(title)

    def sync(self, records):
        """Backward-compatible one-tab sync used by diagnostics and existing tests."""
        return self._sync_tab(self.settings.sheet_title, records, set())

    def sync_partitioned(self, buckets):
        """Synchronise mutually-exclusive review queues without losing candidates.

        A record is written and read back in its destination first.  Only after that
        proof is received are stale copies cleared from the other managed tabs.
        Re-running after an interrupted move therefore reconciles safely.
        """
        titles = (self.settings.sheet_title, "Партнёрам", "Нецелевые")
        if set(buckets) != set(titles):
            raise SheetsError("Unexpected review queue names")
        ids = [str(record["id"]) for records in buckets.values() for record in records]
        if len(ids) != len(set(ids)):
            raise SheetsError("A tender cannot belong to more than one review queue")
        managed_ids = set(ids)
        # Phase 1 delivers every destination. Phase 2 removes stale copies only
        # after all destinations are known to be present.
        result = {title: self._sync_tab(title, buckets[title], set()) for title in titles}
        for title in titles:
            cleanup = self._sync_tab(title, buckets[title], managed_ids)
            result[title]["cleared"] = cleanup["cleared"]
            result[title]["written_rows"] += cleanup["written_rows"]
        return result

    def reference(self, defaults):
        """Load editable keywords/rules, creating a human-friendly source once."""
        title = "Справочник"
        if not self.target_sheet(title):
            self._write_reference(defaults)
            return defaults
        # The editable reference normally has only a few hundred populated
        # rows.  Avoid asking Sheets to materialise an unused 1,000-row tail
        # during every operational command.
        rows = self.populated_values("'Справочник'", "J", max_rows=500)
        if not rows or not any(rows[0]):
            self._write_reference(defaults)
            return defaults
        keyword_at = next((i for i, row in enumerate(rows) if row and row[0] == "Ключевики"), None)
        filter_at = next((i for i, row in enumerate(rows) if row and row[0] == "Фильтры отбора"), None)
        if keyword_at is None or filter_at is None:
            raise SheetsError("Reference tab layout was changed; restore its section headings")
        keywords, rules = [], []
        for row in rows[keyword_at + 2 : filter_at]:
            row = row + [""] * 10
            if row[0] and row[4].strip().lower() not in {"нет", "false", "0"}:
                keywords.append({"category": row[1], "label": row[2], "query": row[3]})
        for row in rows[filter_at + 2 :]:
            row = row + [""] * 10
            if not row[0]:
                continue
            if row[7].strip().lower() in {"нет", "false", "0"}:
                continue
            if row[2] not in {"direct", "partner", "non_target"}:
                raise SheetsError(f"Reference rule {row[0]} has an unknown route")
            try:
                priority = int(row[1])
                for pattern in filter(None, (row[4] + "\n" + row[5]).splitlines()):
                    re.compile(pattern.removeprefix("!"), re.I)
            except (ValueError, re.error) as error:
                raise SheetsError(f"Reference rule {row[0]} is invalid") from error
            rules.append(
                {
                    "id": row[0],
                    "priority": priority,
                    "bucket": row[2],
                    "name": row[3],
                    "all": row[4],
                    "any": row[5],
                    "reason": row[6],
                    "enabled": True,
                }
            )
        if not keywords or not rules:
            raise SheetsError("Reference has no active keywords or filters")
        # Newly shipped safety rules take effect even before an administrator
        # opens the reference tab; existing user-edited rules keep precedence.
        present = {rule["id"] for rule in rules}
        missing_rules = [rule for rule in defaults["rules"] if rule["id"] not in present]
        if missing_rules:
            # Shipped safety filters must be visible and editable, not only
            # silently applied in memory. Append them below the existing filter
            # list so no user-authored rule is moved or overwritten.
            first_free = next(
                (index for index in range(filter_at + 2, len(rows)) if not rows[index] or not rows[index][0]),
                len(rows),
            )
            values = [
                [
                    rule["id"], rule["priority"], rule["bucket"], rule["name"],
                    rule["all"], rule["any"], rule["reason"], "да", "",
                ]
                for rule in missing_rules
            ]
            self.request(
                "/values/" + quote(f"'Справочник'!A{first_free + 1}:I{first_free + len(values)}", safe="")
                + "?valueInputOption=RAW",
                "PUT",
                {"values": values},
            )
        rules.extend(missing_rules)
        self._write_operator_help()
        return {"keywords": keywords, "rules": rules}

    def _write_operator_help(self):
        """Keep the private operator-panel access instructions beside rules.

        This is only a convenience note for an operator.  In some workbooks
        the reference sheet is protected while the working queue sheets remain
        editable for the service account.  A protected note must never stop
        the collection, document registry, or AI queue from running.
        """
        rows = [
            ["Панель управления"],
            ["Адрес в браузере", "http://localhost:18091"],
            ["PowerShell-команда", 'ssh -i "C:\\Users\\Andrey\\Documents\\ChatGPT\\Скрипт для тендоров\\.secrets\\server_ed25519" -L 18091:127.0.0.1:18091 codex-rtm@62.109.6.159'],
            ["Как открыть", "Запустить команду, не закрывать окно PowerShell, затем открыть адрес выше."],
        ]
        try:
            self.request(
                "/values/" + quote("'Справочник'!K1:L4", safe="") + "?valueInputOption=RAW",
                "PUT",
                {"values": rows},
            )
        except SheetsError as error:
            LOG.warning("Operator help note was not updated: %s", error)

    def _write_reference(self, defaults):
        sheet = self.target_sheet("Справочник", create=True)
        rows = [
            ["Справочник поиска"],
            ["Меняйте только строки таблиц. Изменения применяются при следующем ежедневном запуске."],
            [],
            ["Ключевики"],
            ["ID", "Категория", "Направление", "Запрос TenderLand", "Активно", "Комментарий"],
        ]
        for index, item in enumerate(defaults["keywords"], 1):
            rows.append([f"keyword-{index:03d}", item["category"], item["label"], item["query"], "да", ""])
        rows += [
            [],
            ["Фильтры отбора"],
            [
                "ID",
                "Приоритет",
                "Маршрут",
                "Название",
                "Все условия (каждое с новой строки; ! = нет)",
                "Любое условие",
                "Причина",
                "Активно",
                "Комментарий",
            ],
        ]
        for item in defaults["rules"]:
            rows.append(
                [
                    item["id"],
                    item["priority"],
                    item["bucket"],
                    item["name"],
                    item["all"],
                    item["any"],
                    item["reason"],
                    "да",
                    "",
                ]
            )
        prefix = "'Справочник'"
        self.request(
            "/values/" + quote(prefix + "!A1:I" + str(len(rows)), safe="") + "?valueInputOption=RAW",
            "PUT",
            {"values": rows},
        )
        self.request(
            "/values/" + quote(prefix + "!H4:H" + str(4 + len(MANAGER_NAMES)), safe="") + "?valueInputOption=RAW",
            "PUT",
            {"values": [["Менеджеры"], *[[name] for name in MANAGER_NAMES]]},
        )
        self.format_sheet(sheet["sheetId"])
        self.format_data(sheet["sheetId"], len(rows))

    def sync_documents(self, documents, tenders=()):
        title, headers = (
            "Документы",
            [
                "ID TenderLand",
                "Название тендера",
                "",
                "",
                "Ссылки первоисточников",
                "Документы в Google Drive",
                "Статусы архива",
                "Доступ",
                "Обновлено",
            ],
        )
        sheet = self.target_sheet(title, create=True)
        prefix = "'Документы'"
        existing = self.values(prefix + "!A1:J10000")
        existing_header = [(value or "") for value in existing[0]] if existing else []
        prior_headers = [
            "ID TenderLand", "Тип", "Документ", "Ссылка первоисточника", "Ссылка Google Drive",
            "Статус архива", "Доступ", "SHA-256", "Найдено",
        ]
        current_headers = [
            "ID TenderLand", "Название тендера", "Тип", "Документ", "Ссылка первоисточника",
            "Ссылка Google Drive", "Статус архива", "Доступ", "SHA-256", "Найдено",
        ]
        legacy_headers = ["ID TenderLand", "Тип", "Документ", "Ссылка", "Доступ", "SHA-256", "Найдено"]
        normalized_header = existing_header[: len(headers)]
        if (
            existing
            and any(existing_header)
            and normalized_header != headers
            and existing_header != prior_headers
            and existing_header != current_headers
            and existing_header != legacy_headers
        ):
            raise SheetsError("Document registry headers differ; refusing to overwrite")
        # Entry pages are retained in PostgreSQL for audit, but this tab is for
        # actual tender attachments. Showing landing pages here misled reviewers.
        attachments = []
        seen_content = set()
        for document in documents:
            if document["kind"] in {"tenderland_card", "source_entry"}:
                continue
            # Telephone/mail/javascript links from a source page are not
            # attachments and must never appear in the operator registry.
            if not document["url"].startswith(("https://", "http://")):
                continue
            # Old archive attempts could expand Office containers into their
            # internal XML members. They are audit artefacts, never useful
            # tender documents for a manager and must not pollute the sheet.
            if document["url"].startswith("zip://") or document["access_status"] == "archived_from_zip":
                continue
            # A platform can publish identical files separately and as a ZIP.
            # Keep one usable Drive link per tender/file, while PostgreSQL keeps
            # every source URL for audit and future retry.
            fingerprint = (document["tender_id"], document.get("sha256"))
            if document.get("sha256") and fingerprint in seen_content:
                continue
            if document.get("sha256"):
                seen_content.add(fingerprint)
            attachments.append(document)
        grouped = {
            tender["id"]: {"title": tender.get("title", ""), "documents": []}
            for tender in tenders
        }
        # Keep the registry aligned one-to-one with the target-tender queue.
        # A tender can temporarily have no public attachment: it must still be
        # visible as an empty row instead of silently disappearing from the
        # document workflow.
        for document in documents:
            grouped.setdefault(
                document["tender_id"],
                {"title": document.get("tender_title", ""), "documents": []},
            )
        for document in attachments:
            group = grouped.setdefault(
                document["tender_id"],
                {"title": document.get("tender_title", ""), "documents": []},
            )
            group["documents"].append(document)
        def links_cell(items, url_key, with_title=False):
            parts, runs, position = [], [], 0
            for item in items:
                url = item.get(url_key) or ""
                if not url:
                    continue
                label = f"{item['title']}: " if with_title else ""
                text = label + url
                if parts:
                    position += 1  # newline between independently clickable links
                parts.append(text)
                link_start = position + len(label)
                link_end = link_start + len(url)
                if label:
                    runs.append({"startIndex": position, "format": {}})
                # zip:// is an internal audit pointer after unpacking. Google
                # Sheets only accepts public HTTP(S) addresses as rich links.
                if url.startswith(("https://", "http://")):
                    runs.extend(
                        [
                            {"startIndex": link_start, "format": {"link": {"uri": url}}},
                            {"startIndex": link_end, "format": {}},
                        ]
                    )
                position += len(text)
            value = "\n".join(parts)
            # Google Sheets does not accept a run that starts after the final
            # character; terminal reset runs are therefore unnecessary.
            return value, [run for run in runs if run["startIndex"] < len(value)]

        rows, link_cells = [headers], []
        for tender_id, group in grouped.items():
            items = group["documents"]
            tenderland_items = [x for x in items if x["access_status"] == "tenderland_download"]
            source_text, source_runs = links_cell(tenderland_items or items, "url")
            drive_text, drive_runs = links_cell(items, "archive_url", with_title=True)
            rows.append(
                [
                    tender_id,
                    group["title"],
                    "",
                    "",
                    source_text,
                    drive_text,
                    "\n".join(sorted({x.get("archive_status") or "pending" for x in items}))
                    if items
                    else "нет документов",
                    "\n".join(sorted({x["access_status"] for x in items}))
                    if items
                    else "не найдено в TenderLand",
                    max((x["discovered_at"] for x in items), default=""),
                ]
            )
            link_cells.append((source_text, source_runs, drive_text, drive_runs))
        if len(rows) > sheet["gridProperties"]["rowCount"]:
            self.request(
                ":batchUpdate",
                "POST",
                {
                    "requests": [
                        {
                            "updateSheetProperties": {
                                "properties": {
                                    "sheetId": sheet["sheetId"],
                                    "gridProperties": {"rowCount": len(rows) + 100},
                                },
                                "fields": "gridProperties.rowCount",
                            }
                        }
                    ]
                },
            )
        writes = [{"range": prefix + f"!A{i}:I{i}", "values": [row]} for i, row in enumerate(rows, 1)]
        old_end = len(existing)
        for i in range(len(rows) + 1, old_end + 1):
            writes.append({"range": prefix + f"!A{i}:J{i}", "values": [[""] * 10]})
        for offset in range(0, len(writes), 100):
            self.request(
                "/values:batchUpdate",
                "POST",
                {"valueInputOption": "RAW", "data": writes[offset : offset + 100]},
            )
        # A plain cell value can only auto-detect one link.  Rich-text runs make
        # every URL in E and F independently clickable for people and the AI.
        for offset in range(0, len(link_cells), 100):
            segment = link_cells[offset : offset + 100]
            self.request(
                ":batchUpdate",
                "POST",
                {
                    "requests": [
                        {
                            "updateCells": {
                                "start": {
                                    "sheetId": sheet["sheetId"],
                                    "rowIndex": offset + 1,
                                    "columnIndex": 4,
                                },
                                "rows": [
                                    {
                                        "values": [
                                            {
                                                "userEnteredValue": {"stringValue": source_text},
                                                "textFormatRuns": source_runs,
                                            },
                                            {"userEnteredValue": {"stringValue": drive_text}, "textFormatRuns": drive_runs},
                                        ]
                                    }
                                    for source_text, source_runs, drive_text, drive_runs in segment
                                ],
                                "fields": "userEnteredValue,textFormatRuns",
                            }
                        }
                    ]
                },
            )
        # C and D are deliberately hidden: the concise view begins with the
        # tender identity and keeps the full Drive document set in column F.
        self.request(
            ":batchUpdate",
            "POST",
            {
                "requests": [
                    {
                        "updateDimensionProperties": {
                            "range": {"sheetId": sheet["sheetId"], "dimension": "COLUMNS", "startIndex": 2, "endIndex": 4},
                            "properties": {"hiddenByUser": True},
                            "fields": "hiddenByUser",
                        }
                    }
                ]
            },
        )
        if not existing or not any(existing[0]):
            self.format_sheet(sheet["sheetId"])
        return {"rows": len(grouped), "documents": len(attachments)}

    def document_tender_ids(self):
        """Return existing registry IDs so an expired tender is retained, not reintroduced."""
        if not self.target_sheet("Документы", create=False):
            return set()
        return {
            str(row[0]).strip()
            for row in self.values("'Документы'!A2:A10000")
            if row and str(row[0]).strip()
        }

    def ensure_ai_analysis(self):
        title = "AI-анализ"
        headers = AI_ANALYSIS_HEADERS
        sheet = self.target_sheet(title, create=True)
        manager_names = self.manager_names()
        prefix = "'AI-анализ'"
        existing = self.values(prefix + "!A1:U2")
        if existing and any(existing[0]) and existing[0] != headers:
            raise SheetsError("AI analysis headers differ; refusing to overwrite")
        if not existing or not any(existing[0]):
            self.request(
                "/values:batchUpdate",
                "POST",
                {"valueInputOption": "RAW", "data": [{"range": prefix + "!A1:U1", "values": [headers]}]},
            )
            self.request(
                ":batchUpdate",
                "POST",
                {
                    "requests": [
                        {
                            "updateSheetProperties": {
                                "properties": {
                                    "sheetId": sheet["sheetId"],
                                    "gridProperties": {"frozenRowCount": 1, "frozenColumnCount": 4},
                                },
                                "fields": "gridProperties.frozenRowCount,gridProperties.frozenColumnCount",
                            }
                        },
                        {
                            "setDataValidation": {
                                "range": {
                                    "sheetId": sheet["sheetId"],
                                    "startRowIndex": 1,
                                    "endRowIndex": 1000,
                                    "startColumnIndex": 6,
                                    "endColumnIndex": 7,
                                },
                                "rule": {
                                    "condition": {
                                        "type": "ONE_OF_LIST",
                                        "values": [{"userEnteredValue": item} for item in MANAGER_DECISIONS],
                                    },
                                    "strict": True,
                                    "showCustomUi": True,
                                },
                            }
                        },
                        {
                            "setDataValidation": {
                                "range": {
                                    "sheetId": sheet["sheetId"],
                                    "startRowIndex": 1,
                                    "endRowIndex": 1000,
                                    "startColumnIndex": 7,
                                    "endColumnIndex": 8,
                                },
                                "rule": {
                                    "condition": {
                                        "type": "ONE_OF_LIST",
                                        "values": [{"userEnteredValue": name} for name in manager_names],
                                    },
                                    "strict": True,
                                    "showCustomUi": True,
                                },
                            }
                        },
                    ]
                },
            )
        # The list can change after the sheet was first created, so refresh
        # validation on every run instead of leaving an older dropdown behind.
        self.request(
            ":batchUpdate",
            "POST",
            {"requests": [
                {"setDataValidation": {
                    "range": {"sheetId": sheet["sheetId"], "startRowIndex": 1, "endRowIndex": 1000,
                              "startColumnIndex": 6, "endColumnIndex": 7},
                    "rule": {"condition": {"type": "ONE_OF_LIST", "values": [
                        {"userEnteredValue": item} for item in MANAGER_DECISIONS
                    ]}, "strict": True, "showCustomUi": True},
                }},
                {"setDataValidation": {
                    "range": {"sheetId": sheet["sheetId"], "startRowIndex": 1, "endRowIndex": 1000,
                              "startColumnIndex": 7, "endColumnIndex": 8},
                    "rule": {"condition": {"type": "ONE_OF_LIST", "values": [
                        {"userEnteredValue": name} for name in manager_names
                    ]}, "strict": True, "showCustomUi": True},
                }},
            ]},
        )
        self.format_ai_price_column(sheet)
        self.ensure_prospective_format(sheet)
        return {"headers": len(headers)}

    def clean_ai_analysis(self, tender_ids=None, retained_ids=None):
        """Keep active tenders in the AI queue and hide retained stale history.

        Existing rows are moved only by deleting entire rows, so human choices,
        comments and row colouring remain attached to their TenderLand ID.
        Missing tender IDs are appended with an empty AI decision: the scheduled
        analyst then knows exactly which rows still await review.
        """
        ai_sheet = self.target_sheet("AI-анализ", create=True)
        self.ensure_ai_analysis()
        if tender_ids is None:
            tender_ids = [
                str(row[0]).strip()
                for row in self.values("'Тендеры'!A2:A1000")
                if row and str(row[0]).strip()
            ]
        tender_ids = list(dict.fromkeys(str(tender_id).strip() for tender_id in tender_ids if str(tender_id).strip()))
        tender_id_set = set(tender_ids)
        retained_ids = list(dict.fromkeys(
            str(tender_id).strip()
            for tender_id in (retained_ids if retained_ids is not None else tender_ids)
            if str(tender_id).strip()
        ))
        retained_id_set = set(retained_ids)
        # Queue maintenance only decides which row IDs to retain or remove.
        # Reading J:U pulls large AI narratives and document evidence without
        # using any of it, and was the dominant source of Sheets timeouts.
        rows = self.column_values("'AI-анализ'", "A")
        if rows and any(rows[0]) and str(rows[0][0]).strip() != AI_ANALYSIS_HEADERS[0]:
            raise SheetsError("AI analysis headers differ; refusing to delete rows")
        kept_ids, removal_rows = set(), []
        for row_index, row in enumerate(rows[1:], start=2):
            tender_id = str(row[0]).strip() if row else ""
            if not tender_id:
                removal_rows.append(row_index)
                continue
            if tender_id not in retained_id_set or tender_id in kept_ids:
                removal_rows.append(row_index)
                continue
            kept_ids.add(tender_id)
        # Delete from bottom to top in bounded batches.  A separate HTTPS
        # request per stale row made a routine queue refresh take minutes and
        # multiplied the chance of a transient Sheets timeout.
        descending_removals = list(reversed(removal_rows))
        for offset in range(0, len(descending_removals), 100):
            requests = [
                {
                    "deleteDimension": {
                        "range": {
                            "sheetId": ai_sheet["sheetId"],
                            "dimension": "ROWS",
                            "startIndex": row_index - 1,
                            "endIndex": row_index,
                        }
                    }
                }
                for row_index in descending_removals[offset: offset + 100]
            ]
            self.request(":batchUpdate", "POST", {"requests": requests})
        missing_ids = [tender_id for tender_id in tender_ids if tender_id not in kept_ids]
        if missing_ids:
            start_row = len(kept_ids) + 2
            self.request(
                "/values:batchUpdate",
                "POST",
                {
                    "valueInputOption": "RAW",
                    "data": [{
                        "range": f"'AI-анализ'!A{start_row}:A{start_row + len(missing_ids) - 1}",
                        "values": [[tender_id] for tender_id in missing_ids],
                    }],
                },
            )
        # Queue rows created above must have the same manual controls as
        # existing rows, including when the row is later picked up by AI.
        manager_names = self.manager_names()
        self.request(
            ":batchUpdate",
            "POST",
            {
                "requests": [
                    {
                        "setDataValidation": {
                            "range": {"sheetId": ai_sheet["sheetId"], "startRowIndex": 1, "endRowIndex": 1000, "startColumnIndex": 6, "endColumnIndex": 7},
                            "rule": {"condition": {"type": "ONE_OF_LIST", "values": [{"userEnteredValue": item} for item in MANAGER_DECISIONS]}, "strict": True, "showCustomUi": True},
                        }
                    },
                    {
                        "setDataValidation": {
                            "range": {"sheetId": ai_sheet["sheetId"], "startRowIndex": 1, "endRowIndex": 1000, "startColumnIndex": 7, "endColumnIndex": 8},
                            "rule": {"condition": {"type": "ONE_OF_LIST", "values": [{"userEnteredValue": name} for name in manager_names]}, "strict": True, "showCustomUi": True},
                        }
                    },
                ]
            },
        )
        last_row = max(2, len(kept_ids) + len(missing_ids) + 1)
        self._refresh_ai_registry_fields(last_row)
        perspectives = self.sync_perspective_register()
        visibility = self.set_ai_visibility(tender_id_set)
        return {
            "removed": len(removal_rows),
            "added": len(missing_ids),
            "kept": len(kept_ids) + len(missing_ids),
            "perspectives": perspectives,
            "visibility": visibility,
        }

    def _set_tab_visibility(self, title, visible_ids, max_rows=10000):
        """Hide non-active tender rows while retaining their existing formatting."""
        visible_ids = {str(tender_id) for tender_id in visible_ids}
        sheet = self.target_sheet(title, create=False)
        if not sheet:
            return {"hidden": 0, "shown": 0}
        rows = self.values("'" + title.replace("'", "''") + f"'!A2:A{max_rows}")
        hide, show = [], []
        for row_number, row in enumerate(rows, start=2):
            if not row or not str(row[0]).strip():
                continue
            (show if str(row[0]).strip() in visible_ids else hide).append(row_number)
        result = {"hidden": 0, "shown": 0}
        for row_numbers, hidden, key in ((hide, True, "hidden"), (show, False, "shown")):
            for offset in range(0, len(row_numbers), 200):
                requests = [
                    {"updateDimensionProperties": {"range": {
                        "sheetId": sheet["sheetId"], "dimension": "ROWS",
                        "startIndex": row_number - 1, "endIndex": row_number,
                    }, "properties": {"hiddenByUser": hidden}, "fields": "hiddenByUser"}}
                    for row_number in row_numbers[offset : offset + 200]
                ]
                if requests:
                    self.request(":batchUpdate", "POST", {"requests": requests})
            result[key] += len(row_numbers)
        return result

    def set_documents_visibility(self, visible_ids):
        """Hide expired tender document rows; their red formatting/history remains."""
        return self._set_tab_visibility("Документы", visible_ids)

    def set_ai_visibility(self, visible_ids):
        """Hide AI rows which are no longer eligible for analysis."""
        return self._set_tab_visibility("AI-анализ", visible_ids, max_rows=500)

    def set_review_visibility(self, visible_ids):
        """Hide expired rows in the three review queues without deleting history."""
        result = {"hidden": 0, "shown": 0}
        for title in (self.settings.sheet_title, "Партнёрам", "Нецелевые"):
            outcome = self._set_tab_visibility(title, visible_ids)
            result["hidden"] += outcome["hidden"]
            result["shown"] += outcome["shown"]
        return result

    def _refresh_ai_registry_fields(self, last_row=500):
        """Fill the non-AI part of the queue directly from the source tabs.

        These columns are intentionally formulas rather than copied values: a
        later daily TenderLand refresh updates title, dates, price, links and
        location without touching a manager's decision or any AI conclusion.
        Column S is reserved for the complete Google Drive document set from
        ``Документы!F``; the analyst must not overwrite it with prose.
        """
        prefix = "'AI-анализ'"
        for cell_range in (f"B2:F{last_row}", f"L2:M{last_row}", f"S2:T{last_row}"):
            self.request("/values/" + quote(prefix + "!" + cell_range, safe="") + ":clear", "POST", {})
        formulas = [
            [
                '=ARRAYFORMULA(IF(A2:A="";"";IFERROR(VLOOKUP(A2:A;\'Тендеры\'!A:B;2;FALSE);"")))',
                '=ARRAYFORMULA(IF(A2:A="";"";IFERROR(VLOOKUP(A2:A;\'Тендеры\'!A:S;19;FALSE);"")))',
                '=ARRAYFORMULA(IF(A2:A="";"";IFERROR(VALUE(SUBSTITUTE(VLOOKUP(A2:A;\'Тендеры\'!A:N;14;FALSE);".";","));"")))',
                '=ARRAYFORMULA(IF(A2:A="";"";HYPERLINK("https://tenderland.ru/Entity/Tender?id="&A2:A;"https://tenderland.ru/Entity/Tender?id="&A2:A)))',
                '=ARRAYFORMULA(IF(A2:A="";"";IFERROR(HYPERLINK(VLOOKUP(A2:A;\'Тендеры\'!A:F;6;FALSE);VLOOKUP(A2:A;\'Тендеры\'!A:F;6;FALSE));"")))',
            ],
        ]
        self.request(
            "/values:batchUpdate", "POST",
            {"valueInputOption": "USER_ENTERED", "data": [
                {"range": prefix + "!B2:F2", "values": formulas},
                {"range": prefix + "!L2:M2", "values": [[
                    '=ARRAYFORMULA(IF(A2:A="";"";IFERROR(VLOOKUP(A2:A;\'Тендеры\'!A:P;16;FALSE);"")))',
                    '=ARRAYFORMULA(IF(A2:A="";"";IFERROR(VLOOKUP(A2:A;\'Тендеры\'!A:T;20;FALSE);"")))',
                ]]},
                {"range": prefix + "!S2:T2", "values": [[
                    '=ARRAYFORMULA(IF(A2:A="";"";IFERROR(VLOOKUP(A2:A;\'Документы\'!A:F;6;FALSE);"")))',
                    '=ARRAYFORMULA(IF(A2:A="";"";IFERROR(VLOOKUP(A2:A;\'Тендеры\'!A:G;7;FALSE);"")))',
                ]]},
            ]},
        )
        self.format_ai_document_links(last_row)

    def refresh_ai_registry_fields(self):
        """Refresh document evidence after an archive pass without rerunning AI."""
        self._refresh_ai_registry_fields()

    def format_ai_document_links(self, last_row=500):
        """Make every document URL in S short, separate and clickable."""
        sheet = self.target_sheet("AI-анализ", create=False)
        if not sheet:
            return
        try:
            rows = self.values(f"'AI-анализ'!S2:S{last_row}")
            requests = []
            for row_index, row in enumerate(rows, start=1):
                value = row[0] if row else ""
                if not value or not URL_PATTERN.search(str(value)):
                    continue
                text, runs = compact_link_text(value)
                requests.append({"updateCells": {
                    "range": {"sheetId": sheet["sheetId"], "startRowIndex": row_index,
                              "endRowIndex": row_index + 1, "startColumnIndex": 18, "endColumnIndex": 19},
                    "rows": [{"values": [{"userEnteredValue": {"stringValue": text}, "textFormatRuns": runs}]}],
                    "fields": "userEnteredValue,textFormatRuns",
                }})
            for offset in range(0, len(requests), 100):
                if requests[offset:offset + 100]:
                    self.request(":batchUpdate", "POST", {"requests": requests[offset:offset + 100]})
        except SheetsError as error:
            # Link shortening is presentation-only.  Preserve the published
            # evidence text and let the next refresh retry it instead of
            # failing the document registry or the AI queue.
            LOG.warning("AI document-link formatting deferred: %s", error)

    def _sync_tab(self, title, records, managed_ids):
        sheet = self.target_sheet(title, create=True)
        prefix = "'" + title.replace("'", "''") + "'"
        columns = len(HEADERS)
        max_rows = sheet["gridProperties"]["rowCount"]
        if max_rows > 100000:
            raise SheetsError("Target tab exceeds 100000 rows; review retention before syncing")
        if sheet["gridProperties"]["columnCount"] < columns:
            self.request(
                ":batchUpdate",
                "POST",
                {
                    "requests": [
                        {
                            "updateSheetProperties": {
                                "properties": {
                                    "sheetId": sheet["sheetId"],
                                    "gridProperties": {"columnCount": columns},
                                },
                                "fields": "gridProperties.columnCount",
                            }
                        }
                    ]
                },
            )
        rows = self.values(f"{prefix}!A1:AD{max_rows}")
        if rows and any(rows[0]) and rows[0] != HEADERS:
            if rows[0] != HEADERS[:-1]:
                raise SheetsError("Target headers differ; refusing to overwrite another table")
        index = {}
        for number, row in enumerate(rows[1:], 2):
            if not row or not row[0]:
                if any(row):
                    raise SheetsError(f"Row {number} has data but no TenderLand ID")
                continue
            tender_id = str(row[0])
            if tender_id in index:
                raise SheetsError(f"Duplicate tender ID in spreadsheet: {tender_id}")
            index[tender_id] = number
        writes = []
        if not rows or not any(rows[0]) or rows[0] != HEADERS:
            writes.append({"range": f"{prefix}!A1:AD1", "values": [HEADERS]})
        # Every managed queue is rendered as a compact list.  Previously we reused
        # holes left by records moved to another tab, which made the sheet look
        # randomly sparse.  The database remains the source of truth, so placing
        # rows consecutively is safe and keeps links/reasons with their tender.
        next_row = 2
        new_count, updated_count = 0, 0
        for record in records:
            number = next_row
            next_row += 1
            if record["id"] not in index:
                new_count += 1
            values = sheet_row(record, record.get("_decision"))
            old = rows[number - 1] if number <= len(rows) else []
            old = [str(x) for x in old] + [""] * (columns - len(old))
            if old != values:
                writes.append({"range": f"{prefix}!A{number}:AD{number}", "values": [values]})
                updated_count += int(record["id"] in index)
        if next_row - 1 > max_rows:
            self.request(
                ":batchUpdate",
                "POST",
                {
                    "requests": [
                        {
                            "updateSheetProperties": {
                                "properties": {
                                    "sheetId": sheet["sheetId"],
                                    "gridProperties": {"rowCount": next_row + 100},
                                },
                                "fields": "gridProperties.rowCount",
                            }
                        }
                    ]
                },
            )
        # Destination rows have been verified above. Now clear stale copies of
        # managed TenderLand IDs, preserving other rows and any manual notes.
        expected_ids = {str(record["id"]) for record in records}
        stale = [
            number
            for tender_id, number in index.items()
            if tender_id in managed_ids - expected_ids or number >= next_row
        ]
        for offset in range(0, len(stale), 100):
            clear_batch = [
                {"range": f"{prefix}!A{number}:AD{number}", "values": [[""] * columns]}
                for number in stale[offset : offset + 100]
            ]
            self.request("/values:batchUpdate", "POST", {"valueInputOption": "RAW", "data": clear_batch})
            writes.extend(clear_batch)
        if not rows or not any(rows[0]):
            self.format_sheet(sheet["sheetId"])
        for offset in range(0, len(writes), 100):
            batch = writes[offset : offset + 100]
            self.request("/values:batchUpdate", "POST", {"valueInputOption": "RAW", "data": batch})
            # Read back exact cells: a successful HTTP response alone is not delivery proof.
            ranges = urlencode([("ranges", item["range"]) for item in batch])
            readback = self.request("/values:batchGet?" + ranges).get("valueRanges", [])
            if len(readback) != len(batch):
                raise SheetsError("Google Sheets readback omitted requested ranges")
            for item, result in zip(batch, readback, strict=True):
                observed = result.get("values", [])
                actual = observed[0] if observed else []
                actual += [""] * (columns - len(actual))
                if actual != item["values"][0]:
                    raise SheetsError("Google Sheets readback mismatch")
            if offset + 100 < len(writes):
                time.sleep(2)
        if new_count:
            self.format_data(sheet["sheetId"], next_row - 1)
        return {
            "new": new_count,
            "updated": updated_count,
            "cleared": len(stale),
            "written_rows": len(writes),
        }

    def format_data(self, sheet_id, last_row):
        requests = []
        # Explicit widths avoid broken header words and keep IDs/numbers readable.
        widths = [
            (0, 1, 140),
            (1, 2, 520),
            (2, 4, 165),
            (4, 6, 240),
            (6, 7, 170),
            (7, 8, 300),
            (8, 9, 160),
            (9, 10, 440),
            (10, 11, 300),
            (11, 12, 165),
            (12, 13, 280),
            (13, 14, 150),
            (14, 15, 100),
            (15, 16, 350),
            (16, 19, 190),
            (19, 20, 300),
            (20, 21, 190),
            (21, 27, 200),
        ]
        for first, end, pixels in widths:
            requests.append(
                {
                    "updateDimensionProperties": {
                        "range": {
                            "sheetId": sheet_id,
                            "dimension": "COLUMNS",
                            "startIndex": first,
                            "endIndex": end,
                        },
                        "properties": {"pixelSize": pixels},
                        "fields": "pixelSize",
                    }
                }
            )
        if last_row > 1:
            requests.append(
                {
                    "repeatCell": {
                        "range": {
                            "sheetId": sheet_id,
                            "startRowIndex": 1,
                            "endRowIndex": last_row,
                            "startColumnIndex": 1,
                            "endColumnIndex": 2,
                        },
                        "cell": {"userEnteredFormat": {"wrapStrategy": "WRAP", "verticalAlignment": "TOP"}},
                        "fields": "userEnteredFormat.wrapStrategy,userEnteredFormat.verticalAlignment",
                    }
                }
            )
        self.request(":batchUpdate", "POST", {"requests": requests})

    def format_sheet(self, sheet_id):
        self.request(
            ":batchUpdate",
            "POST",
            {
                "requests": [
                    {
                        "updateSpreadsheetProperties": {
                            "properties": {"timeZone": "Europe/Moscow"},
                            "fields": "timeZone",
                        }
                    },
                    {
                        "updateSheetProperties": {
                            "properties": {
                                "sheetId": sheet_id,
                                "gridProperties": {"frozenRowCount": 1, "frozenColumnCount": 2},
                            },
                            "fields": "gridProperties.frozenRowCount,gridProperties.frozenColumnCount",
                        }
                    },
                    {
                        "repeatCell": {
                            "range": {
                                "sheetId": sheet_id,
                                "startRowIndex": 0,
                                "endRowIndex": 1,
                                "startColumnIndex": 0,
                                "endColumnIndex": len(HEADERS),
                            },
                            "cell": {
                                "userEnteredFormat": {
                                    "backgroundColor": {"red": 0.93, "green": 0.93, "blue": 0.93},
                                    "textFormat": {"bold": True},
                                    "wrapStrategy": "WRAP",
                                }
                            },
                            "fields": "userEnteredFormat",
                        }
                    },
                    {
                        "updateDimensionProperties": {
                            "range": {
                                "sheetId": sheet_id,
                                "dimension": "ROWS",
                                "startIndex": 0,
                                "endIndex": 1,
                            },
                            "properties": {"pixelSize": 60},
                            "fields": "pixelSize",
                        }
                    },
                    {
                        "updateDimensionProperties": {
                            "range": {
                                "sheetId": sheet_id,
                                "dimension": "COLUMNS",
                                "startIndex": 1,
                                "endIndex": 2,
                            },
                            "properties": {"pixelSize": 420},
                            "fields": "pixelSize",
                        }
                    },
                    {
                        "setBasicFilter": {
                            "filter": {
                                "range": {
                                    "sheetId": sheet_id,
                                    "startRowIndex": 0,
                                    "startColumnIndex": 0,
                                    "endColumnIndex": len(HEADERS),
                                }
                            }
                        }
                    },
                ]
            },
        )
