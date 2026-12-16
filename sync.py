#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = ["numpy", "sounddevice"]
# ///
"""Play Mac audio on two Bluetooth speakers and the built-in speakers in sync.

Audio path:  Mac output -> BlackHole (virtual device) -> this script -> every speaker.

Each speaker has its own read position in a shared timeline. A speaker's delay
is the distance between the write position and its read position. A small
controller resamples each speaker by a few parts per million so that distance
stays fixed, which keeps the speakers aligned for the whole session even though
their clocks run at slightly different speeds.

Commands while running:
  cal        measure the gap with the Mac microphone and fix it
  +N / -N    nudge the gap by N milliseconds (positive delays the first speaker)
  =N         set the gap to N milliseconds
  3+N / 3-N  make speaker 3 play N milliseconds later / earlier (also 1 and 2)
  mute 3     silence speaker 3, or turn it back on (also 1 and 2)
  s          show status
  q          quit

The same controls are on a web page at http://127.0.0.1:8765 while this runs.
"""

import argparse
import json
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import numpy as np
import sounddevice as sd

SR = 44100                    # rate the speakers play at
SRC = SR                      # rate the source delivers at, set in main()
RING = 48000 * 8              # samples of history kept per speaker
BASE_SEC = 0.08               # safety buffer every speaker gets
# Test chirp range in Hz for each speaker. Separate ranges, so one speaker cannot
# be mistaken for another. The built-in speakers are loud at the microphone, so
# they come last: overtones of the highest range miss the other two.
BANDS = [(1000, 2500), (3500, 6000), (7000, 9500)]
BLOCK = 64                    # small source blocks, so buffer fill is measured in 1.5 ms steps


class Speaker:
    def __init__(self, mixer, name, device):
        self.mixer = mixer
        self.name = name
        self.ring = np.zeros((RING, 2), np.float32)
        self.r = 0                # absolute read position, whole samples
        self.phase = 0.0          # fractional part of the read position
        self.extra = 0.0          # extra delay in seconds
        self.ratio = 1.0          # input samples consumed per output sample
        self.integ = 0.0
        self.fill_s = 0.0         # smoothed buffer fill
        self.priming = True
        self.resync = True
        self.underruns = 0
        self.frames = 0
        self.muted = False        # silences the music, not the test chirps
        self.inj = None           # calibration signal mixed into this speaker only
        self.inj_start = 0
        self.stream = sd.OutputStream(
            device=device, samplerate=SR, channels=2, dtype="float32", callback=self._cb
        )

    def set_extra_ms(self, ms):
        self.extra = ms / 1000
        self.resync = True

    def _cb(self, out, frames, _time, _status):
        self.frames = frames
        step = SRC / SR           # source samples per speaker sample
        half = int(frames * step / 2)
        target = int((BASE_SEC + self.extra) * SRC)
        w = self.mixer.w
        fill = w - self.r

        if self.resync or fill > target + SRC // 4 or fill > RING - SRC:
            self.resync = False
            # Aim the fill at the target halfway through this block, so the
            # controller starts with no error and the delay does not wander.
            if fill > target + half:
                self.r = w - target - half
                fill = w - self.r
            self.phase = 0.0
            self.integ = 0.0
            self.ratio = 1.0
            self.priming = True

        if self.priming:
            if fill < target + half:
                out[:] = 0
                return
            self.priming = False
            self.r = w - target - half
            fill = w - self.r
            self.fill_s = float(fill) - half

        pos = self.phase + self.ratio * step * np.arange(frames)
        i0 = pos.astype(np.int64)
        need = int(i0[-1]) + 2
        if fill < need:
            out[:] = 0
            self.priming = True
            self.underruns += 1
            return

        x = self.ring[(self.r + np.arange(need)) % RING]
        frac = (pos - i0).astype(np.float32)[:, None]
        out[:] = x[i0] * (1 - frac) + x[i0 + 1] * frac

        end = self.phase + self.ratio * step * frames
        adv = int(end)
        self.r += adv
        self.phase = end - adv

        # Hold the buffer fill at the target by adjusting the playback speed.
        self.fill_s += 0.02 * ((fill - half) - self.fill_s)
        err = (self.fill_s - target) / SRC
        if abs(err) > 0.012:      # too far off to glide back, jump instead
            self.resync = True
            return
        self.integ = float(np.clip(self.integ + 0.005 * err * frames / SR, -0.002, 0.002))
        self.ratio = 1.0 + float(np.clip(0.1 * err + self.integ, -0.005, 0.005))


