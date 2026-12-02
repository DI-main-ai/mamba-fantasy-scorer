from copy import deepcopy
from datetime import datetime, timezone

import pytest
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient
from app import playoffs as p, live_dashboard as live
from app.week_selector import HistoricalWeekSelectorMiddleware


def seeds():
    return [{'seed': i, 'mamba_rank': i, 'mamba_points': 200-i, 'team_key': f't{i}', 'name': f'Team {i}', 'logo_url': ''} for i in range(1, 15)]


def result(scores, final=True, projections=None):
    return {'scores': {f't{k}': v for k,v in scores.items()}, 'final': final,
            'projections': {f't{k}':v for k,v in (projections or {}).items()}}


def test_full_tournament_ties_use_mamba_rank_in_every_round():
    results = {14: result({7:50,8:100,9:100,10:100}),
               15: result({1:0,2:20,3:50,4:50,5:50,6:50,8:50,10:0}),
               16: result({3:80,4:80,5:80,6:5}), 17: result({3:100,4:100})}
    rounds, champion = p.build_rounds(seeds(), results, 17, True)
    assert rounds[0]['winners'] == ['t10','t8']
    assert {r['team_key'] for r in rounds[1]['rows']} == {'t1','t2','t3','t4','t5','t6','t8','t10'}
    assert rounds[1]['winners'] == ['t3','t4','t5','t6']
    assert rounds[2]['winners'] == ['t3','t4']
    assert champion['team_key'] == 't3'


def test_live_projection_cannot_advance_and_zero_negative_are_real_scores():
    rounds, champ = p.build_rounds(seeds(), {14:result({7:0,8:-2,9:-3,10:-4},False,{7:1,8:2,9:100,10:200})},14,True)
    assert rounds[0]['started'] and not rounds[0]['final']
    assert rounds[0]['rows'][0]['score'] == 0
    assert rounds[0]['winners'] == []
    assert len(rounds[1]['rows']) == 6 and rounds[1]['missing_slots'] == 2
    assert rounds[2]['rows'] == [] and champ is None


def test_missing_nonfinite_or_unfinalized_data_never_advances():
    for scores in ({7:90,8:80,9:70}, {7:90,8:80,9:70,10:None}, {7:90,8:80,9:70,10:float('nan')}):
        rounds,_ = p.build_rounds(seeds(), {14: result(scores)}, 15,True)
        assert not rounds[0]['final'] and rounds[0]['winners'] == []
    rounds,_ = p.build_rounds(seeds(), {14:result({7:90,8:80,9:70,10:60})},14,False)
    assert not rounds[0]['final'] and all(r['score'] is None for r in rounds[0]['rows'])


def test_stat_correction_rebuilds_all_downstream_entrants():
    results = {14:result({7:90,8:80,9:70,10:60}),15:result({i:i for i in range(1,15)})}
    before,_ = p.build_rounds(seeds(), results,16,True)
    results[14]['scores']['t10'] = 100
    after,_ = p.build_rounds(seeds(), results,16,True)
    assert {t['team_key'] for t in before[1]['rows']} != {t['team_key'] for t in after[1]['rows']}
    assert 't10' in after[1]['winners'] and 't7' not in {t['team_key'] for t in after[1]['rows']}


def test_team_points_coverage_and_complete_set_required():
    def payload(week):
        return {'teams':[{'team':[{'team_key':key},{'team_points':{'coverage_type':'week','week':str(week),'total':score}}]} for key,score in [('t1','0'),('t2','-2.40')]]}
    assert p.weekly_scores(payload(14),14,{'t1','t2'}) == {'t1':0,'t2':-2.4}
    with pytest.raises(RuntimeError): p.weekly_scores(payload(13),14,{'t1','t2'})
    with pytest.raises(RuntimeError): p.weekly_scores(payload(14),14,{'t1','t2','t3'})


def test_all_final_requires_every_team_and_final_status():
    boards=[{'status':'postevent','teams':[{'team_key':'t1','score':0},{'team_key':'t2','score':0}]}]
    assert p.all_final(boards,{'t1','t2'})
    assert not p.all_final(boards,{'t1','t2','t3'})
    boards[0]['status']='midevent'
    assert not p.all_final(boards,{'t1','t2'})


