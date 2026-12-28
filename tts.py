"""Server TTS: Microsoft Edge neural voice (Emily, calm) with disk cache.
Text is sent to Microsoft's speech service; no account/key. Browser fallback
in the client covers outages."""
import asyncio, hashlib, os, re, threading, time
from pathlib import Path

VOICE = os.environ.get("SPRITEOPS_TTS_VOICE", "en-IE-EmilyNeural")
# Sethman picked Emily at -12% (calm, unrushed); +18% matched the Muse
# reference duration but he flagged it too fast 2026-12-27, so back to -12%.
RATE = os.environ.get("SPRITEOPS_TTS_RATE", "-12%")
PITCH = os.environ.get("SPRITEOPS_TTS_PITCH", "-2Hz")
_lock = threading.Lock()
# Emily is the picked voice; if Edge closes on her (seen live 2026-12-27,
# close 1006 after ~17s) fall back to Jenny/Ava instead of going silent,
# and skip the failing voice for 10 minutes so replies stay fast.
FALLBACKS = ["en-US-JennyNeural", "en-US-AvaNeural"]
_failed_until = {}
LAST_VOICE = VOICE

def clean(text):
    text = re.sub(r"https?://\S+", "", str(text or ""))
    text = re.sub(r"[*_`#>\[\]]", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:700]

def cache_dir():
    base = Path(os.environ.get("SPRITEOPS_DATA", Path(__file__).resolve().parent.parent / "data"))
    d = base / "tts-cache"; d.mkdir(parents=True, exist_ok=True); return d

def _cache_path(voice, text):
    key = hashlib.sha256(f"{voice}|{RATE}|{PITCH}|{text}".encode()).hexdigest()
    return cache_dir() / f"{key}.mp3"

def _synth_voice(text, voice):
    import edge_tts  # installed on the Sprite (pip --user)
    async def run():
        chunks = []
        async for msg in edge_tts.Communicate(text, voice, rate=RATE, pitch=PITCH, proxy=os.environ.get("https_proxy") or os.environ.get("HTTPS_PROXY")).stream():
            if msg["type"] == "audio": chunks.append(msg["data"])
        return b"".join(chunks)
    # Hard cap: a hung/closing Edge connection must never mute her.
    audio = asyncio.run(asyncio.wait_for(run(), timeout=12))
    if len(audio) < 1000: raise RuntimeError("TTS returned no audio")
    return audio

def synthesize(text):
    """Return (mp3_bytes, cache_hit). Raises only if every voice fails."""
    global LAST_VOICE
    text = clean(text)
    if not text: raise ValueError("empty text")
    voices = [VOICE] + [v for v in FALLBACKS if v != VOICE]
    now = time.time()
    ordered = [v for v in voices if _failed_until.get(v, 0) <= now] or voices
    # Any cached voice beats a fresh synthesis wait.
    for voice in ordered:
        path = _cache_path(voice, text)
        if path.is_file() and path.stat().st_size > 1000:
            LAST_VOICE = voice
            return path.read_bytes(), True
    errors = []
    if True:  # no global lock: one slow synthesis must not block other replies
        for voice in ordered:
            path = _cache_path(voice, text)
            if path.is_file() and path.stat().st_size > 1000:
                LAST_VOICE = voice
                return path.read_bytes(), True
            try:
                audio = _synth_voice(text, voice)
            except Exception as e:
                _failed_until[voice] = time.time() + 600
                errors.append(f"{voice}: {e}")
                continue
            tmp = path.with_suffix(f".{threading.get_ident()}.tmp"); tmp.write_bytes(audio); tmp.replace(path)
            files = sorted(cache_dir().glob("*.mp3"), key=lambda p: p.stat().st_mtime)
            for old in files[:-200]:
                try: old.unlink()
                except OSError: pass
            LAST_VOICE = voice
            return audio, False
    raise RuntimeError("; ".join(errors) or "TTS unavailable")
