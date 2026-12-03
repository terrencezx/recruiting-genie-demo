import io
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import progress


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


class ProgressBarTest(unittest.TestCase):
    def tearDown(self):
        progress.stop()

    def bar(self, stages):
        clock = Clock()
        return progress.Bar(stages, stream=io.StringIO(), tick=60, clock=clock), clock

    def test_inactive_calls_do_nothing(self):
        self.assertFalse(progress.active())
        progress.stage('feeds', total=3)
        progress.update(1)
        progress.advance()

    def test_future_steps_count_with_their_typical_time(self):
        bar, clock = self.bar([('a', 'A', 100, None), ('b', 'B', 300, None)])
        bar.stage('a')
        clock.t = 50
        self.assertAlmostEqual(bar.remaining(), 350)
        self.assertAlmostEqual(bar.percent(), 12.5)        # 50 / (50 + 350)

    def test_current_step_uses_its_real_speed_after_a_few_items(self):
        bar, clock = self.bar([('a', 'A', 100, 1.0), ('b', 'B', 300, None)])
        bar.stage('a', total=10)
        bar.update(2)
        self.assertAlmostEqual(bar.remaining(), 8 * 1.0 + 300)   # typical speed until 3 items
        clock.t = 30
        bar.update(3)                                            # really 10 s per item
        self.assertAlmostEqual(bar.remaining(), 7 * 10 + 300)

    def test_skipped_steps_cost_nothing_and_bar_never_goes_back(self):
        bar, clock = self.bar([('a', 'A', 1000, None), ('b', 'B', 100, 1.0)])
        bar.stage('a')
        clock.t = 10
        low = bar.percent()
        bar.stage('b', total=100)          # 'a' finished early: the estimate drops a lot
        clock.t = 20
        bar.update(50)
        self.assertGreater(bar.percent(), low)
        bar.update(1, total=10_000)        # count jumped: estimate falls, the shown value holds
        self.assertGreaterEqual(bar.percent(), low)
        bar.stage('a')                     # an earlier step can't pull the bar back
        self.assertEqual(bar.stages[bar.index][0], 'b')
        bar.update(10_000)
        self.assertLessEqual(bar.percent(), 99.0)   # 100% only when stopped

    def test_same_step_again_adds_its_count(self):
        bar, clock = self.bar([('a', 'A', 100, 2.0)])
        bar.stage('a')
        clock.t = 5
        bar.stage('a', total=10)
        self.assertEqual(bar.count, 10)
        self.assertAlmostEqual(bar.remaining(), 20)

    def test_line_shows_time_left(self):
        bar, clock = self.bar([('a', 'A', 600, None)])
        bar.stage('a', note='x')
        clock.t = 60
        self.assertIn('~9 min left', bar.line())
        clock.t = 590
        self.assertIn('under 1 min left', bar.line())

    def test_say_and_stop_write_whole_lines(self):
        out = io.StringIO()
        progress.start(screening=False, stream=out)
        progress.stage('hc_search', total=10, note='strategy')
        progress.update(5)
        progress.say('Scan: {}')
        progress.stop('Scan finished.')
        text = out.getvalue()
        self.assertIn('A typical run takes about', text)
        self.assertIn('HiringCafe searches 5/10 - strategy', text)
        self.assertIn('Scan: {}\n', text)
        self.assertTrue(text.rstrip().endswith('Scan finished.'))
        self.assertIn('100%', text)
        self.assertFalse(progress.active())

    def test_line_is_cleared_not_padded(self):
        # A full-width padded line wraps when the window gets narrower and leaves stale copies (2026-12-02).
        out = io.StringIO()
        bar = progress.Bar([('a', 'Step', 10, 1.0)], stream=out, tick=60)
        bar.stage('a', total=5)
        written = out.getvalue()
        self.assertTrue(written.startswith('\r' + progress.CLEAR_EOL + '['))
        self.assertFalse(written.endswith(' '))
        plain = io.StringIO()
        old = progress.Bar([('a', 'Step', 10, 1.0)], stream=plain, tick=60, ansi=False)
        old.stage('a', total=5)
        self.assertNotIn(progress.CLEAR_EOL, plain.getvalue())   # console without ANSI: pads with spaces as before
        self.assertEqual(len(plain.getvalue()), progress.Bar._cols() + 1)


if __name__ == '__main__':
    unittest.main()