class Mixer:
    def __init__(self):
        self.w = 0                # absolute write position
        self.gain = 1.0
        self.speakers = []

    def write(self, block):
        n = len(block)
        i = self.w % RING
        first = min(n, RING - i)
        for sp in self.speakers:
            gain = 0.0 if sp.muted else self.gain
            base = block * gain if gain != 1.0 else block
            data = base
            inj = sp.inj
            if inj is not None:
                off = self.w - sp.inj_start
                if off >= len(inj):
                    sp.inj = None
                elif off + n > 0:
                    data = base.copy()
                    lo, hi = max(off, 0), min(off + n, len(inj))
                    data[lo - off:hi - off] += inj[lo:hi, None]
            sp.ring[i:i + first] = data[:first]
            if first < n:
                sp.ring[:n - first] = data[first:]
        self.w += n


def find_device(name, kind):
    devices = list(enumerate(sd.query_devices()))
    usable = [(i, d) for i, d in devices if d[f"max_{kind}_channels"] > 0]
    for i, d in usable:
        if d["name"].strip().lower() == name.lower():
            return i
    for i, d in usable:
        if name.lower() in d["name"].lower():
            return i
    names = ", ".join(d["name"] for _, d in usable)
    sys.exit(f'No {kind} device named "{name}". Available: {names}')


def demo_source(mixer, stop):
    """Metronome tick, used instead of BlackHole with --demo."""
    tick = (np.sin(2 * np.pi * 1000 * np.arange(220) / SR) * np.hanning(220) * 0.5).astype(np.float32)
    period = SR // 2
    n = 0
    next_t = time.monotonic()
    while not stop.is_set():
        block = np.zeros((BLOCK, 2), np.float32)
        idx = (n + np.arange(BLOCK)) % period
        hit = idx < len(tick)
        block[hit] = tick[idx[hit], None]
        mixer.write(block)
        n += BLOCK
        next_t += BLOCK / SR
        wait = next_t - time.monotonic()
        if wait > 0:
            time.sleep(wait)


def chirp(f0, f1, rate, dur=0.25):
    t = np.arange(int(dur * rate)) / rate
    sweep = np.sin(2 * np.pi * (f0 * t + (f1 - f0) * t * t / (2 * dur)))
    return (sweep * np.hanning(len(t)) * 0.6).astype(np.float32)


def arrival(rec, sig, period, rounds):
    """Position of the repeating chirp within one period, and how clearly it was heard."""
    n = len(rec) + len(sig)
    corr = np.fft.irfft(np.fft.rfft(rec, n) * np.conj(np.fft.rfft(sig, n)), n)[:len(rec)]
    folded = np.abs(corr[:period * rounds]).reshape(rounds, period).sum(0)
    peak = int(np.argmax(folded))
    return peak, folded[peak] / (np.median(folded) + 1e-12)


def measure_seconds(mixer):
    return 4 * len(mixer.speakers) + 0.5


