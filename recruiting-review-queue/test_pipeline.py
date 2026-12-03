"""Pipeline statuses and the status history line (2026-11-30). Temp DBs only."""
import tempfile
import unittest
from pathlib import Path

from review_queue import connect, ingest, records
from workflow import review, status_trail, skip_label, STATUSES, now, _et_day, SKIP_CODES, NOT_FEEDBACK_CODES
from test_screening import job


class Pipeline(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = connect(Path(self.temp.name) / 'q.sqlite3')
        ingest(self.db, [job(1), job(2)])
        self.ids = [r[0] for r in self.db.execute("SELECT id FROM jobs ORDER BY json_extract(payload,'$.company')")]

    def tearDown(self):
        self.db.close(); self.temp.cleanup()

    def card(self, job_id):
        return next(j for j in records(self.db) if j['id'] == job_id)

    def test_applied_interview_rejected_trail_latest_first(self):
        a = self.ids[0]
        review(self.db, a, 'applied', '', confirmed_submission=True)
        review(self.db, a, 'interviewing', '')
        review(self.db, a, 'rejected', '', outcome='after interview')
        self.assertIn('rejected', STATUSES)
        trail = self.card(a)['status_trail']
        self.assertRegex(trail, r'^Rejected on \d{1,2} \w{3} \d{4} \(after interview\) · Interviewing on .* · Applied on ')

    def test_skip_reason_in_trail_and_label(self):
        b = self.ids[1]
        review(self.db, b, 'skipped', '', skip_reason='too_junior')
        self.assertRegex(self.card(b)['status_trail'], r'^Skipped on \d{1,2} \w{3} \d{4}, reason: Too junior$')
        review(self.db, b, 'new', '', skip_reason='')          # Undo skip
        review(self.db, b, 'skipped', '', skip_reason='other: mostly sales quotas')
        self.assertTrue(self.card(b)['status_trail'].startswith('Skipped on'))
        self.assertIn('reason: Other: mostly sales quotas · Skip undone on', self.card(b)['status_trail'])
        self.assertEqual(skip_label('free text reason'), 'free text reason')

    def test_notes_only_changes_are_not_status_history(self):
        a = self.ids[0]
        review(self.db, a, 'new', 'just a note')
        self.assertEqual(self.card(a)['status_trail'], '')
        self.assertEqual(status_trail([]), '')

    def test_dates_are_new_york_days_and_long_reasons_are_shortened(self):
        from workflow import _et_day
        self.assertEqual(_et_day('2026-12-01T00:30:00+00:00'), '30 Nov 2026')   # 7:30 pm EST
        self.assertEqual(_et_day('2026-07-01T03:30:00+00:00'), '30 Jun 2026')   # 11:30 pm EDT
        self.assertEqual(_et_day('2026-11-30T15:00:00+00:00'), '30 Nov 2026')
        trail = status_trail([dict(old_status='new', new_status='skipped', changed_at='2026-11-30T15:00:00+00:00',
                                   new_metadata='{"skip_reason": "other: ' + 'x' * 200 + '"}'),
                              dict(old_status='legacy', new_status='new', changed_at='2026-11-25T15:00:00+00:00', new_metadata='{}')])
        self.assertTrue(trail.endswith('…'))
        self.assertLess(len(trail), 130)
        self.assertNotIn('Skip undone', trail, 'a data migration back to new is not a decision')

    def test_entered_date_is_used_in_history_and_dates(self):
        a = self.ids[0]
        review(self.db, a, 'applied', '', confirmed_submission=True, happened_on='2026-11-20')
        review(self.db, a, 'rejected', '', outcome='without interview', happened_on='2026-11-27')
        card = self.card(a)
        self.assertEqual(card['status_steps'], ['Rejected on 27 Nov 2026 (without interview)', 'Applied on 20 Nov 2026'])
        self.assertEqual(card['status_trail'], 'Rejected on 27 Nov 2026 (without interview) · Applied on 20 Nov 2026')
        self.assertEqual(card['applied_at'], '2026-11-20')
        self.assertEqual(card['decision_at'], '2026-11-27')
        self.assertIn('"happened_on": "2026-11-27"', card['history'][-1]['new_metadata'])

    def test_entered_date_is_checked(self):
        a = self.ids[0]
        for bad in ('2999-01-01', '27/11/2026', '2026-02-30', '2020-01-01'):
            with self.assertRaises(ValueError, msg=bad):
                review(self.db, a, 'applied', '', confirmed_submission=True, happened_on=bad)
        with self.assertRaises(ValueError):   # only a change into a dated status takes a date
            review(self.db, a, 'skipped', '', skip_reason='too_junior', happened_on='2026-11-27')
        with self.assertRaises(ValueError):   # still needs the submission confirmation
            review(self.db, a, 'applied', '', happened_on='2026-11-27')
        self.assertEqual(self.card(a)['status'], 'new')
        today = _et_day(now(), as_text=False)
        review(self.db, a, 'applied', '', confirmed_submission=True, happened_on=today)
        self.assertEqual(self.card(a)['applied_at'], today)

    def test_without_a_date_the_click_day_is_used(self):
        a = self.ids[0]
        review(self.db, a, 'interviewing', '')
        self.assertEqual(self.card(a)['status_steps'], ['Interviewing on ' + _et_day(now())])

    def test_not_the_right_time_is_a_plain_skip_without_rule(self):
        a = self.ids[0]
        self.assertNotIn('hours', SKIP_CODES)
        review(self.db, a, 'skipped', '', action='skip', skip_reason='timing: Foxfield 90-day limit')
        self.assertEqual(self.card(a)['status'], 'skipped')
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM screening_rules').fetchone()[0], 0)
        self.assertEqual(self.card(a)['status_steps'],
                         ['Skipped on ' + _et_day(now()) + ', reason: Not the right time (my timing, not the role): Foxfield 90-day limit'])

    def test_skills_skip_is_feedback_without_company_rule(self):
        a = self.ids[0]
        review(self.db, a, 'skipped', '', action='skip', skip_reason='skills: 3+ yrs management consulting')
        self.assertNotIn('skills', NOT_FEEDBACK_CODES)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM screening_rules').fetchone()[0], 0)
        self.assertEqual(skip_label('skills: 3+ yrs management consulting'),
                         'Missing core experience / skills: 3+ yrs management consulting')

    def test_timing_and_already_applied_are_not_feedback(self):
        # Neither says the user dislikes the role; the skip-pattern review must leave both out.
        self.assertEqual(set(NOT_FEEDBACK_CODES), {'timing', 'already_applied'})
        self.assertTrue(set(NOT_FEEDBACK_CODES) <= set(SKIP_CODES))

    def test_skip_comment_is_kept_with_the_skip(self):
        a = self.ids[0]
        review(self.db, a, 'skipped', '', action='skip', skip_reason='industry: Banking & capital markets',
               skip_comment='Traditional transaction-banking RM, not fintech. Payments fintech roles still wanted.')
        card = self.card(a)
        self.assertEqual(card['skip_comment'], 'Traditional transaction-banking RM, not fintech. Payments fintech roles still wanted.')
        self.assertIn('reason: Industry not a fit: Banking & capital markets — comments: Traditional transaction-banking RM', card['status_steps'][0])
        with self.assertRaises(ValueError):   # comments belong to a skip
            review(self.db, self.ids[1], 'saved', '', skip_comment='x')
        review(self.db, a, 'new', '', skip_reason='')
        self.assertNotIn('skip_comment', self.card(a))


if __name__ == '__main__':
    unittest.main()
