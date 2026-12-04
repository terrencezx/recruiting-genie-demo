"""Console progress bar for the launcher's scan + screening.

The launcher turns it on (only in a real console window); the scan steps call the module-level functions below.
When it isn't on (tests, scripts run on their own, output redirected) every call does nothing.

The bar estimates TIME, not steps: percent = time so far / (time so far + time still expected).
- Finished steps count with the time they really took (a step already done today takes ~0 s).
- The current step projects its remaining items at the speed it is actually going (after a few items),
  or at the typical seconds per item until then.
- Steps not reached yet count with their typical duration (measured on a real run, see TYPICAL_RUN).
It never moves backwards and shows 100% only when the run is done.
"""
import shutil
import sys
import threading
import time

# key, label, typical seconds for the whole step, typical seconds per item (None = no item count).
# Measured on the 2026-12-02 laptop run (97 min in all, budgets 2,500 searches / 800 details): 19 feeds in 6 s;
# NextPlay 11 listing + job pages in 105 s; 2,500 HiringCafe searches in 2,968 s (1.19 s each); AI card check
# (6,976 cards = 70 batches) + 800 detail lookups in 1,244 s together (split ~500 / ~744 using the 11-30 detail
# speed of 0.93 s); no official pages due; logos ~81 s; quick screen 800 jobs + full assessment 350 jobs (opus)
# ~1,425 s together. Update these after a few more runs if the bar is consistently off.
SCAN_STAGES = [
    ('feeds', 'Company job feeds', 150, None),   # 2026-12-04: 19 JSON feeds ~6 s + 4 Workday sites ~45 list/detail calls 2 s apart
    ('nextplay', 'NextPlay', 150, 1.0),   # 2026-12-04: 3 connector searches (~10-20 s each) + job pages 1.5 s apart
    ('newsletters', 'Newsletters', 60, None),   # 2026-12-02 estimate: 2 feeds + ~40 job pages at ~1.4 s when an issue is new
    ('hc_search', 'HiringCafe searches', 2968, 1.19),
    ('hc_triage', 'AI card check', 500, 7),   # 2026-12-02: ~7,000 cards = 70 batches of 100 (haiku, 3 at a time)
    ('hc_details', 'HiringCafe job details', 744, 0.93),
    ('pages', 'Official job pages', 0, 2.5),
    ('logos', 'Company logos', 81, None),
]
SCREEN_STAGES = [
    ('screen1', 'AI quick screen', 193, 7.1),
    ('screen2', 'AI full assessment', 1230, 30),
    ('labels', 'AI industry / function labels', 10, 7.1),   # usually 0-1 batches a day; ~20 batches once for the backlog
]
SPINNER = '|/-\\'
# ANSI "erase to end of line" instead of padding with spaces: a full-width padded line wraps when the window is made
# narrower, and every redraw then leaves the old top row behind (seen 2026-12-02). Windows Terminal understands it;
# enable_ansi() switches it on for the classic console host. If that fails, the bar pads with spaces as before.
CLEAR_EOL = '\x1b[K'
MIN_ITEMS_FOR_RATE = 3   # items done before the step's own speed replaces the typical speed


