"""Portugal Running: публичный календарь EventON, без закрытого REST API."""
import datetime
import html
import logging
import re
from html.parser import HTMLParser
from urllib.parse import urlsplit, urlunsplit
from zoneinfo import ZoneInfo
from playwright.sync_api import BrowserContext
from app.integrations.geocode import format_coordinates, geocode_location_portugal
from app.integrations.url_normalize import normalize_url
from app.sources.source1_portugalruncalendar import registration_url, distinct_registration_events

_KEY_RE = re.compile(r"export-events/\d+_0/\?key=([a-f0-9]+)")
_YEAR_RE = re.compile(r"20\d{2}")
_ICS_FIELD = lambda name, text: (  # noqa: E731
    re.search(rf"^{name}[^:\r\n]*:(.+)$", text, re.MULTILINE)
)


def _clean_name(raw: str) -> str:
    name = html.unescape(raw or "")
    name = name.replace("–", "-").replace("—", "-")
    return re.sub(r"\s+", " ", name).strip()


def _clean_location(location: str) -> str:
    loc = location.replace("\\,", ",").replace("\\;", ";").strip()
    half = len(loc) // 2
    first, second = loc[:half].strip().strip(","), loc[half:].strip().strip(",")
    if first and first == second:
        return first
    return loc



_ROOT = '#evcal_calendar_pr_jumper_todas'
_MONTHS = ('JANEIRO', 'FEVEREIRO', 'MARÇO', 'ABRIL', 'MAIO', 'JUNHO',
           'JULHO', 'AGOSTO', 'SETEMBRO', 'OUTUBRO', 'NOVEMBRO', 'DEZEMBRO')
_CARDS_JS = """ns => ns.map(n => ({
    id: n.getAttribute('data-event_id'), time: n.getAttribute('data-time'),
    url: n.querySelector('.evo_event_schema a')?.href,
    name: n.querySelector('[itemprop=name]')?.textContent,
    location: n.querySelector('.event_location_attrs')?.getAttribute('data-location_address'),
    pt: !!n.querySelector('a.evo_portugal')
}))"""


def _calendar_click(page, button):
    # EventON использует и AJAX, и локальный кэш: ждём спокойного DOM в обоих случаях.
    button.evaluate('n=>n.click()')
    page.wait_for_function("""s => {
        const r=document.querySelector(s), markup=r.innerHTML, now=Date.now();
        if (r._rfMarkup !== markup) { r._rfMarkup=markup; r._rfChanged=now; }
        return !r.classList.contains('ajax_loading_cal') && now-r._rfChanged >= 1000;
    }""", arg=_ROOT)


def _calendar_events(page, calendar_url, today, logger):
    initial = []
    page.on('response', lambda r: initial.append(r) if 'evo-ajax=eventon_init_load' in r.url else None)
    response = page.goto(calendar_url, wait_until='networkidle')
    if response is None or response.status != 200:
        raise ValueError('Public calendar unavailable')
    # Первое действие запускает отложенные LiteSpeed-скрипты.
    page.locator('#prSegmentJumperBtn').click()
    page.wait_for_function("typeof window.jQuery !== 'undefined' && typeof window.handleViewModeChange === 'function'")
    if not initial:
        initial.append(page.wait_for_event('response', predicate=lambda r: 'evo-ajax=eventon_init_load' in r.url))
    if initial[-1].status != 200:
        raise ValueError('Public calendar initialization failed')
    initial[-1].body()
    page.wait_for_timeout(300)
    page.locator('#prSegmentJumperBtn').evaluate('n=>n.click()')
    page.wait_for_function("document.querySelector('#prCalendarJumper').style.display === 'block'")
    page.wait_for_function("""s => {
        const r=document.querySelector(s);
        return !r.classList.contains('ajax_loading_cal') && !!r.querySelector('.eventon_list_event[data-event_id]');
    }""", arg=_ROOT)
    events = {}
    months = 25 - today.month
    for month_index in range(months):
        title = page.locator(_ROOT + ' .evo_month_title').inner_text()
        expected = today.month - 1 + month_index
        if title.strip().upper() != f'{_MONTHS[expected % 12]}, {today.year + expected // 12}':
            raise ValueError('Public calendar skipped a month: ' + title)
        for batch in range(100):
            more = page.locator(_ROOT + ' .evoShow_more_events:visible')
            if not more.count():
                break
            before = page.locator(_ROOT + ' .eventon_list_event').count()
            _calendar_click(page, more.first)
            page.wait_for_function("""([s, count]) => {
                const r=document.querySelector(s), b=r.querySelector('.evoShow_more_events');
                return !r.classList.contains('ajax_loading_cal') &&
                    (r.querySelectorAll('.eventon_list_event').length > count || !b || !b.getClientRects().length);
            }""", arg=[_ROOT, before])
        else:
            raise ValueError('Public calendar pagination limit reached')
        cards = page.locator(_ROOT + ' .eventon_list_event[data-event_id]').evaluate_all(_CARDS_JS)
        for event in cards:
            if not all(event.get(k) for k in ('id', 'time', 'url', 'name')):
                raise ValueError('Incomplete public calendar card')
            events[event['id']] = event
        logger.info('source2 public month=%s cards=%d unique=%d', title, len(cards), len(events))
        if month_index + 1 < months:
            _calendar_click(page, page.locator(_ROOT + ' button[aria-label="Next Month"]'))
            page.wait_for_function("""([s, old]) => {
                const r=document.querySelector(s);
                return !r.classList.contains('ajax_loading_cal') && r.querySelector('.evo_month_title').innerText !== old;
            }""", arg=[_ROOT, title])
    if not events:
        raise ValueError('Public calendar unexpectedly empty')
    return list(events.values())