def data(week=12):
    year=datetime.now(timezone.utc).year
    return {'mode':'dashboard' if week<=13 else 'matchups', 'season':year, 'league_key':'test-league',
            'current_week':week,'maximum_week':week, 'actual_through_week':min(week,13),
            'available_weeks':list(range(1,week+1)),
            'teams':[{'team_key':s['team_key'],'name':s['name'],'logo_url':''} for s in seeds()],
            'weeks':{str(w):{f'Team {i}':float(20-i) for i in range(1,15)} for w in range(1,min(week,13)+1)},
            'week_numbers':[str(w) for w in range(1,min(week,13)+1)],
            'yahoo_teams':{f'Team {i}':{'weekly_results':{str(w):'W' if i<=7 else 'L' for w in range(1,min(week,13)+1)}} for i in range(1,15)},
            'weekly_mamba_points':{str(w):{f'Team {i}':15-i for i in range(1,15)} for w in range(1,min(week,13)+1)},
            'matchups':[{'status':'postevent','teams':[{'team_key':f't{i}','name':f'Team {i}','score':20-i},{'team_key':f't{i+7}','name':f'Team {i+7}','score':13-i}]} for i in range(1,8)],
            '_refresh_meta':{'refreshed_at':100}}


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.setattr(p,'_memory',{})
    monkeypatch.setattr(p,'_read_json',lambda key:None)
    monkeypatch.setattr(p,'_write_json',lambda *args,**kw:None)


def test_seeds_saved_after_final13_and_stable_by_id(monkeypatch):
    initial=data(13)
    state=p.load_playoffs(None, initial,initial['season'])
    assert state['locked']
    later=data(14)
    later['teams'][0]['name']='Renamed'
    monkeypatch.setattr(p,'cached',lambda key,ttl,fn: ({'scores':{f't{i}':i for i in range(1,15)},'final':True},100,False))
    monkeypatch.setattr(p,'seed_rows',lambda d:pytest.fail('Must not reseed from postseason standings'))
    state=p.load_playoffs(None,later,later['season'])
    assert state['seeds'][0]['name']=='Renamed' and state['seeds'][0]['team_key']=='t1'
    assert state['rounds'][0]['winners']==['t10','t9']


def test_preview_seeds_not_locked_from_unfinished13():
    initial=data(13); initial['matchups'][0]['status']='midevent'
    state=p.load_playoffs(None,initial,initial['season'])
    assert not state['locked'] and state['rounds'][0]['rows'][0]['seed']==7
    assert not p._memory


def client(monkeypatch,week):
    monkeypatch.setattr(live,'_latest_available_season',lambda r:datetime.now(timezone.utc).year)
    monkeypatch.setattr(live,'load_cached_yahoo_dashboard_data',lambda **kw:deepcopy(data(kw.get('requested_week') or week)))
    monkeypatch.setattr(live,'load_trade_section',lambda **kw:{})
    monkeypatch.setattr(p,'load_cached_yahoo_dashboard_data',lambda *a,**kw:data(13))
    monkeypatch.setattr(p,'cached',lambda key,ttl,fn:({'scores':{f't{i}':i for i in range(1,15)},'final':True},100,False))
    app=FastAPI();app.mount('/static',StaticFiles(directory='static'),name='static');app.include_router(live.live_dashboard_router)
    app.add_middleware(HistoricalWeekSelectorMiddleware)
    return TestClient(app)


def test_page_default_rollover_and_explicit_views(monkeypatch):
    c=client(monkeypatch,14)
    response=c.get('/')
    assert response.status_code==200 and 'id="playoff-dashboard"' in response.text
    assert 'id="period-selector-form"' not in response.text
    assert 'aria-label="Previous week:' not in response.text
    actual=c.get('/?view=actual&week=13')
    assert actual.status_code==200 and 'id="playoff-dashboard"' not in actual.text
    assert '>Playoffs</a>' in actual.text
    historical=c.get('/?week=8')
    assert historical.status_code==200 and 'id="playoff-dashboard"' not in historical.text
    payload=c.get(f'/api/playoffs?season={datetime.now(timezone.utc).year}').json()
    assert payload['locked'] and payload['rounds'][0]['final']


def test_preview_route_before14_and_default_still_actual(monkeypatch):
    c=client(monkeypatch,12)
    assert 'id="playoff-dashboard"' not in c.get('/').text
    response=c.get('/?view=playoffs')
    assert response.status_code==200 and 'id="playoff-dashboard"' in response.text
    assert '"locked": false' in response.text


def test_mamba_rank_overrides_hybrid_seed_in_every_round():
    entrants = seeds()
    for team in entrants:
        team['mamba_rank'] = 15 - team['seed']
        team['mamba_points'] = 100 + team['seed']
    results = {w: result({i:100 for i in range(1,15)}) for w in range(14,18)}
    rounds, champion = p.build_rounds(entrants, results, 17, True)
    assert rounds[0]['winners'] == ['t10','t9']
    assert rounds[1]['winners'] == ['t10','t5','t6','t9']
    assert rounds[2]['winners'] == ['t10','t9']
    assert champion['team_key'] == 't10'
    assert champion['seed'] == 10 and champion['mamba_rank'] == 5
    assert {t['team_key'] for t in rounds[1]['rows']} == {'t1','t2','t3','t4','t5','t6','t9','t10'}


def test_seeding_preserves_mamba_totals_and_rank():
    initial = data(13)
    rows = p.seed_rows(initial)
    assert rows[0]['mamba_points'] == 14 * 13
    assert rows[-1]['mamba_points'] == 13
    assert sorted(t['mamba_rank'] for t in rows) == list(range(1,15))


