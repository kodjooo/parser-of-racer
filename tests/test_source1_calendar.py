import json
from app.sources.source1_portugalruncalendar import event_schema,schema_location,registration_url,_extract_event_links
from unittest.mock import Mock,patch


def test_schema_uses_parent_and_handles_graph_and_unicode():
    event={'@type':'SportsEvent','url':'https://calendar.test/event/a','name':'São Silvestre 2027','subEvent':[{'@type':'SportsEvent','name':'10 km'}]}
    assert event_schema([json.dumps({'@graph':[{'@type':'BreadcrumbList'},event]})],event['url'])==event
    assert event_schema(['invalid',json.dumps(event)],'https://calendar.test/event/b')=={}


def test_structured_country_and_coordinates_do_not_depend_on_css():
    e={'location':{'geo':{'latitude':'37.7','longitude':-25.4},'address':{'addressCountry':'PT'}}}
    assert schema_location(e)==((37.7,-25.4),'pt')
    e['location']['geo']['latitude']='nan';assert schema_location(e)[0] is None
    assert schema_location({})==(None,'')


def test_registration_preserves_external_event_link_not_regulation_or_menu():
    url='https://calendar.test/event/a'
    links=[{'href':'/event/b','text':'Inscrever-se'},{'href':'https://organizer.test/reg.pdf','text':'Regulamento'},{'href':'https://register.test/event/a-2027','text':'Inscrever-se'}]
    assert registration_url(links,url)=='https://register.test/event/a-2027'
    assert registration_url([],url)==url


def test_new_markup_fallback_is_semantic():
    with patch('app.sources.source1_portugalruncalendar._extract_links_by_selector',side_effect=[[],['/event/a']]) as find:
        assert _extract_event_links(Mock(),'old-css')==['/event/a']
        assert find.call_args.args[1]=='a[href^="/event/"]'


def test_calendar_dedup_known_cross_source_and_years():
    from app.unified import missing_events,was_notified,event_key
    from tests.test_unified import config,event
    known={'COUNTRY':'Portugal','WEBSITE':'https://register.test/known-2026','RACE NAME':'Known Race 2026'}
    a=event(url='https://calendar.test/event/a',name='São Silvestre 2026',date='')
    b=dict(a,url='https://running.test/events/a')
    later=dict(a,url='https://calendar.test/event/a-2027',name='São Silvestre 2027')
    k=event(url=known['WEBSITE'],name=known['RACE NAME'])
    found=missing_events([a,b,later,k],[known],config())
    assert found==[a,later]
    state={'notified':{event_key(a):{'source':'existing'}},'legacy_notified':{'pt':{},'es':{}}}
    assert was_notified(a,state) and not was_notified(later,state)


def test_shared_registration_page_does_not_merge_different_races():
    from app.sources.source1_portugalruncalendar import distinct_registration_events
    values={'//calendar.test/event/a':('https://association.test/calendar','1,2','Race A 2027'),'//calendar.test/event/b':('https://association.test/calendar','1,2','Race B 2027'),'//calendar.test/event/c':('https://register.test/c-2027','1,2','Race C 2027')}
    got=distinct_registration_events(values)
    assert len(got)==3
    assert got['//calendar.test/event/a'][0]=='https://calendar.test/event/a'
    assert got['//calendar.test/event/b'][0]=='https://calendar.test/event/b'
    assert got['//register.test/c-2027'][0]=='https://register.test/c-2027'


def test_pt_notification_name_history_preserves_country_and_year():
    from app.unified import seed_pt_notification_names,was_notified,event_key
    from tests.test_unified import event
    old=event(name='São Silvestre Porto 2026',date='')
    state={'notified':{event_key(old):{'original':'kept'}},'sources':{'pt_calendar':{'events':[old]}},'legacy_notified':{'pt':{},'es':{}}}
    seed_pt_notification_names(state)
    changed=dict(old,url='https://different.test/new-link')
    assert was_notified(changed,state)
    assert not was_notified(dict(changed,name='São Silvestre Porto 2027'),state)
    assert not was_notified(dict(changed,country='Spain'),state)
    assert state['notified'][event_key(old)]=={'original':'kept'}
