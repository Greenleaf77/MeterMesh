import sqlite3
import unittest
from quota_card import account_card, summarize


class QuotaCardTests(unittest.TestCase):
    def card(self, usage, *, deadlines=None, statuses=None, credits=None, times=None):
        stamps = times or [1_800_000_000_000 + i*900_000 for i in range(len(usage))]
        deadlines = deadlines or [stamps[-1]//1000 + 5000]*len(usage)
        statuses = statuses or ['ok']*len(usage)
        credits = credits or [None]*len(usage)
        polls = [dict(observed_ms=t,status=s,reset_credits=c) for t,s,c in zip(stamps,statuses,credits)]
        windows = [dict(observed_ms=t,pool='main',slot='primary',window_minutes=300,used_percent=v,resets_at=d)
                   for t,v,d in zip(stamps,usage,deadlines) if v is not None]
        return summarize(polls,windows,'main',lambda a,b:1200,stamps[-1])

    def test_pace_includes_idle_time_and_conversion_uses_last_positive_interval(self):
        window = self.card([10,14,14])['windows'][0]
        self.assertEqual(window['pace_per_hour'],8)
        self.assertEqual(window['pace_minutes'],30)
        self.assertEqual(window['last_interval']['tokens_per_point'],300)

    def test_reset_gap_or_failed_poll_never_contribute_to_pace(self):
        start = 1_800_000_000
        card=self.card([99,4],deadlines=[start+450,start+6000],credits=[2,1])
        self.assertIsNone(card['windows'][0]['pace_per_hour'])
        self.assertIsNone(card['windows'][0]['last_interval'])
        self.assertEqual(len(card['windows'][0]['segments']),2)
        self.assertEqual({e['kind'] for e in card['events']},{'window_change','credits'})
        self.assertEqual(self.card([4,5],deadlines=[start+6000,start+6001])['events'], [])
        self.assertIsNone(self.card([2,None,10],statuses=['ok','error','ok'])['windows'][0]['pace_per_hour'])
        self.assertIsNone(self.card([2,10],times=[start*1000,(start+1801)*1000])['windows'][0]['pace_per_hour'])
        old=self.card([2,10,None],statuses=['ok','ok','error'])
        self.assertFalse(old['windows'][0]['fresh'])
        self.assertIsNone(old['windows'][0]['pace_per_hour'])

    def test_recorded_zero_and_missing_measurements_are_distinct(self):
        self.assertEqual(self.card([10,10])['windows'][0]['pace_per_hour'],0)
        self.assertIsNone(self.card([10,10])['windows'][0]['last_interval'])
        self.assertIsNone(self.card([None],statuses=['error'])['observed_ms'])

    def test_scoped_database_read_and_local_token_boundary(self):
        with sqlite3.connect(":memory:") as db:
            db.row_factory = sqlite3.Row
            db.executescript("""
                create table quota_polls(scope, observed_ms, status, reset_credits);
                create table quota_poll_windows(scope,observed_ms,pool,slot,window_minutes,resets_at,used_percent);
                create table active_events(provider,occurred_at,input_tokens,cache_read_tokens,cache_write_tokens,output_tokens);
                insert into quota_polls values ('mine',1800000000000,'ok',2),('mine',1800000900000,'ok',2),
                    ('another',1800000999000,'ok',8);
                insert into quota_poll_windows values ('mine',1800000000000,'c','primary',300,1800010000,4),
                    ('mine',1800000900000,'c','primary',300,1800010000,6);
                insert into active_events values ('codex',1800000000,100,100,0,50),
                    ('codex',1800000900,20,30,0,10),('claude',1800000890,100,0,0,0);
            """)
            card=account_card(db,'mine','c',1800000900000,days=30)
            self.assertEqual(card['days'],30)
            self.assertEqual(card['windows'][0]['last_interval']['tokens_per_point'],30)
            self.assertEqual(card['windows'][0]['intervals'][0]['pace'],8)
            self.assertEqual(card['reset_credits'],2)
            self.assertFalse(account_card(db,None,'c')['enabled'])
            with self.assertRaises(ValueError):
                account_card(db,'mine','c',days=400)