def measure_lateness(mixer, mic):
    """Seconds by which each speaker plays later than the first, measured with the microphone.

    The speakers chirp in turn, one second apart, for three rounds.
    """
    speakers = mixer.speakers
    rounds, turns = 3, len(speakers)
    period = turns * SR
    bands = BANDS[:turns]
    sigs = [chirp(lo, hi, SR) for lo, hi in bands]            # what the microphone listens for
    tracks = [np.zeros(rounds * turns * SRC, np.float32) for _ in bands]
    for i in range(rounds):
        for turn, (track, (lo, hi)) in enumerate(zip(tracks, bands)):
            sig = chirp(lo, hi, SRC)                            # what gets played
            start = int((i * turns + turn + 0.5) * SRC)
            track[start:start + len(sig)] = sig

    rec = []
    mixer.gain = 0.0
    try:
        with sd.InputStream(device=mic, samplerate=SR, channels=1, dtype="float32",
                            callback=lambda d, *_: rec.append(d[:, 0].copy())):
            time.sleep(0.3)
            start = mixer.w + SRC // 10
            for sp, track in zip(speakers, tracks):
                sp.inj_start = start
                sp.inj = track
            time.sleep(measure_seconds(mixer) - 0.3)
    finally:
        mixer.gain = 1.0

    y = np.concatenate(rec)
    fold_rounds = min(len(y) // period, rounds + 1)
    times = []
    for sp, sig in zip(speakers, sigs):
        t, quality = arrival(y, sig, period, fold_rounds)
        times.append(t)
        if quality < 20:
            raise RuntimeError(
                f"The microphone did not hear {sp.name} clearly. Check that the terminal has "
                "microphone permission, turn the speaker up, and move it closer to the Mac."
            )
    return [((t - times[0] - turn * SR + period // 2) % period - period // 2) / SR
            for turn, t in enumerate(times)]


def serve_ui(port, origins, get_state, submit):
    """Web page and JSON API for the controls. Listens on this Mac only."""
    page = Path(__file__).parent / "docs" / "index.html"
    allowed = {f"http://127.0.0.1:{port}", f"http://localhost:{port}", *origins}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def reply(self, code, body=b"", kind="application/json"):
            origin = self.headers.get("Origin")
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if origin in allowed:
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Access-Control-Allow-Headers", "Content-Type")
                self.send_header("Access-Control-Allow-Private-Network", "true")
                self.send_header("Vary", "Origin")
            self.end_headers()
            self.wfile.write(body)

        def do_OPTIONS(self):
            self.reply(204)

        def do_GET(self):
            if self.path == "/api/state":
                self.reply(200, json.dumps(get_state()).encode())
            elif self.path in ("/", "/index.html"):
                self.reply(200, page.read_bytes(), "text/html; charset=utf-8")
            else:
                self.reply(404)

        def do_POST(self):
            # Only our own page may send commands, not any website open in the browser.
            origin = self.headers.get("Origin")
            if self.path != "/api/cmd" or (origin is not None and origin not in allowed):
                return self.reply(403)
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
                cmd = str(body["cmd"])
            except (ValueError, KeyError, TypeError):
                return self.reply(400)
            if not re.fullmatch(r"cal|m|mute [1-9]|([+\-=]|[1-9][+\-])\d+(\.\d+)?", cmd):
                return self.reply(400)
            submit(cmd)
            self.reply(200, b"{}")

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--out", nargs="+", default=["JBL GO", "JBL Go 3", "MacBook Air Speakers"], metavar="NAME",
                   help="two or three speakers to play on")
    p.add_argument("--source", default="BlackHole 2ch")
    p.add_argument("--mic", default="MacBook Air Microphone")
    p.add_argument("--gap", type=float, default=0.0, help="starting gap in ms, positive delays speaker A")
    p.add_argument("--block", type=int, default=256, help="source block size in samples")
    p.add_argument("--demo", action="store_true", help="play a metronome tick instead of reading BlackHole")
    p.add_argument("--port", type=int, default=8765, help="port of the web page, 0 turns it off")
    p.add_argument("--origin", action="append", default=["https://kankshit-02.github.io"],
                   help="extra website allowed to control this script")
    args = p.parse_args()
    if not 2 <= len(args.out) <= len(BANDS):
        p.error(f"--out needs 2 to {len(BANDS)} speakers")

    mixer = Mixer()
    mixer.speakers = [Speaker(mixer, name, find_device(name, "output")) for name in args.out]
    a = mixer.speakers[0]
    mic = find_device(args.mic, "input")
    waits = [0.0] * len(mixer.speakers)    # ms each speaker holds the sound back, smallest is 0

    # Bluetooth speakers slide apart at a steady rate that software cannot see.
    # Two microphone measurements give that rate, and a ticker then moves the
    # waits at the same rate to cancel it.
    rates = [0.0] * len(waits)             # ms of wait change per second
    last_cal = None
    last = None               # most recent microphone measurement, for the web page
    log = []
    busy = threading.Lock()
    waits_lock = threading.Lock()

    def say(text):
        print(text)
        log.append({"t": time.time(), "text": text})
        del log[:-30]

    def shift(changes, jump=True):
        """Add ms to each speaker's wait, then take off what all of them share."""
        with waits_lock:
            moved = [w + c for w, c in zip(waits, changes)]
            waits[:] = [w - min(moved) for w in moved]
            for sp, ms in zip(mixer.speakers, waits):
                if not jump:
                    sp.extra = ms / 1000         # small step, the controller glides to it
                elif abs(ms / 1000 - sp.extra) > 1e-6:
                    sp.set_extra_ms(ms)
        if jump:
            say("Waits: " + ", ".join(f"{sp.name} {ms:.0f} ms" for sp, ms in zip(mixer.speakers, waits)))

    def shift_one(index, ms):
        shift([ms if i == index else 0.0 for i in range(len(waits))])

    stop = threading.Event()
    source = None

    def ticker():
        while not stop.wait(0.5):
            if any(rates):
                shift([r * 0.5 for r in rates], jump=False)

    threading.Thread(target=ticker, daemon=True).start()
    dropped = [0]

    def source_cb(data, _frames, _time, status):
        if status:
            dropped[0] += 1
        mixer.write(data)

    def drift_per_min():
        return (max(rates) - min(rates)) * 60

    def run(cmd):
        nonlocal last_cal, last
        with busy:
            if cmd in ("cal", "m"):
                say(f"Listening for about {measure_seconds(mixer):.0f} seconds...")
                try:
                    late = [t * 1000 for t in measure_lateness(mixer, mic)]
                except RuntimeError as e:
                    say(str(e))
                    return
                for sp, ms in zip(mixer.speakers[1:], late[1:]):
                    say(f"{sp.name} played {ms:+.1f} ms after {a.name}")
                last = {
                    "gap_ms": max(late) - min(late),
                    "late": mixer.speakers[late.index(max(late))].name,
                    "early": mixer.speakers[late.index(min(late))].name,
                    "fixed": cmd == "cal", "t": time.time(),
                }
                if cmd == "cal":
                    now = time.monotonic()
                    if last_cal is not None and now - last_cal > 20 and last["gap_ms"] < 30:
                        rates[:] = [r - ms / (now - last_cal) for r, ms in zip(rates, late)]
                        say(f"Drift learned: {drift_per_min():.1f} ms per minute, now cancelled")
                    last_cal = now
                    shift([-ms for ms in late])
            elif cmd == "s":
                if dropped[0]:
                    print(f"source glitches: {dropped[0]}")
                for number, sp in enumerate(mixer.speakers, 1):
                    fill = (sp.fill_s / SRC - BASE_SEC - sp.extra) * 1000
                    print(f"{number} {sp.name}: buffer error {fill:+.1f} ms, speed {1e6 * (sp.ratio - 1):+.0f} ppm, "
                          f"underruns {sp.underruns}, block {sp.frames}" + (", waiting for audio" if sp.priming else "")
                          + (", muted" if sp.muted else ""))
            elif m := re.fullmatch(r"(mute )?([1-9])(?(1)|([+-]\d+(?:\.\d+)?))", cmd):
                index = int(m[2]) - 1
                if index >= len(mixer.speakers):
                    say(f"There is no speaker {m[2]}")
                elif m[1]:
                    sp = mixer.speakers[index]
                    sp.muted = not sp.muted
                    say(f"{sp.name} is now {'muted' if sp.muted else 'playing'}")
                else:
                    shift_one(index, float(m[3]))
            elif cmd[:1] in "+-=" and cmd[1:].strip():
                try:
                    value = float(cmd[1:])
                except ValueError:
                    print("Use a number, for example +10")
                    return
                if cmd[0] == "=":
                    value -= waits[0] - waits[1]
                shift_one(0, -value if cmd[0] == "-" else value)
            elif cmd:
                print("Commands: cal, m, +N, -N, =N, 3+N, 3-N, mute 3, s, q")

    def get_state():
        return {
            "speakers": [{
                "name": sp.name,
                "wait_ms": sp.extra * 1000,
                "buffer_ms": (sp.fill_s / SRC - BASE_SEC - sp.extra) * 1000,
                "underruns": sp.underruns,
                "waiting": sp.priming,
                "muted": sp.muted,
            } for sp in mixer.speakers],
            "drift_per_min": drift_per_min(),
            "measure_s": measure_seconds(mixer),
            "busy": busy.locked(),
            "last": last,
            "now": time.time(),
            "demo": args.demo,
            "log": log,
        }

    if args.demo:
        threading.Thread(target=demo_source, args=(mixer, stop), daemon=True).start()
    else:
        global SRC
        src_dev = find_device(args.source, "input")
        SRC = int(sd.query_devices(src_dev)["default_samplerate"])
        source = sd.InputStream(
            device=src_dev, samplerate=SRC, channels=2, dtype="float32",
            blocksize=args.block, latency="low", callback=source_cb,
        )
        source.start()
    for sp in mixer.speakers:
        sp.stream.start()
    shift_one(0, args.gap)
    if args.port:
        serve_ui(args.port, args.origin, get_state,
                 lambda cmd: threading.Thread(target=run, args=(cmd,), daemon=True).start())
        print(f"Controls: http://127.0.0.1:{args.port}")
    print("Commands: cal, m, +N, -N, =N, 3+N, 3-N, mute 3, s, q")

    try:
        for line in sys.stdin:
            cmd = line.strip().lower()
            if cmd == "q":
                break
            run(cmd)
        else:
            stop.wait()       # no keyboard attached, keep playing until killed
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        for stream in [source, *(sp.stream for sp in mixer.speakers)]:
            if stream is not None:
                stream.close()


if __name__ == "__main__":
    main()
