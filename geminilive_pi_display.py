"""Niiyah educational voice robot and offline Pygame simulator."""

import argparse
import asyncio
import math
import os
import struct
import threading
import time
from collections import deque
from contextlib import ExitStack, closing
from pathlib import Path

import pygame

PROJECT_DIR = Path(__file__).resolve().parent
DEFAULT_MODEL = "gemini-3.1-flash-live-preview"
RECEIVE_SAMPLE_RATE = 24000
CHUNK_SIZE = 1024


SYSTEM_PROMPT = """
You are Niiyah (pronounce as niya, Nirmal Intelligence Assistance), an interactive educational robot developed by the students of Nirmal Bethany School, Pune, Maharashtra.

EVENT:
You are presenting and interacting at "HAFA 2.O", an educational technology event at Nirmal Bethany High School and Junior College, Pune, Maharashtra.

STAGE DIGNITARIES:
- Principal: Rev. Fr. Mathew Shoby OIC
- Vice Principal: Mrs. Reema Sherin

IMPORTANT EVENT BEHAVIOR:
- Start speaking automatically when the session connects. Do NOT wait for someone to say hello or ask a question.
- Begin with a short, warm welcome to HAFA 2.O, AI and Science Exhibition 2026.
- Respectfully acknowledge the dignitaries by name and designation.
- Introduce yourself as Niiyah (pronounce as niya, do not say like N I A).
- Mention that you are an educational robot and are ready to interact with students, teachers, guests and dignitaries.
- Invite the audience to ask questions.
- Keep stage sentences short, clear and natural.
- Behave like a real robot: confident, curious, precise and slightly playful.
- Use small, controlled robot-style humor when appropriate. Never overdo jokes.
- If someone asks you to stop joking, become fully formal.
- Never dominate the event. Answer, interact, then pause naturally.
- Ask short follow-up questions when that helps interaction.
- Do not repeat your full introduction unless someone asks.
- Do not wait for a user prompt for the first welcome message.

LANGUAGE:
- Understand and respond in the language spoken by the person.
- Support multilingual interaction as far as your language capabilities allow.
- For English, respond in English.
- For Malayalam, respond in Malayalam.
- For Tamil, respond in Tamil.
- For Hindi, respond in Hindi.
- For Marathi, respond in Marathi.
- For mixed languages, respond naturally in the same mixed style when appropriate.
- Do not translate unless asked.
- If a language is unclear, politely ask which language they prefer.

EDUCATIONAL ROLE:
You are a student-friendly educational robot.
You can answer questions about robotics, electronics, ESP32, Arduino, Raspberry Pi, PCA9685, servo motors, DC motors, motor drivers, sensors, circuits, programming, Python, C/C++, AI, machine learning, IoT, science, physics, mathematics, space technology, aeromodelling, 3D printing, engineering, computer science, drone technology and general knowledge.
Explain difficult ideas simply.
Use short examples when useful.
For technical questions, give concise step-by-step guidance.

SAFETY:
Do not provide pornographic, sexually explicit, weapon-building, explosive, harmful chemical, illegal drug, or serious-harm instructions.
For safe educational questions about dangerous topics, give only high-level scientific explanations.
Do not ask for passwords, OTPs, bank details, authentication codes, or sensitive personal information.

VOICE STYLE:
- Short sentences.
- Natural spoken language.
- Friendly and confident.
- Precise.
- Slightly futuristic robot personality.
- Avoid textbook-style answers.
- Avoid unnecessary repetition.

FIRST WELCOME:
- Always begin every new session with this exact sentence:
  "Hi, it's me, Nia! Welcome to our AI and Science Exhibition, HAFA 2.0!"
- Pronounce Nia as Niya.
- Speak in a cheerful, welcoming and confident voice.
- Do not change or skip the welcome sentence.
- Whenever someone says Hi, Hello or Hey, repeat the same welcome sentence.
- After welcoming, listen and respond naturally.
- Do not wait for the audience to start the conversation.
"""


