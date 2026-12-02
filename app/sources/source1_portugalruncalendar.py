import logging
import json
import math
import re
import time
from urllib.parse import urljoin, urlsplit

from playwright.sync_api import BrowserContext, TimeoutError as PlaywrightTimeoutError

from app.integrations.geocode import (
    format_coordinates,
    parse_coordinates,
    reverse_geocode_portugal,
)
from app.integrations.url_normalize import normalize_url
from app.utils.retry import run_with_retries


def _extract_links_by_selector(page, selector: str) -> list[str]:
    locator = page.locator(selector)
    links: list[str] = []
    for idx in range(locator.count()):
        href = locator.nth(idx).get_attribute("href")
        if href:
            links.append(href)
    return links


def _extract_event_links(page, selector_primary: str) -> list[str]:
    selectors = [
        selector_primary,
        'a[href^="/event/"]',
        "div.space-y-6 a[href]",
        "div.space-y-6 a",
    ]
    for selector in selectors:
        links = _extract_links_by_selector(page, selector)
        if links:
            return links
    return []


def _to_relative_selector(selector: str) -> str:
    parts = selector.strip().split()
    return parts[-1] if parts else selector.strip()


def _get_first_event_marker(page, selector_primary: str) -> str:
    links = _extract_event_links(page, selector_primary)
    return links[0] if links else ""


def event_schema(documents, page_url):
    """Берём родительское событие страницы, а не отдельную дистанцию subEvent."""
    def walk(value):
        if isinstance(value, list):
            for item in value:
                yield from walk(item)
        elif isinstance(value, dict):
            yield value
            if '@graph' in value:
                yield from walk(value['@graph'])
    for raw in documents:
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            continue
        for item in walk(data):
            kinds = item.get('@type', [])
            kinds = [kinds] if isinstance(kinds, str) else kinds
            if not any(k in ('Event', 'SportsEvent') for k in kinds):
                continue
            if item.get('url') and normalize_url(item['url']) != normalize_url(page_url):
                continue
            return item
    return {}


def schema_location(event):
    location = event.get('location') or {}
    if not isinstance(location, dict):
        return None, ''
    address = location.get('address') or {}
    country = address.get('addressCountry', '') if isinstance(address, dict) else ''
    if isinstance(country, dict):
        country = country.get('name') or country.get('@id') or ''
    geo = location.get('geo') or {}
    try:
        lat, lon = float(geo['latitude']), float(geo['longitude'])
        coords = (lat, lon) if math.isfinite(lat) and math.isfinite(lon) and -90 <= lat <= 90 and -180 <= lon <= 180 else None
    except (KeyError, TypeError, ValueError):
        coords = None
    return coords, str(country).strip().lower()


def registration_url(links, page_url):
    """Сохраняем прежний смысл ссылки: регистрация, иначе карточка календаря."""
    for link in links:
        href = urljoin(page_url, link.get('href') or '')
        parts = urlsplit(href)
        if parts.scheme not in ('http', 'https') or parts.hostname == urlsplit(page_url).hostname:
            continue
        if re.search(r'inscrev|inscri|regist', link.get('text') or '', re.I):
            return href
    return page_url


def distinct_registration_events(results):
    """Общая страница регистрации не делает разные гонки одним мероприятием."""
    from collections import Counter
    counts = Counter(normalize_url(value[0]) for value in results.values())
    out = {}
    for calendar_url, (url, coords, name) in results.items():
        if counts[normalize_url(url)] > 1:
            url = 'https:' + calendar_url
        out[normalize_url(url)] = (url, coords, name)
    return out


