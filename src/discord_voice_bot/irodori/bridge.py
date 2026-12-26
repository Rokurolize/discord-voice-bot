"""HTTP bridge that serves an Irodori-TTS install through the VOICEVOX API subset the bot speaks.

This file is run *by the Irodori install's own Python* (a Windows interpreter when the
install lives on a Windows drive), not by the bot's environment. Its module-level imports
must therefore stay within the standard library; torch and the Irodori runtime are imported
only once the server is running.

Endpoints:
    GET  /version      200 once the model can synthesize, 503 while it is loading
    GET  /speakers     voices, in the VOICEVOX response shape
    POST /audio_query  ?text=&speaker=  -> query JSON
    POST /synthesis    ?speaker=, body: query JSON -> 16-bit mono WAV
"""

import argparse
import importlib
import io
import json
import os
import re
import sys
import tempfile
import threading
import time
import traceback
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, NamedTuple, cast, override
from urllib.parse import parse_qs, urlsplit


class Voice(NamedTuple):
    """A selectable voice: its ID on the wire, the caption it is designed from and its anchor line.

    The anchor is spoken once; the result is the speaker reference for everything after. Its
    delivery carries over to every message, so a bland anchor gives a flat voice.
    """

    speaker_id: int
    caption: str
    anchor: str


_PLAIN_ANCHOR = "こんにちは。今日はいい天気ですね。みなさんのメッセージを、順番に読み上げていきます。"
_LIVELY_ANCHOR = "みんな、おまたせ！今日もいーっぱいお話ししようね！え、ほんとに？やったあ、すっごくうれしい！"

# IDs stay clear of the VOICEVOX (small) and AivisSpeech (>= 100000) ranges.
VOICES: dict[str, Voice] = {
    "normal": Voice(90001, "アニメのヒロインのような、明るく元気で表情豊かな若い女性の声。高めで張りがあり、よく通る声ではきはきと話す。", _LIVELY_ANCHOR),
    "calm": Voice(90002, "落ち着いた、柔らかい大人の女性の声", _PLAIN_ANCHOR),
    "male": Voice(90003, "落ち着いた低めの声の男性", _PLAIN_ANCHOR),
    "boy": Voice(90004, "元気で明るい少年の声", _PLAIN_ANCHOR),
    "actress": Voice(90005, "プロの女性声優によるスタジオ収録のアニメ演技。クリアで艶のある高音質な声、豊かな抑揚と強い発声。", _LIVELY_ANCHOR),
    "genki": Voice(90006, "元気いっぱいのアニメ声の少女。高く透き通った声で、抑揚が大きく、感情豊かに楽しそうに話す。", _LIVELY_ANCHOR),
    "moe": Voice(90007, "かわいらしく甘いアニメ声の少女。高くて明るく、鼻にかかった声で生き生きと話す。", _LIVELY_ANCHOR),
}
# Voice cloned from the reference audio given with --ref-wav.
REFERENCE_VOICE_NAME = "reference"
REFERENCE_VOICE_ID = 90099

# One generation is limited to the model's training clip length, so longer text is split.
MAX_SEGMENT_CHARS = 100
SEGMENT_PAUSE_SECONDS = 0.15
SEED = 0


def split_text(text: str, limit: int = MAX_SEGMENT_CHARS) -> list[str]:
    """Split text into segments of at most ``limit`` characters, preferring sentence ends, then commas."""
    segments: list[str] = []
    current = ""
    for sentence in re.findall(r"[^。！？!?\n]*[。！？!?\n]+|[^。！？!?\n]+", text):
        parts = [sentence] if len(sentence) <= limit else re.findall(r"[^、,\s]*[、,\s]+|[^、,\s]+", sentence)
        for part in parts:
            if len(current) + len(part) > limit:
                segments.append(current)
                current = ""
            while len(part) > limit:
                segments.append(part[:limit])
                part = part[limit:]
            current += part
    segments.append(current)
    return [s.strip() for s in segments if s.strip()]


