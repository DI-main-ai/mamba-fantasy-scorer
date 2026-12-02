"""Mamba's custom playoffs, independent of Yahoo's bracket pairings."""
from copy import deepcopy
from decimal import Decimal, InvalidOperation
import json
from datetime import datetime, timezone
import time
import threading
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from app.routes import build_yahoo_snapshot
from app.scoring import build_hybrid_standings
from app.trade_tracker import _read_json, _write_json
from app.yahoo_auth import _fantasy_get
from app.yahoo_live_cache import load_cached_yahoo_dashboard_data
from app.yahoo_live_projections import live_team_totals
from app.yahoo_mamba import _walk_values_for_key, _scalar_map, _first_value_for_key, _league_metadata

PREFIX = 'mamba:playoffs:test:v1'
FINAL = {'postevent', 'final', 'complete', 'completed'}
ROUNDS = ((14, 'Play-in', 4, 2), (15, 'Quarterfinals', 8, 4),
          (16, 'Semifinals', 4, 2), (17, 'Championship', 2, 1))
_memory = {}
_locks = {}
_guard = threading.Lock()


def number(value):
    try:
        n = Decimal(str(value))
        return float(n.quantize(Decimal('.01'))) if n.is_finite() else None
    except (InvalidOperation, TypeError, ValueError):
        return None


def cached(key, ttl, fetch):
    """Separate test cache; failed reads preserve evidence and expose staleness."""
    key = f'{PREFIX}:{key}'
    with _guard:
        lock = _locks.setdefault(key, threading.Lock())
    with lock:
        record = _memory.get(key) or _read_json(key)
        if record and time.time() - record['updated'] < ttl:
            return deepcopy(record['value']), record['updated'], False
        try:
            value = fetch()
            record = {'updated': time.time(), 'value': value}
            _memory[key] = record
            try:
                _write_json(key, record)
            except Exception:
                pass
            return deepcopy(value), record['updated'], False
        except Exception:
            if record:
                return deepcopy(record['value']), record['updated'], True
            raise


def seed_rows(data):
    weeks = {w: v for w, v in data['weeks'].items() if int(w) <= 13}
    numbers = sorted(weeks, key=int)
    _, ranks = build_yahoo_snapshot(data['yahoo_teams'], weeks, numbers)
    ordered = build_hybrid_standings(weeks, ranks)
    teams = {t['name']: t for t in data['teams']}
    return [{'seed': row.final_rank, 'mamba_rank': row.mamba_rank,
             'mamba_points': row.mamba_points, 'team_key': teams[row.team_name]['team_key'],
             'name': row.team_name, 'logo_url': teams[row.team_name].get('logo_url', '')}
            for row in ordered]


def all_final(matchups, expected_keys):
    found = {t['team_key'] for m in matchups for t in m.get('teams', []) if t.get('score') is not None}
    return bool(matchups) and found == set(expected_keys) and all(str(m.get('status')).lower() in FINAL for m in matchups)


def weekly_scores(payload, week, expected_keys):
    """Team stats includes byes and teams outside Yahoo's own playoff bracket."""
    scores = {}
    for resource in _walk_values_for_key(payload, 'team'):
        key = str(_scalar_map(resource).get('team_key') or '')
        if key not in expected_keys:
            continue
        fields = _scalar_map(_first_value_for_key(resource, 'team_points'))
        if fields.get('coverage_type') != 'week' or str(fields.get('week')) != str(week):
            continue
        value = number(fields.get('total'))
        if value is not None:
            scores[key] = value
    if set(scores) != set(expected_keys):
        raise RuntimeError('Incomplete weekly team scores')
    return scores


def nfl_week_finished(season, week):
    url = f'https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard?dates={season}&seasontype=2&week={week}'
    with urllib.request.urlopen(url, timeout=20) as response:
        events = json.load(response).get('events', [])
    return bool(events) and all(e.get('status', {}).get('type', {}).get('completed') for e in events)


