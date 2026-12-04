# Niiyah on Raspberry Pi

Niiyah is the educational voice robot from Nirmal Bethany School’s HAFA 2.0 exhibition. Gemini Live handles the conversation. Pygame displays an animated face and live captions. Live mode sends microphone audio to Google Gemini. The simulator runs locally with a scripted conversation.

## Raspberry Pi setup

Use a Raspberry Pi 5 with **64-bit Raspberry Pi OS Desktop** (Bookworm or Trixie), an internet connection, a display, and a working microphone and speaker. A USB microphone and an HDMI display with speakers or a USB headset are practical options. Other 64-bit Pi models running the same desktop OS may work if they meet these requirements. Run the display from a terminal in the Pi’s desktop session. Raspberry Pi OS Lite and an SSH-only session need a graphical session to show the display.

```bash
sudo apt update
sudo apt install -y git
git clone https://github.com/Jebarson-10/niiyah-raspberry-pi.git
cd niiyah-raspberry-pi
bash setup-pi.sh
.venv/bin/python geminilive_pi_display.py --sim
```

The setup script installs Pygame and PyAudio from Raspberry Pi OS packages and makes those modules available inside `.venv`, and installs the Gemini SDK, dotenv, and PocketSphinx with its English wake-word model there. To install and verify all dependencies without launching the robot, run `bash setup-pi.sh`. The simulator opens in a window. Press **F11** to toggle fullscreen and **Q** or **Esc** to quit.

### Add your Gemini key and run live

Create a Gemini authorization API key in [Google AI Studio](https://aistudio.google.com/apikey), or use a valid key you received privately. In the cloned folder, run:

```bash
if [ ! -e .env ]; then (umask 077; cp .env.example .env); fi
chmod 600 .env
nano .env
```

Replace `paste_your_key_here` after `GEMINI_API_KEY=` in `.env`. Save with **Ctrl+O**, **Enter**, and **Ctrl+X**. Keep this file local. `.env.example` is the shareable template, and Git ignores `.env`. An exported `GEMINI_API_KEY` takes precedence over `.env`. The app reads `.env` next to the script, so the clone may live in any folder you can write to.

Connect your microphone and speaker. For a Bluetooth speaker, pair it and wait for it to connect in the Pi desktop. Open a terminal in that desktop session as your regular user, then run:

```bash
.venv/bin/python geminilive_pi_display.py --check-audio
.venv/bin/python geminilive_pi_display.py --check-api
.venv/bin/python geminilive_pi_display.py --windowed
```

Niiyah scans desktop audio and prefers a USB microphone (including a webcam mic) and a Bluetooth speaker when available. It tries the desktop defaults and other available devices if its preferred devices fail to open. Each direction can fall back to PortAudio. The audio check prints which devices opened. The API check requests a short audio response from Gemini and works without a microphone or display. Live mode starts quietly. Say **Hi Nia** or **Hey Nia**, wait for **LISTENING**, and ask one question. Pause briefly to finish. During playback, say **stop** to cut the answer short and return to standby. The Brio checks this word locally. In a crowd, speak close to the mic. After an uninterrupted answer plays, the display prompts you to say the wake phrase again. Standby detection runs locally with PocketSphinx. If you stay silent for eight seconds after activation, Niiyah returns to standby. Remove `--windowed` for fullscreen. The mic pauses during the robot’s spoken turn to reduce speaker feedback.

### Updating an existing install

Connect the USB camera and Bluetooth speaker first. In a terminal on the Pi desktop, run this from inside your existing clone:

```bash
git pull --ff-only && bash setup-pi.sh --run
```

This updates the clone, installs the dependencies, prints the microphone and speaker it opened, and starts live mode in a window if the audio check passes. Live mode reads the key from your existing `.env` or `GEMINI_API_KEY` environment variable. If you need to configure it, follow [Add your Gemini key and run live](#add-your-gemini-key-and-run-live).

If Niiyah chooses the wrong device, list the sources and sinks that the desktop audio server sees.

```bash
pactl list short sources
pactl list short sinks
```

Use the device names from the second columns with `--mic` and `--speaker`, in either the audio check or live mode. For example, replace both placeholders here with your actual device names.

```bash
.venv/bin/python geminilive_pi_display.py --check-audio --mic 'SOURCE_NAME' --speaker 'SINK_NAME'
```

## Prompt for Codex or ChatGPT on the Pi

> Set up Niiyah from this repository on my Raspberry Pi. Check my Raspberry Pi OS version, CPU architecture, and desktop session, then follow the Raspberry Pi setup above. Run the offline simulator and the audio and Gemini checks. If a key is missing, tell me where to enter it on the Pi. Keep the key out of chat, command output, and Git. Confirm that saying Hi Nia activates one question and that standby resumes after the spoken answer.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| `API key not valid` | Confirm the value in `.env` came from Google AI Studio. Replace a rejected key and rerun `--check-api`. Check for an old exported `GEMINI_API_KEY`. |
| Model unavailable, permission denied, or quota error | Check the Google project’s Live API access, region, and quota. The default is `gemini-3.1-flash-live-preview`. You can set `GEMINI_MODEL` in `.env` to a compatible audio-output Live model available to your project. |
| USB mic or Bluetooth speaker missing | Check `pactl list short sources` and `pactl list short sinks` in the Pi desktop session. If the speaker is missing, reconnect it in the desktop Bluetooth menu and confirm it appears as an audio output. If `pactl` reports a connection error, run the app from the Pi’s graphical desktop as its logged-in user. |
| Bluetooth audio stops while captions continue | If desktop playback blocks or fails, Niiyah closes the stalled stream and retries the connection. If the M4 vanishes from `pactl list short sinks` or other apps are also silent, reconnect the speaker in the Pi desktop Bluetooth menu. |
| Audio devices open but sound is missing | Confirm the mic and speaker independently. With ALSA utilities installed, try `arecord -D default -f S16_LE -r 16000 -c 1 -d 3 /tmp/niiyah-audio-test.wav` and `aplay -D default /tmp/niiyah-audio-test.wav`. |
| Display error | Open a terminal in the Pi’s graphical desktop and run `--sim` or `--windowed`. |

For API details see the [Gemini Live guide](https://ai.google.dev/gemini-api/docs/live-guide). For Python environment and audio setup see the [Raspberry Pi OS documentation](https://www.raspberrypi.com/documentation/computers/os.html).
