"""Read-only NHL game-day G+A benchmark for Fantrax ACTIVE.object1 candidates.

No claims about historical lineup authorization or period credit. NHL response
integrity is checked before an equality observation counts toward agreement.
Neither scorer identities nor fantasy team IDs leave this module.
"""
from __future__ import annotations

import re
import unicodedata
from collections import Counter
from datetime import date
from decimal import Decimal


def _key(name):
    if not isinstance(name, str):
        return None
    s = unicodedata.normalize('NFKD', name).casefold()
    s = ''.join(c for c in s if not unicodedata.combining(c))
    s = re.sub(r'[^a-z ]', ' ', s)
    s = ' '.join(s.split())
    return s if len(s.split()) >= 2 else None


def _name_value(value):
    if isinstance(value, dict):
        value = value.get('default')
    return value if isinstance(value, str) else ''


def _fantrax_key(name):
    """Use only unambiguous full-name formats, not fuzzy/surname guesses.

    Fantrax can render a player as `Last, First`. A comma is meaningful:
    it indicates a reversible ordering, not arbitrary word reordering.
    """
    if not isinstance(name, str):
        return None
    if name.count(',') == 1:
        last, first = name.split(',', 1)
        if _key(last) is None and _key(first) is None:
            # Both components are single tokens in a conventional full name.
            last_key, first_key = _key('X ' + last), _key('X ' + first)
            if last_key and first_key and len(last.split()) == 1 and len(first.split()) == 1:
                return _key(first.strip() + ' ' + last.strip())
        # Multi-word names work as well, but require a real token on each side.
        if last.strip() and first.strip():
            return _key(first.strip() + ' ' + last.strip())
    return _key(name)


def _name_signature(name):
    """Initial + surname is diagnostic evidence, not canonical identity."""
    if not isinstance(name, str):
        return None
    tokens = name.split()
    if len(tokens) < 2 or len(tokens[0]) < 1:
        return None
    return (tokens[0][0], ' '.join(tokens[1:]))


def _possible_abbreviated_name(name):
    if not isinstance(name, str):
        return False
    tokens = name.split()
    return len(tokens) >= 2 and len(tokens[0]) == 1


def _fantrax_name_diagnostic(payload):
    """Export format counts only; never names, IDs, or fantasy rosters."""
    data = payload.get('data', payload) if isinstance(payload, dict) else {}
    root = data.get('scorerMap') if isinstance(data, dict) else None
    counts = Counter()
    if not isinstance(root, dict):
        return {'status': 'scorer_map_missing'}
    stack = [(root, 0)]
    inspected = 0
    while stack and inspected < 15000:
        node, depth = stack.pop()
        inspected += 1
        if isinstance(node, dict):
            scorer = node.get('scorer')
            if isinstance(scorer, dict) and scorer.get('team') is not True and isinstance(scorer.get('scorerId'), str):
                name = scorer.get('name')
                counts['scorer_objects'] += 1
                if not isinstance(name, str) or not name.strip():
                    counts['name_absent_or_nonstring'] += 1
                elif ',' in name:
                    counts['comma_separated'] += 1
                elif len(name.split()) >= 2:
                    counts['space_separated'] += 1
                    if re.match(r'^\s*[A-Za-z]\s*[.]?\s+', name):
                        counts['leading_initial'] += 1
                    if '(' in name or ')' in name:
                        counts['parenthetical_qualifier'] += 1
                else:
                    counts['single_token'] += 1
                if isinstance(scorer.get('shortName'), str):
                    counts['short_name_available'] += 1
                if isinstance(scorer.get('firstName'), (str, dict)):
                    counts['first_name_available'] += 1
                if isinstance(scorer.get('lastName'), (str, dict)):
                    counts['last_name_available'] += 1
            if depth < 7:
                stack.extend((v, depth + 1) for v in list(node.values())[:200] if isinstance(v, (dict, list)))
        elif isinstance(node, list) and depth < 7:
            stack.extend((v, depth + 1) for v in node[:400] if isinstance(v, (dict, list)))
    return dict(counts)


