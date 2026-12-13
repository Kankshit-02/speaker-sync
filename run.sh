#!/bin/zsh
# Send Mac sound to BlackHole, run the sync script, restore the old output on exit.
cd "$(dirname "$0")"
if ! SwitchAudioSource -a -t output | grep -q "BlackHole 2ch"; then
  echo "BlackHole 2ch is not installed. Run: brew install --cask blackhole-2ch"
  exit 1
fi
previous="$(SwitchAudioSource -c -t output)"
trap 'SwitchAudioSource -t output -s "$previous" >/dev/null' EXIT
SwitchAudioSource -t output -s "BlackHole 2ch" >/dev/null
(sleep 3; open "http://127.0.0.1:8765") &
uv run sync.py "$@"