def _eligible(event, today):
    # Сначала фактическая дата и страна из календаря, затем прежний фильтр года.
    start = datetime.datetime.fromtimestamp(int(event['time'].split('-')[0]), ZoneInfo('Europe/Lisbon')).date()
    years = set(_YEAR_RE.findall(event['name']))
    return (event['pt'] and today <= start <= datetime.date(today.year + 1, 12, 31)
            and (not years or bool(years & {str(today.year), str(today.year + 1)})))


class _PublicLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []
        self.current = None

    def handle_starttag(self, tag, attrs):
        if tag == 'a':
            self.current = {'href': dict(attrs).get('href', ''), 'text': ''}

    def handle_data(self, data):
        if self.current is not None:
            self.current['text'] += data

    def handle_endtag(self, tag):
        if tag == 'a' and self.current is not None:
            self.links.append(self.current)
            self.current = None


def _public_registration(context, url, logger):
    for attempt in range(2):
        try:
            # Не запрашиваем br: у отдельных кэшированных страниц зависает передача тела.
            response = context.request.get(url, headers={
                'Accept': 'text/html,application/xhtml+xml', 'Accept-Encoding': 'gzip, deflate',
            })
            if response.status != 200:
                raise ValueError(f'HTTP {response.status}')
            parser = _PublicLinks()
            parser.feed(response.text())
            candidate = registration_url(parser.links, url)
            parts = urlsplit(candidate)
            # https://race.example и https://race.example/ — одна страница регистрации.
            return urlunsplit(parts._replace(path=parts.path or '/'))
        except Exception as exc:
            if attempt == 0:
                continue
            # В журнал не выводятся заголовки и cookie из подробного исключения браузера.
            logger.warning('source2 public registration unavailable: %s (%s)', url, str(exc).splitlines()[0])
    return url


def scrape_source2(
    context: BrowserContext, rest_url: str, export_base: str, ical_key: str,
    reg_link_selector: str, timeout_ms: int, opencage_base_url: str,
    opencage_api_key: str, opencage_delay_sec: float, known_index,
    logger: logging.Logger,
    calendar_url: str = 'https://www.portugalrunning.com/calendario-de-corridas/',
) -> dict[str, tuple[str, str, str]]:
    # Старые аргументы оставлены для совместимости обоих режимов запуска.
    browser = context.browser
    ua = ('Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 '
          '(KHTML, like Gecko) Chrome/' + browser.version + ' Safari/537.36')
    public = browser.new_context(user_agent=ua, locale='pt-PT')
    page = public.new_page()
    page.set_default_timeout(max(timeout_ms, 45000))
    results = {}
    today = datetime.datetime.now(ZoneInfo('Europe/Lisbon')).date()
    known = excluded = 0
    try:
        events = _calendar_events(page, calendar_url, today, logger)
        for event in events:
            name = _clean_name(event['name'])
            url = event['url']
            if not _eligible(event, today):
                excluded += 1
                continue
            if known_index is not None and (known_index.match_name(name) or known_index.match(url, name)):
                known += 1
                continue
            table_url = _public_registration(public, url, logger)
            if known_index is not None and known_index.match(table_url, name):
                known += 1
                continue
            location = _clean_location(event.get('location') or '')
            if not location:
                raise ValueError('Public calendar location missing: ' + url)
            coords = geocode_location_portugal(location + ', Portugal', opencage_base_url, opencage_api_key, opencage_delay_sec, logger)
            if not coords:
                logger.warning('source2 public location unresolved: %s (%s)', url, location)
            results[normalize_url(url)] = (table_url, format_coordinates(*coords) if coords else '', name)
    finally:
        public.close()
    logger.info('source2 public: total=%d excluded=%d known=%d missing=%d', len(events), excluded, known, len(results))
    return distinct_registration_events(results)
