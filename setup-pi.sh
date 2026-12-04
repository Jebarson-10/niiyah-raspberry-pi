#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"

if (( $# > 1 )) || [[ ${1:-} != "" && ${1:-} != --run ]]; then
    echo "Usage: bash setup-pi.sh [--run]" >&2
    exit 2
fi

if ! /usr/bin/python3 -c 'import sys; raise SystemExit(sys.version_info < (3, 11))'; then
    echo "Use Raspberry Pi OS Bookworm or Trixie with Python 3.11 or later." >&2
    exit 1
fi

sudo apt update
sudo apt install -y python3-venv python3-pygame python3-pyaudio fonts-dejavu-core alsa-utils pulseaudio-utils libportaudio2 libpulse0
/usr/bin/python3 -m venv --system-site-packages .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -c 'import pygame, pyaudio, dotenv, pocketsphinx; from google import genai; from niiyah_audio import PulseAudio; PulseAudio()'
.venv/bin/python -c 'from wake_listener import WakeListener; WakeListener(); WakeListener(stop=True)'
if [[ ${1:-} == --run ]]; then
    .venv/bin/python geminilive_pi_display.py --check-audio
    exec .venv/bin/python geminilive_pi_display.py --windowed
fi

echo "Setup complete. Try: .venv/bin/python geminilive_pi_display.py --sim"
