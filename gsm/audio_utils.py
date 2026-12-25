"""
Audio preparation utilities for SIMCom A76XX voice-call playback.

For remote playback during a voice call the module expects a WAV file with
PCM 8000 Hz, 16-bit, mono.  Standard-library conversion handles WAV sources
of any sample rate / channel count; ffmpeg or GStreamer are used as an
optional fallback for non-WAV sources (mp3, amr, ...).
"""
import array
import os
import re
import shutil
import subprocess
import sys
import tempfile
import wave

TARGET_RATE = 8000
TARGET_CHANNELS = 1
TARGET_WIDTH = 2  # bytes (16-bit PCM)
MAX_AUDIO_FILE_SIZE_BYTES = 3 * 1024 * 1024


def validate_audio_size(size: int) -> None:
    if size > MAX_AUDIO_FILE_SIZE_BYTES:
        raise ValueError(
            f"Audio file exceeds the 3 MiB limit "
            f"({size} bytes; maximum {MAX_AUDIO_FILE_SIZE_BYTES} bytes)")


def _decode_raw_to_mono16(raw: bytes, nch: int, width: int) -> array.array:
    """Decode PCM bytes of any common width/channel count to mono int16."""
    if nch < 1 or width < 1:
        raise ValueError("Invalid WAV format")
    if width == 2:
        a = array.array("h")
        a.frombytes(raw[: len(raw) // 2 * 2])
        if sys.byteorder != "little":
            a.byteswap()
        if nch == 1:
            return a
        count = len(a) // nch
        mono = array.array("h", [0]) * count
        if nch == 2:
            for i in range(count):
                mono[i] = (a[2 * i] + a[2 * i + 1]) // 2
        else:
            for i in range(count):
                base = i * nch
                total = 0
                for c in range(nch):
                    total += a[base + c]
                mono[i] = total // nch
        return mono
    if width == 1:
        count = len(raw) // nch
        mono = array.array("h", [0]) * count
        for i in range(count):
            base = i * nch
            total = 0
            for c in range(nch):
                total += raw[base + c] - 128
            mono[i] = int((total / nch) * 256)
        return mono
    if width == 3:
        count = len(raw) // (3 * nch)
        mono = array.array("h", [0]) * count
        for i in range(count):
            base = i * 3 * nch
            total = 0
            for c in range(nch):
                o = base + 3 * c
                v = raw[o] | (raw[o + 1] << 8) | (raw[o + 2] << 16)
                if v & 0x800000:
                    v -= 0x1000000
                total += v >> 8
            mono[i] = max(-32768, min(32767, total // nch))
        return mono
    if width == 4:
        a = array.array("i")
        a.frombytes(raw[: len(raw) // 4 * 4])
        if sys.byteorder != "little":
            a.byteswap()
        count = len(a) // nch
        mono = array.array("h", [0]) * count
        for i in range(count):
            base = i * nch
            total = 0
            for c in range(nch):
                total += a[base + c]
            mono[i] = max(-32768, min(32767, (total // nch) >> 16))
        return mono
    raise ValueError(f"Unsupported PCM sample width: {width} bytes")


def _resample_mono16(mono: array.array, src_rate: int) -> array.array:
    if src_rate == TARGET_RATE or len(mono) < 2:
        return mono
    ratio = src_rate / float(TARGET_RATE)
    out_len = max(1, int(round(len(mono) / ratio)))
    out = array.array("h", [0]) * out_len
    last = len(mono) - 1
    for i in range(out_len):
        pos = i * ratio
        idx = int(pos)
        if idx >= last:
            out[i] = mono[last]
        else:
            frac = pos - idx
            s0 = mono[idx]
            s1 = mono[idx + 1]
            v = int(round(s0 + (s1 - s0) * frac))
            out[i] = -32768 if v < -32768 else (32767 if v > 32767 else v)
    return out


def _write_wav(path: str, mono: array.array) -> None:
    data = mono
    if sys.byteorder != "little":
        data = array.array("h", mono)
        data.byteswap()
    with wave.open(path, "wb") as w:
        w.setnchannels(TARGET_CHANNELS)
        w.setsampwidth(TARGET_WIDTH)
        w.setframerate(TARGET_RATE)
        w.writeframes(data.tobytes())


def _read_wav(path: str):
    with wave.open(path, "rb") as w:
        params = {
            "channels": w.getnchannels(),
            "width": w.getsampwidth(),
            "rate": w.getframerate(),
            "frames": w.getnframes(),
            "comptype": w.getcomptype(),
        }
        raw = w.readframes(params["frames"])
    return params, raw


def _convert_external(src_path: str, dst_path: str) -> bool:
    """Convert any audio file to 8 kHz/16-bit/mono WAV with ffmpeg or GStreamer."""
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg:
        try:
            subprocess.run(
                [ffmpeg, "-y", "-loglevel", "error", "-i", src_path,
                 "-ac", "1", "-ar", str(TARGET_RATE), "-sample_fmt", "s16",
                 "-acodec", "pcm_s16le", dst_path],
                check=True, timeout=120,
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            )
            return os.path.isfile(dst_path) and os.path.getsize(dst_path) > 44
        except Exception:
            pass
    gst = shutil.which("gst-launch-1.0")
    if gst:
        try:
            subprocess.run(
                [gst, "-q", "filesrc", f"location={src_path}", "!", "decodebin",
                 "!", "audioconvert", "!", "audioresample",
                 "!", "audio/x-raw,format=S16LE,channels=1,rate=8000",
                 "!", "wavenc", "!", "filesink", f"location={dst_path}"],
                check=True, timeout=120,
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            )
            return os.path.isfile(dst_path) and os.path.getsize(dst_path) > 44
        except Exception:
            pass
    return False


def prepare_audio_file(src_path: str, dst_path: str = None) -> dict:
    """
    Prepare a file for playback during a voice call.

    Returns a dict with:
      path, name, duration, rate, channels, width, size, converted, source
    Raises ValueError on unsupported/corrupt input.
    """
    if not os.path.isfile(src_path):
        raise ValueError(f"File not found: {src_path}")

    src_name = os.path.basename(src_path)
    ext = os.path.splitext(src_path)[1].lower()
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", os.path.splitext(src_name)[0]).strip("._") or "audio"
    if not dst_path:
        dst_path = os.path.join(tempfile.gettempdir(), f"gsm_audio_{stem}_8k.wav")

    # 1. Fast path: WAV convertible with the standard library.
    if ext == ".wav":
        try:
            params, raw = _read_wav(src_path)
            if params["comptype"] != "NONE":
                raise ValueError("compressed WAV")
            if (params["channels"] == TARGET_CHANNELS
                    and params["width"] == TARGET_WIDTH
                    and params["rate"] == TARGET_RATE):
                return {
                    "path": src_path,
                    "name": src_name,
                    "duration": params["frames"] / float(params["rate"]),
                    "rate": params["rate"],
                    "channels": params["channels"],
                    "width": params["width"],
                    "size": os.path.getsize(src_path),
                    "converted": False,
                    "source": src_path,
                }
            mono = _decode_raw_to_mono16(raw, params["channels"], params["width"])
            mono = _resample_mono16(mono, params["rate"])
            _write_wav(dst_path, mono)
            return {
                "path": dst_path,
                "name": os.path.basename(dst_path),
                "duration": len(mono) / float(TARGET_RATE),
                "rate": TARGET_RATE,
                "channels": TARGET_CHANNELS,
                "width": TARGET_WIDTH,
                "size": os.path.getsize(dst_path),
                "converted": True,
                "source": src_path,
            }
        except Exception as wav_err:
            # Fall through to external decoder for compressed/odd WAVs.
            if not _convert_external(src_path, dst_path):
                raise ValueError(f"Cannot convert WAV file: {wav_err}")

    # 2. Non-WAV (or WAV failed above): try ffmpeg / GStreamer.
    elif not _convert_external(src_path, dst_path):
        raise ValueError(
            "Only WAV files can be converted internally. "
            "Install ffmpeg or GStreamer to use MP3/AMR/other formats."
        )

    params, raw = _read_wav(dst_path)
    if (params["comptype"] != "NONE" or params["channels"] != TARGET_CHANNELS
            or params["width"] != TARGET_WIDTH or params["rate"] != TARGET_RATE):
        raise ValueError("External converter produced unexpected audio format")
    return {
        "path": dst_path,
        "name": os.path.basename(dst_path),
        "duration": params["frames"] / float(params["rate"]),
        "rate": params["rate"],
        "channels": params["channels"],
        "width": params["width"],
        "size": os.path.getsize(dst_path),
        "converted": True,
        "source": src_path,
    }