def build_rounds(seeds, results, current_week, locked):
    """Only complete, final actual results advance. Projections never feed entrants."""
    rounds, champion = [], None
    byes = [dict(t) for t in seeds if t['seed'] <= 6]
    entrants = [dict(t) for t in seeds if 7 <= t['seed'] <= 10]
    for week, title, count, advance in ROUNDS:
        result = results.get(week, {})
        known = len(entrants) == count
        scores = result.get('scores', {})
        complete = known and all(number(scores.get(t['team_key'])) is not None for t in entrants)
        final = locked and complete and bool(result.get('final'))
        started = locked and week <= current_week and complete
        rows = [{**t, 'score': number(scores.get(t['team_key'])) if locked and week <= current_week else None,
                 'projected': number(result.get('projections', {}).get(t['team_key']))}
                for t in entrants]
        for row in rows:
            if final:
                row['projected'] = row['score']
        rows.sort(key=lambda t: (t['score'] is None, -(t['score'] or 0), t['mamba_rank'] if t['score'] is not None else t['seed']))
        matchups = []
        if week == 14:
            by_seed = {t['seed']: t for t in rows}
            for high, low in ((7, 10), (8, 9)):
                pair = [by_seed[s] for s in (high, low) if s in by_seed]
                winner = min(pair, key=lambda t: (-t['score'], t['mamba_rank']))['team_key'] if final and len(pair) == 2 else None
                matchups.append({'seed': high, 'teams': pair, 'winner': winner})
            winners = {m['winner'] for m in matchups if m['winner']}
        else:
            winners = {t['team_key'] for t in rows[:advance]} if final else set()
        rounds.append({'week': week, 'title': title, 'count': count, 'advance': advance,
                       'rows': rows, 'matchups': matchups, 'final': final, 'started': started,
                       'status': 'Final' if final else 'Live' if started else 'Upcoming',
                       'missing_slots': count - len(rows), 'winners': sorted(winners),
                       'stale': bool(result.get('stale')), 'projection_error': bool(result.get('projection_error'))})
        if week == 17 and final:
            champion = rows[0]
        if week == 14:
            entrants = byes + [t for t in rows if t['team_key'] in winners]
        else:
            entrants = [t for t in rows if t['team_key'] in winners]
    return rounds, champion


