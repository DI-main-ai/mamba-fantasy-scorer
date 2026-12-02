from copy import deepcopy
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse

from app.ros_projection import read_forecast, apply_live_week, END_WEEK
from app.routes import (
    add_previous_week_rank_changes,
    build_mamba_audit_rows,
    build_points_for_audit_rows,
    build_yahoo_snapshot,
    templates,
)
from app.scoring import build_hybrid_standings, calculate_weekly_mamba_points
from app.trade_tracker_positive import load_trade_section
from app.yahoo_dashboard import HYBRID_START_SEASON, mamba_scoring_end_week
from app.yahoo_live_cache import load_cached_yahoo_dashboard_data
from app.yahoo_seasons import discover_mamba_seasons


live_dashboard_router = APIRouter()


def _latest_available_season(request: Request) -> int:
    try:
        seasons = discover_mamba_seasons(request)
        if seasons:
            return max(int(item["season"]) for item in seasons)
    except Exception as exc:
        print(f"WARNING: Yahoo season discovery failed; using current year: {exc}")
    return max(2025, datetime.now(timezone.utc).year)


def _add_yahoo_previous_week_rank_changes(
    *,
    yahoo_rows: List[Dict[str, Any]],
    yahoo_teams: Dict[str, Dict[str, Any]],
    weeks: Dict[str, Dict[str, float]],
    week_numbers: List[str],
) -> None:
    """Add Yahoo standings movement for seasons without Mamba scoring."""
    for row in yahoo_rows:
        row["rank_change"] = None

    if len(week_numbers) <= 1:
        return

    previous_week_numbers = week_numbers[:-1]
    previous_weeks = {
        week_number: weeks[week_number]
        for week_number in previous_week_numbers
    }
    previous_rows, _ = build_yahoo_snapshot(
        yahoo_teams=yahoo_teams,
        weeks=previous_weeks,
        week_numbers=previous_week_numbers,
    )
    previous_rank = {
        row["team_name"]: int(row["rank"])
        for row in previous_rows
    }

    for row in yahoo_rows:
        old_rank = previous_rank.get(row["team_name"])
        if old_rank is not None:
            row["rank_change"] = old_rank - int(row["rank"])


def _attach_team_logos(
    rows: List[Any],
    team_logos_by_name: Dict[str, str],
) -> None:
    """Attach logo URLs to both dict audit rows and StandingRow dataclasses."""
    for row in rows:
        if isinstance(row, dict):
            team_name = str(row.get("team_name") or "")
            row["logo_url"] = team_logos_by_name.get(team_name, "")
        else:
            team_name = str(getattr(row, "team_name", "") or "")
            setattr(row, "logo_url", team_logos_by_name.get(team_name, ""))


def _projection_result_for_team(
    matchup: Dict[str, Any],
    team: Dict[str, Any],
    opponent: Dict[str, Any],
) -> str:
    team_score = team.get("projected_score")
    opponent_score = opponent.get("projected_score")
    if team_score is None or opponent_score is None:
        return "P"
    team_score = float(team_score)
    opponent_score = float(opponent_score)
    if team_score > opponent_score:
        return "W"
    if team_score < opponent_score:
        return "L"
    return "T"


