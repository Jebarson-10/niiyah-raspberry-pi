"""Offline detection of Hi Nia / Hey Nia, followed by one spoken question."""

import os
from array import array
from collections import deque
from pathlib import Path

ROOT = Path(__file__).resolve().parent


class WakeListener:
    def __init__(self, model=None, *, stop=False):
        from pocketsphinx import Decoder

        model = model or Path("/usr/share/pocketsphinx/model/en-us/en-us")
        if not model.is_dir():
            from pocketsphinx import get_model_path
            model = Path(get_model_path()) / "en-us" / "en-us"

        config = Decoder.default_config()
        config.set_string("-hmm", str(model))
        config.set_string("-dict", str(ROOT / "wake.dict"))
        config.set_string("-lm", None)
        config.set_string("-kws", str(ROOT / ("stop.keywords" if stop else "wake.keywords")))
        config.set_string("-logfn", os.devnull)
        self.decoder = Decoder(config)
        self.min_frames = 15 if stop else 42

    async def wait_keyword(self, read, rate, level, enabled=None):
        # Convert standby audio to the acoustic model's 16 kHz sample rate.
        # Gemini receives the question at the microphone's original rate.
        phase = 0
        noise = 0.008
        self.decoder.start_utt()
        try:
            while True:
                active = enabled is None or enabled.is_set()
                data = await read()
                if not active:
                    continue
                if rate == 16000:
                    pcm = data
                else:
                    samples = array("h")
                    for sample in array("h", data):
                        phase += 16000
                        while phase >= rate:
                            samples.append(sample)
                            phase -= rate
                    pcm = samples.tobytes()
                self.decoder.process_raw(pcm, False, False)
                # Reject very short matches such as the name spoken on its own.
                if self.decoder.hyp() and any(
                    part.end_frame - part.start_frame >= self.min_frames for part in self.decoder.seg()
                ):
                    break
                noise = 0.97 * noise + 0.03 * min(level(data), 0.12)
        finally:
            self.decoder.end_utt()

        return noise

    async def question(self, state, read, rate, level):
        state.set_status("STANDBY")
        noise = await self.wait_keyword(read, rate, level)
        state.set_status("LISTENING")
        threshold = max(0.012, noise * 2.2)
        pre_roll = deque()
        buffered = elapsed = quiet = 0
        question = bytearray()
        while elapsed < rate * 35:
            data = await read()
            frames = len(data) // 2
            elapsed += frames
            volume = level(data)
            state.set_audio_level(volume)
            if not question:
                pre_roll.append(data)
                buffered += frames
                while buffered > rate // 3 and len(pre_roll) > 1:
                    buffered -= len(pre_roll.popleft()) // 2
                if volume >= threshold:
                    question.extend(b"".join(pre_roll))
                elif elapsed >= rate * 8:
                    return None
            else:
                question.extend(data)
                quiet = quiet + frames if volume < threshold else 0
                if quiet >= rate * 1.2:
                    break
        return bytes(question) or None
