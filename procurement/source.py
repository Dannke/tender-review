import hashlib
import json
import re
from dataclasses import dataclass
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .domain import InputError, encoded, source_moment

HOST = "www.find-tender.service.gov.uk"
BASE = f"https://{HOST}"
PACKAGE = "/api/1.0/ocdsReleasePackages/"
OCID = r"ocds-h6vhtk-[a-f0-9]{6}"
NOTICE = r"[0-9]{6}-[0-9]{4}"
MAX_BYTES = 16 * 1024 * 1024
FIELDS = {
    "submission": ("tenderPeriod", "Срок подачи"),
    "questions": ("enquiryPeriod", "Срок вопросов"),
}
TENDER_TAGS = {"tender", "tenderUpdate"}
PRE_TENDER = {"planning", "planningUpdate", "tenderPlanning"}
OUTCOME_TAGS = {"award", "awardUpdate", "awardCancellation", "contract", "contractUpdate",
                "contractAmendment", "implementation", "contractTermination"}
MISSING = object()


class SourceError(InputError):
    def __init__(self, message, status=502, code="source_format"):
        super().__init__(message, status=status, code=code)


def target(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 1024:
        raise InputError("Введите ссылку Find a Tender или OCID.", field="source")
    value = value.strip()
    if re.fullmatch(OCID, value):
        return "process", value
    try:
        parts = urlsplit(value)
        if parts.scheme == "https" and parts.netloc.lower() == HOST:
            notice = re.fullmatch(rf"/Notice/({NOTICE})/?", parts.path)
            process = re.fullmatch(rf"{PACKAGE}({OCID})/?", parts.path)
            if notice:
                return "notice", notice[1]
            if process:
                return "process", process[1]
    except ValueError:
        pass
    raise InputError("Укажите OCID Find a Tender или HTTPS-ссылку на извещение или пакет этого сервиса.", field="source")


def notice_url(release_id):
    return f"{BASE}/Notice/{release_id}" if re.fullmatch(NOTICE, release_id) else ""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def read_package(url):
    request = Request(url, headers={"Accept": "application/json", "User-Agent": "Tender-review-local/1.0"})
    try:
        with build_opener(NoRedirect()).open(request, timeout=5) as response:
            if response.status != 200:
                raise SourceError(f"Find a Tender вернул неожиданный статус HTTP {response.status}.")
            if response.headers.get_content_type() not in ("application/json", "application/ocds+json"):
                raise SourceError("Find a Tender вернул ответ другого формата.")
            payload = response.read(MAX_BYTES + 1)
    except HTTPError as error:
        if error.code == 404:
            raise SourceError("Find a Tender не нашёл извещение или процесс (HTTP 404).", code="source_404") from error
        if error.code == 429:
            raise SourceError("Find a Tender ограничил частоту запросов (HTTP 429).", 503, "source_rate") from error
        if 500 <= error.code < 600:
            raise SourceError(f"Find a Tender временно недоступен (HTTP {error.code}).", 503, "source_http") from error
        if 300 <= error.code < 400:
            raise SourceError("Find a Tender перенаправил запрос. Переход отклонён.", code="source_redirect") from error
        raise SourceError(f"Find a Tender отклонил запрос (HTTP {error.code}).", code="source_http") from error
    except (TimeoutError, URLError, OSError) as error:
        if isinstance(getattr(error, "reason", error), TimeoutError):
            raise SourceError("Find a Tender не ответил вовремя. Повторите проверку позже.", 504, "source_timeout") from error
        raise SourceError("Связь с Find a Tender недоступна. Повторите проверку позже.", 503, "source_network") from error
    if len(payload) > MAX_BYTES:
        raise SourceError("Размер ответа Find a Tender превышает допустимый.")
    def reject_constant(value):
        raise ValueError(value)
    try:
        return json.loads(payload, parse_constant=reject_constant)
    except (ValueError, RecursionError) as error:
        raise SourceError("Find a Tender вернул некорректный JSON.", code="source_json") from error


def releases_in(package):
    if not isinstance(package, dict) or not isinstance(package.get("releases"), list):
        raise SourceError("В ответе Find a Tender отсутствует список публикаций.")
    releases = package["releases"]
    if not releases:
        raise SourceError("В ответе Find a Tender нет публикаций.", code="source_empty")
    if any(not isinstance(release, dict) for release in releases):
        raise SourceError("В ответе Find a Tender есть запись неверного формата.")
    return releases


def fetch_process(value, reader=None):
    reader = reader or read_package
    kind, identifier = target(value)
    if kind == "notice":
        package = reader(BASE + PACKAGE + identifier)
        ids = {release["ocid"] for release in releases_in(package) if release.get("id") == identifier
               and isinstance(release.get("ocid"), str) and re.fullmatch(OCID, release["ocid"])}
        if len(ids) != 1:
            raise SourceError("Из извещения не удалось однозначно определить OCID.")
        identifier = ids.pop()
    route = PACKAGE + identifier
    url = BASE + route
    seen = set()
    releases = []
    for _ in range(10):
        if url in seen:
            break
        seen.add(url)
        package = reader(url)
        releases.extend(release for release in releases_in(package) if release.get("ocid") == identifier)
        links = package.get("links") or {}
        next_page = links.get("next") if isinstance(links, dict) else None
        if not next_page:
            if not releases:
                raise SourceError("В ответе нет публикаций запрошенного процесса.", code="source_empty")
            return identifier, releases
        try:
            parts = urlsplit(next_page)
            if parts.scheme != "https" or parts.netloc.lower() != HOST or parts.path != route:
                raise ValueError
            url = BASE + route + "?" + urlencode(parse_qsl(parts.query, max_num_fields=16))
        except (ValueError, TypeError, AttributeError) as error:
            raise SourceError("Источник указал неподдерживаемый адрес следующей страницы.") from error
    raise SourceError("Не удалось получить полную историю процесса в пределах лимита страниц.")


def canonical_digest(value):
    content = json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(content.encode()).hexdigest()


def published_field(tender, container):
    if not isinstance(tender, dict):
        return "invalid", "Некорректные данные об условиях закупки"
    period = tender.get(container, MISSING)
    if period is MISSING:
        return "missing", None
    if not isinstance(period, dict):
        return "invalid", "Нет однозначного значения срока"
    if "endDate" not in period:
        return "missing", None
    try:
        return "value", encoded(source_moment(period["endDate"]))
    except (ValueError, OverflowError):
        return "invalid", "Нет корректной даты с часовым смещением"


@dataclass(frozen=True)
class ParsedRelease:
    data: dict
    id: str
    time: object
    kind: str
    status: str
    title: str
    number: str
    fields: dict


def parse_release(raw, *, scenario=False):
    release_id = raw.get("id")
    valid_id = r"training-[a-z0-9-]+" if scenario else NOTICE
    if not isinstance(release_id, str) or len(release_id) > 60 or not re.fullmatch(valid_id, release_id):
        raise SourceError("У публикации отсутствует корректный идентификатор.")
    try:
        published_at = source_moment(raw.get("date"))
    except (ValueError, OverflowError) as error:
        raise SourceError(f"У публикации {release_id} нет корректного времени с часовым смещением.") from error
    tags = raw.get("tag")
    tags = set(tags) if isinstance(tags, list) and all(isinstance(tag, str) for tag in tags) else set()
    tender = raw.get("tender", {})
    tender_info = tender if isinstance(tender, dict) else {}
    title = tender_info.get("title")
    number = tender_info.get("id")
    status = tender_info.get("status")
    terminal = (
        "cancelled" if status in ("cancelled", "withdrawn") or "tenderCancellation" in tags
        else "awarded" if tags & OUTCOME_TAGS
        else "completed" if status in ("complete", "unsuccessful")
        else ""
    )
    has_tender = bool(tags & TENDER_TAGS)
    mixed = has_tender and (bool(tags - TENDER_TAGS) or "tender" in tags and len(tags) > 1)
    kind = (
        "ambiguous" if mixed
        else "tender" if has_tender
        else "outcome" if terminal
        else "planning" if tags and tags <= PRE_TENDER
        else "unknown"
    )
    fields = {key: published_field(tender, container) for key, (container, _) in FIELDS.items()}
    for key, (container, _) in FIELDS.items():
        lots = tender_info.get("lots", [])
        if not isinstance(lots, list):
            fields[key] = "invalid", "Некорректный список лотов"
            continue
        lot_fields = [published_field(lot, container) for lot in lots]
        if any(state != "missing" and (state, value) != fields[key] for state, value in lot_fields):
            fields[key] = "invalid", "Сроки по лотам расходятся с общими условиями закупки"
    if status in ("planned", "planning", "inactive", "pending") and kind == "tender":
        fields = {key: ("invalid", "Условия подачи ещё не действуют") for key in FIELDS}
    return ParsedRelease(raw, release_id, published_at, kind, terminal, title if isinstance(title, str) else "",
                         number[:200] if isinstance(number, str) else "", fields)
