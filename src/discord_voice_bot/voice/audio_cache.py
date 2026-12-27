"""In-memory reuse of synthesized audio."""

from collections import OrderedDict
from typing import NamedTuple

DEFAULT_MAX_BYTES = 100 * 1024 * 1024


class AudioKey(NamedTuple):
    """Everything that varies the audio within one bot process; speed and volume are fixed by the config."""

    text: str
    speaker_id: int | None
    engine_name: str | None


class AudioCache:
    """Least-recently-used cache of WAV data, bounded by its total size."""

    def __init__(self, max_bytes: int = DEFAULT_MAX_BYTES) -> None:
        """Create an empty cache holding at most ``max_bytes`` of audio."""
        super().__init__()
        self._max_bytes = max_bytes
        self._total_bytes = 0
        self._entries: OrderedDict[AudioKey, bytes] = OrderedDict()

    def get(self, key: AudioKey) -> bytes | None:
        """Return the audio for ``key`` and mark it as recently used."""
        audio = self._entries.get(key)
        if audio is not None:
            self._entries.move_to_end(key)
        return audio

    def put(self, key: AudioKey, audio: bytes) -> None:
        """Store ``audio``, evicting the least recently used entries to stay within the limit."""
        self._total_bytes -= len(self._entries.pop(key, b""))
        if len(audio) > self._max_bytes:
            return
        self._entries[key] = audio
        self._total_bytes += len(audio)
        while self._total_bytes > self._max_bytes:
            _, evicted = self._entries.popitem(last=False)
            self._total_bytes -= len(evicted)
