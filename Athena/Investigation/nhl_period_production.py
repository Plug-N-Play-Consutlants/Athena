"""Acquire verified NHL goals/assists for the league reporting window.

NHL game performances are *not* Fantrax credited points: fantasy period
eligibility, locked lineups, and historical ownership require their own proof.
Fetch game-granular skater summary and boundary-day schedule, not 280+ player
requests. Fail closed if date/window/source coverage cannot be established.
"""
from __future__ import annotations

from datetime import date, datetime, timezone, timedelta
from pathlib import Path
import json
import hashlib
import re
from typing import Any
from zoneinfo import ZoneInfo

from Core.project_paths import OUTPUT_DIR


def _instant(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        return stamp.astimezone(timezone.utc) if stamp.tzinfo else None
    except ValueError:
        return None


def _season_id(season: Any) -> str | None:
    value = str(season).strip()
    match = re.fullmatch(r"(20\d{2})", value)
    if match:
        year = int(match[1])
        return f"{year}{year + 1}"
    match = re.fullmatch(r"(20\d{2})[-/](\d{2}|20\d{2})", value)
    if match:
        start, suffix = int(match[1]), int(match[2])
        if suffix in (start + 1, (start + 1) % 100):
            return f"{start}{start + 1}"
    return None


def _schedule_starts(payload: Any) -> dict[int, datetime]:
    """Official NHL weekly schedule: gameWeek[] contains startTimeUTC."""
    if not isinstance(payload, dict) or not isinstance(payload.get("gameWeek"), list):
        raise ValueError("NHL schedule has no gameWeek")
    seen: dict[int, datetime] = {}
    for day in payload["gameWeek"]:
        if not isinstance(day, dict) or not isinstance(day.get("games"), list):
            raise ValueError("Invalid NHL schedule day")
        for game in day["games"]:
            if not isinstance(game, dict) or type(game.get("id")) is not int:
                raise ValueError("Invalid NHL schedule game identity")
            timestamp = _instant(game.get("startTimeUTC"))
            if timestamp is None:
                raise ValueError("Invalid NHL game startTimeUTC")
            previous = seen.get(game["id"])
            if previous is not None and previous != timestamp:
                raise ValueError("NHL schedule contains conflicting puck drops")
            seen[game["id"]] = timestamp
    return seen


def normalize_nhl_period_production(payload: Any, schedules: list[Any], *,
                                    league_id: str, season: Any, period: int,
                                    start_at: str, end_at: str,
                                    identity_rows: list, roster_rows: list,
                                    reporting_dates: tuple[str, str] | None = None,
                                    historical_roster_verified: bool = False) -> dict:
    """Validate complete game-granular source and aggregate named rostered skaters.

    No roster eligibility is inferred from the current owner; team attribution
    here is explicitly *current snapshot only*.
    """
    start, end = _instant(start_at), _instant(end_at)
    if start is None or end is None or start >= end or not _season_id(season):
        raise ValueError("Verified offset-aware reporting boundaries and season required")
    if type(period) is not int or period < 1 or not re.fullmatch(r"[A-Za-z0-9]+", str(league_id)):
        raise ValueError("Invalid league or reporting period")
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise ValueError("NHL game summary data missing")
    rows = payload["data"]
    if not rows or (type(payload.get("total")) is int and payload["total"] != len(rows)):
        raise ValueError("NHL game result is empty or paginated/incomplete")
    # Exact game start time is needed for boundary-day inclusions/exclusions.
    starts = {}
    for schedule in schedules:
        for game_id, timestamp in _schedule_starts(schedule).items():
            if game_id in starts and starts[game_id] != timestamp:
                raise ValueError("Conflicting NHL schedule responses")
            starts[game_id] = timestamp
    # JHLPAA reporting dates and Fantrax's timestamp interval are separate.
    # The former selects the NHL games; the latter is retained as provider
    # provenance, never substituted for the effective lineup lock.
    reporting_start, reporting_end = start.date(), end.date()
    game_days: dict[int, date] = {}
    activation = None
    if reporting_dates is not None:
        reporting_start, reporting_end = (date.fromisoformat(d) for d in reporting_dates)
        if reporting_start.weekday() != 0 or reporting_end - reporting_start != timedelta(days=6):
            raise ValueError("JHLPAA reporting dates must be Monday through Sunday")
        from Athena.Investigation.period_timeline import scheduled_week_lock
        # The policy path uses a complete official seven-day schedule. The
        # legacy path continues to accept only boundary-day schedules.
        if len(schedules) != 1:
            raise ValueError("Complete JHLPAA weekly schedule required")
        activation = scheduled_week_lock(period, reporting_dates[0], reporting_dates[1], schedules[0])
        if activation.get("status") != "calculated_from_scheduled_start":
            raise ValueError("JHLPAA weekly schedule or activation time unverified")
        for day in schedules[0]["gameWeek"]:
            game_day = date.fromisoformat(day["date"])
            for game in day["games"]:
                if game.get("gameType", 2) != 2:
                    continue
                if game.get("gameState") not in ("OFF", "FINAL"):
                    raise ValueError("NHL reporting week contains a non-final game")
                if game["id"] in game_days:
                    raise ValueError("NHL reporting week contains a duplicate game")
                game_days[game["id"]] = game_day
    matching: dict[str, dict] = {}
    fantrax_to_nhl: dict[str, str] = {}
    for row in identity_rows:
        if not isinstance(row, dict) or row.get("resolution_status") != "resolved":
            continue
        if not isinstance(row.get("nhl_player_id"), (str, int)):
            continue
        nhl_id = str(row["nhl_player_id"])
        fantrax_id = str(row.get("fantrax_player_id") or "")
        if nhl_id and fantrax_id:
            if nhl_id in matching and matching[nhl_id]["fantrax_player_id"] != fantrax_id:
                raise ValueError("Conflicting NHL identity assignments")
            if fantrax_id in fantrax_to_nhl and fantrax_to_nhl[fantrax_id] != nhl_id:
                raise ValueError("Conflicting Fantrax identity assignments")
            fantrax_to_nhl[fantrax_id] = nhl_id
            matching[nhl_id] = {"fantrax_player_id": fantrax_id, "name": row.get("canonical_player_name") or row.get("fantrax_player_name") or ""}
    roster = {str(row["player_id"]): row for row in roster_rows
              if isinstance(row, dict) and row.get("player_id") is not None}
    crosswalk_rostered = sum(1 for row in matching.values()
                            if row["fantrax_player_id"] in roster)
    observed_games = set()
    totals: dict[str, dict] = {}
    interior_date_start, interior_date_end = reporting_start, reporting_end
    included_game_ids = set()
    for row in rows:
        if not isinstance(row, dict) or type(row.get("gameId")) is not int:
            raise ValueError("NHL summary requires gameId per record")
        game_id = row["gameId"]
        player_id = row.get("playerId")
        if isinstance(player_id, bool) or not isinstance(player_id, (str, int)) or not str(player_id).isdigit():
            raise ValueError("NHL summary requires playerId per record")
        key = (str(player_id), game_id)
        if key in observed_games:
            raise ValueError("Duplicate NHL player/game evidence")
        observed_games.add(key)
        try:
            game_day = date.fromisoformat(str(row["gameDate"])[:10])
        except (ValueError, KeyError, TypeError):
            raise ValueError("NHL summary requires gameDate") from None
        if not (interior_date_start <= game_day <= interior_date_end):
            raise ValueError("NHL response contains games outside requested date range")
        for field in ("goals", "assists"):
            if type(row.get(field)) is not int or row[field] < 0:
                raise ValueError("Invalid NHL goals or assists")
        if "points" in row and (type(row["points"]) is not int or row["points"] != row["goals"] + row["assists"]):
            raise ValueError("NHL points do not reconcile to goals + assists")
        # Boundary dates can contain NHL games belonging to adjacent reporting
        # periods. Verify actual UTC starts rather than guess by calendar day.
        if reporting_dates is not None:
            if game_days.get(game_id) != game_day:
                raise ValueError("NHL game row does not match the verified reporting-week schedule")
            in_scope = True
        elif game_day in (interior_date_start, interior_date_end):
            if game_id not in starts:
                raise ValueError("Boundary-day game lacks verified NHL puck drop")
            game_start = starts[game_id]
            if game_start.date() < game_day - timedelta(days=1) or game_start.date() > game_day + timedelta(days=1):
                raise ValueError("NHL gameDate disagrees with scheduled start")
            in_scope = start <= game_start <= end
        else:
            in_scope = True
        if not in_scope:
            continue
        included_game_ids.add(game_id)
        linked = matching.get(str(player_id))
        if linked is None or linked["fantrax_player_id"] not in roster:
            continue
        player_key = linked["fantrax_player_id"]
        item = totals.setdefault(player_key, {
            "fantrax_player_id": player_key, "nhl_player_id": str(player_id),
            "player_name": linked["name"] or roster[player_key].get("player_name") or "Unknown",
            "current_owner": roster[player_key].get("owner_team") or None,
            "owner_attribution": ("historical_period_roster_not_confirmed_fantasy_credit" if historical_roster_verified else "current_roster_snapshot_only_not_period_eligibility"),
            "goals": 0, "assists": 0, "games_played": 0, "game_records": [],
        })
        item["goals"] += row["goals"]
        item["assists"] += row["assists"]
        item["games_played"] += 1
        item["game_records"].append({
            "game_id": game_id, "game_date": game_day.isoformat(),
            "scheduled_start_at": starts[game_id].isoformat() if game_id in starts else None,
            "goals": row["goals"], "assists": row["assists"],
            "points": row["goals"] + row["assists"],
        })
    if reporting_dates is not None and included_game_ids != set(game_days):
        raise ValueError("NHL game summary does not cover every final game in the reporting week")
    result_rows = sorted(totals.values(), key=lambda x: (-(x["goals"] + x["assists"]), -x["goals"], x["player_name"]))
    for row in result_rows:
        row["points"] = row["goals"] + row["assists"]
        row["game_records"].sort(key=lambda g: (g["game_date"], g["game_id"]))
    return {
        "roster_crosswalk_ids": sorted(row["fantrax_player_id"] for row in matching.values()
                                       if row["fantrax_player_id"] in roster),
        "schema": "athena.nhl_window_production.v1", "status": "verified_nhl_window",
        "verified": True, "league_id": str(league_id), "season": str(season),
        "season_id": _season_id(season), "period": period,
        "start_at": start.isoformat(), "end_at": end.isoformat(),
        "source": "nhl_stats_game_summary_plus_nhl_schedule",
        "game_evidence_contract": "v67.60",
        "reporting_dates": list(reporting_dates) if reporting_dates is not None else None,
        "reporting_date_source": ("JHLPAA_Monday_Sunday" if reporting_dates is not None else
                                  "provider_timestamp_window"),
        "schedule_coverage": "complete_reporting_week" if reporting_dates is not None else "boundary_days_only",
        "lineup_activation": activation,
        "official_production_only": True,
        "interpretation": "NHL G+A in reporting window; credited Fantrax points require active lineup and standings reconciliation",
        "game_count": len(included_game_ids), "nhl_game_rows": len(rows),
        "matched_players": len(result_rows),
        "roster_count": len(roster),
        "roster_crosswalk_resolved": crosswalk_rostered,
        "crosswalk_complete": crosswalk_rostered == len(roster),
        "records": result_rows,
    }


def fetch_complete_nhl_game_summary(client, cayenne: str, *, max_rows: int = 15000, trace: list[dict] | None = None) -> dict:
    """Fetch all NHL game rows without assuming that requested page size is honoured.

    Stats REST can return fewer rows than ``limit`` while still declaring the
    full ``total``. Offset by the *actual number of returned records*, not the
    requested limit. An empty page, unstable total, repeated player/game, or
    incomplete final coverage always fails closed.
    """
    # Game-level results must have a stable, unique ordering across offset
    # pages. Without an explicit sort, NHL REST may change row order between
    # requests; page overlaps cannot safely be interpreted as new evidence.
    # gameId + playerId together uniquely identify the requested skater rows.
    sort = json.dumps([
        {"property": "gameId", "direction": "ASC"},
        {"property": "playerId", "direction": "ASC"},
    ], separators=(",", ":"))
    base = {"isAggregate": "false", "isGame": "true",
            "factCayenneExp": "gamesPlayed>=1", "cayenneExp": cayenne,
            "sort": sort}
    initial = client.get_stats("skater/summary", params={**base, "start": 0, "limit": -1})
    if trace is not None:
        trace.append({"request": "initial", "offset": 0, "requested_limit": -1,
                      "declared_total": initial.get("total") if isinstance(initial, dict) else None,
                      "returned_rows": len(initial.get("data")) if isinstance(initial, dict) and isinstance(initial.get("data"), list) else None,
                      "schema_valid": isinstance(initial, dict) and isinstance(initial.get("data"), list)})
    if not isinstance(initial, dict) or not isinstance(initial.get("data"), list):
        raise ValueError("NHL game summary response schema invalid")
    total = initial.get("total")
    if type(total) is not int or total < 0:
        raise ValueError("NHL game summary has no reliable total count")
    if total == 0:
        raise ValueError("NHL game summary returned zero rows for the period/season filter")
    if total > max_rows:
        raise ValueError("NHL game summary exceeds bounded historical retrieval limit")
    rows = initial["data"]
    if len(rows) > total:
        raise ValueError("NHL game summary returned more records than declared")
    if len(rows) == total:
        return {"total": total, "data": rows}

    # A single limit=-1 response may be cut off by an intermediary. Restart
    # with explicit offsets. A shorter-than-requested page is not necessarily
    # incomplete: some NHL interfaces impose a smaller effective page limit.
    page_size = 500
    max_pages = 200
    gathered: list[dict] = []
    seen: set[tuple[str, str]] = set()
    page_count = 0
    while len(gathered) < total:
        # Page cap prevents a server returning one row per request forever.
        if page_count >= max_pages:
            raise ValueError("NHL game summary pagination exceeded request budget")
        offset = len(gathered)
        requested = min(page_size, total - offset)
        page = client.get_stats("skater/summary", params={**base, "start": offset, "limit": requested})
        page_count += 1
        if trace is not None:
            trace.append({"request": "page", "page": page_count, "offset": offset,
                          "requested_limit": requested,
                          "declared_total": page.get("total") if isinstance(page, dict) else None,
                          "returned_rows": len(page.get("data")) if isinstance(page, dict) and isinstance(page.get("data"), list) else None,
                          "schema_valid": isinstance(page, dict) and isinstance(page.get("data"), list)})
        if (not isinstance(page, dict) or type(page.get("total")) is not int or
                page["total"] != total or not isinstance(page.get("data"), list)):
            raise ValueError("NHL game summary pagination changed total or schema")
        chunk = page["data"]
        if not chunk or len(chunk) > requested or offset + len(chunk) > total:
            raise ValueError("NHL game summary pagination returned an empty or invalid page")
        for row in chunk:
            if not isinstance(row, dict):
                raise ValueError("NHL game summary pagination contains a malformed row")
            key = (str(row.get("playerId")), str(row.get("gameId")))
            if key in seen:
                raise ValueError("NHL game summary pagination contains overlapping player/game rows")
            seen.add(key)
        gathered.extend(chunk)
    if len(gathered) != total:
        raise ValueError("NHL game summary pagination coverage is incomplete")
    return {"total": total, "data": gathered}


def acquire_nhl_period_production(*, league_id: str | None, season: Any, period: int | None,
                                  boundary: dict, client_factory=None, output_dir: Path | None = None,
                                  clock=None, period_rosters: dict | None = None) -> dict:
    """One NHL game-stat call + boundary schedules; cache verified closed windows.

    On errors return bounded status; don't report guessed or partial leaders.
    """
    result = {"status": "not_attempted", "verified": False, "records": [], "reason": ""}
    if not league_id or period is None or not isinstance(boundary, dict):
        result["reason"] = "League, period and reporting window required"
        return result
    if (not re.fullmatch(r"[A-Za-z0-9]+", str(league_id)) or
            type(period) is not int or period < 1 or _season_id(season) is None):
        return {**result, "reason": "Invalid league, season or period identity"}
    if any(boundary.get(k) is not None and str(boundary[k]) != str(v)
           for k, v in (("league_id", league_id), ("season", season), ("period", period))):
        return {**result, "reason": "Reporting boundary identity differs from requested period"}
    start, end = _instant(boundary.get("start_at")), _instant(boundary.get("end_at"))
    if not start or not end or boundary.get("status") != "verified_boundary":
        result["reason"] = "Precise authenticated period boundaries unavailable"
        return result
    if boundary.get("boundary_kind") not in ("points_based_roster_period", "scoring"):
        result["reason"] = "Points-based reporting or scoring-period semantics are not established"
        return result
    now = clock or datetime.now(timezone.utc)
    if now.tzinfo is None:
        result["reason"] = "UTC-aware clock required"
        return result
    reporting_dates = None
    if boundary.get("league_reporting_policy") == "JHLPAA_Monday_Sunday":
        try:
            if boundary.get("reporting_date_source") != "commissioner_policy_and_provider_period_sequence":
                raise ValueError("Reporting policy provenance missing")
            first, last = (date.fromisoformat(boundary[k]) for k in ("start", "end"))
            if first.weekday() != 0 or last - first != timedelta(days=6):
                raise ValueError("Invalid league reporting dates")
            reporting_dates = (first.isoformat(), last.isoformat())
            eastern = ZoneInfo("America/Toronto")
            reporting_close = datetime.combine(last + timedelta(days=1), datetime.min.time(), eastern)
            if now < reporting_close:
                return {**result, "reason": "League reporting week has not ended"}
        except (KeyError, TypeError, ValueError):
            return {**result, "reason": "JHLPAA reporting dates or policy provenance unverified"}
    if now <= end:
        result["reason"] = "Reporting period has not ended"
        return result
    season_id = _season_id(season)
    if season_id is None:
        result["reason"] = "Unsupported NHL season"
        return result
    # Cache identity must include historical period membership. Otherwise a
    # current-roster-only result from v53 could contaminate a v54 period audit.
    period_rows = (period_rosters or {}).get("records") if isinstance(period_rosters, dict) and period_rosters.get("verified") and period_rosters.get("period") == period else None
    if period_rows is not None and any(period_rosters.get(k) is not None and
           str(period_rosters[k]) != str(v) for k, v in (("league_id", league_id), ("season", season))):
        return {**result, "reason": "Historical roster league or season differs from requested period"}
    if period_rows is not None and (not isinstance(period_rows, list) or any(not isinstance(r, dict) for r in period_rows)):
        return {**result, "reason": "Invalid historical roster records"}
    if period_rows is not None:
        normalized_scope = sorted((str(row.get("player_id")), str(row.get("owner_team_id")),
                                   str(row.get("roster_status"))) for row in period_rows)
        scope = "historical_period:" + hashlib.sha256(json.dumps(normalized_scope).encode()).hexdigest()
    else:
        scope = "current_roster_snapshot"
    target_dir = Path(output_dir) if output_dir is not None else OUTPUT_DIR
    identity_path = target_dir / "player_identity_map.json"
    try:
        roster_for_scope = period_rows if period_rows is not None else json.loads((target_dir / "player_master.json").read_text(encoding="utf-8"))
        if not isinstance(roster_for_scope, list) or not roster_for_scope or any(not isinstance(r, dict) for r in roster_for_scope):
            raise ValueError("Canonical roster membership unavailable")
        roster_fingerprint = hashlib.sha256(json.dumps(sorted((str(r.get("player_id")), str(r.get("owner_team_id")),
                          str(r.get("owner_team")), str(r.get("roster_status"))) for r in roster_for_scope)).encode()).hexdigest()
        identity_rows_for_scope = json.loads(identity_path.read_text(encoding="utf-8"))
        if not isinstance(identity_rows_for_scope, list) or not identity_rows_for_scope:
            raise ValueError("Canonical player identity map is missing")
        identity_links = sorted((str(row.get("fantrax_player_id") or ""), str(row.get("nhl_player_id") or ""))
                                for row in identity_rows_for_scope
                                if isinstance(row, dict) and row.get("resolution_status") == "resolved")
        identity_scope = hashlib.sha256(json.dumps(identity_links).encode()).hexdigest()
    except (OSError, ValueError, TypeError) as exc:
        return {**result, "status": "source_unverified", "reason": f"Cannot verify player identity or roster scope: {type(exc).__name__}"}
    path = target_dir / "PeriodPlayerProduction" / str(league_id) / str(season) / f"period_{period:03d}.json"
    try:
        if path.is_file():
            cached = json.loads(path.read_text(encoding="utf-8"))
            fetched = _instant(cached.get("fetched_at"))
            if (cached.get("schema") == "athena.nhl_window_production.v1" and
                    cached.get("verified") is True and
                    cached.get("game_evidence_contract") == "v67.60" and
                    cached.get("reporting_dates") == (list(reporting_dates) if reporting_dates is not None else None) and
                    cached.get("league_id") == str(league_id) and
                    cached.get("season") == str(season) and
                    cached.get("period") == period and
                    cached.get("roster_scope") == scope and
                    cached.get("roster_fingerprint") == roster_fingerprint and
                    cached.get("identity_scope") == identity_scope and
                    cached.get("start_at") == start.isoformat() and
                    cached.get("end_at") == end.isoformat() and
                    fetched and timedelta(0) <= now - fetched < timedelta(hours=12) and
                    isinstance(cached.get("records"), list)):
                return {**cached, "status": "verified_nhl_window", "cached": True}
    except (OSError, ValueError, TypeError):
        pass
    try:
        # Fixture and production both use canonical Output/player_identity_map.
        identity = identity_rows_for_scope
        roster = roster_for_scope
        if not isinstance(identity, list) or not isinstance(roster, list) or not identity or not roster:
            raise ValueError("Canonical player identity or roster artifact unavailable")
        if client_factory is None:
            from Providers.NHL.nhl_client import NHLClient
            client_factory = NHLClient
        client = client_factory()
        start_date, end_date = ((date.fromisoformat(reporting_dates[0]), date.fromisoformat(reporting_dates[1]))
                                if reporting_dates is not None else (start.date(), end.date()))
        # NHL gameDate is date-typed. Avoid appending a time-of-day value
        # that can make the REST filter reject the entire range.
        cayenne = (f'gameDate>="{start_date.isoformat()}" and '
                   f'gameDate<="{end_date.isoformat()}" and '
                   f'gameTypeId=2 and seasonId={season_id}')
        # Persist only request counts and response shape on failure. Do not
        # record credentials, URLs, headers, raw players, or the Cayenne filter.
        source_trace: list[dict] = []
        try:
            payload = fetch_complete_nhl_game_summary(client, cayenne, trace=source_trace)
        except (ValueError, TypeError, OSError) as fetch_error:
            trace_path = target_dir / "PeriodScoringAudit" / "nhl_source_traces" / str(league_id) / str(season) / f"period_{period:03d}.json"
            diagnostic = {"schema": "athena.nhl_source_trace.v1", "period": period,
                          "season": str(season), "status": "acquisition_failed",
                          "error_type": type(fetch_error).__name__,
                          "error": str(fetch_error)[:160], "requests": source_trace[:201]}
            try:
                trace_path.parent.mkdir(parents=True, exist_ok=True)
                temp = trace_path.with_suffix(".tmp")
                temp.write_text(json.dumps(diagnostic, indent=2), encoding="utf-8")
                temp.replace(trace_path)
                trace_note = f" [source trace: {trace_path.relative_to(target_dir)}]"
            except (OSError, ValueError):
                trace_note = " [source trace unavailable]"
            raise ValueError(str(fetch_error)[:150] + trace_note) from fetch_error
        schedule_dates = [start_date] if reporting_dates is not None else sorted({start_date, end_date})
        boundary_schedules = [client.get_web(f"schedule/{day.isoformat()}") for day in schedule_dates]
        data = normalize_nhl_period_production(payload, boundary_schedules,
            league_id=league_id, season=season, period=period,
            start_at=start.isoformat(), end_at=end.isoformat(),
            identity_rows=identity, roster_rows=roster, reporting_dates=reporting_dates,
            historical_roster_verified=period_rows is not None)
        data["roster_scope"] = scope
        data["roster_fingerprint"] = roster_fingerprint
        data["identity_scope"] = identity_scope
        data["roster_basis"] = "verified_historical_period" if period_rows is not None else "current_snapshot_only"
        data["fetched_at"] = now.isoformat()
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = path.with_suffix(".tmp")
        temp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        temp_path.replace(path)
        return data
    except (OSError, ValueError, TypeError, KeyError, ImportError) as exc:
        return {**result, "status": "source_unverified", "reason": str(exc)[:180]}
    except Exception as exc:
        # Requests exceptions may contain private URLs; do not dump full message.
        return {**result, "status": "source_unavailable", "reason": f"{type(exc).__name__} acquiring NHL window evidence"}