def _build_projected_dashboard_state(
    data: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    projected_scores = data.get("projected_scores")
    if not isinstance(projected_scores, dict) or not projected_scores:
        return None

    projection_week = str(int(data.get("current_week") or 0))
    if projection_week == "0":
        return None

    projected_weeks = {
        str(week_number): {
            str(team_name): float(score)
            for team_name, score in week_scores.items()
        }
        for week_number, week_scores in data.get("weeks", {}).items()
    }
    projected_weeks[projection_week] = {
        str(team_name): float(score)
        for team_name, score in projected_scores.items()
    }

    projected_week_numbers = sorted(
        projected_weeks.keys(),
        key=lambda value: int(value),
    )

    projected_yahoo_teams = deepcopy(data.get("yahoo_teams", {}))
    for matchup in data.get("matchups", []):
        matchup_teams = matchup.get("teams", [])
        if len(matchup_teams) < 2:
            continue
        first, second = matchup_teams[0], matchup_teams[1]
        for team, opponent in ((first, second), (second, first)):
            team_name = str(team.get("name") or "")
            if not team_name:
                continue
            projected_yahoo_teams.setdefault(team_name, {"weekly_results": {}})
            projected_yahoo_teams[team_name].setdefault("weekly_results", {})[
                projection_week
            ] = _projection_result_for_team(matchup, team, opponent)

    projected_weekly_mamba_points = {
        str(week_number): dict(values)
        for week_number, values in data.get("weekly_mamba_points", {}).items()
    }
    projected_weekly_mamba_points[projection_week] = calculate_weekly_mamba_points(
        projected_weeks[projection_week]
    )

    return {
        "week_numbers": projected_week_numbers,
        "weeks": projected_weeks,
        "yahoo_teams": projected_yahoo_teams,
        "weekly_mamba_points": projected_weekly_mamba_points,
    }


def _build_trade_activity_leaders(
    trades: List[Dict[str, Any]],
    limit: int = 5,
) -> List[Dict[str, Any]]:
    """Rank teams by completed-trade participation for the selected season."""
    counts: Dict[str, Dict[str, Any]] = {}

    for trade in trades:
        seen_team_keys = set()
        for side in trade.get("sides", []):
            team_key = str(side.get("team_key") or "")
            if not team_key or team_key in seen_team_keys:
                continue
            seen_team_keys.add(team_key)

            entry = counts.setdefault(
                team_key,
                {
                    "team_key": team_key,
                    "team_name": str(side.get("team_name") or "Yahoo Team"),
                    "logo_url": str(side.get("logo_url") or ""),
                    "trade_count": 0,
                },
            )
            entry["team_name"] = str(side.get("team_name") or entry["team_name"])
            entry["logo_url"] = str(side.get("logo_url") or entry["logo_url"])
            entry["trade_count"] = int(entry["trade_count"]) + 1

    ranked = sorted(
        counts.values(),
        key=lambda item: (
            -int(item.get("trade_count") or 0),
            str(item.get("team_name") or "").lower(),
        ),
    )

    # Competition ranking: 1, 1, 3, 4... for tied trade counts.
    previous_count: Optional[int] = None
    current_rank = 0
    for index, item in enumerate(ranked, start=1):
        count = int(item.get("trade_count") or 0)
        if count != previous_count:
            current_rank = index
            previous_count = count
        item["rank"] = current_rank

    return ranked[: max(1, int(limit))]


@live_dashboard_router.get("/", response_class=HTMLResponse)
def live_dashboard_home(
    request: Request,
    season: Optional[int] = Query(default=None, ge=2000, le=2100),
    week: Optional[int] = Query(default=None, ge=1, le=18),
    view: str = Query(default=""),
):
    selected_season = season if season is not None else _latest_available_season(request)
    data = load_cached_yahoo_dashboard_data(
        request=request, season=selected_season, requested_week=None if view.lower() in {"projected", "ros", "playoffs"} else week
    )

    playoffs_enabled = selected_season >= 2026
    if not view and week is None and playoffs_enabled and int(data.get("maximum_week") or 0) >= 14:
        view = "playoffs"
    if view.lower() == "playoffs" and playoffs_enabled:
        from app.playoffs import load_playoffs
        state = load_playoffs(request, data, selected_season)
        return templates.TemplateResponse("playoffs.html", {
            "request": request, "page_title": "Mamba Playoffs", "season": selected_season,
            "current_week": state["current_week"], "available_weeks": [],
            "view_mode": "playoffs", "playoffs_enabled": True, "ros_enabled": True,
            "ros_end_week": END_WEEK, "playoff_state": state,
        })

    refresh_meta = data.get("_refresh_meta", {})
    current_calendar_season = datetime.now(timezone.utc).year
    hybrid_scoring_enabled = selected_season >= HYBRID_START_SEASON
    standings_end_week = int(
        data.get("standings_end_week")
        or (
            mamba_scoring_end_week(selected_season)
            if hybrid_scoring_enabled
            else 13
        )
    )
    team_logos_by_name = {
        str(team.get("name") or ""): str(team.get("logo_url") or "")
        for team in data.get("teams", [])
        if team.get("name")
    }

    league_key = str(data.get("league_key") or "")
    trade_state = load_trade_section(
        request=request,
        season=selected_season,
        league_key=league_key,
    ) if league_key else {
        "trades": [],
        "trade_count": 0,
        "association_count": 0,
        "refreshed_at": 0,
    }
    trades = trade_state.get("trades", []) if isinstance(trade_state.get("trades"), list) else []
    trade_activity_leaders = _build_trade_activity_leaders(trades, limit=5)

    projection_state = _build_projected_dashboard_state(data)
    projection_enabled = bool(
        hybrid_scoring_enabled
        and projection_state
        and data.get("projection_available")
        and selected_season == current_calendar_season
        and int(data.get("current_week") or 0) == int(data.get("maximum_week") or 0)
        and int(data.get("current_week") or 0) <= standings_end_week
    )
    view_mode = "projected" if view.lower() == "projected" and projection_enabled else "actual"

    ros_enabled = selected_season == current_calendar_season and hybrid_scoring_enabled
    ros_state = apply_live_week(read_forecast(), data) if view.lower() == "ros" and ros_enabled else None
    if view.lower() == "ros" and ros_enabled:
        view_mode = "ros"
        if ros_state and (ros_state.get("season") != selected_season or ros_state.get("league_key") != league_key):
            ros_state = None

    common_context = {
        "request": request,
        "page_title": "Mamba Fantasy",
        "season": selected_season,
        "available_weeks": data["available_weeks"],
        "current_week": data["current_week"],
        "maximum_week": data["maximum_week"],
        "yahoo_source": True,
        "league_name": data.get("league_name") or "The Mamba League",
        "league_key": data.get("league_key"),
        "yahoo_refresh_epoch": float(refresh_meta.get("refreshed_at") or 0),
        "yahoo_data_version": str(refresh_meta.get("signature") or ""),
        "yahoo_refresh_interval_seconds": int(
            refresh_meta.get("refresh_interval_seconds") or 300
        ),
        "yahoo_refresh_stale": bool(refresh_meta.get("stale")),
        "yahoo_refresh_error": refresh_meta.get("error"),
        "live_refresh_enabled": (
            selected_season == current_calendar_season
            and int(data.get("current_week") or 0) == int(data.get("maximum_week") or 0)
        ),
        "live_refresh_requested_week": None if view.lower() in {"projected", "ros", "playoffs"} else week,
        "hybrid_scoring_enabled": hybrid_scoring_enabled,
        "standings_end_week": standings_end_week,
        "view_mode": view_mode,
        "ros_enabled": ros_enabled,
        "playoffs_enabled": playoffs_enabled,
        "ros_state": ros_state,
        "ros_end_week": END_WEEK,
        "projection_enabled": projection_enabled,
        "projection_week": int(data.get("current_week") or 0),
        "actual_through_week": int(data.get("actual_through_week") or data.get("current_week") or 0),
        "team_logos_by_name": team_logos_by_name,
        "trades": trades,
        "trade_activity_leaders": trade_activity_leaders,
        "trade_count": int(trade_state.get("trade_count") or len(trades)),
        "trade_faab_match_count": int(trade_state.get("association_count") or 0),
        "trade_tracker_refreshed_at": float(trade_state.get("refreshed_at") or 0),
        "trade_tracker_stale": bool(trade_state.get("stale")),
        "trade_tracker_error": trade_state.get("error"),
        "show_trades_section": bool(trades) or selected_season == current_calendar_season,
    }

    if view_mode == "ros":
        common_context["live_refresh_requested_week"] = None
        if not ros_state:
            return templates.TemplateResponse("ros_pending.html", common_context)

    if data["mode"] == "matchups" and view_mode != "ros":
        return templates.TemplateResponse(
            "matchups.html",
            {**common_context, "matchups": data.get("matchups", [])},
        )

    if view_mode == "ros" and ros_state:
        week_numbers = ros_state["week_numbers"]
        weeks = ros_state["weeks"]
        yahoo_teams = ros_state["yahoo_teams"]
        weekly_mamba_points = ros_state["weekly_mamba_points"]
    elif view_mode == "projected" and projection_state:
        week_numbers = projection_state["week_numbers"]
        weeks = projection_state["weeks"]
        yahoo_teams = projection_state["yahoo_teams"]
        weekly_mamba_points = projection_state["weekly_mamba_points"]
    else:
        week_numbers = data["week_numbers"]
        weeks = data["weeks"]
        yahoo_teams = data["yahoo_teams"]
        weekly_mamba_points = data["weekly_mamba_points"]

    yahoo_rows, yahoo_ranks = build_yahoo_snapshot(
        yahoo_teams=yahoo_teams,
        weeks=weeks,
        week_numbers=week_numbers,
    )

    if data["mode"] == "yahoo_only" or not hybrid_scoring_enabled:
        _add_yahoo_previous_week_rank_changes(
            yahoo_rows=yahoo_rows,
            yahoo_teams=yahoo_teams,
            weeks=weeks,
            week_numbers=week_numbers,
        )
        _attach_team_logos(yahoo_rows, team_logos_by_name)

        return templates.TemplateResponse(
            "yahoo_only.html",
            {
                **common_context,
                "week_numbers": week_numbers,
                "yahoo_rows": yahoo_rows,
                "matchups": data.get("matchups", []),
                "show_bottom_matchups": True,
            },
        )

    standings = build_hybrid_standings(
        weeks=weeks,
        yahoo_ranks=yahoo_ranks,
    )
    points_for_rows = build_points_for_audit_rows(
        weeks=weeks,
        week_numbers=week_numbers,
        standings=standings,
    )
    mamba_rows = build_mamba_audit_rows(
        weekly_mamba_points=weekly_mamba_points,
        week_numbers=week_numbers,
        standings=standings,
    )

    add_previous_week_rank_changes(
        weeks=weeks,
        weekly_mamba_points=weekly_mamba_points,
        yahoo_teams=yahoo_teams,
        week_numbers=week_numbers,
        standings=standings,
        yahoo_rows=yahoo_rows,
        points_for_rows=points_for_rows,
        mamba_rows=mamba_rows,
    )

    _attach_team_logos(standings, team_logos_by_name)
    _attach_team_logos(yahoo_rows, team_logos_by_name)
    _attach_team_logos(points_for_rows, team_logos_by_name)
    _attach_team_logos(mamba_rows, team_logos_by_name)

    return templates.TemplateResponse(
        "home.html",
        {
            **common_context,
            "standings": standings,
            "week_numbers": week_numbers,
            "yahoo_rows": yahoo_rows,
            "points_for_rows": points_for_rows,
            "mamba_rows": mamba_rows,
            "matchups": data.get("matchups", []),
            "show_bottom_matchups": view_mode != "ros",
        },
    )

@live_dashboard_router.get("/api/playoffs")
def playoff_data(request: Request, season: int = Query(..., ge=2000, le=2100)):
    from app.playoffs import load_playoffs
    data = load_cached_yahoo_dashboard_data(request=request, season=season, requested_week=None)
    return load_playoffs(request, data, season)


@live_dashboard_router.get("/playoffs/matchup", response_class=HTMLResponse)
def playoff_matchup_detail(request: Request, season: int = Query(..., ge=2000, le=2100), seed: int = Query(..., ge=7, le=8)):
    from fastapi import HTTPException
    from app.playoffs import load_playoffs, cached
    from app.yahoo_matchup_detail import _load_team_roster
    data = load_cached_yahoo_dashboard_data(request=request, season=season, requested_week=None)
    state = load_playoffs(request, data, season)
    playin = state['rounds'][0]
    pair = next((m for m in playin['matchups'] if m['seed'] == seed), None)
    if not pair or len(pair['teams']) != 2:
        raise HTTPException(status_code=404, detail="Both play-in teams are not available yet.")
    details = []
    roster_stale = False
    for team in pair['teams']:
        key = f"{data['league_key']}:playin-roster:14:{team['team_key']}"
        try:
            roster, _, stale = cached(key, 40, lambda team=team: _load_team_roster(request, data['league_key'], team, 14))
        except Exception:
            raise HTTPException(status_code=503, detail="Yahoo Week 14 lineups are temporarily unavailable. Please try again shortly.")
        roster_stale = roster_stale or stale
        # Totals come from the same live playoff state, not a cached roster header.
        roster.update(name=team['name'], logo_url=team.get('logo_url', ''), score=team['score'],
                      projected_score=team['projected'], is_winner=pair['winner'] == team['team_key'])
        details.append(roster)
    return templates.TemplateResponse("matchup_detail.html", {
        'request': request, 'page_title': 'Week 14 Play-in - Mamba Fantasy',
        'season': season, 'current_week': 14, 'teams': details,
        'detail_heading': f"Week 14 Play-in · Seed {seed} vs Seed {17-seed}",
        'playoff_preview': not state['locked'], 'roster_stale': roster_stale, 'projection_enabled': True,
        'back_url': f"/?season={season}&view=playoffs", 'back_label': '← Back to Playoffs',
        'matchup_auto_refresh_enabled': True, 'matchup_refresh_seconds': 45,
    })