def _fantrax_names(payload):
    data = payload.get('data', payload) if isinstance(payload, dict) else {}
    root = data.get('scorerMap') if isinstance(data, dict) else None
    if not isinstance(root, dict):
        return {}, 0
    found, conflicts = {}, 0
    stack = [(root, 0)]
    inspected = 0
    while stack and inspected < 15000:
        node, depth = stack.pop()
        inspected += 1
        if isinstance(node, dict):
            scorer = node.get('scorer')
            if isinstance(scorer, dict) and scorer.get('team') is not True:
                sid, name = scorer.get('scorerId'), _fantrax_key(scorer.get('name'))
                if isinstance(sid, str) and name:
                    if sid in found and found[sid] != name:
                        conflicts += 1
                        found[sid] = None
                    elif sid not in found:
                        found[sid] = name
            if depth < 7:
                stack.extend((v, depth + 1) for v in list(node.values())[:200] if isinstance(v, (dict, list)))
        elif isinstance(node, list) and depth < 7:
            stack.extend((v, depth + 1) for v in node[:400] if isinstance(v, (dict, list)))
    return found, conflicts


def _fantrax_nhl_teams(payload):
    """Read scorer.teamShortName by Fantrax scorerId; conflicts fail closed."""
    data = payload.get('data', payload) if isinstance(payload, dict) else {}
    root = data.get('scorerMap') if isinstance(data, dict) else None
    if not isinstance(root, dict):
        return {}
    found = {}
    stack = [(root, 0)]
    inspected = 0
    while stack and inspected < 15000:
        node, depth = stack.pop()
        inspected += 1
        if isinstance(node, dict):
            scorer = node.get('scorer')
            if isinstance(scorer, dict) and scorer.get('team') is not True:
                sid = scorer.get('scorerId')
                raw = scorer.get('teamShortName')
                team = raw.strip().upper() if isinstance(raw, str) else None
                team = team if team and re.fullmatch(r'[A-Z]{2,4}', team) else None
                if isinstance(sid, str):
                    if sid in found and found[sid] != team:
                        found[sid] = None
                    elif sid not in found:
                        found[sid] = team
            if depth < 7:
                stack.extend((v, depth+1) for v in list(node.values())[:200] if isinstance(v, (dict,list)))
        elif isinstance(node, list) and depth < 7:
            stack.extend((v, depth+1) for v in node[:400] if isinstance(v, (dict,list)))
    return found



def _position_group(value):
    """Strict F/D classification of *observed* provider position labels.

    Only actual letter position labels count; opaque Fantrax position IDs
    cannot be mapped without a separate authoritative league position table.
    Reject mixed forward/defence labels and unknown nonempty values.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    # Fantrax posShortNames can contain display markup (<b>C</b>).
    clean = re.sub(r'<[^>]+>', ' ', value).upper()
    tokens = re.findall(r'[A-Z]+', clean)
    if not tokens or any(t not in ('C', 'L', 'R', 'LW', 'RW', 'F', 'D', 'LD', 'RD') for t in tokens):
        return None
    groups = {'D' if t in ('D', 'LD', 'RD') else 'F' for t in tokens}
    return next(iter(groups)) if len(groups) == 1 else None


def _fantrax_position_groups(payload):
    """Read documented scorer.posShortNames by scorerId; conflicts fail closed."""
    data = payload.get('data', payload) if isinstance(payload, dict) else {}
    root = data.get('scorerMap') if isinstance(data, dict) else None
    if not isinstance(root, dict):
        return {}
    found = {}
    stack = [(root, 0)]
    inspected = 0
    while stack and inspected < 15000:
        node, depth = stack.pop()
        inspected += 1
        if isinstance(node, dict):
            scorer = node.get('scorer')
            if isinstance(scorer, dict) and scorer.get('team') is not True:
                sid = scorer.get('scorerId')
                if isinstance(sid, str):
                    group = _position_group(scorer.get('posShortNames'))
                    if sid in found and found[sid] != group:
                        found[sid] = None
                    elif sid not in found:
                        found[sid] = group
            if depth < 7:
                stack.extend((v, depth + 1) for v in list(node.values())[:200] if isinstance(v, (dict, list)))
        elif isinstance(node, list) and depth < 7:
            stack.extend((v, depth + 1) for v in node[:400] if isinstance(v, (dict, list)))
    return found


def _game_team_abbrevs(pbp):
    """Correlate rosterSpots.teamId to this game's actual home/away teams."""
    teams = {}
    for side in ('awayTeam', 'homeTeam'):
        team = pbp.get(side)
        if not isinstance(team, dict):
            return {}
        tid, raw = team.get('id'), team.get('abbrev')
        abbr = raw.strip().upper() if isinstance(raw, str) else None
        if not isinstance(tid, int) or isinstance(tid, bool) or not abbr or not re.fullmatch(r'[A-Z]{2,4}', abbr):
            return {}
        if tid in teams:
            return {}
        teams[tid] = abbr
    return teams