class Bar:
    def __init__(self, stages, stream=None, width=24, tick=0.5, clock=time.monotonic, ansi=True):
        self.stages = list(stages)
        self.ansi = ansi
        self.stream = stream or sys.stdout
        self.width = width
        self.tick = tick
        self.clock = clock
        self.index = -1        # current stage
        self.done = 0
        self.count = None      # items in the current stage, if known
        self.note = ''
        self.shown = 0.0       # highest percent shown so far (never go backwards)
        self.started = self.stage_started = clock()
        self.lock = threading.Lock()
        self.stopped = threading.Event()
        self.spin = 0
        self.thread = threading.Thread(target=self._heartbeat, daemon=True)

    def begin(self, intro):
        with self.lock:
            self.stream.write(intro + '\n')
        self.thread.start()
        self.draw()

    # --- updates from the scan ---
    def stage(self, key, total=None, note=''):
        with self.lock:
            keys = [k for k, *_ in self.stages]
            if key not in keys:
                return
            new = keys.index(key)
            if new > self.index:
                self.index, self.stage_started = new, self.clock()
                self.done, self.count, self.note = 0, total, note
            elif new == self.index:   # same step, now with a count
                if total is not None:
                    self.count = total
                if note:
                    self.note = note
        self.draw()

    def update(self, done, total=None, note=None):
        with self.lock:
            self.done = done
            if total is not None:
                self.count = total
            if note is not None:
                self.note = note
        self.draw()

    def advance(self, n=1, note=None):
        with self.lock:
            done = self.done + n
        self.update(done, note=note)

    # --- estimate ---
    def remaining(self):
        """Seconds still expected: rest of the current step + typical time of the steps after it."""
        if self.index < 0:
            return float(sum(s[2] for s in self.stages))
        _, _, typical, per_item = self.stages[self.index]
        spent = self.clock() - self.stage_started
        if self.count:
            done = min(self.done, self.count)
            if done >= MIN_ITEMS_FOR_RATE and spent > 0:
                rate = spent / done
            else:
                rate = per_item if per_item else typical / self.count
            current = (self.count - done) * rate
        else:
            current = max(0.0, typical - spent)
        return current + sum(s[2] for s in self.stages[self.index + 1:])

    def percent(self):
        elapsed = self.clock() - self.started
        left = self.remaining()
        value = 100.0 * elapsed / (elapsed + left) if elapsed + left > 0 else 0.0
        self.shown = max(self.shown, min(value, 99.0))
        return self.shown

    # --- drawing ---
    @staticmethod
    def _left(seconds):
        minutes = round(seconds / 60)
        return 'under 1 min left' if minutes < 1 else f'~{minutes} min left'

    def line(self):
        pct = self.percent()
        filled = int(self.width * pct / 100)
        bar = '#' * filled + '-' * (self.width - filled)
        mins, secs = divmod(int(self.clock() - self.started), 60)
        label = self.stages[self.index][1] if self.index >= 0 else 'Starting'
        if self.count:
            label += f' {min(self.done, self.count)}/{self.count}'
        if self.note:
            label += f' - {self.note}'
        text = f'[{bar}] {pct:3.0f}%  {mins}:{secs:02d} ({self._left(self.remaining())})  {SPINNER[self.spin % 4]}  {label}'
        return text[:self._cols()]

    def _overwrite(self, text):
        """Return to the line start and replace its contents with text (never wider than the window)."""
        text = text[:self._cols()]
        return '\r' + (CLEAR_EOL + text if self.ansi else text.ljust(self._cols()))

    @staticmethod
    def _cols():
        # One column short of the window so the line never wraps (a wrapped line leaves a stale copy behind).
        return shutil.get_terminal_size((100, 20)).columns - 1

    def draw(self):
        if self.stopped.is_set():
            return
        with self.lock:
            try:
                self.stream.write(self._overwrite(self.line()))
                self.stream.flush()
            except (OSError, ValueError):
                pass

    def _heartbeat(self):
        while not self.stopped.wait(self.tick):
            self.spin += 1
            self.draw()

    def say(self, text):
        """Print a normal line without breaking the bar."""
        with self.lock:
            self.stream.write(self._overwrite('') + '\r' + text + '\n')
            self.stream.flush()
        self.draw()

    def stop(self, message):
        self.stopped.set()
        if self.thread.is_alive():
            self.thread.join(timeout=2)
        with self.lock:
            mins, secs = divmod(int(self.clock() - self.started), 60)
            bar = '#' * self.width
            self.stream.write(self._overwrite(f'[{bar}] 100%  {mins}:{secs:02d}  {message}') + '\n')
            self.stream.flush()


_bar = None


def enable_ansi():
    """Make sure the console understands ANSI codes (Windows: turn on virtual terminal processing). True if it does."""
    if sys.platform != 'win32':
        return True
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)   # STD_OUTPUT_HANDLE
        mode = ctypes.c_uint32()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        return bool(mode.value & 0x0004 or kernel32.SetConsoleMode(handle, mode.value | 0x0004))
    except Exception:
        return False


def start(screening=True, stream=None):
    """Turn the bar on for this process. Returns the Bar."""
    global _bar
    stages = SCAN_STAGES + (SCREEN_STAGES if screening else [])
    _bar = Bar(stages, stream=stream, ansi=enable_ansi() if stream is None else True)
    minutes = round(sum(s[2] for s in stages) / 60)
    _bar.begin(f'Scanning for jobs{" and AI screening" if screening else ""}. A typical run takes about {minutes} minutes - '
               'please keep this window open.\n'
               'Time left is an estimate from the current speed; it may pause on a slow step. Ctrl+C stops the run.')
    return _bar


def stop(message='Done.'):
    global _bar
    if _bar:
        _bar.stop(message)
    _bar = None


def active():
    return _bar is not None


def stage(key, total=None, note=''):
    if _bar:
        _bar.stage(key, total, note)


def update(done, total=None, note=None):
    if _bar:
        _bar.update(done, total, note)


def advance(n=1, note=None):
    if _bar:
        _bar.advance(n, note)


def say(text):
    if _bar:
        _bar.say(text)
    else:
        print(text, flush=True)