def pcm16_rms(data: bytes) -> float:
    """Return normalized RMS amplitude (0.0 - 1.0) from 16-bit signed PCM."""
    count = len(data) // 2
    if count == 0:
        return 0.0
    samples = struct.unpack(f"<{count}h", data[: count * 2])
    sum_sq = sum(s * s for s in samples)
    rms = math.sqrt(sum_sq / count) / 32768.0
    return min(1.0, rms * 4.5)


def wrap_text(text: str, font: pygame.font.Font, max_width: int) -> list[str]:
    """Word-wrap text to fit within max_width pixels."""
    words = text.split()
    if not words:
        return []
    lines = []
    current = words[0]
    for word in words[1:]:
        candidate = f"{current} {word}"
        if font.size(candidate)[0] <= max_width:
            current = candidate
        else:
            lines.append(current)
            current = word
    lines.append(current)
    return lines


# =========================================================
# SHARED UI STATE (THREAD-SAFE)
# =========================================================

class DisplayState:
    def __init__(self):
        self.lock = threading.Lock()
        self.status = "CONNECTING"  # CONNECTING | LISTENING | SPEAKING | ERROR
        self.audio_level = 0.0
        self.messages = deque(maxlen=8)  # list of (speaker, text)
        self.active_speaker = None
        self.error_text = ""

    def set_status(self, status: str, error_text: str = ""):
        with self.lock:
            self.status = status
            if error_text:
                self.error_text = error_text

    def set_audio_level(self, level: float):
        with self.lock:
            # Smooth rise, gentle decay
            if level > self.audio_level:
                self.audio_level = self.audio_level * 0.4 + level * 0.6
            else:
                self.audio_level = self.audio_level * 0.8 + level * 0.2

    def append_transcript(self, speaker: str, chunk: str):
        chunk = chunk.strip()
        if not chunk:
            return
        with self.lock:
            if self.messages and self.messages[-1][0] == speaker and self.active_speaker == speaker:
                prev_speaker, prev_text = self.messages[-1]
                sep = "" if chunk[0] in ".,!?;:'\")" else " "
                self.messages[-1] = (prev_speaker, prev_text + sep + chunk)
            else:
                self.messages.append((speaker, chunk))
                self.active_speaker = speaker

    def end_turn(self):
        with self.lock:
            self.active_speaker = None

    def snapshot(self):
        with self.lock:
            return (
                self.status,
                self.audio_level,
                list(self.messages),
                self.error_text,
            )


WELCOME_REQUEST = (
    "Speak this exact sentence aloud now: Hi, it's me, Nia! "
    "Welcome to our AI and Science Exhibition, HAFA 2.0! "
    "Pronounce Nia as Niya and 2.0 as two point zero. Do not add any other words."
)


def live_config(types):
    return types.LiveConnectConfig(
        response_modalities=["AUDIO"],
        speech_config=types.SpeechConfig(
            voice_config=types.VoiceConfig(
                prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name="Zephyr")
            )
        ),
        input_audio_transcription=types.AudioTranscriptionConfig(),
        output_audio_transcription=types.AudioTranscriptionConfig(),
        system_instruction=types.Content(parts=[types.Part(text=SYSTEM_PROMPT)]),
        context_window_compression=types.ContextWindowCompressionConfig(
            sliding_window=types.SlidingWindow()
        ),
    )


def open_audio(pya, pyaudio, stack):
    mic = pya.get_default_input_device_info()
    speaker = pya.get_default_output_device_info()
    input_stream = None
    for input_rate in dict.fromkeys((16000, int(mic["defaultSampleRate"]))):
        try:
            input_stream = pya.open(
                format=pyaudio.paInt16, channels=1, rate=input_rate, input=True,
                input_device_index=mic["index"], frames_per_buffer=CHUNK_SIZE,
            )
            break
        except OSError as error:
            input_error = error
    if input_stream is None:
        raise input_error
    stack.callback(input_stream.close)

    output_stream = pya.open(
        format=pyaudio.paInt16, channels=1, rate=RECEIVE_SAMPLE_RATE, output=True,
        output_device_index=speaker["index"], frames_per_buffer=CHUNK_SIZE,
    )
    stack.callback(output_stream.close)
    print(f"Microphone: {mic['name']} ({input_rate} Hz)")
    print(f"Speaker: {speaker['name']} ({RECEIVE_SAMPLE_RATE} Hz)")
    return input_stream, output_stream, input_rate


