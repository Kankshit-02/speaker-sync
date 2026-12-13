# speaker-sync

Play Mac audio on two Bluetooth speakers at the same time, in sync.

macOS can already send audio to two speakers with a Multi-Output Device, but each
Bluetooth speaker adds a different delay, so you hear an echo. This script delays
the early speaker until both match, and measures the gap with the Mac microphone.

```
Mac output -> BlackHole 2ch -> sync.py -+-> speaker A (delayed by N ms)
                                        +-> speaker B
                     Mac microphone -> measures the gap
```

## Setup

```
brew install --cask blackhole-2ch
brew install switchaudio-osx uv
```

Connect both speakers over Bluetooth, then:

```
./run.sh
```

`run.sh` switches the Mac output to BlackHole, runs the script, and restores the
previous output on exit. The default speakers are "JBL GO" and "JBL Go 3". Pass
`--out "Name A" "Name B"` for others.

## Web page

While the script runs, the same controls are on a web page at
http://127.0.0.1:8765. `run.sh` opens it for you. The page is also published
with GitHub Pages and connects to the script on your Mac when it is running.
The script accepts commands only from its own page and from the published one.

## Commands

| Command | Action |
|---|---|
| `cal` | Play test chirps, measure the gap with the microphone, fix it |
| `m` | Measure only |
| `+N` / `-N` | Nudge the gap by N ms |
| `=N` | Set the gap to N ms |
| `s` | Status |
| `q` | Quit |

Run `cal` twice, at least 20 seconds apart. The second run learns how fast the
speakers drift apart and cancels that drift.

`uv run sync.py --demo` plays a metronome tick without BlackHole.

## Limits

- The gap is different on every Bluetooth connection, so run `cal` at each start.
- Speakers drift 1 to 4 ms per minute inside their own buffers. Software cannot
  see that drift, only the microphone can. Run `cal` again when you hear an echo.
- The script adds about 0.3 seconds of delay, so video lips lag the sound.
