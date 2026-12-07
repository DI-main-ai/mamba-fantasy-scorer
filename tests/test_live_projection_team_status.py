import io
import json

import pytest

from app import yahoo_live_projections as live


def player(team, actual='0.40', projected='21.07'):
    return {
        'editorial_team_abbr': team,
        'player_points': {'coverage_type': 'week', 'week': '13', 'total': actual},
        'player_live_projected_points': {'coverage_type': 'week', 'week': '13', 'total': projected},
        'player_projected_points': {'coverage_type': 'week', 'week': '13', 'total': projected},
    }


@pytest.mark.parametrize('yahoo,espn', [('Was', 'WSH'), ('WSH', 'WAS'), ('Jax', 'JAX'), ('Jac', 'JAX'), ('LA', 'LAR'), ('LAR', 'LAR')])
@pytest.mark.parametrize('actual', ['0.40', '0.00', '-2.00'])
def test_finished_game_aliases_use_actual(yahoo, espn, actual):
    assert live.player_projection(player(yahoo, actual), 13, {espn}) == (float(actual), True)


def test_sunday_results_and_monday_projections(monkeypatch):
    def event(teams, completed):
        return {'status': {'type': {'completed': completed}}, 'competitions': [
            {'competitors': [{'team': {'abbreviation': team}} for team in teams]}]}
    payload = {'events': [event(['WSH', 'TEN'], True), event(['SEA', 'DAL'], False)]}
    monkeypatch.setattr(live.urllib.request, 'urlopen', lambda *a, **kw: io.BytesIO(json.dumps(payload).encode()))
    finished = live.completed_teams(13, 2026)
    assert finished == {'WSH', 'TEN'}
    daniels, _ = live.player_projection(player('Was'), 13, finished)
    assert round(116.87 - 21.07 + daniels, 2) == 96.20
    assert 107.06 > 96.20  # Mr. Cleo wins the finished matchup.
    assert live.player_projection(player('Sea'), 13, finished) == (21.07, True)
    assert live.player_projection(player('Dal'), 13, finished) == (21.07, True)


def test_unfinished_washington_keeps_live_projection():
    assert live.player_projection(player('Was'), 13, {'TEN'}) == (21.07, True)


def test_finished_missing_actual_does_not_fall_back_to_pregame():
    resource = player('Was')
    del resource['player_points']
    with pytest.raises(RuntimeError, match='omitted'):
        live.player_projection(resource, 13, {'WSH'})