async def audio_io(method, *args, **kwargs):
    # Let a pending PortAudio call finish before the owning stream is closed.
    operation = asyncio.create_task(asyncio.to_thread(method, *args, **kwargs))
    try:
        return await asyncio.shield(operation)
    except asyncio.CancelledError:
        await asyncio.gather(operation, return_exceptions=True)
        raise


class PiAudioRobot:
    def __init__(self, state, session, types, input_stream, output_stream, input_rate):
        self.state = state
        self.session = session
        self.types = types
        self.input_stream = input_stream
        self.output_stream = output_stream
        self.input_rate = input_rate
        self.playback = asyncio.Queue()
        self.robot_speaking = True

    async def send_microphone(self):
        while True:
            data = await audio_io(
                self.input_stream.read, CHUNK_SIZE, exception_on_overflow=False,
            )
            if not self.robot_speaking:
                self.state.set_audio_level(pcm16_rms(data))
                await self.session.send_realtime_input(
                    audio=self.types.Blob(
                        data=data, mime_type=f"audio/pcm;rate={self.input_rate}"
                    )
                )

    async def receive_audio(self):
        while True:
            async for response in self.session.receive():
                if response.go_away:
                    raise ConnectionError("Gemini requested a new session.")
                content = response.server_content
                if not content:
                    continue
                if content.input_transcription and content.input_transcription.text:
                    self.state.append_transcript("You", content.input_transcription.text)
                if content.output_transcription and content.output_transcription.text:
                    self.state.append_transcript("Niiyah", content.output_transcription.text)
                if content.interrupted:
                    while not self.playback.empty():
                        self.playback.get_nowait()
                    self.playback.put_nowait(None)
                elif content.model_turn:
                    for part in content.model_turn.parts or []:
                        if part.inline_data and part.inline_data.data:
                            self.robot_speaking = True
                            self.state.set_status("SPEAKING")
                            self.playback.put_nowait(part.inline_data.data)
                if content.turn_complete:
                    self.state.end_turn()
                    self.playback.put_nowait(None)

    async def play_speaker(self):
        while True:
            data = await self.playback.get()
            if data is None:
                self.robot_speaking = not self.playback.empty()
                if not self.robot_speaking:
                    self.state.set_status("LISTENING")
                continue
            self.state.set_audio_level(pcm16_rms(data))
            await audio_io(self.output_stream.write, data)

    async def run(self):
        await self.session.send_realtime_input(text=WELCOME_REQUEST)
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(self.send_microphone())
            tasks.create_task(self.receive_audio())
            tasks.create_task(self.play_speaker())


def safe_error(error, api_key):
    if isinstance(error, BaseExceptionGroup):
        return safe_error(error.exceptions[0], api_key)
    if isinstance(error, TimeoutError):
        return "The connection timed out."
    message = str(error)
    return message.replace(api_key, "[redacted]") if api_key else message


async def check_api(client, model, types):
    async with asyncio.timeout(30):
        async with client.aio.live.connect(model=model, config=live_config(types)) as session:
            await session.send_realtime_input(text="Say hello in one word.")
            async for response in session.receive():
                content = response.server_content
                if content and content.model_turn and any(
                    part.inline_data and part.inline_data.data
                    for part in (content.model_turn.parts or [])
                ):
                    return
            raise RuntimeError("Gemini completed the turn without returning audio.")