def load_playoffs(request, data, season):
    league = data['league_key']
    current = int(data.get('maximum_week') or data['current_week'])
    warnings = []
    updated = []
    # NFL seasons cross January; the league season is not the calendar year.
    if season != datetime.now(timezone.utc).year:
        try:
            metadata, _, _ = cached(f'{league}:metadata', 300,
                lambda: _league_metadata(_fantasy_get(request, f'league/{league}')))
            current = max(current, int(metadata.get('current_week') or current))
        except Exception:
            warnings.append('League week verification is delayed; showing the latest available round.')
    seed_key = f'{PREFIX}:{league}:seeds:mamba-v2'
    saved = _memory.get(seed_key) or _read_json(seed_key)
    locked = bool(saved)
    regular = None
    if saved:
        seeds = saved['seeds']
    else:
        regular = data if current <= 13 else load_cached_yahoo_dashboard_data(request, season, 13)
        seeds = seed_rows(regular)
        if current >= 13 and set(regular['weeks']) == {str(w) for w in range(1, 14)}:
            keys = {t['team_key'] for t in seeds}
            locked = (not regular.get('_refresh_meta', {}).get('stale')
                      and all_final(regular.get('matchups', []), keys))
            if locked:
                saved = {'seeds': seeds, 'season': season, 'league_key': league, 'locked_at': time.time()}
                _memory[seed_key] = saved
                try:
                    _write_json(seed_key, saved)
                except Exception:
                    warnings.append('Seed storage is temporarily unavailable; using the verified Week 13 standings.')
        meta = regular.get('_refresh_meta', {})
        if meta.get('refreshed_at'):
            updated.append(meta['refreshed_at'])
        if meta.get('stale'):
            warnings.append('The seeding preview is using the last available Yahoo standings.')
    # IDs keep seed history stable even when a manager renames their team.
    current_teams = {t['team_key']: t for t in data['teams']}
    seeds = [{**s, 'name': current_teams.get(s['team_key'], {}).get('name', s['name']),
              'logo_url': current_teams.get(s['team_key'], {}).get('logo_url', s.get('logo_url', ''))} for s in seeds]
    keys = {t['team_key'] for t in seeds}
    results = {}

    def fetch_week(week):
        def collect():
            # Yahoo's week rollover confirms a completed scoring period. In the
            # current week require all NFL games to finish before advancing.
            final = current > week
            status_error = False
            if not final:
                try:
                    final = nfl_week_finished(season, week)
                except Exception:
                    status_error = True
            scores = weekly_scores(_fantasy_get(request, f'league/{league}/teams/stats;type=week;week={week}'), week, keys)
            return {'scores': scores, 'final': final, 'status_error': status_error}
        value, stamp, stale = cached(f'{league}:week:{week}', 45 if week == current else 300, collect)
        return week, {**value, 'stale': stale}, stamp

    if locked and current >= 14:
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = {w: pool.submit(fetch_week, w) for w in range(14, min(current, 17) + 1)}
            for week, future in futures.items():
                try:
                    _, results[week], stamp = future.result()
                    updated.append(stamp)
                    if results[week].get('status_error'):
                        warnings.append(f'Week {week} completion could not be verified; scores are live and advancement is pending.')
                    if results[week]['stale']:
                        warnings.append(f'Week {week} scores are temporarily stale; showing the last successful update.')
                except Exception:
                    warnings.append(f'Week {week} scores are temporarily unavailable. Advancement will wait for complete scores.')
        if current in results and not results[current]['final']:
            current_rounds, _ = build_rounds(seeds, results, current, locked)
            active_keys = {t['team_key'] for r in current_rounds if r['week'] == current for t in r['rows']}
            try:
                live, stamp, stale = cached(f"{league}:live:{current}:{','.join(sorted(active_keys))}", 45,
                    lambda: live_team_totals(request, league, current, active_keys, season=season))
                results[current]['projections'] = {key: value['total'] for key, value in live.items()}
                results[current]['projection_error'] = stale
                updated.append(stamp)
                if stale:
                    warnings.append('Live projections are temporarily stale; actual scores continue to update.')
            except Exception:
                results[current]['projection_error'] = True
                warnings.append('Live projections are temporarily unavailable; actual scores are still shown.')
    # Fetch each upcoming round's selected starters as soon as entrants exist.
    # Before seeds lock, this includes the play-in and six provisional bye teams.
    # Later rounds gain entrants only from completed actual results.
    preview_rounds, _ = build_rounds(seeds, results, current, locked)
    for preview_round in preview_rounds:
        week = preview_round['week']
        preview_keys = {t['team_key'] for t in preview_round['rows']}
        if week <= current or not preview_keys or preview_round['final']:
            continue
        try:
            preview, stamp, stale = cached(f"{league}:preview:{week}:{','.join(sorted(preview_keys))}", 45,
                lambda: live_team_totals(request, league, week, preview_keys, season=season))
            results.setdefault(week, {}).update(
                projections={key: value['total'] for key, value in preview.items()}, projection_error=stale)
            updated.append(stamp)
            if stale:
                warnings.append(f'Week {week} projections are temporarily stale; showing the last available totals.')
        except Exception:
            results.setdefault(week, {})['projection_error'] = True
            warnings.append(f'Week {week} starter projections are temporarily unavailable; retrying automatically.')
    rounds, champion = build_rounds(seeds, results, current, locked)
    return {'season': season, 'current_week': current, 'active_round': max(14, min(current, 17)),
            'locked': locked, 'seeds': seeds, 'byes': seeds[:6], 'outside': seeds[10:],
            'rounds': rounds, 'champion': champion, 'warnings': warnings,
            'updated': min(updated) if updated else time.time(),
            'seed_through_week': min(13, int((regular or data).get('actual_through_week') or current))}
