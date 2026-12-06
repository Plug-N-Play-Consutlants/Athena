from datetime import datetime, timedelta, date
from Athena.Investigation.period_timeline import league_reporting_calendar, scheduled_week_lock
from Athena.Investigation.league_editorial import investigate_league_period
from Athena.Inquiry.execution import summarize_recent_league_activity


def calendar():
    return {'status':'calendar_closed','period':9,'boundary_kind':'points_based_roster_period', 'schedule':{
      8:{'start':'2026-11-16','end':'2026-11-23','start_at':'2026-11-16T19:30:00-05:00','end_at':'2026-11-23T18:59:59-05:00'},
      9:{'start':'2026-11-23','end':'2026-11-30','start_at':'2026-11-23T19:00:00-05:00','end_at':'2026-11-30T12:59:59-05:00'},
      10:{'start':'2026-11-30','end':'2026-12-07','start_at':'2026-11-30T13:00:00-05:00','end_at':'2026-12-07T18:59:59-05:00'}}}


def test_separate_dates_and_provider_instants():
    raw=calendar(); mapped=league_reporting_calendar(raw,league_name='JHLPAA')
    assert mapped['schedule'][9]['end']=='2026-11-29'
    assert mapped['schedule'][9]['provider_end']=='2026-11-30'
    assert mapped['schedule'][9]['end_at']==raw['schedule'][9]['end_at']
    assert league_reporting_calendar(raw,league_name='another league')==raw


def test_transaction_and_activation_not_same_event_week():
    mapped=league_reporting_calendar(calendar(),league_name='JHLPAA')
    row={'transaction_id':'example','transaction_type':'trade','status':'executed','timestamp':'2026-11-18T15:00:00-05:00','season_week':9}
    history={'records':[row]}
    def bounds(n): return {**mapped['schedule'][n],'reporting_schedule':mapped['schedule']}
    week8=investigate_league_period(history,8,period_bounds=bounds(8))
    week9=investigate_league_period(history,9,period_bounds=bounds(9))
    assert week8['trade_count']==1 and week9['trade_count']==0
    assert week9['prior_event_activations'][0]['event_period']==8
    assert summarize_recent_league_activity(history,period=9,period_bounds=bounds(9))['transaction_count']==0
    assert week9['prior_event_activations'][0]['completion_timestamp'] is None


def schedule(day_offset=None):
    days=[{'date':(date(2026,11,16)+timedelta(days=i)).isoformat(),'games':[]} for i in range(7)]
    if day_offset is not None:
        days[day_offset]['games']=[{'id':123,'startTimeUTC':(datetime.fromisoformat(days[day_offset]['date']+'T19:30:00-05:00')).isoformat()}]
    return {'gameWeek':days}


def test_monday_and_delayed_start():
    for i in (0,1,4):
        value=scheduled_week_lock(8,'2026-11-16','2026-11-22',schedule(i))
        assert value['status']=='calculated_from_scheduled_start'
        assert datetime.fromisoformat(value['first_scheduled_start'])-datetime.fromisoformat(value['lock_at'])==timedelta(minutes=5)
        assert not value['credit_eligible']


def test_no_games_and_missing_evidence():
    assert scheduled_week_lock(8,'2026-11-16','2026-11-22',schedule())['status']=='no_scheduled_games'
    incomplete=schedule(0); incomplete['gameWeek'].pop()
    assert scheduled_week_lock(8,'2026-11-16','2026-11-22',incomplete)['status']=='schedule_unverified'