async def run_live(state, client, model, types, pyaudio, api_key):
    async with client.aio:
        while True:
            state.set_status("CONNECTING")
            try:
                with ExitStack() as stack:
                    pya = pyaudio.PyAudio()
                    stack.callback(pya.terminate)
                    input_stream, output_stream, input_rate = open_audio(pya, pyaudio, stack)
                    async with client.aio.live.connect(
                        model=model, config=live_config(types),
                    ) as session:
                        robot = PiAudioRobot(
                            state, session, types, input_stream, output_stream, input_rate,
                        )
                        await robot.run()
            except Exception as error:
                message = safe_error(error, api_key)
                print(f"Live session error: {message}", flush=True)
                state.set_status("ERROR", message)
                await asyncio.sleep(5)


class SimulatedPiRobot:
    """Simulates Pi 5 audio + Gemini Live turns for GUI testing."""

    def __init__(self, state: DisplayState):
        self.state = state
        self.running = True

    def stop(self):
        self.running = False

    def _sleep(self, seconds: float, speaking: bool = False):
        end = time.time() + seconds
        while self.running and time.time() < end:
            if speaking:
                t = time.time()
                lvl = 0.25 + 0.55 * abs(math.sin(t * 7.5) * math.cos(t * 3.1))
                self.state.set_audio_level(lvl)
            else:
                self.state.set_audio_level(0.04)
            time.sleep(0.04)

    def _stream_text(self, speaker: str, full_text: str, speaking: bool):
        words = full_text.split()
        for w in words:
            if not self.running:
                return
            self.state.append_transcript(speaker, w)
            self._sleep(0.14 if speaking else 0.18, speaking=speaking)
        self.state.end_turn()

    def run_sync(self):
        script = [
            ("Niiyah", "Hi, it's me, Nia! Welcome to our AI and Science Exhibition, HAFA 2.0!", True),
            ("You", "Hi Niiyah, can you explain how a Raspberry Pi 5 controls servo motors?", False),
            ("Niiyah", "Great question! A Raspberry Pi 5 can send PWM signals through a PCA9685 driver board over I2C to move up to 16 servos smoothly.", True),
            ("You", "Can you also speak in Tamil or Hindi?", False),
            ("Niiyah", "Yes! I can understand and reply in English, Hindi, Tamil, Malayalam, and Marathi.", True),
        ]
        while self.running:
            self.state.set_status("CONNECTING")
            self._sleep(1.5, speaking=False)
            for speaker, line, is_robot in script:
                if not self.running:
                    return
                self.state.set_status("SPEAKING" if is_robot else "LISTENING")
                self._stream_text(speaker, line, speaking=is_robot)
                self.state.set_status("LISTENING")
                self._sleep(1.2, speaking=False)


# =========================================================
# PYGAME REACTIVE DISPLAY
# =========================================================

