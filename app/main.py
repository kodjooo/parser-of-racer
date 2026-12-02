import logging
import re
from datetime import datetime
import sys


from app.config import load_config
from app.integrations.matching import (
    KnownIndex,
    MatchConfig,
    is_service_page,
    normalize_event_name,
)
from app.integrations.url_normalize import normalize_url
from app.integrations.sheets import (
    fetch_country_records,
    fetch_known_names,
    fetch_known_websites,
    fetch_worksheet_gid,
    write_missing_races,
)
from app.integrations.state import add_notified, get_notified_set, load_state, prune_known, save_state
from app.integrations.telegram import chunk_lines, send_message
from app.logging_setup import setup_logging


def _log_config(logger: logging.Logger, config) -> None:
    logger.info(
        "Запуск с параметрами: sheet_id=%s worksheet=%s url_column=%s",
        config.sheet_id,
        config.worksheet_name,
        config.url_column,
    )
    logger.info("Источники: source1=%s source2=%s", config.source1_enabled, config.source2_enabled)
    logger.info("DRY_RUN=%s RUN_HEADLESS=%s", config.dry_run, config.run_headless)


def main() -> int:
    config = load_config()
    setup_logging(config.log_level)
    logger = logging.getLogger("race_monitor")
    _log_config(logger, config)
    import os
    country = os.getenv("MONITOR_COUNTRY", "pt").strip().lower()
    if country == "both":
        from app.unified import run_unified
        return run_unified(config)
    if country == "es":
        from app.spain import run_spain
        return run_spain(config)
    if country != "pt":
        raise ValueError("MONITOR_COUNTRY должен быть pt, es или both")

    # Браузер и зависимости PT не нужны HTTP-монитору Испании.
    from playwright.sync_api import sync_playwright
    from app.sources.source1_portugalruncalendar import scrape_source1
    from app.sources.source2_portugalrunning import scrape_source2

    known_rows = fetch_country_records(config.sheet_id, config.worksheet_name,
                                       config.google_credentials_path, logger, 'pt', config.url_column)
    known_websites = [row.get('WEBSITE', '') for row in known_rows]
    known_names = [row.get(column, '') for row in known_rows for column in config.race_name_columns] if config.name_match else []
    match_config = MatchConfig(
        lang_prefixes=config.canonical_lang_prefixes,
        subpage_segments=config.subpage_segments,
        container_segments=config.container_segments,
        service_blocklist=config.service_page_blocklist,
        block_homepage=config.block_homepage,
        block_generic_forms=config.block_generic_forms,
        cross_platform_match=config.cross_platform_match,
        cross_platform_min_slug_len=config.cross_platform_min_slug_len,
        slug_stoplist=config.slug_stoplist,
        name_match=config.name_match,
    )
    known_index = KnownIndex(known_websites, match_config, names=known_names)
    known_urls = known_index.exact
    logger.info(
        "Загружено известных: URL=%s уникальных(норм.)=%s названий(с годом)=%s",
        len(known_websites),
        len(known_urls),
        len(known_index.by_name),
    )

    state = load_state(config.state_path)
    notified_set = get_notified_set(state)

    source_errors: list[str] = []
    source_results: dict[str, dict[str, tuple[str, str, str]]] = {}

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=config.run_headless)
        context = browser.new_context(user_agent=config.user_agent)

        if config.source1_enabled:
            try:
                source_results["portugalruncalendar.com"] = scrape_source1(
                    context,
                    config.source1_url,
                    config.source1_event_links,
                    config.source1_next_button_selector,
                    config.source1_coords_selector,
                    config.source1_detail_links,
                    config.timeout_ms,
                    config.max_pagination_pages,
                    config.opencage_base_url,
                    config.opencage_api_key,
                    config.opencage_delay_sec,
                    logger,
                )
            except Exception as exc:  # noqa: BLE001
                logger.exception("Ошибка источника portugalruncalendar.com: %s", exc)
                source_errors.append("portugalruncalendar.com")

        if config.source2_enabled:
            try:
                source_results["portugalrunning.com"] = scrape_source2(
                    context,
                    config.source2_rest_url,
                    config.source2_export_base,
                    config.source2_ical_key,
                    config.source2_event_links,
                    config.timeout_ms,
                    config.opencage_base_url,
                    config.opencage_api_key,
                    config.opencage_delay_sec,
                    known_index,
                    logger,
                    calendar_url=config.source2_url,
                )
            except Exception as exc:  # noqa: BLE001
                logger.exception("Ошибка источника portugalrunning.com: %s", exc)
                source_errors.append("portugalrunning.com")

        context.close()
        browser.close()

    if not source_results:
        logger.error("Не удалось получить данные ни с одного источника")
        return 1

    to_notify_map: dict[str, set[str]] = {}
    # Собираем новых кандидатов со всех источников с названием, чтобы затем
    # дедуплицировать МЕЖДУ источниками (одно событие из source1 и source2).
    all_new: list[tuple[str, str, str, str]] = []  # (source, url, coords, name)

    for source_name, url_map in source_results.items():
        scraped_set = set(url_map.keys())
        new_candidates: set[str] = set()
        skipped_service = 0
        skipped_duplicate = 0

        for normalized in scraped_set:
            url, _, name = url_map[normalized]

            if is_service_page(url, match_config):
                skipped_service += 1
                logger.info("Отфильтровано (служебная страница, D): %s", url)
                continue

            match = known_index.match(url, name or None)
            if match is not None:
                skipped_duplicate += 1
                category, matched = match
                logger.info("Дубль (%s): %s ~ %s", category, url, matched)
                continue

            new_candidates.add(normalized)

        to_notify_map[source_name] = new_candidates

        logger.info(
            "Источник %s: всего=%s служебных=%s дублей=%s новых=%s",
            source_name,
            len(scraped_set),
            skipped_service,
            skipped_duplicate,
            len(new_candidates),
        )

        for normalized in sorted(new_candidates):
            url, coords, name = url_map[normalized]
            all_new.append((source_name, url, coords, name))

    # Часть 2: дедуп между источниками — одно и то же событие, найденное и
    # source1, и source2 (одинаковый URL, либо один забег под разными URL,
    # опознаётся по имени+год). Оставляем первое вхождение.
    missing_candidates: list[tuple[str, str, str]] = []
    seen_urls: set[str] = set()
    seen_names: set[str] = set()
    cross_dupes = 0
    for source_name, url, coords, name in all_new:
        norm_url = normalize_url(url)
        name_key = normalize_event_name(name) if (name and re.search(r"20\d{2}", name)) else ""
        if norm_url in seen_urls or (name_key and name_key in seen_names):
            cross_dupes += 1
            logger.info("Кросс-источниковый дубль: %s (%s)", url, name)
            continue
        seen_urls.add(norm_url)
        if name_key:
            seen_names.add(name_key)
        missing_candidates.append((source_name, url, coords))

    if cross_dupes:
        logger.info("Убрано кросс-источниковых дублей: %s", cross_dupes)
    missing_rows = list(missing_candidates)

    if not config.dry_run:
        missing_gid = write_missing_races(
            config.sheet_id,
            config.missing_worksheet_name,
            missing_candidates,
            config.google_credentials_path,
            logger,
        )
    else:
        missing_gid = fetch_worksheet_gid(
            config.sheet_id,
            config.missing_worksheet_name,
            config.google_credentials_path,
            logger,
        )

    if all(not urls for urls in to_notify_map.values()):
        logger.info("Новых ссылок нет, уведомления не отправляются")
        if not config.dry_run:
            prune_known(state, known_urls)
            save_state(config.state_path, state)
        return 1 if source_errors else 0

    total_missing = len(missing_rows)
    sheet_link = (
        f"https://docs.google.com/spreadsheets/d/{config.sheet_id}"
        f"/edit#gid={missing_gid}"
    )
    today_str = datetime.now().strftime("%d.%m.%Y")
    message_lines = [
        f"<b>{today_str}</b>",
        f"<b>{total_missing}</b> races were found that aren't in our table.",
        "",
        f"\ud83d\udc49 <a href=\"{sheet_link}\">View the full list</a>",
    ]
    chunks = chunk_lines(message_lines, config.max_telegram_chars)
    if config.dry_run:
        logger.info("DRY_RUN включен, сообщения не отправляются")
        for chunk in chunks:
            logger.info("Сообщение:\n%s", chunk)
        return 1 if source_errors else 0

    for chunk in chunks:
        send_message(
            config.telegram_api_id,
            config.telegram_api_hash,
            config.telegram_session_path,
            config.telegram_session_string,
            config.telegram_target,
            chunk,
            logger,
        )

    for source_name, to_notify in to_notify_map.items():
        if to_notify:
            add_notified(state, to_notify, source_name)

    prune_known(state, known_urls)
    save_state(config.state_path, state)

    return 1 if source_errors else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001
        logging.getLogger("race_monitor").exception("Критическая ошибка: %s", exc)
        sys.exit(1)
