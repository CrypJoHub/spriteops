"""Server TTS: Microsoft Edge neural voice (Jenny young, soft) with disk cache.
Text is sent to Microsoft's speech service; no account/key. Browser fallback
in the client covers outages."""
import asyncio, hashlib, importlib.util, os, re, threading, time
from pathlib import Path

VOICE = os.environ.get("SPRITEOPS_TTS_VOICE", "en-US-JennyNeural")
# Sethman picked Jenny young 2026-12-28 (younger feminine, soft):
# -10% rate, +2Hz pitch. Emily -12%/-2Hz stays in the picker as previous.
RATE = os.environ.get("SPRITEOPS_TTS_RATE", "-10%")
PITCH = os.environ.get("SPRITEOPS_TTS_PITCH", "+2Hz")
_lock = threading.Lock()
# Jenny is the picked voice; if Edge closes on her (seen live 2026-12-27
# with Emily, close 1006 after ~17s) fall back instead of going silent,
# and skip the failing voice for 10 minutes so replies stay fast.
FALLBACKS = ["en-US-AvaMultilingualNeural", "en-IE-EmilyNeural"]
# Soft voice picker (Sethman asked for something soft, 2026-12-28).
# id -> (edge voice, rate, pitch). Allowlist only; unknown id = default.
VOICES = {
    "emma-young": ("en-US-EmmaMultilingualNeural", "-10%", "+2Hz"),
    "jenny-young": ("en-US-JennyNeural", "-10%", "+2Hz"),
    "molly-young": ("en-NZ-MollyNeural", "-10%", "+2Hz"),
    "luna-young": ("en-SG-LunaNeural", "-10%", "+2Hz"),
    "rosa-young": ("en-PH-RosaNeural", "-10%", "+2Hz"),
    "ezinne-young": ("en-NG-EzinneNeural", "-10%", "+2Hz"),
    "leah-young": ("en-ZA-LeahNeural", "-10%", "+2Hz"),
    "emily-current": ("en-IE-EmilyNeural", "-12%", "-2Hz"),
    "ava-soft": ("en-US-AvaMultilingualNeural", "-18%", "-4Hz"),
    "emily-softer": ("en-IE-EmilyNeural", "-18%", "-4Hz"),
    "clara-soft": ("en-CA-ClaraNeural", "-15%", "-2Hz"),
    "natasha-soft": ("en-AU-NatashaNeural", "-15%", "-2Hz"),
    "libby-soft": ("en-GB-LibbyNeural", "-15%", "-2Hz"),
    "hollie-soft": ("en-GB-HollieNeural", "-15%", "-2Hz"),
    "michelle-soft": ("en-US-MichelleNeural", "-15%", "-2Hz"),
}
def configured():
    """True when the Edge TTS client is installed; synthesis itself is
    member-gated at the HTTP layer and verified separately."""
    return importlib.util.find_spec("edge_tts") is not None

def resolve_voice(voice_id):
    return VOICES.get(str(voice_id or ""), (VOICE, RATE, PITCH))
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

def _cache_path(voice, text, rate=None, pitch=None):
    key = hashlib.sha256(f"{voice}|{rate or RATE}|{pitch or PITCH}|{text}".encode()).hexdigest()
    return cache_dir() / f"{key}.mp3"

def _synth_voice(text, voice, rate=None, pitch=None):
    import edge_tts  # installed on the Sprite (pip --user)
    async def run():
        chunks = []
        async for msg in edge_tts.Communicate(text, voice, rate=rate or RATE, pitch=pitch or PITCH, proxy=os.environ.get("https_proxy") or os.environ.get("HTTPS_PROXY")).stream():
            if msg["type"] == "audio": chunks.append(msg["data"])
        return b"".join(chunks)
    # Hard cap: a hung/closing Edge connection must never mute her.
    audio = asyncio.run(asyncio.wait_for(run(), timeout=12))
    if len(audio) < 1000: raise RuntimeError("TTS returned no audio")
    return audio

def synthesize(text, voice_id=None):
    """Return (mp3_bytes, cache_hit). Raises only if every voice fails."""
    global LAST_VOICE
    text = clean(text)
    if not text: raise ValueError("empty text")
    picked, rate, pitch = resolve_voice(voice_id)
    voices = [picked] + [v for v in FALLBACKS if v != picked]
    now = time.time()
    ordered = [v for v in voices if _failed_until.get(v, 0) <= now] or voices
    # Any cached voice beats a fresh synthesis wait, even one whose
    # synthesis recently failed (the cache needs no network).
    for voice in voices:
        path = _cache_path(voice, text, rate, pitch)
        if path.is_file() and path.stat().st_size >= 1000:
            LAST_VOICE = voice
            return path.read_bytes(), True
    errors = []
    if True:  # no global lock: one slow synthesis must not block other replies
        for voice in ordered:
            path = _cache_path(voice, text, rate, pitch)
            if path.is_file() and path.stat().st_size >= 1000:
                LAST_VOICE = voice
                return path.read_bytes(), True
            try:
                audio = _synth_voice(text, voice, rate, pitch)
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