def scrape_source1(
    context: BrowserContext,
    base_url: str,
    event_selector: str,
    next_button_selector: str,
    coords_selector: str,
    detail_links_selector: str,
    timeout_ms: int,
    max_pages: int,
    opencage_base_url: str,
    opencage_api_key: str,
    opencage_delay_sec: float,
    logger: logging.Logger,
) -> dict[str, tuple[str, str, str]]:
    page = context.new_page()
    page.set_default_timeout(timeout_ms)

    results: dict[str, tuple[str, str, str]] = {}
    detail_page = context.new_page()
    detail_page.set_default_timeout(timeout_ms)

    def _goto(url: str) -> None:
        page.goto(url, wait_until="networkidle")

    use_button_pagination = bool(next_button_selector.strip())

    def _collect_links() -> tuple[int, int]:
        listing_links = list(dict.fromkeys(_extract_event_links(page, event_selector)))
        if not listing_links:
            raise ValueError('Calendar listing contains no event links')
        added = 0
        for href in listing_links:
            coords_absolute = urljoin(page.url, href)
            # Новая карточка — семантическая /event/-ссылка без прежних CSS-классов.
            absolute = coords_absolute
            normalized = normalize_url(absolute)
            if normalized not in results:
                def _open_detail() -> None:
                    detail_page.goto(coords_absolute, wait_until="networkidle")

                run_with_retries(_open_detail, logger=logger, action_name="загрузка карточки")

                documents = detail_page.locator('script[type="application/ld+json"]').all_text_contents()
                schema = event_schema(documents, detail_page.url)
                coords, country = schema_location(schema)
                if not coords:
                    coords_locator = detail_page.locator(coords_selector)
                    coords = parse_coordinates(coords_locator.first.inner_text()) if coords_locator.count() else None
                if not coords:
                    logger.warning("Не найдены координаты для события %s", coords_absolute)
                    continue
                lat, lon = coords
                if country:
                    in_portugal = country in ('pt', 'portugal')
                else:
                    in_portugal = reverse_geocode_portugal(lat, lon, opencage_base_url,
                        opencage_api_key, opencage_delay_sec, logger)
                if not in_portugal:
                    continue
                name = str(schema.get('name') or '').strip()
                if not name:
                    name = re.split(r"\s[-|]\s", detail_page.title())[0].strip()
                links = detail_page.locator('a[href]').evaluate_all(
                    '(nodes)=>nodes.map(n=>({href:n.href,text:n.innerText}))')
                absolute = registration_url(links, coords_absolute)
                normalized = normalize_url(coords_absolute)
                coord_str = format_coordinates(lat, lon)
                results[normalized] = (absolute, coord_str, name)
                added += 1
            else:
                logger.debug("Дубликат после нормализации: %s", absolute)
        return len(listing_links), added

    if not use_button_pagination:
        logger.error("SOURCE1_NEXT_BUTTON_SELECTOR не задан, пагинация недоступна")
        page.close()
        detail_page.close()
        return distinct_registration_events(results)

    try:
        run_with_retries(lambda: _goto(base_url), logger=logger, action_name="загрузка страницы")
    except PlaywrightTimeoutError as exc:
        logger.error("Таймаут при загрузке %s: %s", base_url, exc)
        page.close()
        detail_page.close()
        return distinct_registration_events(results)

    last_marker = ""
    for page_index in range(1, max_pages + 1):
        marker_before = _get_first_event_marker(page, event_selector)
        if marker_before and marker_before == last_marker:
            logger.debug("Маркер списка не изменился, остановка пагинации")
            break
        last_marker = marker_before
        logger.debug("Страница %s, маркер списка до клика: %s", page_index, marker_before)
        raw_count, added_count = _collect_links()
        logger.info("Calendar page %s: links=%s added=%s", page_index, raw_count, added_count)
        logger.debug(
            "Страница %s, ссылок в DOM: %s, добавлено уникальных: %s",
            page_index,
            raw_count,
            added_count,
        )

        next_button = page.locator(next_button_selector)
        count = next_button.count()
        if count == 0:
            logger.debug("Кнопка Próxima не найдена на странице: %s", page.url)
            break
        if next_button.first.is_disabled():
            logger.debug("Кнопка Próxima отключена на странице: %s", page.url)
            break

        if page_index == max_pages:
            page.close(); detail_page.close()
            raise RuntimeError("Calendar page limit reached before the end")

        def _click_next() -> None:
            next_button.first.click()

        run_with_retries(_click_next, logger=logger, action_name="клик Próxima")

        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            marker_after = _get_first_event_marker(page, event_selector)
            if marker_after and marker_after != marker_before:
                logger.debug("Маркер списка после клика: %s", marker_after)
                break
            page.wait_for_timeout(500)
        else:
            page.close(); detail_page.close()
            raise RuntimeError("Calendar pagination did not advance; previous results must be retained")

    if max_pages <= 0:
        logger.warning("MAX_PAGINATION_PAGES задан неверно: %s", max_pages)

    page.close()
    detail_page.close()
    return distinct_registration_events(results)
