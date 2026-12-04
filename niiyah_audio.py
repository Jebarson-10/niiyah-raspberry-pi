"""Select a working microphone and speaker through desktop audio or PortAudio."""

import ctypes as ct
import json
import socket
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
        # Let the server prebuffer again after a gap between Gemini packets.
        # A zero prebuffer keeps the playback timeline moving during underruns.
        attrs = BufferAttr(
            PA_BUFFER_DEFAULT, rate * 2 // 3, PA_BUFFER_DEFAULT,
            PA_BUFFER_DEFAULT, CHUNK_SIZE * 2,
        )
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


DESKTOP_AUDIO_TIMEOUT = 4


def send_packet(sock, payload):
    sock.sendall(len(payload).to_bytes(4, "big") + payload)


def read_packet(reader):
    header = reader.read(4)
    if len(header) != 4:
        raise EOFError("desktop audio worker exited")
    length = int.from_bytes(header, "big")
    payload = reader.read(length)
    if len(payload) != length:
        raise EOFError("desktop audio worker sent an incomplete response")
    return payload


class DesktopAudio:
    """Keep blocking Linux audio calls in a process that can be restarted."""

    def open(self, name, recording):
        return DesktopStream(name, recording)


class DesktopStream:
    def __init__(self, name, recording):
        self.label = "microphone" if recording else "speaker"
        self.sock, worker_sock = socket.socketpair()
        self.sock.settimeout(DESKTOP_AUDIO_TIMEOUT)
        self.reader = self.sock.makefile("rb")
        self.process = None
        try:
            with worker_sock:
                fd = worker_sock.fileno()
                self.process = subprocess.Popen(
                    [sys.executable, __file__, "--pulse-worker", str(fd), name, self.label],
                    pass_fds=(fd,),
                )
            self.response()
        except (OSError, EOFError) as error:
            self.close()
            raise OSError(f"Could not open desktop {self.label}: {error}") from error

    def response(self):
        reply = read_packet(self.reader)
        if not reply or reply[0] != 0:
            raise OSError(reply[1:].decode(errors="replace") or "Audio worker failed")
        return reply[1:]

    def request(self, action, payload):
        try:
            send_packet(self.sock, payload)
            return self.response()
        except (OSError, EOFError) as error:
            self.close()
            if isinstance(error, TimeoutError):
                raise OSError(f"Desktop {self.label} timed out while {action}; reopening audio.") from error
            raise OSError(f"Desktop {self.label} failed while {action}: {error}") from error

    def read(self, frames, exception_on_overflow=False):
        return self.request("reading", b"R" + frames.to_bytes(4, "big"))

    def write(self, data):
        # Apply the stall deadline to 100 ms of PCM at a time. A large model
        # response can legitimately take several seconds to play.
        block_bytes = OUTPUT_RATE * 2 // 10
        for start in range(0, len(data), block_bytes):
            self.request("playing", b"W" + data[start:start + block_bytes])

    def drain(self):
        self.request("finishing playback", b"D")

    def abort(self):
        # The request thread owns the socket. Killing its peer wakes any blocked call.
        process = self.process
        if process is not None and process.poll() is None:
            process.kill()

    def close(self):
        if self.process is not None:
            if self.process.poll() is None:
                self.process.kill()
            self.process.wait()
            self.process = None
        self.reader.close()
        self.sock.close()


def pulse_worker(fd, name, recording):
    with socket.socket(fileno=fd) as sock, sock.makefile("rb") as reader, ExitStack() as stack:
        try:
            stream = PulseAudio().open(name, recording)
            stack.callback(stream.close)
            send_packet(sock, b"\0")
            while True:
                request = read_packet(reader)
                command, data = request[:1], request[1:]
                if command == b"R":
                    send_packet(sock, b"\0" + stream.read(int.from_bytes(data, "big")))
                    continue
                if command == b"W":
                    stream.write(data)
                elif command == b"D":
                    stream.drain()
                else:
                    raise OSError("Unknown audio worker request")
                send_packet(sock, b"\0")
        except EOFError:
            pass
        except OSError as error:
            try:
                send_packet(sock, b"\1" + str(error).encode())
            except OSError:
                pass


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
    desktop = DesktopAudio() if sys.platform.startswith("linux") else None

    pya = None

    def select(recording, target):
        nonlocal pya
        label = "Microphone" if recording else "Speaker"
        error = None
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


if __name__ == "__main__" and sys.argv[1:2] == ["--pulse-worker"]:
    pulse_worker(int(sys.argv[2]), sys.argv[3], sys.argv[4] == "microphone")