def encode_wav(pcm: bytes, sample_rate: int) -> bytes:
    """Wrap 16-bit mono PCM in a WAV container."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(pcm)
    return buffer.getvalue()


class IrodoriSynthesizer:
    """Owns the loaded Irodori runtime. ``synthesize`` calls are serialized."""

    def __init__(self, install_dir: Path, *, steps: int, decoder: str, precision: str, ref_wav: str | None) -> None:
        """Remember the settings; nothing is loaded until ``load``."""
        super().__init__()
        self._install_dir = install_dir
        self._steps = steps
        self._decoder = decoder
        self._precision = precision
        self._designs = {voice.speaker_id: voice for voice in VOICES.values()}
        self._references: dict[int, str] = {REFERENCE_VOICE_ID: ref_wav} if ref_wav else {}
        self._anchor_dir = tempfile.TemporaryDirectory(prefix="irodori-voices-")
        self._lock = threading.Lock()
        self._torch: Any = None
        self._runtime_module: Any = None
        self._runtime: Any = None
        self.ready = False

    @property
    def voices(self) -> dict[str, int]:
        """Voice name to speaker ID, for the voices this process can produce."""
        voices = {name: voice.speaker_id for name, voice in VOICES.items()}
        if REFERENCE_VOICE_ID in self._references:
            voices[REFERENCE_VOICE_NAME] = REFERENCE_VOICE_ID
        return voices

    def load(self) -> None:
        """Import the install's runtime, load the model and speak once to warm it up."""
        sys.path.insert(0, str(self._install_dir))
        os.chdir(self._install_dir)
        self._torch = importlib.import_module("torch")
        self._runtime_module = importlib.import_module("irodori_tts.inference_runtime")
        self._cast_weights_before_gpu()
        pdd_runtime: Any = importlib.import_module("pdd_runtime")
        self._runtime = pdd_runtime.load_pdd_runtime(steps=self._steps, decoder_variant=self._decoder, precision=self._precision)
        _ = self.synthesize("準備ができました。", VOICES["normal"].speaker_id)
        self.ready = True

    def _cast_weights_before_gpu(self) -> None:
        """Make the runtime cast weights to the target precision on the CPU, then upload them.

        Upstream uploads the fp32 checkpoint (4.5 GB) and casts it on the GPU, which runs out
        of memory next to other GPU programs although the bf16 model itself fits.
        """
        module = self._runtime_module
        move_module = module.move_module
        cpu = self._torch.device("cpu")

        def cast_then_move(model: Any, *, device: Any, dtype: Any) -> Any:
            return move_module(move_module(model, device=cpu, dtype=dtype), device=device, dtype=dtype)

        module.move_module = cast_then_move

    def _generate(self, text: str, **conditions: Any) -> Any:
        """Run one generation and return the result (``audio`` is (1, samples))."""
        return self._runtime.synthesize(self._runtime_module.SamplingRequest(text=text, seed=SEED, **conditions))

    def _reference_for(self, speaker_id: int) -> str:
        """Return the reference WAV of a voice, designing it from its caption on first use.

        A caption alone gives a somewhat different speaker for every text. Conditioning on one
        fixed recording keeps the voice the same from message to message.
        """
        reference = self._references.get(speaker_id)
        if reference is None:
            voice = self._designs[speaker_id]
            result = self._generate(voice.anchor, voice_caption=voice.caption)
            reference = str(Path(self._anchor_dir.name) / f"{speaker_id}.wav")
            _ = Path(reference).write_bytes(encode_wav(self._to_pcm(result.audio, 1.0), int(result.sample_rate)))
            self._references[speaker_id] = reference
        return reference

    def _to_pcm(self, audio: Any, volume: float) -> bytes:
        """Convert a float waveform to 16-bit little-endian PCM."""
        samples = (audio.detach().float().cpu().mean(dim=0) * volume).clamp(-1.0, 1.0)
        return (samples * 32767.0).round().to(self._torch.int16).numpy().tobytes()

    def synthesize(self, text: str, speaker_id: int, *, speed: float = 1.0, volume: float = 1.0) -> bytes:
        """Return ``text`` spoken by ``speaker_id`` as WAV bytes at the model's sample rate."""
        segments = split_text(text)
        if not segments:
            raise ValueError("text is empty")
        with self._lock:
            reference = self._reference_for(speaker_id)
            pcm: list[bytes] = []
            sample_rate = 0
            for segment in segments:
                result = self._generate(segment, ref_wav=reference, duration_scale=1.0 / speed)
                sample_rate = int(result.sample_rate)
                pcm.append(self._to_pcm(result.audio, volume))
        pause = bytes(2 * int(sample_rate * SEGMENT_PAUSE_SECONDS))
        return encode_wav(pause.join(pcm), sample_rate)


class BridgeServer(ThreadingHTTPServer):
    """HTTP server that hands requests to one synthesizer."""

    daemon_threads = True

    def __init__(self, address: tuple[str, int], synthesizer: IrodoriSynthesizer) -> None:
        """Bind ``address`` and serve ``synthesizer``."""
        super().__init__(address, BridgeHandler)
        self.synthesizer = synthesizer


