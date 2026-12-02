from app.sources.source2_portugalrunning import _clean_location, _clean_name, _KEY_RE


def test_clean_name_unescapes_and_normalizes() -> None:
    assert _clean_name("Tor des G&#233;ants (TOR330) 2026 &#8211; Vale") == \
        "Tor des Géants (TOR330) 2026 - Vale"


def test_clean_location_dedupes_doubled_string() -> None:
    # EventON дублирует локацию
    assert _clean_location("Santo Tirso,  Porto Santo Tirso,  Porto") == "Santo Tirso,  Porto"


def test_clean_location_single_kept() -> None:
    assert _clean_location("Lisboa") == "Lisboa"


def test_key_regex_extracts_per_event_key() -> None:
    html = 'href="https://www.portugalrunning.com/export-events/48030_0/?key=94c88e0378"'
    m = _KEY_RE.search(html)
    assert m and m.group(1) == "94c88e0378"


def test_calendar_filters_country_dates_and_year():
    import datetime as dt
    from zoneinfo import ZoneInfo
    from app.sources.source2_portugalrunning import _eligible
    today = dt.date(2026, 12, 2)
    def event(day, **kwargs):
        stamp = int(dt.datetime.combine(day, dt.time(), ZoneInfo('Europe/Lisbon')).timestamp())
        return dict(time=f'{stamp}-{stamp}', pt=True, name='Race 2027', **kwargs)
    assert _eligible(event(dt.date(2027, 1, 1)), today)
    assert not _eligible(dict(event(dt.date(2027, 1, 1)), pt=False), today)
    assert not _eligible(event(dt.date(2026, 12, 1)), today)
    assert not _eligible(event(dt.date(2028, 1, 1)), today)
    assert not _eligible(dict(event(dt.date(2027, 1, 1)), name='Race 2025'), today)


def test_public_adapter_keeps_contract_and_closes_context(monkeypatch):
    import datetime as dt
    import logging
    from zoneinfo import ZoneInfo
    from app.sources import source2_portugalrunning as source
    stamp = int(dt.datetime.now(ZoneInfo('Europe/Lisbon')).replace(hour=23, minute=0).timestamp())
    item = dict(id='1', time=f'{stamp}-{stamp}', name='Race', url='https://www.portugalrunning.com/eventos/race/', location='Lisboa', pt=True)
    class Page:
        def set_default_timeout(self, value): pass
    class Public:
        closed = False
        def new_page(self): return Page()
        def close(self): self.closed = True
    public = Public()
    class Browser:
        version = '141.0'
        def new_context(self, **kwargs):
            assert 'Headless' not in kwargs['user_agent']
            assert kwargs['locale'] == 'pt-PT'
            return public
    class Context: browser = Browser()
    monkeypatch.setattr(source, '_calendar_events', lambda *args: [item, item])
    monkeypatch.setattr(source, '_public_registration', lambda *args: item['url'])
    monkeypatch.setattr(source, 'geocode_location_portugal', lambda *args: (38.7, -9.1))
    result = source.scrape_source2(Context(), 'CLOSED REST MUST NOT BE USED', '', '', '', 1000, '', '', 0, None, logging.getLogger())
    assert list(result.values()) == [(item['url'], '38.700000, -9.100000', 'Race')]
    assert public.closed


def test_calendar_click_waits_for_dom_even_without_network():
    from app.sources.source2_portugalrunning import _calendar_click
    actions = []
    class Page:
        def wait_for_function(self, script, arg):
            assert 'ajax_loading_cal' in script and '_rfChanged' in script
            actions.append('wait')
    class Button:
        def evaluate(self, script): actions.append('click')
    _calendar_click(Page(), Button())
    assert actions == ['click', 'wait']


def test_registration_public_html_and_entities_match():
    from app.sources.source2_portugalrunning import _PublicLinks
    from app.sources.source1_portugalruncalendar import registration_url
    from app.integrations.matching import normalize_event_name
    parser = _PublicLinks()
    parser.feed('<a href="https://lap2go.com/pt/event/sscoimbra-2026"><span>Inscreve-te</span></a>')
    assert registration_url(parser.links, 'https://www.portugalrunning.com/eventos/coimbra/') == 'https://lap2go.com/pt/event/sscoimbra-2026'
    assert normalize_event_name('Paris &#038; Londres 2026') == normalize_event_name('Paris & Londres 2026')
    assert normalize_event_name('Paris & Londres 2027') != normalize_event_name('Paris & Londres 2026')


def test_entity_name_migration_preserves_notification_history():
    import copy
    from app.unified import event_key, seed_pt_notification_names, was_notified
    old = dict(country='Portugal', name='Paris &#038; Londres 2026', url='https://old.test/race', date='')
    state = dict(notified={event_key(old): {'sent': 'before'}}, sources={'pt_calendar': {'events': [old]}}, pt_notified_names={'paris 038 londres 2026': {'old_index': True}})
    before = copy.deepcopy(state)
    seed_pt_notification_names(state)
    assert was_notified(dict(old, name='Paris & Londres 2026', url='https://new.test/race'), state)
    assert state['notified'] == before['notified']
    assert state['pt_notified_names']['paris 038 londres 2026'] == before['pt_notified_names']['paris 038 londres 2026']
    assert not was_notified(dict(old, name='Paris & Londres 2027', url='https://new.test/race'), state)


def test_registration_root_url_matches_existing_sheet_url():
    import logging
    from app.sources.source2_portugalrunning import _public_registration
    from app.integrations.url_normalize import normalize_url
    class Response:
        status = 200
        def text(self): return '<a href="https://race.example">Inscreve-te</a>'
    class Request:
        def get(self, url, **kwargs): return Response()
    class Context: request = Request()
    url = _public_registration(Context(), 'https://www.portugalrunning.com/eventos/race/', logging.getLogger())
    assert normalize_url(url) == normalize_url('https://race.example/')


def test_registration_retries_transient_response_with_supported_encoding():
    import logging
    from app.sources.source2_portugalrunning import _public_registration
    calls = []
    class Response:
        status = 200
        def text(self): return '<a href="https://race.example">Inscreve-te</a>'
    class Request:
        def get(self, url, **kwargs):
            assert kwargs['headers']['Accept-Encoding'] == 'gzip, deflate'
            calls.append(url)
            if len(calls) == 1: raise TimeoutError('temporary body timeout')
            return Response()
    class Context: request = Request()
    assert _public_registration(Context(), 'https://www.portugalrunning.com/eventos/race/', logging.getLogger()) == 'https://race.example/'
    assert len(calls) == 2
