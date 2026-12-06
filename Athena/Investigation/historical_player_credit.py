"""Read-only player-credit evidence chain; never a production scoring ledger.

The NHL owns official game production. Fantrax owns actual credited fantasy
points. Period rosters, date-requested ACTIVE scoring observations, and team
aggregate equality are separate observations, not a certification of individual
credits. In particular, a calculated JHLPAA lock is not an observed locked
lineup. This module is used by the existing period scoring audit and weekly
credit diagnostic; it does not introduce an independent provider or ledger.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any


SCHEMA = "athena.historical_player_credit_reconstruction.v1"


def _id(value: Any) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    text = str(value)
    return text if text and text.isascii() and text.isalnum() else None


def _integer_points(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal, str)):
        return None
    try:
        number = Decimal(str(value))
        if number.is_finite() and number == number.to_integral_value() and 0 <= number <= 10000:
            return int(number)
    except (InvalidOperation, ValueError, OverflowError):
        pass
    return None


def _identity(source: dict) -> tuple[str, str, int] | None:
    league, season, period = _id(source.get("league_id")), str(source.get("season") or ""), source.get("period")
    if league and season.isdigit() and type(period) is int and period > 0:
        return league, season, period
    return None


def _instant(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return stamp.astimezone(timezone.utc) if stamp.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


def _week(value: Any) -> list[str] | None:
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return None
    try:
        first, last = (date.fromisoformat(v) for v in value)
        if first.weekday() == 0 and last - first == timedelta(days=6):
            return [(first + timedelta(days=i)).isoformat() for i in range(7)]
    except (ValueError, TypeError):
        pass
    return None


def _base(status="incomplete", *limitations: str) -> dict:
    return {
        "schema": SCHEMA, "status": status, "records": [],
        "limitations": list(limitations), "historical_lineup_verified": False,
        "game_effective_eligibility_verified": False,
        "verified_period_credit": False, "credited_points_verified": False,
        "credit_eligible": False, "ledger_written": False,
        "actual_player_credit_source": "not_independently_validated",
    }


def reconstruct_player_credit(rosters: dict, nhl: dict, comparison: dict | None = None,
                              *, observations: dict | None = None) -> dict:
    """Join independently normalized evidence by period, player and date.

    ``observations`` is optional, and is built by the existing weekly credit
    probe from ephemeral dated ACTIVE.statsMap observations. It is explicitly
    candidate evidence, not a verified per-player Fantrax credit source. Team
    standings comparison never supplies a player's points. Only official NHL
    G+A and snapshot-context candidate production are numeric here. Actual
    credited points and game-effective eligible points remain unknown until
    a separately validated historical lock-lineup and player-credit contract
    is available. Unknown is None, never a silently invented zero.
    """
    if not isinstance(nhl, dict) or nhl.get("verified") is not True:
        return _base("nhl_production_unavailable", "Official NHL production not verified")
    scope = _identity(nhl)
    if scope is None or nhl.get("game_evidence_contract") != "v67.60":
        return _base("legacy_production_needs_refresh", "Refresh period production with v67.60 game evidence")
    league, season, period = scope
    dates = _week(nhl.get("reporting_dates"))
    complete_week = (dates is not None and nhl.get("schedule_coverage") == "complete_reporting_week"
                     and nhl.get("reporting_date_source") == "JHLPAA_Monday_Sunday")
    activation = nhl.get("lineup_activation") or {}
    lock, first = _instant(activation.get("lock_at")), _instant(activation.get("first_scheduled_start"))
    lock_calculated = (complete_week and activation.get("status") == "calculated_from_scheduled_start"
                       and lock is not None and first is not None and first - lock == timedelta(minutes=5))
    output = _base("candidate_reconstruction", "No independently verified locked lineup or player-credit source")
    output.update(league_id=league, season=season, period=period,
                  reporting_dates=nhl.get("reporting_dates"),
                  provider_start_at=nhl.get("start_at"), provider_end_at=nhl.get("end_at"),
                  schedule_coverage=nhl.get("schedule_coverage"),
                  lineup_activation={"status": "calculated_from_scheduled_start" if lock_calculated else "unverified",
                                     "lock_at": lock.isoformat() if lock_calculated else None,
                                     "first_scheduled_start": first.isoformat() if lock_calculated else None})
    if not complete_week:
        output["limitations"].append("Complete commissioner-defined reporting-week schedule unavailable")
    if not lock_calculated:
        output["limitations"].append("League-effective lock not calculated from complete scheduled starts")

    # Independently preserve official production even when historical roster
    # evidence is absent. Do not infer owner from NHL data or current snapshot.
    production = {}
    seen_nhl_ids = set()
    records = nhl.get("records")
    if not isinstance(records, list):
        return _base("invalid_nhl_evidence", "NHL production records missing")
    for row in records:
        if not isinstance(row, dict):
            return _base("invalid_nhl_evidence", "Malformed NHL production record")
        pid, nid = _id(row.get("fantrax_player_id")), _id(row.get("nhl_player_id"))
        goals, assists, pts = (_integer_points(row.get(k)) for k in ("goals", "assists", "points"))
        games = row.get("game_records")
        if (pid is None or nid is None or pid in production or nid in seen_nhl_ids or
                goals is None or assists is None or pts != goals + assists or
                not isinstance(games, list) or not games or type(row.get("games_played")) is not int or
                row["games_played"] != len(games)):
            return _base("invalid_nhl_evidence", "Ambiguous identity or inconsistent NHL totals")
        by_day = defaultdict(int)
        game_ids = set()
        total_g = total_a = 0
        for game in games:
            if not isinstance(game, dict):
                return _base("invalid_nhl_evidence", "Malformed NHL game evidence")
            gid, day = game.get("game_id"), game.get("game_date")
            g, a, p = (_integer_points(game.get(k)) for k in ("goals", "assists", "points"))
            stamp = _instant(game.get("scheduled_start_at"))
            if (type(gid) is not int or gid in game_ids or not isinstance(day, str) or
                    g is None or a is None or p != g + a or
                    (complete_week and (day not in dates or stamp is None)) or
                    (lock_calculated and stamp < lock)):
                return _base("invalid_nhl_evidence", "Inconsistent or duplicate NHL game/date evidence")
            try:
                if date.fromisoformat(day).isoformat() != day:
                    raise ValueError()
            except ValueError:
                return _base("invalid_nhl_evidence", "Invalid NHL game date")
            game_ids.add(gid)
            total_g += g
            total_a += a
            by_day[day] += p
        if (total_g, total_a) != (goals, assists):
            return _base("invalid_nhl_evidence", "NHL game totals differ from period totals")
        seen_nhl_ids.add(nid)
        production[pid] = (row, dict(by_day))

    # A verified period snapshot establishes provider-observed membership and
    # ACTIVE status in that snapshot, not the identity of the locked lineup.
    snapshot = {}
    teams = set()
    roster_verified = (isinstance(rosters, dict) and rosters.get("verified") is True and
                       rosters.get("status") == "verified_period_rosters" and _identity(rosters) == scope)
    if roster_verified:
        roster_rows, roster_teams = rosters.get("records"), rosters.get("teams")
        if not isinstance(roster_rows, list) or not isinstance(roster_teams, list) or not roster_teams:
            roster_verified = False
        else:
            teams = {_id(t.get("team_id")) for t in roster_teams if isinstance(t, dict)}
            if None in teams or len(teams) != len(roster_teams):
                roster_verified = False
            for row in roster_rows:
                if not isinstance(row, dict):
                    roster_verified = False
                    break
                pid, tid = _id(row.get("player_id")), _id(row.get("owner_team_id"))
                status = row.get("roster_status")
                if (pid is None or tid not in teams or pid in snapshot or
                        status not in ("ACTIVE", "RESERVE", "INJURED_RESERVE") or
                        type(row.get("active_for_period")) is not bool or
                        row["active_for_period"] != (status == "ACTIVE")):
                    roster_verified = False
                    break
                snapshot[pid] = row
            if (len(snapshot) != rosters.get("player_count") or len(teams) != rosters.get("team_count")):
                roster_verified = False
    if not roster_verified:
        snapshot, teams = {}, set()
        output["limitations"].append("Historical period roster unavailable or inconsistent; NHL production retained independently")
    output["historical_roster_status"] = "verified_period_snapshot" if roster_verified else "unverified"

    # Team aggregates are authoritative for TEAM totals only. Strict identity
    # matching here is additive; the pre-existing numeric audit is unchanged.
    team_totals = {}
    if (roster_verified and isinstance(comparison, dict) and comparison.get("status") == "compared" and
            _identity(comparison) == scope and comparison.get("comparison_scope_verified") is True and
            comparison.get("comparison_kind") == "period_delta" and comparison.get("baseline_period") == period - 1 and
            isinstance(comparison.get("teams"), list)):
        for row in comparison["teams"]:
            if not isinstance(row, dict):
                team_totals = {}
                break
            tid, pts = _id(row.get("team_id")), _integer_points(row.get("period_points"))
            if tid not in teams or tid in team_totals or pts is None:
                team_totals = {}
                break
            team_totals[tid] = pts
        if set(team_totals) != teams:
            team_totals = {}
    output["team_credit_status"] = "verified_team_period_totals_only" if team_totals else "unavailable_or_incomplete"

    # Date-requested provider scoring observations stay distinct from actual
    # credited points. A date marker/aggregate match cannot elevate them.
    daily = defaultdict(list)
    observed_dates = set()
    observation_status = "not_requested"
    if observations is not None:
        observation_status = "unverified_observation_scope"
        if (isinstance(observations, dict) and _identity(observations) == scope and complete_week and
                observations.get("source") == "fantrax_getLiveScoringStats_candidate_ACTIVE_object1" and
                _week(observations.get("reporting_dates")) == dates and
                isinstance(observations.get("records"), list) and isinstance(observations.get("covered_dates"), list)):
            observed_dates = set(observations["covered_dates"])
            unique = set()
            valid = bool(observed_dates) and observed_dates <= set(dates)
            for row in observations["records"]:
                if not isinstance(row, dict):
                    valid = False
                    break
                pid, tid, day = _id(row.get("player_id")), _id(row.get("team_id")), row.get("date")
                pts = _integer_points(row.get("observed_points"))
                key = (pid, day)
                if (pid is None or tid is None or day not in observed_dates or pts is None or key in unique):
                    valid = False
                    break
                unique.add(key)
                daily[pid].append({"date": day, "team_id": tid, "observed_points": pts,
                                   "date_marker_observed": row.get("date_marker_observed") is True})
            if valid:
                observation_status = "all_requested_dates_observed_not_credit_verified" if observed_dates == set(dates) else "partial_dates_observed_not_credit_verified"
            else:
                daily.clear()
                observed_dates.clear()
                observation_status = "invalid_or_conflicting_observations"
    output["observation_status"] = observation_status
    output["observed_dates"] = len(observed_dates)
    if observation_status != "all_requested_dates_observed_not_credit_verified":
        output["limitations"].append("Complete dated candidate observations not available")

    # Missing NHL game rows must not be rewritten as a played zero-point game.
    # Missing provider observations must not become a zero-credit assertion.
    crosswalk = {_id(pid) for pid in (nhl.get("roster_crosswalk_ids") or [])}
    records = []
    for pid in sorted(set(production) | set(snapshot) | set(daily)):
        roster = snapshot.get(pid)
        produced, nhl_by_day = production.get(pid, ({}, {}))
        nhl_points = produced.get("points") if produced else None
        owner = roster.get("owner_team_id") if roster else None
        status = roster.get("roster_status") if roster else None
        candidate = (nhl_points if status == "ACTIVE" else 0) if roster and nhl_points is not None else None
        observations_for_player = []
        conflicts = set()
        for observation in sorted(daily.get(pid, []), key=lambda row: row["date"]):
            day, team, points = observation["date"], observation["team_id"], observation["observed_points"]
            official = nhl_by_day.get(day)
            if roster and team != owner:
                conflicts.add("observed_owner_differs_from_period_snapshot")
            if roster and status != "ACTIVE":
                conflicts.add("observed_active_differs_from_period_snapshot")
            if teams and team not in teams:
                conflicts.add("observed_team_not_in_period_snapshot")
            if official is not None and points != official:
                conflicts.add("observed_value_differs_from_nhl_game_date")
            if official is None:
                conflicts.add("no_matching_nhl_game_date_record")
            observations_for_player.append({**observation, "nhl_points_on_date": official,
                                            "numeric_match": (points == official) if official is not None else None,
                                            "credited_points_verified": False})
        records.append({
            "player_id": pid, "nhl_player_id": produced.get("nhl_player_id"),
            "player_name": produced.get("player_name"),
            "official_nhl_production_status": ("verified_game_records" if produced else
                "resolved_identity_no_game_rows" if pid in crosswalk else "unresolved_or_unavailable"),
            "official_nhl_points": nhl_points,
            "nhl_goals": produced.get("goals"), "nhl_assists": produced.get("assists"),
            "nhl_games_played": produced.get("games_played"),
            "snapshot_owner_team_id": owner, "snapshot_lineup_status": status,
            "historical_ownership_status": "period_snapshot_only" if roster else "unverified",
            "active_lineup_status": "period_snapshot_only" if roster else "unverified",
            "game_effective_eligibility_status": "historical_locked_lineup_unverified",
            "snapshot_eligible_nhl_points_candidate": candidate,
            "calculated_eligible_points": None,
            "fantrax_active_observations": observations_for_player,
            "actual_fantrax_credited_points": None,
            "credited_points_verified": False,
            "reconciliation_exceptions": sorted(conflicts),
        })
    output["records"] = records
    # Team-level candidate sums are still not proof of player attribution.
    # Do not infer a zero for an unresolved roster member or missing date.
    snapshot_sums = defaultdict(int)
    snapshot_missing = set()
    daily_sums = defaultdict(int)
    for record in records:
        tid = record["snapshot_owner_team_id"]
        if record["snapshot_lineup_status"] == "ACTIVE":
            if record["snapshot_eligible_nhl_points_candidate"] is None:
                snapshot_missing.add(tid)
            else:
                snapshot_sums[tid] += record["snapshot_eligible_nhl_points_candidate"]
        for observation in record["fantrax_active_observations"]:
            daily_sums[observation["team_id"]] += observation["observed_points"]
    comparable_snapshot_teams = set(team_totals) - snapshot_missing
    comparable_daily_teams = (set(team_totals) if observation_status == "all_requested_dates_observed_not_credit_verified"
                              and set(daily_sums) == set(team_totals) else set())
    output["team_reconciliation"] = {
        "official_team_count": len(team_totals),
        "snapshot_candidate_teams_compared": len(comparable_snapshot_teams),
        "snapshot_candidate_equal_teams": sum(snapshot_sums[t] == team_totals[t] for t in comparable_snapshot_teams),
        "daily_candidate_teams_compared": len(comparable_daily_teams),
        "daily_candidate_equal_teams": sum(daily_sums[t] == team_totals[t] for t in comparable_daily_teams),
        "individual_credit_verified": False,
    }
    output["status"] = ("candidate_reconstruction" if roster_verified and complete_week else
                        "partial_reconstruction")
    output["limitations"].append("Numeric team agreement cannot establish individual credits")
    return output


def summarize_player_credit(result: dict) -> dict:
    """Sanitized aggregate projection: no player/team IDs, names, raw values or payloads."""
    records = result.get("records") if isinstance(result.get("records"), list) else []
    conflicts = Counter(x for row in records for x in row.get("reconciliation_exceptions", []))
    observations = [o for row in records for o in row.get("fantrax_active_observations", [])]
    # Use only fixed keys and bounded contract text from this module.
    return {
        "schema": SCHEMA, "status": result.get("status", "unavailable"),
        "reporting_dates": result.get("reporting_dates"), "schedule_coverage": result.get("schedule_coverage"),
        "lineup_activation": result.get("lineup_activation"),
        "historical_roster_status": result.get("historical_roster_status", "unverified"),
        "team_credit_status": result.get("team_credit_status", "unavailable_or_incomplete"),
        "observation_status": result.get("observation_status", "not_requested"),
        "observed_dates": result.get("observed_dates", 0),
        "player_records": len(records),
        "official_nhl_production_records": sum(r.get("official_nhl_production_status") == "verified_game_records" for r in records),
        "snapshot_owner_records": sum(r.get("historical_ownership_status") == "period_snapshot_only" for r in records),
        "snapshot_candidate_records": sum(r.get("snapshot_eligible_nhl_points_candidate") is not None for r in records),
        "date_observations": len(observations),
        "date_marker_observations": sum(o.get("date_marker_observed") is True for o in observations),
        "matching_nhl_date_values": sum(o.get("numeric_match") is True for o in observations),
        "different_nhl_date_values": sum(o.get("numeric_match") is False for o in observations),
        "unmatched_nhl_date_observations": sum(o.get("numeric_match") is None for o in observations),
        "player_exception_counts": dict(sorted(conflicts.items())),
        "team_reconciliation": result.get("team_reconciliation", {}),
        "historical_lineup_verified": False, "game_effective_eligibility_verified": False,
        "verified_period_credit": False, "credited_points_verified": False,
        "credit_eligible": False, "ledger_written": False,
        "limitations": result.get("limitations", []),
    }