class BridgeHandler(BaseHTTPRequestHandler):
    """Implements the VOICEVOX endpoints listed in the module docstring."""

    @property
    def _synthesizer(self) -> IrodoriSynthesizer:
        return cast(BridgeServer, self.server).synthesizer

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            _ = self.wfile.write(body)
        except ConnectionError:
            print("client disconnected before the response was sent", flush=True)

    def _send_json(self, status: int, payload: Any) -> None:
        self._send(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json")

    def _parse_speaker(self, params: dict[str, list[str]]) -> int:
        """Return the requested speaker ID; raises ValueError unless it is an available voice."""
        raw = params.get("speaker", [""])[0]
        if not raw.isdecimal() or int(raw) not in self._synthesizer.voices.values():
            raise ValueError(f"unknown speaker {raw!r}")
        return int(raw)

    def do_GET(self) -> None:
        """Serve /version and /speakers."""
        path = urlsplit(self.path).path
        if path == "/version":
            if self._synthesizer.ready:
                self._send_json(200, "irodori-bridge")
            else:
                self._send_json(503, {"detail": "model is loading"})
        elif path == "/speakers":
            self._send_json(200, [{"name": name, "styles": [{"name": name, "id": sid}]} for name, sid in self._synthesizer.voices.items()])
        else:
            self._send_json(404, {"detail": "not found"})

    def do_POST(self) -> None:
        """Serve /audio_query and /synthesis."""
        url = urlsplit(self.path)
        params = parse_qs(url.query)
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if url.path not in ("/audio_query", "/synthesis"):
            self._send_json(404, {"detail": "not found"})
            return
        if not self._synthesizer.ready:
            self._send_json(503, {"detail": "model is loading"})
            return
        try:
            speaker_id = self._parse_speaker(params)
            if url.path == "/audio_query":
                self._send_json(200, {"text": params.get("text", [""])[0], "speedScale": 1.0, "volumeScale": 1.0})
                return
            query: Any = json.loads(body)
            text = str(query["text"])
            speed = min(max(float(query.get("speedScale", 1.0)), 0.5), 2.0)
            volume = min(max(float(query.get("volumeScale", 1.0)), 0.0), 1.0)
            if not text.strip():
                raise ValueError("text is empty")
        except (ValueError, KeyError, TypeError, AttributeError) as e:
            self._send_json(422, {"detail": f"{type(e).__name__}: {e}"})
            return
        try:
            started = time.perf_counter()
            wav = self._synthesizer.synthesize(text, speaker_id, speed=speed, volume=volume)
            print(f"synthesized {len(text)} chars, {len(wav)} bytes in {time.perf_counter() - started:.2f}s", flush=True)
        except Exception as e:
            traceback.print_exc()
            self._send_json(500, {"detail": f"{type(e).__name__}: {e}"})
            return
        self._send(200, wav, "audio/wav")

    @override
    def log_message(self, format: str, *args: Any) -> None:
        """Drop per-request access logs; synthesis and errors are printed explicitly."""


def _exit_when_stdin_closes() -> None:
    """End the process when the bot does, however it ends, so the GPU memory is released.

    The pipe is moved off the stdin handle first. On Windows, a DLL being loaded queries the
    stdin handle, and that query blocks for as long as another thread is reading from it, so
    importing torch would hang forever.
    """
    lifeline = os.dup(0)
    devnull = os.open(os.devnull, os.O_RDONLY)
    _ = os.dup2(devnull, 0)
    os.close(devnull)

    def wait_for_eof() -> None:
        while os.read(lifeline, 1024):
            pass
        os._exit(0)

    threading.Thread(target=wait_for_eof, daemon=True).start()


def main() -> None:
    """Start serving immediately, then load the model."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    _ = parser.add_argument("--install-dir", type=Path, required=True, help="Irodori-TTS checkout containing pdd_runtime.py")
    _ = parser.add_argument("--host", default="127.0.0.1")
    _ = parser.add_argument("--port", type=int, default=50121)
    _ = parser.add_argument("--ref-wav", default=None, help=f"reference audio for the '{REFERENCE_VOICE_NAME}' voice")
    _ = parser.add_argument("--steps", type=int, choices=[2, 4], default=4)
    _ = parser.add_argument("--decoder", choices=["w768-48k", "w384-48k", "original"], default="w768-48k")
    _ = parser.add_argument("--precision", choices=["bf16", "fp32"], default="bf16")
    _ = parser.add_argument("--exit-on-stdin-close", action="store_true", help="stop when the launching process goes away")
    args = parser.parse_args()

    install_dir = args.install_dir.resolve()
    if not (install_dir / "pdd_runtime.py").is_file():
        parser.error(f"no pdd_runtime.py in {install_dir}")
    if args.ref_wav and not Path(args.ref_wav).is_file():
        parser.error(f"reference audio not found: {args.ref_wav}")

    if args.exit_on_stdin_close:
        _exit_when_stdin_closes()

    synthesizer = IrodoriSynthesizer(install_dir, steps=args.steps, decoder=args.decoder, precision=args.precision, ref_wav=args.ref_wav)
    server = BridgeServer((args.host, args.port), synthesizer)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"listening on http://{args.host}:{args.port}, loading model from {install_dir}", flush=True)
    started = time.perf_counter()
    synthesizer.load()
    print(f"model ready in {time.perf_counter() - started:.0f}s", flush=True)
    _ = threading.Event().wait()


if __name__ == "__main__":
    main()