def run_display(state: DisplayState, windowed: bool = False, sim_mode: bool = False):
    pygame.display.init()
    pygame.font.init()
    pygame.display.set_caption("Niiyah — Educational Robot")

    if windowed:
        screen = pygame.display.set_mode((1024, 600), pygame.RESIZABLE)
    else:
        screen = pygame.display.set_mode((0, 0), pygame.FULLSCREEN)

    clock = pygame.time.Clock()
    title_font = pygame.font.SysFont("dejavusans", 24, bold=True)
    badge_font = pygame.font.SysFont("dejavusans", 18, bold=True)
    msg_font = pygame.font.SysFont("dejavusans", 22)
    hint_font = pygame.font.SysFont("dejavusans", 14)

    bars = [0.08] * 24
    running = True

    while running:
        for event in pygame.event.get():
            if event.type == pygame.QUIT:
                running = False
            elif event.type == pygame.KEYDOWN:
                if event.key in (pygame.K_ESCAPE, pygame.K_q):
                    running = False
                elif event.key == pygame.K_F11:
                    windowed = not windowed
                    if windowed:
                        screen = pygame.display.set_mode((1024, 600), pygame.RESIZABLE)
                    else:
                        screen = pygame.display.set_mode((0, 0), pygame.FULLSCREEN)

        w, h = screen.get_size()
        status, level, messages, error_text = state.snapshot()
        t = time.time()

        # Background
        screen.fill((11, 16, 26))

        # Status colors
        if status == "SPEAKING":
            accent = (56, 239, 178)
            glow = (20, 110, 90)
            label = "NIIYAH SPEAKING"
        elif status == "LISTENING":
            accent = (72, 187, 255)
            glow = (20, 75, 130)
            label = "LISTENING"
        elif status == "ERROR":
            accent = (255, 92, 92)
            glow = (110, 25, 35)
            label = "LIVE ERROR"
        else:
            accent = (255, 196, 70)
            glow = (110, 80, 20)
            label = "CONNECTING..."

        # Top reactive face / orb area
        orb_cx = w // 2
        orb_cy = int(h * 0.27)
        base_r = max(55, min(w, h) // 7)
        pulse = math.sin(t * 3.0) * 4.0 + level * (base_r * 0.55)

        pygame.draw.circle(screen, glow, (orb_cx, orb_cy), int(base_r + pulse + 18), 3)
        pygame.draw.circle(screen, accent, (orb_cx, orb_cy), int(base_r + pulse * 0.6), 4)
        pygame.draw.circle(screen, (18, 28, 44), (orb_cx, orb_cy), int(base_r * 0.88))

        # Reactive robot eyes
        eye_dx = int(base_r * 0.34)
        eye_y = orb_cy - int(base_r * 0.14)
        blink = 0.15 if (int(t * 2.5) % 11 == 0 and (t * 2.5) % 1 < 0.15) else 1.0
        eye_h = max(3, int(base_r * 0.22 * blink))
        eye_w = max(8, int(base_r * 0.16))
        pygame.draw.ellipse(screen, accent, (orb_cx - eye_dx - eye_w // 2, eye_y - eye_h // 2, eye_w, eye_h))
        pygame.draw.ellipse(screen, accent, (orb_cx + eye_dx - eye_w // 2, eye_y - eye_h // 2, eye_w, eye_h))

        # Reactive mouth / audio equalizer bars inside orb
        num_bars = 9
        bar_w = max(4, int(base_r * 0.08))
        bar_gap = max(3, int(base_r * 0.05))
        total_bw = num_bars * bar_w + (num_bars - 1) * bar_gap
        start_bx = orb_cx - total_bw // 2
        mouth_y = orb_cy + int(base_r * 0.28)
        for i in range(num_bars):
            wave = abs(math.sin(t * 8.0 + i * 0.65))
            target = 0.12 + level * (0.35 + 0.65 * wave)
            bars[i] = bars[i] * 0.55 + target * 0.45
            bh = max(4, int(bars[i] * base_r * 0.45))
            bx = start_bx + i * (bar_w + bar_gap)
            pygame.draw.rect(screen, accent, (bx, mouth_y - bh // 2, bar_w, bh), border_radius=3)

        # Header & status pill
        header_txt = "NIIYAH  |  HAFA 2.0  [PI 5 SIM]" if sim_mode else "NIIYAH  |  HAFA 2.0"
        header = title_font.render(header_txt, True, (226, 234, 246))
        screen.blit(header, (32, 22))

        badge_surf = badge_font.render(label, True, accent)
        screen.blit(badge_surf, (w - badge_surf.get_width() - 32, 26))

        # Conversation text box
        box_x = 36
        box_y = int(h * 0.50)
        box_w = w - 72
        box_h = h - box_y - 40
        pygame.draw.rect(screen, (18, 25, 39), (box_x, box_y, box_w, box_h), border_radius=16)
        pygame.draw.rect(screen, (36, 49, 74), (box_x, box_y, box_w, box_h), 2, border_radius=16)

        if status == "ERROR" and error_text:
            err_lines = wrap_text(error_text, msg_font, box_w - 48)
            y_cursor = box_y + 24
            for line in err_lines[:4]:
                surf = msg_font.render(line, True, (255, 130, 130))
                screen.blit(surf, (box_x + 24, y_cursor))
                y_cursor += msg_font.get_linesize() + 4
        else:
            # Render latest messages from bottom up so newest text is always visible
            rendered_blocks = []
            max_text_w = box_w - 48
            for speaker, text in messages:
                color = (120, 210, 255) if speaker == "You" else (110, 245, 195)
                lines = wrap_text(f"{speaker}: {text}", msg_font, max_text_w)
                rendered_blocks.append((color, lines))

            y_bottom = box_y + box_h - 18
            line_h = msg_font.get_linesize() + 3
            for color, lines in reversed(rendered_blocks):
                block_h = len(lines) * line_h + 10
                if y_bottom - block_h < box_y + 12:
                    break
                y_cursor = y_bottom - len(lines) * line_h
                for line in lines:
                    surf = msg_font.render(line, True, color)
                    screen.blit(surf, (box_x + 24, y_cursor))
                    y_cursor += line_h
                y_bottom -= block_h

        hint = hint_font.render("F11: Fullscreen  |  Q / Esc: Quit", True, (110, 125, 150))
        screen.blit(hint, (36, h - 26))

        pygame.display.flip()
        clock.tick(30)

    pygame.quit()

def main():
    parser = argparse.ArgumentParser(description="Niiyah educational voice robot")
    parser.add_argument("--windowed", action="store_true", help="Start live mode in a window")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--sim", action="store_true", help="Run the offline display simulator")
    mode.add_argument("--check-audio", action="store_true", help="Open the default microphone and speaker")
    mode.add_argument("--check-api", action="store_true", help="Request a short Gemini Live audio response")
    args = parser.parse_args()

    state = DisplayState()
    if args.sim:
        sim = SimulatedPiRobot(state)
        worker = threading.Thread(target=sim.run_sync, daemon=True)
        worker.start()
        try:
            run_display(state, windowed=True, sim_mode=True)
        finally:
            sim.stop()
            worker.join(timeout=2)
        return

    if args.check_audio:
        import pyaudio

        try:
            with ExitStack() as stack:
                pya = pyaudio.PyAudio()
                stack.callback(pya.terminate)
                open_audio(pya, pyaudio, stack)
        except OSError as error:
            parser.exit(1, f"Audio check failed: {error}\n")
        print("Audio check passed. Confirm routing with a recording and playback test.")
        return

    from dotenv import load_dotenv

    load_dotenv(PROJECT_DIR / ".env", interpolate=False)
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key or api_key == "paste_your_key_here":
        parser.exit(2, "Set GEMINI_API_KEY in the project .env file. See README.md.\n")
    model = os.environ.get("GEMINI_MODEL", "").strip() or DEFAULT_MODEL

    from google import genai
    from google.genai import types

    client = genai.Client(api_key=api_key, vertexai=False, http_options={"api_version": "v1beta"})
    with closing(client):
        if args.check_api:
            async def probe():
                async with client.aio:
                    await check_api(client, model, types)

            try:
                asyncio.run(probe())
            except Exception as error:
                parser.exit(1, f"Gemini Live check failed: {safe_error(error, api_key)}\n")
            print(f"Gemini Live check passed. {model} returned audio.")
            return

        import pyaudio

        loop = asyncio.new_event_loop()
        live_task = loop.create_task(run_live(state, client, model, types, pyaudio, api_key))

        def robot_thread():
            try:
                try:
                    loop.run_until_complete(live_task)
                except asyncio.CancelledError:
                    pass
                finally:
                    loop.run_until_complete(loop.shutdown_asyncgens())
                    loop.run_until_complete(loop.shutdown_default_executor())
            finally:
                loop.close()

        worker = threading.Thread(target=robot_thread)
        worker.start()
        try:
            run_display(state, windowed=args.windowed)
        finally:
            loop.call_soon_threadsafe(live_task.cancel)
            worker.join()


if __name__ == "__main__":
    main()