def _bounded_identity_trace(payload, active_values, nhl_names, limit=12):
    """Explicit diagnostic only: sampled documented identity fields.

    Does not export fantasy team IDs, auth artifacts, complete rosters or raw
    provider responses. Names/IDs are real observations, never synthesized.
    NHL same-surname values are *candidates*, not matched identity evidence.
    """
    data = payload.get('data', payload) if isinstance(payload, dict) else {}
    root = data.get('scorerMap') if isinstance(data, dict) else None
    if not isinstance(root, dict):
        return {'status': 'scorer_map_missing'}
    active_ids = {pid for _, pid in active_values}
    records = {}
    stack = [(root, 0)]
    inspected = 0
    while stack and inspected < 15000:
        node, depth = stack.pop()
        inspected += 1
        if isinstance(node, dict):
            scorer = node.get('scorer')
            if isinstance(scorer, dict) and scorer.get('scorerId') in active_ids:
                sid = scorer.get('scorerId')
                if isinstance(sid, str) and len(sid) <= 64 and sid not in records:
                    def clean(v, maximum=90):
                        return v if isinstance(v, str) and len(v) <= maximum and all(c.isprintable() for c in v) else None
                    records[sid] = {'fantrax_scorer_id': sid,
                                    'fantrax_name': clean(scorer.get('name')),
                                    'fantrax_short_name': clean(scorer.get('shortName')),
                                    'fantrax_nhl_team_short_name': clean(scorer.get('teamShortName'), 24)}
            if depth < 7:
                stack.extend((v, depth + 1) for v in list(node.values())[:200] if isinstance(v, (dict,list)))
        elif isinstance(node, list) and depth < 7:
            stack.extend((v, depth + 1) for v in node[:400] if isinstance(v, (dict,list)))
    # Deterministic, bounded selection. Player data is diagnostic, not a verified crosswalk.
    selected = sorted(records.values(), key=lambda r: (str(r['fantrax_name']), r['fantrax_scorer_id']))[:limit]
    nhl_sample = sorted(nhl_names)[:limit]
    return {'status': 'sampled_unverified',
            'source_fields': ['scorer.scorerId','scorer.name','scorer.shortName','scorer.teamShortName','NHL play-by-play rosterSpots.firstName/lastName'],
            'active_ids_examined': len(active_ids), 'sample_limit': limit,
            'fantrax_active_sample': selected,
            'nhl_name_sample': nhl_sample,
            'cross_provider_identity_verified': False,
            'warning': 'Sampled public player identity labels only; do not treat name equality or sorting as an ID crosswalk.'}


def _parse_nhl_boxscore_players(boxscore):
    """Return (players, reason) using non-sensitive diagnostics; fail closed.

    NHL's official G+A is authoritative. A reported points field, when present,
    must agree with goals + assists. Never substitute an inferred player ID.
    """
    from Tools.fantrax_period_probe import _decode_number
    if not isinstance(boxscore, dict):
        return None, 'boxscore_not_object'
    groups = boxscore.get('playerByGameStats')
    if not isinstance(groups, dict):
        return None, 'player_by_game_stats_missing'
    result = {}
    for side in ('awayTeam', 'homeTeam'):
        team = groups.get(side)
        if not isinstance(team, dict):
            return None, 'skater_team_group_missing'
        for group in ('forwards', 'defense'):
            players = team.get(group)
            if not isinstance(players, list):
                return None, 'skater_position_group_missing'
            for p in players:
                if not isinstance(p, dict):
                    return None, 'skater_row_invalid'
                pid = p.get('playerId')
                if isinstance(pid, str) and pid.isascii() and pid.isdecimal():
                    pid = int(pid)
                if not isinstance(pid, int) or isinstance(pid, bool) or pid in result:
                    return None, 'skater_identity_invalid_or_duplicate'
                # NHL GameCenter's playerByGameStats skater entries expose
                # `name: {default: "First Last"}`. Some older fixtures and
                # supporting feeds instead carry firstName/lastName. Accept
                # both, but reject conflicting identity strings when both
                # are populated; never guess a name from the player ID.
                full_name = _key(_name_value(p.get('name')))
                first = _name_value(p.get('firstName'))
                last = _name_value(p.get('lastName'))
                split_name = _key(first + ' ' + last)
                if full_name and split_name and full_name != split_name:
                    return None, 'skater_name_fields_disagree'
                name = full_name or split_name
                if not name:
                    return None, 'skater_name_missing'
                goals, assists = (_decode_number(p.get(k)) for k in ('goals', 'assists'))
                if any(x is None or x < 0 or x != x.to_integral_value() for x in (goals, assists)):
                    return None, 'skater_goals_assists_invalid'
                points = goals + assists
                # points may be absent in a response version; G and A alone suffice.
                if p.get('points') is not None:
                    supplied = _decode_number(p['points'])
                    if supplied is None or supplied != points:
                        return None, 'skater_points_disagree_with_g_a'
                result[pid] = (name, points)
    if not result:
        return None, 'no_skaters_found'
    return result, 'ok'