def test_updated_heading_and_distinct_rule_bullets(monkeypatch):
    response = client(monkeypatch,12).get('/?view=playoffs')
    assert response.status_code == 200
    assert 'aria-label="Mamba Fantasy Football Playoffs ' in response.text
    assert 'The road to the title' not in response.text
    assert 'playoff-links' not in response.text
    assert '<ul class="playoff-rule-notes">' in response.text
    assert 'better final Week 13 Mamba rank' in response.text
    assert 'better original Week 13 hybrid seed' not in response.text


def test_playin_advances_one_per_pair_not_top_two_scores():
    rounds, _ = p.build_rounds(seeds(), {14: result({7:140, 10:130, 8:80, 9:90})}, 15, True)
    assert rounds[0]['winners'] == ['t7', 't9']
    assert [[t['seed'] for t in m['teams']] for m in rounds[0]['matchups']] == [[7,10],[8,9]]
    assert {t['seed'] for t in rounds[1]['rows']} == {1,2,3,4,5,6,7,9}


def test_playin_detail_uses_selected_pair_and_week14_rosters(monkeypatch):
    from app import yahoo_matchup_detail as detail
    c = client(monkeypatch, 13)
    rounds, champion = p.build_rounds(seeds(), {}, 13, False)
    monkeypatch.setattr(p, 'load_playoffs', lambda *args: {'rounds': rounds, 'locked': False})
    monkeypatch.setattr(p, 'cached', lambda key, ttl, fn: (fn(), 100, False))
    calls = []
    def roster(request, league, team, week):
        calls.append((team['team_key'], week))
        return {'starters': [{'name':'Week 14 Starter', 'selected_position':'QB','points':None}], 'bench': []}
    monkeypatch.setattr(detail, '_load_team_roster', roster)
    response = c.get('/playoffs/matchup?season=2026&seed=7')
    assert response.status_code == 200
    assert calls == [('t7',14),('t10',14)]
    assert 'Week 14 Starter' in response.text and 'Back to Playoffs' in response.text
    assert 'Provisional matchup' in response.text
    calls.clear()
    assert c.get('/playoffs/matchup?season=2026&seed=8').status_code == 200
    assert calls == [('t8',14),('t9',14)]
    assert c.get('/playoffs/matchup?season=2026&seed=9').status_code == 422


def test_week14_preview_projections_visible_without_locking_or_advancing(monkeypatch):
    initial = data(13)
    initial['matchups'][0]['status'] = 'midevent'
    monkeypatch.setattr(p, 'cached', lambda key, ttl, fn: (fn(), 100, False))
    calls = []
    def totals(request, league, week, keys, season=None):
        calls.append((week, keys))
        return {key: {'total': 101.25} for key in keys}
    monkeypatch.setattr(p, 'live_team_totals', totals)
    state = p.load_playoffs(None, initial, initial['season'])
    assert calls == [(14, {'t7','t8','t9','t10'}), (15, {'t1','t2','t3','t4','t5','t6'})]
    playin = state['rounds'][0]
    assert not state['locked'] and not playin['final']
    assert all(t['projected'] == 101.25 and t['score'] is None for t in playin['rows'])
    assert all(t['projected'] == 101.25 for m in playin['matchups'] for t in m['teams'])
    assert playin['winners'] == [] and len(state['rounds'][1]['rows']) == 6


@pytest.mark.parametrize('current, upcoming, expected', [(15,16,{'t5','t6','t9','t10'}), (16,17,{'t9','t10'})])
def test_next_round_projections_load_as_soon_as_previous_round_final(monkeypatch, current, upcoming, expected):
    initial = data(current)
    monkeypatch.setattr(p, 'load_cached_yahoo_dashboard_data', lambda *a, **kw: data(13))
    monkeypatch.setattr(p, 'seed_rows', lambda d: seeds())
    monkeypatch.setattr(p, 'nfl_week_finished', lambda *args: True)
    monkeypatch.setattr(p, '_fantasy_get', lambda *args: {})
    monkeypatch.setattr(p, 'weekly_scores', lambda *args: {f't{i}':float(i) for i in range(1,15)})
    monkeypatch.setattr(p, 'cached', lambda key, ttl, fn: (fn(),100,False))
    calls=[]
    def totals(request, league, week, keys, season=None):
        calls.append((week,keys))
        return {k:{'total':111.11} for k in keys}
    monkeypatch.setattr(p,'live_team_totals',totals)
    state=p.load_playoffs(None,initial,initial['season'])
    assert calls == [(upcoming,expected)]
    next_round=next(r for r in state['rounds'] if r['week']==upcoming)
    assert all(t['projected']==111.11 and t['score'] is None for t in next_round['rows'])
    assert not next_round['final'] and next_round['winners']==[]
