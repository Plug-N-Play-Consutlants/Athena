"""League-specific fantasy scoring/roster timeline, independent of display timezone.

No schedule, rules or completed-period status is inferred. Caller must supply
verified period boundaries and the applicable league policy. The immutable
snapshot separates event recording from competitive ownership and eligibility.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional


def _aware(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Timeline timestamps must be timezone-aware")
    return value.astimezone(timezone.utc)


@dataclass(frozen=True)
class PeriodWindow:
    identifier: str
    first_puck_drop: datetime
    lock_offset_minutes: int = 5
    # End is the *verified league effective end*, not the last game's horn.
    effective_end: Optional[datetime] = None

    @property
    def lock_at(self) -> datetime:
        if not self.identifier or self.lock_offset_minutes < 0:
            raise ValueError("Invalid period identifier or lock offset")
        lock = _aware(self.first_puck_drop) - timedelta(minutes=self.lock_offset_minutes)
        if self.effective_end is not None and _aware(self.effective_end) <= lock:
            raise ValueError("Period end must follow lineup lock")
        return lock


@dataclass(frozen=True)
class TradeTiming:
    recorded_at: datetime
    origin_team: str
    destination_team: str
    active_period: PeriodWindow
    next_period: PeriodWindow
    # This policy is JHLPAA-specific; other leagues must supply their own.
    defer_locked_transactions: bool = True

    def resolve(self) -> dict:
        at = _aware(self.recorded_at)
        current_lock = self.active_period.lock_at
        next_lock = self.next_period.lock_at
        if next_lock <= current_lock:
            raise ValueError("Next period must lock after current period")
        if not self.origin_team or not self.destination_team or self.origin_team == self.destination_team:
            raise ValueError("Trade requires distinct known teams")
        if at < current_lock:
            return {"phase": "pre_lock", "scoring_team": self.destination_team,
                    "next_period_team": self.destination_team, "eligible_from": self.active_period.identifier,
                    "recorded_at_utc": at.isoformat()}
        if at < next_lock:
            # Includes the grey zone after the prior effective period ends.
            # The trade is effective for the upcoming period, not retroactively.
            phase = "locked_period" if self.active_period.effective_end is None or at < _aware(self.active_period.effective_end) else "grey_zone"
            return {"phase": phase, "scoring_team": self.origin_team if phase == "locked_period" else None,
                    "next_period_team": self.destination_team, "eligible_from": self.next_period.identifier,
                    "recorded_at_utc": at.isoformat()}
        if self.defer_locked_transactions:
            return {"phase": "next_period_locked", "scoring_team": self.origin_team,
                    "next_period_team": self.origin_team, "eligible_from": None,
                    "recorded_at_utc": at.isoformat(),
                    "reason": "A subsequent verified period boundary is required"}
        return {"phase": "next_period_locked", "scoring_team": None,
                "next_period_team": None, "eligible_from": None,
                "recorded_at_utc": at.isoformat(), "reason": "League policy not established"}


def earliest_lock(period_id: str, scheduled_puck_drops: list[datetime], *, offset_minutes: int = 5) -> PeriodWindow:
    """Resolve lock from *verified eligible games*; never from local midnight."""
    if not scheduled_puck_drops:
        raise ValueError("Cannot resolve lock without verified eligible games")
    first = min(_aware(d) for d in scheduled_puck_drops)
    window = PeriodWindow(period_id, first, offset_minutes)
    _ = window.lock_at
    return window



def league_reporting_calendar(calendar: dict, *, league_name: str) -> dict:
    """Apply the confirmed JHLPAA weekly policy without rewriting provider instants.

    Only an identified JHLPAA points-based roster calendar with a Monday anchor
    can establish this mapping. Tuesday starts after off-days are derived from
    that anchor and period sequence, not from the provider end date.
    """
    from datetime import date
    from zoneinfo import ZoneInfo
    if 'jhlpaa' not in str(league_name).casefold() or calendar.get('boundary_kind') != 'points_based_roster_period' or calendar.get('status') not in ('calendar_closed', 'no_completed_period'):
        return calendar
    schedule = calendar.get('schedule') or {}
    try:
        rows = sorted((int(k), v) for k,v in schedule.items())
        eastern = ZoneInfo('America/Toronto')
        starts = [(n, _aware(datetime.fromisoformat(v['start_at'])).astimezone(eastern).date()) for n,v in rows]
        anchors = {d - timedelta(days=7*n) for n,d in starts if d.weekday()==0}
        if len(anchors)!=1:
            return calendar
        anchor = anchors.pop()
        mapped = {}
        for (n,v),(_,provider_day) in zip(rows, starts):
            monday = anchor + timedelta(weeks=n)
            sunday = monday + timedelta(days=6)
            if not monday <= provider_day <= sunday:
                return calendar
            mapped[n] = {**v, 'provider_start':v['start'], 'provider_end':v['end'],
                         'start':monday.isoformat(),'end':sunday.isoformat(),
                         'league_reporting_policy':'JHLPAA_Monday_Sunday',
                         'reporting_date_source':'commissioner_policy_and_provider_period_sequence'}
        chosen = mapped.get(calendar.get('period'), {})
        return {**calendar,'provider_schedule':schedule,'schedule':mapped,
                'start':chosen.get('start'),'end':chosen.get('end'),
                'league_reporting_policy':'JHLPAA_Monday_Sunday'}
    except (ValueError, TypeError, KeyError, OverflowError):
        return calendar


def scheduled_week_lock(period_id, start, end, payload):
    """NHL gameWeek evidence must cover every league reporting date."""
    from datetime import date
    from zoneinfo import ZoneInfo
    from Athena.Investigation.nhl_period_production import _schedule_starts
    result={'status':'schedule_unverified','lock_at':None,'first_scheduled_start':None,
            'credit_eligible':False,'historical_lineup_verified':False}
    try:
        first,last=date.fromisoformat(start),date.fromisoformat(end)
        if first.weekday()!=0 or last-first!=timedelta(days=6):
            return result
        days=payload['gameWeek']
        required={first+timedelta(days=i) for i in range(7)}
        if len(days)!=7 or {date.fromisoformat(d['date']) for d in days}!=required:
            return result
        games=_schedule_starts(payload)
        local=ZoneInfo('America/Toronto')
        for day in days:
            if any(games[g['id']].astimezone(local).date()!=date.fromisoformat(day['date']) for g in day['games']):
                return result
        if not games:
            return {**result,'status':'no_scheduled_games'}
        window=earliest_lock(str(period_id),list(games.values()))
        return {**result,'status':'calculated_from_scheduled_start','lock_at':window.lock_at.isoformat(),
                'first_scheduled_start':window.first_puck_drop.isoformat(), 'source':'NHL gameWeek.startTimeUTC + JHLPAA five-minute policy'}
    except (ValueError, TypeError, KeyError, AttributeError):
        return result


def acquire_week_lock(period_id, bounds, *, client_factory=None):
    if bounds.get('league_reporting_policy')!='JHLPAA_Monday_Sunday':
        return {'status':'league_policy_unverified','lock_at':None,'credit_eligible':False}
    try:
        if client_factory is None:
            from Providers.NHL.nhl_client import NHLClient
            client_factory=NHLClient
        return scheduled_week_lock(period_id,bounds['start'],bounds['end'],client_factory().get_web('schedule/'+bounds['start']))
    except Exception as exc:
        return {'status':'schedule_unavailable','lock_at':None,'credit_eligible':False,'reason':type(exc).__name__}