def _nhl_boxscore_players(boxscore):
    """Compatibility helper for strict player ID -> (name, NHL G+A) parsing."""
    return _parse_nhl_boxscore_players(boxscore)[0]


def _get_json(url, get):
    response = get(url, timeout=12)
    response.raise_for_status()
    obj = response.json()
    return obj if isinstance(obj, dict) else None


def _nhl_full_names_from_game_roster(payload, game_id, day, *, include_team=False):
    """Resolve NHL full names by playerId from GameCenter play-by-play rosterSpots.

    Boxscore `playerByGameStats.*.name.default` is a display label and
    may be *abbreviated* (e.g. A. Fox). rosterSpots exposes firstName and
    lastName separately and is the NHL-ID keyed identity source. Fail closed
    on absent/ambiguous IDs or missing full given names.
    """
    if not isinstance(payload, dict) or payload.get('id') != game_id or payload.get('gameDate') != day:
        return None, 'play_by_play_identity_unverified'
    spots = payload.get('rosterSpots')
    if not isinstance(spots, list) or not spots:
        return None, 'roster_spots_missing'
    out = {}
    teams = _game_team_abbrevs(payload) if include_team else {}
    for item in spots:
        if not isinstance(item, dict):
            return None, 'roster_spot_invalid'
        pid = item.get('playerId')
        if isinstance(pid, str) and pid.isascii() and pid.isdecimal():
            pid = int(pid)
        if not isinstance(pid, int) or isinstance(pid, bool):
            return None, 'roster_spot_identity_invalid'
        first, last = _name_value(item.get('firstName')), _name_value(item.get('lastName'))
        if not first or not last or len(first.strip().rstrip('.')) <= 1:
            return None, 'roster_spot_full_name_missing'
        full = _key(first + ' ' + last)
        if not full:
            return None, 'roster_spot_full_name_invalid'
        team = teams.get(item.get('teamId')) if include_team else None
        position = _position_group(item.get('positionCode')) if include_team else None
        identity = (full, team, position) if include_team else full
        if pid in out and out[pid] != identity:
            return None, 'roster_spot_same_id_conflicting_names_or_teams'
        # Identical repeated roster rows for the same NHL player ID are safe.
        out[pid] = identity
    return out, 'ok'


def _join_boxscore_to_full_roster(boxscore_players, roster_names):
    """Use NHL playerId, never short-label similarity, as the primary join."""
    if not isinstance(boxscore_players, dict) or not isinstance(roster_names, dict):
        return None, 'nhl_roster_join_input_invalid'
    missing = set(boxscore_players).difference(roster_names)
    if missing:
        return None, 'boxscore_player_absent_from_roster'
    # A full name can be shared by distinct NHL IDs. Do not reject an entire
    # official game because of that collision; retain the ID-keyed identities
    # and let the date-level unique-name filter exclude ambiguous names.
    joined = {pid: (roster_names[pid], points)
              for pid, (_label, points) in boxscore_players.items()}
    return joined, 'ok'


