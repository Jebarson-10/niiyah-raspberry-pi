"""Select a working microphone and speaker through desktop audio or PortAudio."""

import ctypes as ct
import json
import subprocess
import sys
from contextlib import ExitStack

INPUT_RATE = 16000
OUTPUT_RATE = 24000
CHUNK_SIZE = 1024

# Public PulseAudio API constants for signed little-endian PCM and stream direction.
PA_SAMPLE_S16LE = 3
PA_STREAM_PLAYBACK = 1
PA_STREAM_RECORD = 2
PA_BUFFER_DEFAULT = 2**32 - 1


class SampleSpec(ct.Structure):
    _fields_ = [("format", ct.c_int), ("rate", ct.c_uint32), ("channels", ct.c_uint8)]


class BufferAttr(ct.Structure):
    _fields_ = [
        (name, ct.c_uint32)
        for name in ("maxlength", "tlength", "prebuf", "minreq", "fragsize")
    ]


class PulseAudio:
    """Use the PulseAudio protocol exposed by PipeWire on Raspberry Pi OS."""

    def __init__(self):
        self.library = ct.CDLL("libpulse-simple.so.0")
        self.errors = ct.CDLL("libpulse.so.0")
        self.errors.pa_strerror.argtypes = [ct.c_int]
        self.errors.pa_strerror.restype = ct.c_char_p
        error_pointer = ct.POINTER(ct.c_int)
        self.library.pa_simple_new.argtypes = [
            ct.c_char_p, ct.c_char_p, ct.c_int, ct.c_char_p, ct.c_char_p,
            ct.POINTER(SampleSpec), ct.c_void_p, ct.POINTER(BufferAttr), error_pointer,
        ]
        self.library.pa_simple_new.restype = ct.c_void_p
        for function in (self.library.pa_simple_read, self.library.pa_simple_write):
            function.argtypes = [ct.c_void_p, ct.c_void_p, ct.c_size_t, error_pointer]
            function.restype = ct.c_int
        self.library.pa_simple_drain.argtypes = [ct.c_void_p, error_pointer]
        self.library.pa_simple_drain.restype = ct.c_int
        self.library.pa_simple_free.argtypes = [ct.c_void_p]
        self.library.pa_simple_free.restype = None

    def error(self, code):
        return OSError(self.errors.pa_strerror(code).decode(errors="replace"))

    def open(self, name, recording):
        rate = INPUT_RATE if recording else OUTPUT_RATE
        spec = SampleSpec(PA_SAMPLE_S16LE, rate, 1)
        # Keep capture and playback buffers short for a responsive conversation.
        attrs = BufferAttr(PA_BUFFER_DEFAULT, rate * 2 // 10, 0, PA_BUFFER_DEFAULT, CHUNK_SIZE * 2)
        error = ct.c_int()
        handle = self.library.pa_simple_new(
            None, b"Niiyah", PA_STREAM_RECORD if recording else PA_STREAM_PLAYBACK,
            name.encode(), b"Microphone" if recording else b"Speaker",
            ct.byref(spec), None, ct.byref(attrs), ct.byref(error),
        )
        if not handle:
            raise self.error(error.value)
        return PulseStream(self, handle)


class PulseStream:
    def __init__(self, audio, handle):
        self.audio = audio
        self.handle = handle

    def read(self, frames, exception_on_overflow=False):
        buffer = ct.create_string_buffer(frames * 2)
        error = ct.c_int()
        if self.audio.library.pa_simple_read(self.handle, buffer, len(buffer), ct.byref(error)) < 0:
            raise self.audio.error(error.value)
        return buffer.raw

    def write(self, data):
        error = ct.c_int()
        if self.audio.library.pa_simple_write(self.handle, data, len(data), ct.byref(error)) < 0:
            raise self.audio.error(error.value)

    def drain(self):
        error = ct.c_int()
        if self.audio.library.pa_simple_drain(self.handle, ct.byref(error)) < 0:
            raise self.audio.error(error.value)

    def close(self):
        self.audio.library.pa_simple_free(self.handle)


def pactl(*args):
    result = subprocess.run(
        ["pactl", *args], capture_output=True, encoding="utf-8", errors="replace", timeout=3,
    )
    if result.returncode:
        raise OSError(result.stderr.strip() or f"pactl exited with status {result.returncode}")
    return result.stdout.strip()


def desktop_candidates(devices, recording, default, target):
    devices = [
        device for device in devices
        if device.get("name") and device["name"] != "auto_null"
        and not device["name"].endswith(".monitor")
    ]
    if target:
        return [device for device in devices if device["name"] == target]

    def priority(device):
        name = device["name"]
        properties = device.get("properties") or {}
        if recording:
            preferred = properties.get("device.bus") == "usb" or name.startswith("alsa_input.usb-")
        else:
            preferred = properties.get("device.bus") == "bluetooth" or name.startswith(("bluez_output.", "bluez_sink."))
        return (not preferred, name != default)

    return sorted(devices, key=priority)


def open_desktop_device(server, stack, recording, target):
    kind = "source" if recording else "sink"
    devices = json.loads(pactl("--format=json", "list", f"{kind}s"))
    try:
        default = pactl(f"get-default-{kind}")
    except OSError:
        default = None
    failures = []
    for device in desktop_candidates(devices, recording, default, target):
        name = device["name"]
        try:
            stream = server.open(name, recording)
        except OSError as error:
            failures.append(f"{name}: {error}")
            continue
        stack.callback(stream.close)
        return stream, device.get("description") or name

    label = "microphone" if recording else "speaker"
    details = "; ".join(failures) or (f"{target} is unavailable" if target else "no devices found")
    raise OSError(f"No usable desktop {label}: {details}")


def open_portaudio_device(pya, pyaudio, stack, recording):
    capability = "maxInputChannels" if recording else "maxOutputChannels"
    try:
        default = (
            pya.get_default_input_device_info() if recording else pya.get_default_output_device_info()
        )
    except OSError:
        default = None

    devices = [pya.get_device_info_by_index(index) for index in range(pya.get_device_count())]
    devices = [device for device in devices if device[capability] > 0]
    if default:
        devices.sort(key=lambda device: device["index"] != default["index"])

    failures = []
    for device in devices:
        name = device["name"]
        if name.lower().endswith(".monitor"):
            continue
        rates = (INPUT_RATE, int(device["defaultSampleRate"])) if recording else (OUTPUT_RATE,)
        direction = {"input": True, "input_device_index": device["index"]} if recording else {
            "output": True, "output_device_index": device["index"],
        }
        for rate in dict.fromkeys(rates):
            try:
                stream = pya.open(
                    format=pyaudio.paInt16, channels=1, rate=rate,
                    frames_per_buffer=CHUNK_SIZE, **direction,
                )
            except OSError as error:
                failures.append(f"{name} ({rate} Hz): {error}")
                continue
            stack.callback(stream.close)
            return stream, name, rate

    label = "microphone" if recording else "speaker"
    raise OSError(f"No usable PortAudio {label}: " + ("; ".join(failures) or "no devices found"))


def open_audio(stack, mic_target=None, speaker_target=None):
    desktop = None
    desktop_error = None
    if sys.platform.startswith("linux"):
        try:
            desktop = PulseAudio()
        except OSError as error:
            desktop_error = error

    pya = None

    def select(recording, target):
        nonlocal pya
        label = "Microphone" if recording else "Speaker"
        error = desktop_error
        if desktop:
            try:
                stream, name = open_desktop_device(desktop, stack, recording, target)
            except (OSError, subprocess.SubprocessError, ValueError) as failure:
                error = failure
            else:
                rate = INPUT_RATE if recording else OUTPUT_RATE
                print(f"{label}: {name} ({rate} Hz, desktop audio)")
                return stream, rate

        if target:
            raise OSError(f"Could not select {label.lower()} {target}: {error}") from error

        try:
            import pyaudio

            if pya is None:
                pya = pyaudio.PyAudio()
                stack.callback(pya.terminate)
            stream, name, rate = open_portaudio_device(pya, pyaudio, stack, recording)
        except (OSError, ImportError) as failure:
            if error:
                raise OSError(f"{label}: {error}. PortAudio fallback failed: {failure}") from failure
            raise OSError(f"{label}: {failure}") from failure
        print(f"{label}: {name} ({rate} Hz, PortAudio)")
        return stream, rate

    microphone, input_rate = select(True, mic_target)
    speaker, _ = select(False, speaker_target)
    return microphone, speaker, input_rate