def _nhl_date_points(day, get):
    scores = _get_json(f'https://api-web.nhle.com/v1/score/{day}', get)
    games = scores.get('games') if isinstance(scores, dict) else None
    if not isinstance(games, list):
        return None, {'status':'schedule_unavailable'}
    ids = {}
    complete = 0
    for g in games[:18]:
        if not isinstance(g, dict) or g.get('gameDate') != day or g.get('gameState') not in ('OFF','FINAL'):
            return None, {'status':'game_not_final_or_date_unverified'}
        game_id = g.get('id')
        if not isinstance(game_id, int):
            return None, {'status':'game_id_unavailable'}
        box = _get_json(f'https://api-web.nhle.com/v1/gamecenter/{game_id}/boxscore', get)
        if not box or box.get('id') != game_id or box.get('gameDate') != day:
            return None, {'status':'boxscore_identity_unverified'}
        players, reason = _parse_nhl_boxscore_players(box)
        if not players:
            return None, {'status':'boxscore_skater_stats_unavailable',
                          'failure_category': reason, 'completed_games_before_failure':complete}
        # NHL boxscore labels can contain initials. Query the NHL's game roster,
        # which has full given/family names keyed by the *same NHL player ID*.
        pbp = _get_json(f'https://api-web.nhle.com/v1/gamecenter/{game_id}/play-by-play', get)
        roster_identities, reason = _nhl_full_names_from_game_roster(pbp, game_id, day, include_team=True)
        if roster_identities is None:
            return None, {'status':'roster_identity_unavailable',
                          'failure_category':reason, 'completed_games_before_failure':complete}
        roster_names = {pid: identity[0] for pid, identity in roster_identities.items()}
        full_names, reason = _join_boxscore_to_full_roster(players, roster_names)
        if full_names is None:
            return None, {'status':'roster_identity_unavailable',
                          'failure_category':reason, 'completed_games_before_failure':complete}
        if any(pid in ids for pid in players):
            return None, {'status':'duplicate_nhl_player_game'}
        ids.update((pid, (roster_identities[pid][0], pts, roster_identities[pid][1], roster_identities[pid][2])) for pid, (_, pts) in players.items())
        complete += 1
    # Preserve names only when unique across participating NHL player IDs.
    names = Counter(name for name, _pts, _team, _position in ids.values())
    unique = {name: pts for name, pts, _team, _position in ids.values() if names[name] == 1}
    ambiguous = frozenset(name for name, count in names.items() if count > 1)
    # Only a *unique*, independently sourced NHL full-name/team pairing
    # can disambiguate a duplicated full name. No team ID inference from name.
    by_name = {}
    for pid, (name, pts, team, position) in ids.items():
        if name in ambiguous:
            by_name.setdefault(name, []).append((pid, team, pts, position))
    qualified = {}
    for name, candidates in by_name.items():
        pairs = Counter(team for _pid, team, _pts, _position in candidates if team)
        for _pid, team, pts, _position in candidates:
            if team and pairs[team] == 1:
                qualified[(name, team)] = pts
    return unique, {'_ambiguous_names':ambiguous, '_team_qualified_ambiguous': qualified, '_ambiguous_candidate_identities': by_name, 'status':'complete', 'final_games':complete,
                    'nhl_skaters':len(ids), 'scheduled_games':len(games), 'unique_names':len(unique),
                    'ambiguous_nhl_names':sum(n>1 for n in names.values()),
                    'identity_source':'play_by_play.rosterSpots_by_nhl_playerId',
                    'verified_nhl_id_joins':len(ids)}


def crosscheck(payload, scoring_date, *, get=None, identity_trace=False):
    """Only observational equality; cannot authorize ledger writes."""
    from Tools.fantrax_period_probe import _dated_credit_snapshot
    report = {'schema':'athena.fantrax_nhl_crosscheck.v1', 'status':'not_attempted',
              'nhl_evidence':'official_game_boxscores', 'credit_eligible':False,
              'historical_lineup_verified':False, 'ledger_written':False}
    try:
        if not isinstance(scoring_date, str) or date.fromisoformat(scoring_date).isoformat() != scoring_date:
            return dict(report, status='invalid_date')
    except ValueError:
        return dict(report, status='invalid_date')
    try:
        if get is None:
            import requests
            get = requests.get
        nhl, nhl_info = _nhl_date_points(scoring_date, get)
        # Internal identity sets must never leave the diagnostic response.
        ambiguous_nhl_names = nhl_info.get('_ambiguous_names', frozenset())
        qualified = nhl_info.get('_team_qualified_ambiguous', {})
        candidate_identities = nhl_info.get('_ambiguous_candidate_identities', {})
        report['nhl'] = {k:v for k,v in nhl_info.items() if not k.startswith('_')}
        if nhl is None:
            report['status'] = 'nhl_incomplete'
            return report
        values, info = _dated_credit_snapshot(payload)
        if nhl_info.get('scheduled_games') == 0:
            # An official empty NHL schedule is positive *zero-game evidence*.
            # Only accept it alongside complete Fantrax ACTIVE team coverage
            # and no numeric player entries; an absent/malformed provider
            # response cannot be mistaken for an off-day.
            from Tools.fantrax_period_probe import _daily_credit_shape
            shape = _daily_credit_shape(payload)
            counts = shape.get('counts', {})
            is_zero_day = (shape.get('status') == 'structure_only'
                           and shape.get('scorer_map_present') is True
                           and counts.get('teams_examined', 0) > 0
                           and counts.get('teams_without_active_map', 0) == 0
                           and counts.get('teams_with_active_map') == counts.get('teams_examined')
                           and counts.get('active_scorer_entries', 0) == 0
                           and counts.get('active_ids_absent_from_scorer_map', 0) == 0
                           and counts.get('active_ids_on_multiple_teams', 0) == 0
                           and not values and info.get('numeric_entries') == 0
                           and info.get('duplicate_player_entries') == 0
                           and info.get('entries_without_numeric_object1') == 0)
            report.update(status='verified_zero_game_day' if is_zero_day else 'zero_game_fantrax_conflict',
                          comparison={'active_entries':len(values),
                                      'matched_exact_unique_names':0,
                                      'equal_numeric_values':0,
                                      'different_numeric_values':0,
                                      'not_in_nhl_game_boxscores':0,
                                      'all_matched_equal':is_zero_day,
                                      'object1_semantics_verified':False,
                                      'date_to_period_verified':False,
                                      'period_totals_reconciled':False,
                                      'credit_eligible':False})
            return report
        if not info.get('usable'):
            report['status'] = 'fantrax_values_unusable'
            return report
        names, conflicts = _fantrax_names(payload)
        fantrax_teams = _fantrax_nhl_teams(payload)
        fantrax_positions = _fantrax_position_groups(payload)
        report['fantrax_name_format'] = _fantrax_name_diagnostic(payload)
        if identity_trace:
            report['source_identity_trace'] = _bounded_identity_trace(payload, values, nhl)
        active_name_counts = Counter(names.get(pid) for _, pid in values if names.get(pid))
        # Compare initial + complete surname only as a *candidate diagnostic*.
        # Never use these loose matches for the exact comparison or ledger.
        nhl_signature_counts = Counter(_name_signature(n) for n in nhl)
        nhl_signature_values = {}
        for n, pts in nhl.items():
            sig = _name_signature(n)
            if sig is not None and nhl_signature_counts[sig] == 1:
                nhl_signature_values[sig] = pts
        fantrax_sig_counts = Counter(_name_signature(names.get(pid)) for _, pid in values if names.get(pid))
        candidate_initial_surname = candidate_equal = candidate_diff = 0
        candidate_short_first = 0
        for (_, pid), value in values.items():
            name = names.get(pid)
            sig = _name_signature(name)
            if not name or name in nhl or sig is None or fantrax_sig_counts[sig] != 1 or sig not in nhl_signature_values:
                continue
            candidate_initial_surname += 1
            candidate_equal += value == nhl_signature_values[sig]
            candidate_diff += value != nhl_signature_values[sig]
            candidate_short_first += _possible_abbreviated_name(name)
        matched = equal = different = missing_name = absent_nhl = ambiguous = ambiguous_nhl_active = 0
        team_qualified_matches = 0
        position_qualified_matches = 0
        collision_trace = []
        zero = nonzero = 0
        for (_, pid), value in values.items():
            name = names.get(pid)
            if not name:
                missing_name += 1
            elif active_name_counts[name] != 1:
                ambiguous += 1
            elif name in ambiguous_nhl_names:
                team = fantrax_teams.get(pid)
                resolved_by = None
                if team and (name, team) in qualified:
                    official = qualified[(name, team)]
                    resolved_by = 'team'
                else:
                    # Only the real Fantrax display position and the NHL's
                    # game-roster positionCode can break a same-name/same-team
                    # collision; never select by player points or ID order.
                    position = fantrax_positions.get(pid)
                    candidates = candidate_identities.get(name, ())
                    matches = [(nid, pts) for nid, nt, pts, np in candidates
                               if team and nt == team and position and np == position]
                    if len(matches) == 1:
                        official = matches[0][1]
                        resolved_by = 'position'
                if resolved_by:
                    if resolved_by == 'team':
                        team_qualified_matches += 1
                    else:
                        position_qualified_matches += 1
                    matched += 1
                    equal += value == official
                    different += value != official
                    zero += official == Decimal('0')
                    nonzero += official > Decimal('0')
                else:
                    ambiguous_nhl_active += 1
                    # Bounded diagnostic records *only* the actually blocking
                    # active scorer, never fantasy team IDs, cookies or rosters.
                    if len(collision_trace) < 4:
                        candidates = candidate_identities.get(name, [])
                        candidate_teams = [t for _nhl_id, t, _points, _position in candidates]
                        valid_teams = [t for t in candidate_teams if t]
                        if not team:
                            reason = 'fantrax_team_missing_or_conflicting'
                        elif not valid_teams:
                            reason = 'nhl_candidate_teams_missing'
                        elif all(t != team for t in valid_teams):
                            reason = 'team_not_in_nhl_candidates'
                        elif sum(t == team for t in candidate_teams) > 1:
                            position = fantrax_positions.get(pid)
                            if not position:
                                reason = 'fantrax_position_missing_or_ambiguous'
                            elif not any(t == team and np for _nid, t, _pts, np in candidates):
                                reason = 'nhl_position_missing_or_ambiguous'
                            elif not any(t == team and np == position for _nid, t, _pts, np in candidates):
                                reason = 'position_not_in_nhl_candidates'
                            else:
                                reason = 'multiple_nhl_candidates_same_team_and_position'
                        else:
                            reason = 'nhl_team_identity_incomplete'
                        collision_trace.append({
                            'fantrax_scorer_id':pid,
                            'fantrax_name':name,
                            'fantrax_nhl_team':team,
                            'fantrax_position_group':fantrax_positions.get(pid),
                            'nhl_candidates':[
                                {'nhl_player_id':nid,'nhl_team':nt,'nhl_position_group':np}
                                for nid, nt, _points, np in candidates[:4]
                            ],
                            'rejection_reason':reason})
            elif name not in nhl:
                absent_nhl += 1
            else:
                matched += 1
                official = nhl[name]
                equal += value == official
                different += value != official
                zero += official == Decimal('0')
                nonzero += official > Decimal('0')
        if collision_trace:
            report['identity_collision_trace'] = {
                'status':'source_identity_unresolved',
                'entries_shown':len(collision_trace),
                'unresolved_active_entries':ambiguous_nhl_active,
                'cases':collision_trace,
                'warning':'Provider identities only; no identity inferred from point values.'}
        report.update(status='compared_unverified', comparison={
            'active_entries':len(values), 'matched_exact_unique_names':matched,
            'equal_numeric_values':equal,'different_numeric_values':different,
            'nhl_zero_point_matches':zero,'nhl_positive_point_matches':nonzero,
            'fantrax_name_missing':missing_name,'ambiguous_active_names':ambiguous,
            'not_in_nhl_game_boxscores':absent_nhl,'ambiguous_nhl_names_for_active':ambiguous_nhl_active,
            'team_qualified_ambiguous_matches':team_qualified_matches,
            'position_qualified_ambiguous_matches':position_qualified_matches,
            'conflicting_scorer_names':conflicts,
            'fantrax_unique_normalized_names':len(set(n for n in names.values() if n)),
            'nhl_unique_normalized_names':len(nhl),
            'unique_initial_surname_candidates_not_verified':candidate_initial_surname,
            'candidate_values_equal_nhl':candidate_equal,
            'candidate_values_differ_nhl':candidate_diff,
            'candidate_fantrax_initial_first_names':candidate_short_first,
            'initial_surname_candidates_are_not_identity_proof':True,
            'all_matched_equal':bool(matched) and different == 0,
            'object1_semantics_verified':False,
            'date_to_period_verified':False,'period_totals_reconciled':False,
            'credit_eligible':False})
    except Exception as exc:
        # Do not copy exception messages (URLs/cookies/provider user text).
        report['status']='crosscheck_failed'
        report['exception_type']=type(exc).__name__
    return report
