#!/usr/bin/env python3
"""
claude-voice: TTS with karaoke-style word highlighting for Claude Code.

The other half of Claude Code's voice mode. You talk to Claude,
Claude talks back — local by default, cloud voices when you want them.

Providers:
    kokoro       Local, free, no API key (Kokoro 82M, runs on CPU)
    system       Your OS voice (macOS `say` / espeak) — zero install
    openai       OpenAI TTS (gpt-4o-mini-tts / tts-1)
    elevenlabs   ElevenLabs — with true word-level karaoke timestamps
    grok         xAI Grok TTS (api.x.ai)
    custom       Any OpenAI-compatible /audio/speech endpoint

Commands:
    claude-voice setup              Install hooks + /voice slash command
    claude-voice on | off | toggle  Enable / disable speech globally
    claude-voice mute | unmute      Mute / unmute this terminal only
    claude-voice status             Show current state
    claude-voice provider <name>    Switch TTS provider
    claude-voice voice <name>       Set voice for current provider
    claude-voice voices [provider]  List voices
    claude-voice key <provider> <k> Store an API key
    claude-voice speed <x>          Playback speed (e.g. 1.2)
    claude-voice volume <x>         Volume 0.0 - 1.0
    claude-voice theme <name>       UI theme (aurora/ember/violet/mint/mono)
    claude-voice clip               Speak the clipboard (bind to a hotkey)
    claude-voice summary on | off   Speak only Claude's summary line
    claude-voice history on | off   Opt in/out of private response history
    claude-voice history [count]    List recent saved responses
    claude-voice replay [n]         Replay a saved response (1 = latest)
    claude-voice seek <seconds>     Seek within the latest synthesized audio
    claude-voice playpause          Pause or resume latest synthesized audio
    claude-voice daemon-status      Show warm-daemon state
    claude-voice daemon-stop        Stop the daemon
    claude-voice demo               Run a polished demo
    claude-voice benchmark          Measure latency stats
    claude-voice doctor             Diagnose install problems
    claude-voice uninstall          Remove hooks + slash command
    claude-voice "some text"        Speak arbitrary text
"""
import argparse
import base64
import fcntl
import io
import json
import math
import os
import re
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import termios
import threading
import time
import tty
import urllib.error
import urllib.request
import warnings
import wave

warnings.filterwarnings("ignore")
os.environ["TOKENIZERS_PARALLELISM"] = "false"

try:
    import numpy as np
except ImportError:
    np = None

try:
    import sounddevice as sd
except (ImportError, OSError):
    # PortAudio may be absent on headless hosts; keep NumPy for mocked tests.
    sd = None

VERSION = "0.3.0"

# ── defaults ──
SAMPLE_RATE = 24000
WINDOW = 8
MIN_CHARS = 30
MAX_CHARS = 8000
DONE_PAUSE = 0.5

# Summary mode: Claude ends each reply with one line that starts with this
# marker, and the Stop hook speaks only that line.
SUMMARY_MARKER = "🔊"
SUMMARY_INSTRUCTION = (
    f"claude-voice summary mode is on. End your reply with one line that starts with "
    f"{SUMMARY_MARKER} followed by a spoken summary of one or two plain sentences: what you did "
    "or found, and anything the user must decide. Text to speech reads that line aloud, so "
    "write no code, paths, URLs or markdown on it."
)
CONFIG_PATH = os.path.expanduser("~/.config/claude-voice/config.json")
ELEVEN_CACHE_PATH = os.path.expanduser("~/.config/claude-voice/elevenlabs_voices.json")
SETTINGS_PATH = os.path.expanduser("~/.claude/settings.json")
COMMAND_PATH = os.path.expanduser("~/.claude/commands/voice.md")
SCRIPT_PATH = os.path.abspath(__file__)

# ── daemon / runtime state ──
RUNTIME_DIR = os.path.expanduser("~/.cache/claude-voice")
SOCK_PATH = os.path.join(RUNTIME_DIR, "daemon.sock")
PID_PATH = os.path.join(RUNTIME_DIR, "daemon.pid")
LOG_PATH = os.path.join(RUNTIME_DIR, "daemon.log")
HISTORY_PATH = os.path.join(RUNTIME_DIR, "history.jsonl")
HISTORY_MAX_ENTRIES = 200
SESSIONS_PATH = os.path.join(RUNTIME_DIR, "sessions.json")
SESSION_TTL = 7 * 86400               # forget per-session overrides after a week
DAEMON_IDLE_TIMEOUT = 1800            # seconds before idle daemon exits
DAEMON_SPAWN_WAIT = 15                # max seconds to wait for cold-spawned daemon
ACTIVE_TTY_STALE = 600                # claim auto-expires after 10 min

# ── dev pronunciation fixes (local engines only — cloud models handle these) ──
PRONOUNCE = {
    "CLI": "C L I",
    "API": "A P I",
    "GPU": "G P U",
    "CPU": "C P U",
    "TUI": "T U I",
    "MCP": "M C P",
    "LLM": "L L M",
    "TTS": "T T S",
    "STT": "S T T",
    "SSH": "S S H",
    "SQL": "sequel",
    "YAML": "yaml",
    "JSON": "jason",
    "PyPI": "pie pee eye",
    "npm": "N P M",
    "vs.": "versus",
    "kwargs": "keyword args",
    "stdout": "standard out",
    "stderr": "standard error",
    "stdin": "standard in",
    "async": "a-sink",
    "sudo": "sue-doo",
    "nginx": "engine-x",
    "kubectl": "kube-control",
    "wget": "w-get",
}

# ── themes ──
THEMES = {
    "aurora": {"accent": (120, 200, 255), "near": (80, 150, 210), "spoken": (65, 65, 85),
               "label": (110, 110, 140), "bar_empty": (40, 40, 55)},
    "ember":  {"accent": (255, 170, 90), "near": (205, 120, 60), "spoken": (85, 65, 55),
               "label": (140, 115, 95), "bar_empty": (55, 42, 35)},
    "violet": {"accent": (195, 145, 255), "near": (140, 100, 205), "spoken": (75, 65, 95),
               "label": (125, 110, 150), "bar_empty": (45, 38, 60)},
    "mint":   {"accent": (110, 235, 185), "near": (70, 175, 140), "spoken": (60, 85, 75),
               "label": (100, 140, 125), "bar_empty": (35, 52, 45)},
    "mono":   {"accent": (235, 235, 235), "near": (170, 170, 170), "spoken": (85, 85, 85),
               "label": (130, 130, 130), "bar_empty": (55, 55, 55)},
}

PROVIDER_COLORS = {
    "kokoro":     (195, 145, 255),
    "system":     (160, 160, 175),
    "openai":     (110, 230, 190),
    "elevenlabs": (255, 150, 80),
    "grok":       (240, 100, 100),
    "custom":     (120, 200, 255),
}

# ── ANSI (theme-dependent globals set by set_theme) ──
RESET = "\033[0m"
DIM = "\033[2m"
BOLD = "\033[1m"
UNDERLINE = "\033[4m"
HIDE_CURSOR = "\033[?25l"
SHOW_CURSOR = "\033[?25h"
GREEN = "\033[38;2;100;220;100m"
RED = "\033[38;2;220;80;80m"
YELLOW = "\033[38;2;230;200;90m"


def _rgb(c):
    return f"\033[38;2;{c[0]};{c[1]};{c[2]}m"


HIGHLIGHT = NEAR = SPOKEN = LABEL = BAR_FILL = BAR_EMPTY = ACCENT = CYAN = ""


def set_theme(name: str):
    global HIGHLIGHT, NEAR, SPOKEN, LABEL, BAR_FILL, BAR_EMPTY, ACCENT, CYAN
    t = THEMES.get(name, THEMES["aurora"])
    ACCENT = _rgb(t["accent"])
    HIGHLIGHT = "\033[1m" + ACCENT
    NEAR = _rgb(t["near"])
    SPOKEN = _rgb(t["spoken"])
    LABEL = _rgb(t["label"])
    BAR_FILL = ACCENT
    BAR_EMPTY = _rgb(t["bar_empty"])
    CYAN = ACCENT


set_theme("aurora")

# ── voice catalogs ──
KOKORO_VOICES = {
    "af_heart": "American female, warm & expressive",
    "af_nova": "American female, clear & professional",
    "af_alloy": "American female, smooth & neutral",
    "af_sky": "American female, bright",
    "am_adam": "American male, natural",
    "am_fenrir": "American male, deep & strong",
    "am_michael": "American male, casual",
    "am_onyx": "American male, smooth & confident",
    "bm_george": "British male, polished",
    "bm_daniel": "British male, warm",
    "bf_emma": "British female, clear",
    "bf_isabella": "British female, elegant",
}

OPENAI_VOICES = {
    "marin": "female, natural & warm (newest)",
    "cedar": "male, natural & grounded (newest)",
    "nova": "female, bright & friendly",
    "shimmer": "female, soft",
    "coral": "female, upbeat",
    "sage": "female, calm",
    "alloy": "neutral, balanced",
    "ash": "male, warm",
    "ballad": "male, expressive",
    "echo": "male, steady",
    "fable": "British, storyteller",
    "onyx": "male, deep",
    "verse": "male, versatile",
}

GROK_VOICES = {
    "eve": "female, expressive (default)",
    "ara": "female, warm",
    "leo": "male, confident",
    "rex": "male, deep",
    "sal": "neutral, smooth",
}

# Well-known ElevenLabs premade voices (name → voice_id). Any other name is
# resolved live against your account's voice list; raw voice IDs also work.
ELEVEN_KNOWN = {
    "rachel": "21m00Tcm4TlvDq8ikWAM",
    "sarah": "EXAVITQu4vr4xnSDxMaL",
    "domi": "AZnzlk1XvdvUeBnXmlld",
    "elli": "MF3mGyEYCF7xYWbV9V6O",
    "antoni": "ErXwobaYiN019PkySvjV",
    "josh": "TxGEqnHWrfWFTfGW9XjX",
    "adam": "pNInz6obpgDQGcFmaJgB",
    "sam": "yoZ06aMxZJJ28mfd3POQ",
}

ENV_KEYS = {
    "openai": ["OPENAI_API_KEY"],
    "elevenlabs": ["ELEVENLABS_API_KEY", "XI_API_KEY"],
    "grok": ["XAI_API_KEY", "GROK_API_KEY"],
    "custom": ["CUSTOM_TTS_API_KEY"],
}

DEMO_TEXT = (
    "Done. Both repos pushed to GitHub with clean commit history. "
    "The TUI now supports search by company name, color-coded scores, "
    "and one-key status shortcuts. Eighteen new jobs matched your profile "
    "since the last scan. Three are above the ninety score threshold."
)

BENCHMARK_SENTENCES = [
    "Commit pushed.",
    "The function has been refactored to reduce complexity and improve readability.",
    "I've analyzed the codebase and identified three potential memory leaks in the connection pooling layer. The first is in the retry handler where connections aren't released on timeout. The second is a reference cycle between the cache and the session manager. The third is more subtle.",
]

_pipe = None
_tty = None
_interrupted = False
_config = None
_tty_fd = None
_old_term = None

# Daemon-only: serialize playback and track idle time for the idle-timeout exit.
_playback_lock = threading.Lock()
_daemon_idle_t0: float = 0.0

# Multi-terminal routing: which tty currently owns the voice, when it claimed,
# and a per-tty deny-list for the explicit-mute toggle.
_active_tty: str | None = None
_active_tty_t: float = 0.0
_muted_ttys: set[str] = set()

# The whole cleaned text of the last hook reply per tty, for `/voice more`.
# Memory only: replies can hold private project context.
_last_full_text: dict[str, str] = {}

# Current or most recent Player, kept so the daemon can pause, resume and
# seek within the last message.
_player = None
_synthesis_lock = threading.Lock()
_speaking_tty: str | None = None


class ProviderError(Exception):
    pass


def _require_audio():
    if np is None or sd is None:
        raise ProviderError(
            "numpy/sounddevice not installed in this Python. "
            "Run: pip install sounddevice numpy   (and `pip install kokoro` for the local voice)"
        )


# ── config ──

def _harden_history_storage() -> None:
    """Repair permissions left by early history prototypes, if present."""
    try:
        if os.path.isdir(RUNTIME_DIR):
            os.chmod(RUNTIME_DIR, 0o700)
        if os.path.exists(HISTORY_PATH):
            os.chmod(HISTORY_PATH, 0o600)
    except OSError:
        # A later history read/write will surface a usable diagnostic without
        # making every status/config command fail on an inaccessible cache.
        pass


def default_config() -> dict:
    return {
        "enabled": True,
        "provider": "kokoro",
        "voices": {
            "kokoro": "af_heart",
            "system": "",
            "openai": "marin",
            "elevenlabs": "rachel",
            "grok": "eve",
            "custom": "alloy",
        },
        "speed": 1.0,
        "volume": 1.0,
        "theme": "aurora",
        "chime": True,
        "announce_project": False,
        # Spoken responses may contain private project context. Persistence is
        # intentionally opt-in, even though the file is local and mode 0600.
        "history_enabled": False,
        # Speak only the summary line Claude is asked to write (see
        # SUMMARY_INSTRUCTION); `/voice more` reads the whole reply.
        "summary_mode": False,
        "use_daemon": True,
        "min_chars": MIN_CHARS,
        "max_chars": MAX_CHARS,
        "window": WINDOW,
        "done_pause": DONE_PAUSE,
        "keys": {},
        "openai_model": "gpt-4o-mini-tts",
        "elevenlabs_model": "eleven_turbo_v2_5",
        "grok_language": "en",
        "custom": {"base_url": "", "model": "tts-1"},
        # Karaoke rendering into the Claude Code terminal. Off by default: the
        # hook writes from outside Claude Code's TUI and corrupts its display.
        "hook_karaoke": False,
        # Whether a Claude Code session speaks when no project or session rule
        # matches it. Project rules key on a directory path (longest prefix
        # wins) and may set "enabled", "voice" and "provider".
        "default_enabled": True,
        "projects": {},
        # Pause speech when a prompt is submitted: "same" = only speech from
        # that prompt's terminal, "any" = any session, "off" = never.
        "pause_on_prompt": "same",
        # Extra term -> spoken form entries, merged over the built-in PRONOUNCE
        # table. Values may be plain respellings or Kokoro "[term](/IPA/)".
        "pronunciations": {},
    }


def load_config() -> dict:
    global _config
    if _config is not None:
        return _config
    _harden_history_storage()
    cfg = default_config()
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH) as f:
                user = json.load(f)
            for k, v in user.items():
                if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                    cfg[k].update(v)
                else:
                    cfg[k] = v
            # migrate v0.1 config: top-level "voice" was the kokoro voice
            if "voice" in user and "voices" not in user:
                cfg["voices"]["kokoro"] = user["voice"]
        except (json.JSONDecodeError, OSError):
            pass
    _config = cfg
    set_theme(cfg.get("theme", "aurora"))
    return _config


def reload_config() -> dict:
    """Force a fresh read — the daemon calls this so config edits made after
    daemon start (provider switches, speed changes) still apply."""
    global _config
    _config = None
    return load_config()


def save_config(cfg: dict):
    global _config
    os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
    cfg = {k: v for k, v in cfg.items() if k != "voice"}
    with open(CONFIG_PATH, "w") as f:
        json.dump(cfg, f, indent=2)
    try:
        os.chmod(CONFIG_PATH, 0o600)  # config may hold API keys
    except OSError:
        pass
    _config = cfg


def get_key(cfg: dict, provider: str) -> str:
    key = (cfg.get("keys") or {}).get(provider, "")
    if key:
        return key
    for env in ENV_KEYS.get(provider, []):
        if os.environ.get(env):
            return os.environ[env]
    return ""


def current_voice(cfg: dict, provider: str) -> str:
    return (cfg.get("voices") or {}).get(provider) or default_config()["voices"].get(provider, "")


# ── terminal ──

def _restore_terminal():
    global _old_term, _tty_fd
    if _old_term is not None and _tty_fd is not None:
        try:
            termios.tcsetattr(_tty_fd, termios.TCSADRAIN, _old_term)
        except (termios.error, OSError):
            pass
        _old_term = None


def _clear_ui(t):
    t.write("\r\033[K\033[1A\033[K\033[1A\033[K")
    t.write(SHOW_CURSOR)
    t.flush()


def _handle_signal(sig, frame):
    global _interrupted
    _interrupted = True
    if _player is not None:
        _player.stop()
    if sd is not None:
        sd.stop()
    _restore_terminal()
    if _tty:
        _clear_ui(_tty)
    sys.exit(0)


signal.signal(signal.SIGINT, _handle_signal)
signal.signal(signal.SIGTERM, _handle_signal)


def get_tty(tty_path: str = "/dev/tty"):
    """Open a writable tty for karaoke rendering.

    `tty_path` defaults to the controlling terminal of the current process.
    The daemon passes the client's tty path here so output lands in the
    user's terminal, not the daemon's (detached) one.
    """
    global _tty
    try:
        _tty = open(tty_path, "w")
    except OSError:
        _tty = sys.stderr
    return _tty


def term_width(t) -> int:
    try:
        return os.get_terminal_size(t.fileno()).columns
    except (OSError, ValueError):
        try:
            return shutil.get_terminal_size().columns
        except Exception:
            return 100


def visible_len(s: str) -> int:
    return len(re.sub(r"\033\[[0-9;]*m", "", s))


def _start_keypress_listener(tty_path: str = "/dev/tty"):
    """Background thread: any keypress sets _interrupted and stops audio.

    `tty_path` lets the daemon listen on the client's terminal rather than
    its own (the daemon has no controlling tty when detached).
    """
    global _tty_fd, _old_term

    def _listen():
        global _interrupted, _tty_fd, _old_term
        fd = None
        try:
            fd = os.open(tty_path, os.O_RDONLY)
            _tty_fd = fd
            _old_term = termios.tcgetattr(fd)
            tty.setraw(fd)
            while not _interrupted:
                ready, _, _ = select.select([fd], [], [], 0.1)
                if ready:
                    os.read(fd, 1)
                    _interrupted = True
                    if sd is not None:
                        sd.stop()
                    break
        except (OSError, termios.error):
            pass
        finally:
            _restore_terminal()
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass

    t = threading.Thread(target=_listen, daemon=True)
    t.start()
    return t


class Spinner:
    FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

    def __init__(self, out, text: str):
        self.out = out
        self.text = text
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        i = 0
        while not self._stop.is_set():
            frame = self.FRAMES[i % len(self.FRAMES)]
            self.out.write(f"\r\033[K  {ACCENT}{frame}{RESET} {LABEL}{self.text}{RESET}")
            self.out.flush()
            i += 1
            self._stop.wait(0.08)

    def start(self):
        self._thread.start()
        return self

    def stop(self):
        self._stop.set()
        self._thread.join(timeout=0.5)
        self.out.write("\r\033[K")
        self.out.flush()


# ── chimes ──

def _chime(f0: float, f1: float, amp: float):
    if np is None or sd is None:
        return
    sr = 44100
    t = np.linspace(0, 0.08, int(sr * 0.08), False)
    freq = np.linspace(f0, f1, len(t))
    tone = np.sin(2 * np.pi * freq * t) * amp
    fade = np.minimum(t / 0.02, 1.0) * np.minimum((0.08 - t) / 0.02, 1.0)
    tone *= fade
    sd.play(tone.astype(np.float32), samplerate=sr)
    sd.wait()


def play_chime_start():
    _chime(600, 900, 0.15)


def play_chime_end():
    _chime(900, 600, 0.12)


# ── streaming playback ──

PA_INVALID_SAMPLE_RATE = -9997  # PortAudio's paInvalidSampleRate


def _resample(audio, src: int, dst: int):
    """Linear resampling, enough for speech. Returns audio unchanged when src == dst."""
    if src == dst or not len(audio):
        return audio
    n = max(1, round(len(audio) * dst / src))
    return np.interp(np.arange(n) * (src / dst), np.arange(len(audio)), audio).astype(np.float32)


class Player:
    """Plays a buffer that keeps growing while synthesis runs.

    Playback starts as soon as the first sentence is appended instead of after
    the whole message. Pause, resume, seek and stop all move one sample cursor
    that the audio callback reads, so they work mid-synthesis too.
    """

    def __init__(self, rate: int = SAMPLE_RATE):
        self.rate = rate         # rate of the buffer and the output stream
        self._src_rate = rate    # rate the provider appends audio at
        self.paused = False
        self.stopped = False
        self.drained = threading.Event()
        self._buf = np.zeros(0, dtype=np.float32)
        self._pos = 0
        self._input_done = False
        self._stream = None
        self._lock = threading.Lock()

    @property
    def position(self) -> float:
        return self._pos / self.rate

    @property
    def duration(self) -> float:
        return len(self._buf) / self.rate

    @property
    def active(self) -> bool:
        return self._stream is not None and not self.paused and not self.stopped

    def append(self, audio, rate: int | None = None) -> None:
        audio = np.asarray(audio, dtype=np.float32).reshape(-1)
        with self._lock:
            if rate and not len(self._buf):
                self.rate = self._src_rate = rate
            audio = _resample(audio, self._src_rate, self.rate)
            self._buf = np.concatenate([self._buf, audio])
        if not self.stopped:
            self._ensure_stream()

    def finish_input(self) -> None:
        with self._lock:
            self._input_done = True
            if self._pos >= len(self._buf):
                self.drained.set()

    def pause(self) -> bool:
        with self._lock:
            if self.stopped or self.drained.is_set():
                return False
            self.paused = True
            return True

    def resume(self) -> None:
        """Continue from the cursor; restart from the top if it already finished."""
        with self._lock:
            if self.drained.is_set():
                self._pos = 0
                self.drained.clear()
            self.paused = False
            self.stopped = False
        self._ensure_stream()

    def seek(self, seconds: float) -> float:
        with self._lock:
            self._pos = int(max(0.0, min(seconds, self.duration)) * self.rate)
            self.drained.clear()
            self.paused = False
            self.stopped = False
        self._ensure_stream()
        return self.position

    def stop(self) -> None:
        with self._lock:
            self.stopped = True

    def _callback(self, outdata, frames, time_info, status):
        with self._lock:
            outdata.fill(0)
            if self.paused or self.stopped:
                return
            chunk = self._buf[self._pos:self._pos + frames]
            outdata[:len(chunk), 0] = chunk
            self._pos += len(chunk)
            if self._input_done and self._pos >= len(self._buf):
                self.drained.set()

    def _ensure_stream(self) -> None:
        with self._lock:
            if self._stream is not None or self.stopped:
                return
            # Resume/seek can arrive while the provider is still synthesizing.
            # The first nonempty chunk establishes its actual sample rate.
            if not len(self._buf):
                if self._input_done:
                    self.drained.set()
                return
            try:
                stream = self._open_stream()
            except sd.PortAudioError as e:
                # A raw ALSA device (HDMI, for example) takes only its own
                # rates, such as 44100 and 48000, not espeak's 22050.
                if e.args[1:2] != (PA_INVALID_SAMPLE_RATE,):
                    raise
                self._convert_buffer(int(sd.query_devices(kind="output")["default_samplerate"]))
                stream = self._open_stream()
            self._stream = stream
        stream.start()
        threading.Thread(target=self._close_when_done, args=(stream,), daemon=True).start()

    def _open_stream(self):
        return sd.OutputStream(samplerate=self.rate, channels=1, dtype="float32",
                               callback=self._callback)

    def _convert_buffer(self, rate: int) -> None:
        """Resample the buffer to rate; later appends follow. Caller holds the lock.

        Runs only before the first stream opens, while the cursor is still 0.
        """
        self._buf = _resample(self._buf, self.rate, rate)
        self.rate = rate

    def _close_when_done(self, stream) -> None:
        # Paused streams stay open (emitting silence) so resume is instant.
        while True:
            time.sleep(0.05)
            with self._lock:
                if self.stopped or self.drained.is_set():
                    if self._stream is stream:
                        self._stream = None
                    stopped = self.stopped
                    break
        try:
            if stopped:
                stream.abort()
            else:
                stream.stop()  # lets queued buffers play out
            stream.close()
        except Exception:
            pass


# ── text processing ──

def is_mostly_code(text: str) -> bool:
    code_blocks = re.findall(r"```[\s\S]*?```", text)
    code_chars = sum(len(b) for b in code_blocks)
    return len(text) > 0 and (code_chars / len(text)) > 0.5


def _speak_inline_code(m: re.Match) -> str:
    # Short inline code is usually a name worth saying (a command, flag, path
    # or file; fix_pronunciation voices the syntax). Long spans are dropped.
    code = m.group(1).strip()
    return code if 0 < len(code) <= 60 else ""


def _speak_table_row(m: re.Match) -> str:
    cells = [c.strip() for c in m.group(1).split("|")]
    return ", ".join(c for c in cells if c) + "."


def clean_for_speech(text: str) -> str:
    text = re.sub(r"```[\s\S]*?```", "", text)
    text = re.sub(r"`([^`\n]+)`", _speak_inline_code, text)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = re.sub(r"https?://\S+", "", text)
    # Tables: drop the |---| rule, read each row as a comma-separated phrase.
    text = re.sub(r"^[ \t]*\|?([ \t]*:?-{2,}:?[ \t]*\|)+[ \t]*(:?-{2,}:?)?[ \t]*(\n|\Z)", "",
                  text, flags=re.MULTILINE)
    text = re.sub(r"^[ \t]*\|(.*)\|[ \t]*$", _speak_table_row, text, flags=re.MULTILINE)
    # Emphasis underscores disappear; snake_case is kept for the lexicon
    # (x86_64, io_uring) and split into words in fix_pronunciation.
    text = re.sub(r"(?<!\w)_+|_+(?!\w)", "", text)
    text = re.sub(r"^[ \t]*#+[ \t]*", "", text, flags=re.MULTILINE)  # headings, not C#
    text = re.sub(r"^[ \t]*>[ \t]?", "", text, flags=re.MULTILINE)   # quotes, not -> or =>
    text = re.sub(r"[*|]", "", text)
    text = re.sub(r"^\s*\d+\.\s+", "", text, flags=re.MULTILINE)
    text = re.sub(r"^\s*[-•]\s+", "", text, flags=re.MULTILINE)
    text = re.sub(r"\n{2,}", ". ", text)
    text = re.sub(r"\n", " ", text)
    text = re.sub(r"(?<!\S)-{2,}(?!\S)", " ", text)  # "--" as a dash, not --flags
    text = re.sub(r"\s{2,}", " ", text)
    return text.strip()


def split_summary(text: str) -> tuple[str, str]:
    """Split a reply into (spoken summary, rest of the reply).

    The summary is the last line outside code fences that starts with
    SUMMARY_MARKER, or "" when there is none. Every marker line is left out
    of the rest, so `/voice more` never reads the summary twice.
    """
    summary, kept, in_fence = "", [], False
    for line in text.splitlines():
        bare = line.strip().lstrip("*_> ")  # Claude sometimes bolds or quotes the line
        if bare.startswith("```"):
            in_fence = not in_fence
        elif not in_fence and bare.startswith(SUMMARY_MARKER):
            summary = bare[len(SUMMARY_MARKER):].strip(" :*_\ufe0f")
            continue
        kept.append(line)
    return summary, "\n".join(kept)


def first_paragraph(text: str) -> str:
    """The first block of prose in a reply, skipping fenced code and headings.

    Summary mode speaks this when Claude left out the summary line.
    """
    prose = re.sub(r"```[\s\S]*?```", "", text)
    for block in re.split(r"\n[ \t]*\n", prose):
        lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
        if lines and not all(ln.startswith("#") for ln in lines):
            return "\n".join(lines)
    return ""


def _clip_words(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit].rsplit(" ", 1)[0] + "..."


def hook_speech(text: str, cfg: dict, max_chars: int | None) -> tuple[str, str]:
    """Return (spoken, full) cleaned text for one Stop-hook reply.

    spoken is "" when the reply should stay silent. In summary mode, spoken
    is Claude's summary line, which always plays, or else the first
    paragraph. Otherwise spoken is the whole reply, and a reply that is
    mostly code stays silent. Without a summary line, a reply shorter than
    min_chars stays silent. full is always the whole reply, even when
    silent, for `/voice more`. max_chars None means no length limit.
    """
    summary, body = split_summary(text)
    summary = clean_for_speech(summary)  # a line of only a path or URL cleans to ""
    full = clean_for_speech(body)
    summary_mode = cfg.get("summary_mode", False)
    if summary_mode and summary:
        spoken = summary
    elif len(full) < cfg.get("min_chars", MIN_CHARS):
        spoken = ""
    elif summary_mode:
        spoken = clean_for_speech(first_paragraph(body))
    elif is_mostly_code(body):
        spoken = ""
    else:
        spoken = full
    if max_chars:
        spoken, full = _clip_words(spoken, max_chars), _clip_words(full, max_chars)
    return spoken, full


# Spoken forms for file extensions and domains after a dot ("main.rs" -> "main dot R S").
EXTENSIONS = {
    "py": "pie", "pyi": "pie I", "pyc": "pie C", "ipynb": "I pie N B", "js": "J S", "mjs": "M J S",
    "cjs": "C J S", "ts": "T S", "tsx": "T S X", "jsx": "J S X", "mts": "M T S", "d": "D",
    "rs": "R S", "go": "go", "c": "C", "h": "H", "cc": "C C", "cpp": "C P P", "hpp": "H P P",
    "cs": "C S", "csproj": "C S proj", "java": "java", "kt": "K T", "kts": "K T S", "rb": "R B",
    "php": "P H P", "swift": "swift", "lua": "lua", "zig": "zig", "ex": "E X", "exs": "E X S",
    "sh": "S H", "bash": "bash", "zsh": "Z S H", "fish": "fish", "ps1": "P S one",
    "json": "jason", "jsonl": "jason L", "yaml": "yaml", "yml": "yaml", "toml": "tommel",
    "ini": "ini", "cfg": "config", "conf": "conf", "env": "env", "lock": "lock", "xml": "X M L",
    "md": "M D", "mdx": "M D X", "txt": "text", "rst": "R S T", "csv": "C S V", "tsv": "T S V",
    "log": "log", "sql": "sequel", "db": "D B", "sqlite": "S Q lite", "html": "H T M L",
    "htm": "H T M", "css": "C S S", "scss": "S C S S", "svg": "S V G", "png": "P N G",
    "jpg": "jay peg", "jpeg": "jay peg", "gif": "gif", "webp": "web P", "ico": "icon", "pdf": "P D F",
    "wav": "wave", "mp3": "M P three", "mp4": "M P four", "zip": "zip", "tar": "tar", "gz": "G Z",
    "tgz": "T G Z", "xz": "X Z", "zst": "Z S T", "deb": "deb", "rpm": "R P M", "so": "S O",
    "dll": "D L L", "exe": "exe", "wasm": "wazzum", "service": "service", "timer": "timer",
    "socket": "socket", "desktop": "desktop", "patch": "patch", "diff": "diff", "pem": "pem",
    "key": "key", "crt": "C R T", "pub": "pub", "nix": "nix", "tf": "T F", "proto": "proto",
    "gradle": "gradle", "vue": "view", "svelte": "svelte", "astro": "astro",
    "com": "com", "org": "org", "net": "net", "io": "I O", "dev": "dev", "ai": "A I",
    "app": "app",
}

SPOKEN_SYMBOLS = [
    (r"(?<!\w)e\.g\.", "for example"), (r"(?<!\w)i\.e\.", "that is"),
    (r"\s&&\s", " and "), (r"\s->\s", " to "), (r"\s=>\s", " arrow "),
    (r"\s!==?\s", " not equal "), (r"\s===?\s", " equals "), (r"\s<=\s", " less or equal "),
    (r"\s>=\s", " greater or equal "), (r"(?<!\w)#(\d+)", r"number \1"),
    (r"(?<![\w$])\$\{?([A-Za-z_]\w*)\}?", r"dollar \1"), (r"(?<![\w.])@(?=[A-Za-z])", "at "),
    (r"(?<=[\w\x00])::(?=[\w\x00])", " "),
    (r"(?<=[\w\x00)\]])\?\.(?=[\w\x00])", " optional "), (r"\s\?\?\s", " or "),
]

_lexicon_cache: tuple = (None, None)


def _lexicon_regex(table: dict):
    global _lexicon_cache
    key = hash(frozenset(table.items()))
    if _lexicon_cache[0] != key:
        pattern = "|".join(re.escape(t) for t in sorted(table, key=len, reverse=True))
        _lexicon_cache = (key, re.compile(rf"(?<!\w)(?:{pattern})(?!\w)", re.IGNORECASE))
    return _lexicon_cache[1]


def _speak_flag(m: re.Match) -> str:
    dashes, name, eq = m.group(1), m.group(2), m.group(3)
    if dashes == "-" and len(name) <= 3 and "\x00" not in name:
        name = " ".join(name.upper())  # -rf -> R F
    spoken = ("dash dash " if dashes == "--" else "dash ") + name.replace("-", " ")
    return spoken + (" equals " if eq else "")


def _speak_path(m: re.Match) -> str:
    token = m.group(0)
    trail = re.search(r"[.,;:!?)]*$", token).group(0)
    token = token[:len(token) - len(trail)]
    if "/" not in token:
        return m.group(0)
    rooted = token.startswith(("/", "~", "./", "../", "@"))
    if not rooted and token.count("/") < 2 and not re.search(r"\.[A-Za-z]", token):
        return m.group(0)  # and/or, I/O, client/server, 24/7
    parts = token.rstrip("/").split("/")
    lead = []
    if parts and parts[0] == "":
        parts = parts[1:]
        lead = ["slash"]
    if len(parts) > 4:
        parts, lead = parts[-3:], []  # long paths: just the tail
    words = {"~": "home", ".": "dot", "..": "dot dot"}
    spoken = [words.get(p, p) for p in parts if p]
    return " ".join(lead + [" slash ".join(spoken)]) + trail


def _speak_dots(text: str) -> str:
    def ext(m):
        spoken = EXTENSIONS.get(m.group(1).lower())
        return f" dot {spoken}" if spoken else m.group(0)
    text = re.sub(r"(?<=[\w\x00])\.([A-Za-z][A-Za-z0-9]{0,6})(?!\w)", ext, text)
    # dotfiles: .env, .gitignore, .config
    return re.sub(r"(?<![\w.\x00])\.([a-z][\w-]*)", r"dot \1", text)


def _split_camel(m: re.Match) -> str:
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z]{2})(?=[A-Z][a-z]{2})", " ", m.group(0))


def fix_pronunciation(text: str, extra: dict | None = None) -> str:
    """Rewrite one sentence the way a developer would say it (spoken text only).

    1. Lexicon terms (PRONOUNCE + user `extra`, longest first; a lowercase
       key also matches its Capitalized form) become placeholders, so later
       rules can't break keys like "Next.js" or "CI/CD" or re-substitute.
    2. Syntax: symbols, --flags, -x flags, /paths and /slash-commands,
       .ext and .dotfiles, snake_case and camelCase.
    3. Lexicon again on words the syntax rules exposed, then placeholders
       are filled in.
    """
    table = {**PRONOUNCE, **(extra or {})}
    regex = _lexicon_regex(table)
    filled: list[str] = []

    def lookup(m: re.Match) -> str:
        term = m.group(0)
        if term in table:
            spoken = table[term]
        elif term[:1].isupper() and term[1:].islower() and term.lower() in table:
            spoken = table[term.lower()]
        else:
            return term
        filled.append(spoken)
        return f"\x00{len(filled) - 1}\x00"

    text = regex.sub(lookup, text)
    text = re.sub(r"(?<![\w-])(--?)((?:[A-Za-z]|\x00\d+\x00)[\w\x00-]*)(=?)", _speak_flag, text)
    text = re.sub(r"(?<!\S)[\w.~@\x00/-]*/[\w.~@\x00/-]*[.,;:!?)]*(?!\S)", _speak_path, text)
    for pattern, spoken in SPOKEN_SYMBOLS:
        text = re.sub(pattern, spoken, text)
    text = _speak_dots(text)
    text = re.sub(r"(?<=[^\W_])_+(?=[^\W_])", " ", text)  # snake_case
    text = re.sub(r"\b[A-Za-z]+(?:[a-z0-9][A-Z]|[A-Z]{2}[a-z]{2})[A-Za-z0-9]*\b", _split_camel, text)
    text = regex.sub(lookup, text)
    text = re.sub(r"\x00(\d+)\x00", lambda m: filled[int(m.group(1))], text)
    return re.sub(r"\s{2,}", " ", text)


def split_sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[.!?])\s+", text.strip())
    return [p.strip() for p in parts if p.strip()]


# ── timing ──

def estimate_word_timings(words: list[str], duration: float) -> list[tuple[float, float]]:
    total_chars = sum(len(w) for w in words)
    if total_chars == 0:
        return [(0.0, duration)] * len(words)
    timings = []
    cursor = 0.0
    for w in words:
        word_dur = (len(w) / total_chars) * duration
        timings.append((cursor, cursor + word_dur))
        cursor += word_dur
    return timings


def remap_timings(timings: list[tuple[float, float]], n: int) -> list[tuple[float, float]]:
    """Stretch/compress m word timings onto n display words (monotonic)."""
    m = len(timings)
    if m == n or m == 0 or n == 0:
        return timings
    out = []
    for i in range(n):
        a = min(int(i * m / n), m - 1)
        b = min(max(a, int((i + 1) * m / n) - 1), m - 1)
        out.append((timings[a][0], timings[b][1]))
    return out


# ── audio decoding ──

def pcm16_to_float(raw: bytes):
    return np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0


def wav_to_float(data: bytes):
    with wave.open(io.BytesIO(data)) as w:
        rate = w.getframerate()
        channels = w.getnchannels()
        width = w.getsampwidth()
        raw = w.readframes(w.getnframes())
    if width == 2:
        audio = pcm16_to_float(raw)
    elif width == 4:
        audio = np.frombuffer(raw, dtype=np.int32).astype(np.float32) / 2147483648.0
    elif width == 1:
        audio = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
    else:
        raise ProviderError(f"unsupported wav sample width: {width}")
    if channels > 1:
        audio = audio.reshape(-1, channels).mean(axis=1)
    return audio, rate


def ffmpeg_decode(data: bytes, rate: int = SAMPLE_RATE):
    if not shutil.which("ffmpeg"):
        raise ProviderError(
            "this provider returned compressed audio and ffmpeg is not installed. "
            "Install it (macOS: brew install ffmpeg) and retry."
        )
    p = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", "pipe:0",
         "-f", "f32le", "-ac", "1", "-ar", str(rate), "pipe:1"],
        input=data, capture_output=True,
    )
    if p.returncode != 0 or not p.stdout:
        raise ProviderError(f"ffmpeg failed to decode audio: {p.stderr.decode(errors='replace')[:200]}")
    return np.frombuffer(p.stdout, dtype=np.float32), rate


def decode_auto(data: bytes):
    """Decode unknown audio bytes: WAV natively, anything else via ffmpeg."""
    if data[:4] == b"RIFF":
        try:
            return wav_to_float(data)
        except (wave.Error, ProviderError):
            pass
    return ffmpeg_decode(data)


# ── HTTP ──

def http_request(url: str, headers: dict, body: dict | None = None,
                 method: str = "POST", timeout: int = 90) -> bytes:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    for k, v in headers.items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode(errors="replace")[:300]
        except Exception:
            pass
        raise ProviderError(f"HTTP {e.code} from {url.split('/')[2]}: {detail or e.reason}")
    except urllib.error.URLError as e:
        raise ProviderError(f"network error reaching {url.split('/')[2]}: {e.reason}")


# ── providers ──
# Each synth_* returns (audio: float32 ndarray, sample_rate: int,
# word_timings: list[(start, end)] | None). Timings of None → estimated later.

def get_pipe():
    global _pipe
    if _pipe is None:
        try:
            from kokoro import KPipeline
        except ImportError:
            raise ProviderError(
                "kokoro is not installed. Run: pip install kokoro  "
                "— or switch providers: claude-voice provider system"
            )
        _pipe = KPipeline(lang_code="a", repo_id="hexgrad/Kokoro-82M")
    return _pipe


def kokoro_sentences(text: str, voice: str, speed: float, cfg: dict):
    """Yield (audio, display_words, timings) one sentence at a time."""
    pipe = get_pipe()
    # Split once: substitutions such as "vs." -> "versus" remove punctuation,
    # so splitting the spoken text again can detach timings from display words.
    for display_sentence in split_sentences(text):
        sentence = fix_pronunciation(display_sentence, cfg.get("pronunciations"))
        chunks = [result.audio.numpy() for result in pipe(sentence, voice=voice, speed=speed)]
        words = display_sentence.split()
        audio = np.concatenate(chunks) if chunks else np.zeros(0, dtype=np.float32)
        yield audio, words, estimate_word_timings(words, len(audio) / SAMPLE_RATE)


def synth_kokoro(text: str, voice: str, speed: float, cfg: dict):
    parts, timings = [], []
    offset = 0.0
    for audio, _, sentence_timings in kokoro_sentences(text, voice, speed, cfg):
        timings.extend((offset + ws, offset + we) for ws, we in sentence_timings)
        if len(audio):
            parts.append(audio)
            offset += len(audio) / SAMPLE_RATE
    if not parts:
        raise ProviderError("kokoro produced no audio")
    return np.concatenate(parts), SAMPLE_RATE, timings


def synth_system(text: str, voice: str, speed: float, cfg: dict):
    speech = fix_pronunciation(text, cfg.get("pronunciations"))
    rate_wpm = str(int(175 * speed))
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
        path = f.name
    try:
        if sys.platform == "darwin":
            cmd = ["say", "-o", path, "--data-format=LEI16@22050", "-r", rate_wpm]
            if voice:
                cmd += ["-v", voice]
            cmd.append(speech)
        else:
            binname = shutil.which("espeak-ng") or shutil.which("espeak")
            if not binname:
                raise ProviderError("no system TTS found (install espeak-ng)")
            cmd = [binname, "-w", path, "-s", rate_wpm]
            if voice:
                cmd += ["-v", voice]
            cmd.append(speech)
        p = subprocess.run(cmd, capture_output=True)
        if p.returncode != 0:
            raise ProviderError(f"system TTS failed: {p.stderr.decode(errors='replace')[:200]}")
        with open(path, "rb") as f:
            data = f.read()
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass
    audio, rate = wav_to_float(data)
    return audio, rate, None


def synth_openai(text: str, voice: str, speed: float, cfg: dict):
    key = get_key(cfg, "openai")
    if not key:
        raise ProviderError("no OpenAI API key. Set OPENAI_API_KEY or run: claude-voice key openai <key>")
    body = {
        "model": cfg.get("openai_model", "gpt-4o-mini-tts"),
        "input": text,
        "voice": voice,
        "response_format": "pcm",  # 24 kHz s16le mono
    }
    if speed != 1.0:
        body["speed"] = speed
    raw = http_request("https://api.openai.com/v1/audio/speech",
                       {"Authorization": f"Bearer {key}"}, body)
    return pcm16_to_float(raw), 24000, None


def _eleven_resolve_voice(name: str, key: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9]{16,}", name) and not name.islower():
        return name  # already a voice ID
    low = name.lower()
    if low in ELEVEN_KNOWN:
        return ELEVEN_KNOWN[low]
    cache = {}
    if os.path.exists(ELEVEN_CACHE_PATH):
        try:
            with open(ELEVEN_CACHE_PATH) as f:
                cache = json.load(f)
        except (json.JSONDecodeError, OSError):
            pass
    if low not in cache:
        raw = http_request("https://api.elevenlabs.io/v1/voices",
                           {"xi-api-key": key}, method="GET")
        voices = json.loads(raw).get("voices", [])
        cache = {v["name"].lower(): v["voice_id"] for v in voices if v.get("voice_id")}
        os.makedirs(os.path.dirname(ELEVEN_CACHE_PATH), exist_ok=True)
        with open(ELEVEN_CACHE_PATH, "w") as f:
            json.dump(cache, f, indent=2)
    if low in cache:
        return cache[low]
    known = ", ".join(sorted(set(list(ELEVEN_KNOWN) + list(cache))))
    raise ProviderError(f"unknown ElevenLabs voice '{name}'. Available: {known}")


def _eleven_word_timings(alignment: dict) -> list[tuple[float, float]] | None:
    chars = alignment.get("characters") or []
    starts = alignment.get("character_start_times_seconds") or []
    ends = alignment.get("character_end_times_seconds") or []
    if not chars or len(chars) != len(starts) or len(chars) != len(ends):
        return None
    timings, w_start, prev_end, in_word = [], 0.0, 0.0, False
    for ch, s, e in zip(chars, starts, ends):
        if ch.isspace():
            if in_word:
                timings.append((w_start, prev_end))
                in_word = False
        else:
            if not in_word:
                w_start, in_word = s, True
            prev_end = e
    if in_word:
        timings.append((w_start, prev_end))
    return timings or None


def synth_elevenlabs(text: str, voice: str, speed: float, cfg: dict):
    key = get_key(cfg, "elevenlabs")
    if not key:
        raise ProviderError("no ElevenLabs API key. Set ELEVENLABS_API_KEY or run: claude-voice key elevenlabs <key>")
    voice_id = _eleven_resolve_voice(voice, key)
    body = {"text": text, "model_id": cfg.get("elevenlabs_model", "eleven_turbo_v2_5")}
    if speed != 1.0:
        body["voice_settings"] = {"speed": max(0.7, min(1.2, speed))}
    base = f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}/with-timestamps"
    headers = {"xi-api-key": key}
    try:
        raw = http_request(f"{base}?output_format=pcm_24000", headers, body)
        resp = json.loads(raw)
        audio = pcm16_to_float(base64.b64decode(resp["audio_base64"]))
        rate = 24000
    except ProviderError as e:
        if "output_format" not in str(e) and "HTTP 4" not in str(e):
            raise
        # some plans don't allow PCM output — fall back to mp3 + ffmpeg
        raw = http_request(f"{base}?output_format=mp3_44100_128", headers, body)
        resp = json.loads(raw)
        audio, rate = ffmpeg_decode(base64.b64decode(resp["audio_base64"]))
    timings = _eleven_word_timings(resp.get("alignment") or {})
    return audio, rate, timings


def synth_grok(text: str, voice: str, speed: float, cfg: dict):
    key = get_key(cfg, "grok")
    if not key:
        raise ProviderError("no xAI API key. Set XAI_API_KEY or run: claude-voice key grok <key>")
    body = {"text": text, "voice_id": voice, "language": cfg.get("grok_language", "en")}
    raw = http_request("https://api.x.ai/v1/tts",
                       {"Authorization": f"Bearer {key}"}, body)
    if raw[:1] == b"{":  # some APIs wrap audio in JSON
        try:
            resp = json.loads(raw)
            b64 = resp.get("audio") or resp.get("audio_base64") or ""
            if b64:
                raw = base64.b64decode(b64)
        except (json.JSONDecodeError, ValueError):
            pass
    audio, rate = decode_auto(raw)
    return audio, rate, None


def synth_custom(text: str, voice: str, speed: float, cfg: dict):
    custom = cfg.get("custom") or {}
    base_url = (custom.get("base_url") or "").rstrip("/")
    if not base_url:
        raise ProviderError(
            "custom provider has no base_url. Edit ~/.config/claude-voice/config.json → "
            '"custom": {"base_url": "https://api.example.com/v1", "model": "tts-1"}'
        )
    key = get_key(cfg, "custom")
    body = {
        "model": custom.get("model", "tts-1"),
        "input": text,
        "voice": voice,
        "response_format": "wav",
    }
    if speed != 1.0:
        body["speed"] = speed
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    raw = http_request(f"{base_url}/audio/speech", headers, body)
    audio, rate = decode_auto(raw)
    return audio, rate, None


PROVIDERS = {
    "kokoro": {"fn": synth_kokoro, "needs_key": False, "local": True,
               "blurb": "local Kokoro 82M — free, private, no key"},
    "system": {"fn": synth_system, "needs_key": False, "local": True,
               "blurb": "your OS voice (say / espeak) — zero install"},
    "openai": {"fn": synth_openai, "needs_key": True, "local": False,
               "blurb": "OpenAI TTS (gpt-4o-mini-tts)"},
    "elevenlabs": {"fn": synth_elevenlabs, "needs_key": True, "local": False,
                   "blurb": "ElevenLabs — true word-level karaoke sync"},
    "grok": {"fn": synth_grok, "needs_key": True, "local": False,
             "blurb": "xAI Grok TTS (api.x.ai)"},
    "custom": {"fn": synth_custom, "needs_key": False, "local": False,
               "blurb": "any OpenAI-compatible /audio/speech endpoint"},
}

PROVIDER_ALIASES = {
    "11labs": "elevenlabs", "eleven": "elevenlabs", "xi": "elevenlabs",
    "xai": "grok", "local": "kokoro", "say": "system", "os": "system",
    "oai": "openai", "gpt": "openai",
}


def resolve_provider(name: str) -> str:
    name = name.lower().strip()
    name = PROVIDER_ALIASES.get(name, name)
    if name not in PROVIDERS:
        raise ProviderError(f"unknown provider '{name}'. Available: {', '.join(PROVIDERS)}")
    return name


def synthesize(provider: str, text: str, voice: str, speed: float, cfg: dict):
    _require_audio()
    audio, rate, timings = PROVIDERS[provider]["fn"](text, voice, speed, cfg)
    audio = np.asarray(audio, dtype=np.float32)
    volume = float(cfg.get("volume", 1.0))
    if volume != 1.0:
        audio = np.clip(audio * volume, -1.0, 1.0)
    return audio, rate, timings


# ── rendering ──

def fmt_time(seconds: float) -> str:
    seconds = max(0, int(seconds))
    return f"{seconds // 60}:{seconds % 60:02d}"


def provider_dot(provider: str) -> str:
    return f"{_rgb(PROVIDER_COLORS.get(provider, (150, 150, 150)))}●{RESET}"


def render_header(provider: str, voice: str, elapsed: float, total: float) -> str:
    t = f"{fmt_time(elapsed)} / {fmt_time(total)}"
    return (f"  {provider_dot(provider)} {BOLD}{provider}{RESET} {LABEL}·{RESET} "
            f"{voice or 'default'} {LABEL}·{RESET} {ACCENT}{t}{RESET}   "
            f"{DIM}any key skips{RESET}")


def render_karaoke(all_words: list[str], idx: int, window: int, width: int) -> str:
    total = len(all_words)
    w = window
    while True:
        start = max(0, idx - w)
        end = min(total, idx + w + 1)
        parts = []
        if start > 0:
            parts.append(f"{DIM}…{RESET}")
        for i in range(start, end):
            if i < idx - 1:
                parts.append(f"{SPOKEN}{all_words[i]}{RESET}")
            elif i == idx - 1 or i == idx + 1:
                parts.append(f"{NEAR}{all_words[i]}{RESET}")
            elif i == idx:
                parts.append(f"{HIGHLIGHT}{UNDERLINE}{all_words[i]}{RESET}")
            else:
                parts.append(f"{DIM}{all_words[i]}{RESET}")
        if end < total:
            parts.append(f"{DIM}…{RESET}")
        line = " ".join(parts)
        if visible_len(line) <= width - 4 or w <= 1:
            return line
        w -= 1


def mini_bar(current: int, total: int, width: int = 22) -> str:
    if total == 0:
        return ""
    frac = current / total
    cells = frac * width
    full = int(cells)
    half = "╸" if (cells - full) >= 0.5 and full < width else ""
    empty = width - full - (1 if half else 0)
    pct = int(frac * 100)
    return (f"{BAR_FILL}{'━' * full}{half}{BAR_EMPTY}{'━' * empty}{RESET} "
            f"{ACCENT}{pct:>3d}%{RESET} {LABEL}{current}/{total}{RESET}")


# ── core speak loop ──

def _log_history(text: str, provider: str, voice: str) -> None:
    """Append one spoken message to the private, bounded history log."""
    try:
        os.makedirs(RUNTIME_DIR, mode=0o700, exist_ok=True)
        os.chmod(RUNTIME_DIR, 0o700)
        fd = os.open(HISTORY_PATH, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, "r+", encoding="utf-8") as f:
            os.fchmod(f.fileno(), 0o600)
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            f.seek(0, os.SEEK_END)
            f.write(json.dumps({"ts": time.time(), "text": text,
                                "provider": provider, "voice": voice}) + "\n")
            f.flush()
            f.seek(0)
            lines = f.readlines()
            if len(lines) > HISTORY_MAX_ENTRIES:
                f.seek(0)
                f.truncate()
                f.writelines(lines[-HISTORY_MAX_ENTRIES:])
                f.flush()
    except OSError as e:
        _daemon_log(f"history write failed: {e}")


def _read_history() -> list[dict]:
    """Return spoken-message history, newest first."""
    entries = []
    try:
        with open(HISTORY_PATH) as f:
            for line in f:
                try:
                    entry = json.loads(line)
                    if isinstance(entry, dict) and isinstance(entry.get("text"), str):
                        entries.append(entry)
                except json.JSONDecodeError:
                    continue
    except OSError:
        pass
    entries.reverse()
    return entries


def _synth_pieces(provider: str, text: str, voice: str, speed: float, cfg: dict):
    """Yield (audio, rate, display_words, timings) as each piece is ready.

    Kokoro yields per sentence so playback can start after the first one;
    cloud providers return the whole message from one request.
    """
    if provider == "kokoro":
        volume = float(cfg.get("volume", 1.0))
        for audio, words, timings in kokoro_sentences(text, voice, speed, cfg):
            if volume != 1.0:
                audio = np.clip(audio * volume, -1.0, 1.0)
            yield audio, SAMPLE_RATE, words, timings
        return
    audio, rate, timings = synthesize(provider, text, voice, speed, cfg)
    words = text.split()
    if timings:
        timings = remap_timings(timings, len(words))
    if not timings or len(timings) != len(words):
        timings = estimate_word_timings(words, len(audio) / rate)
    yield audio, rate, words, timings


def speak_and_highlight(text: str, provider: str | None = None, voice: str | None = None,
                        show_stats: bool = False, tty_path: str = "/dev/tty",
                        record_history: bool = True, render: bool = True) -> dict:
    global _interrupted, _player
    cfg = load_config()
    provider = provider or cfg.get("provider", "kokoro")
    voice = voice or current_voice(cfg, provider)
    speed = float(cfg.get("speed", 1.0))
    window = cfg.get("window", WINDOW)
    done_pause = cfg.get("done_pause", DONE_PAUSE)
    chime = cfg.get("chime", True)
    _require_audio()
    _interrupted = False

    t0 = time.monotonic()
    player = Player()
    _player = player
    words: list[str] = []
    timings: list[tuple[float, float]] = []
    state = {"error": None, "ttfa": None, "gen_time": None}

    if record_history and cfg.get("history_enabled", False):
        _log_history(text, provider, voice)

    def produce():
        _synthesis_lock.acquire()
        try:
            if player.stopped:
                return
            for audio, rate, piece_words, piece_timings in _synth_pieces(
                    provider, text, voice, speed, cfg):
                if player.stopped:
                    return
                offset = player.duration
                words.extend(piece_words)
                timings.extend((offset + ws, offset + we) for ws, we in piece_timings)
                if not len(audio):
                    continue
                first = state["ttfa"] is None
                if first and chime:
                    play_chime_start()
                player.append(audio, rate)
                if first:
                    state["ttfa"] = time.monotonic() - t0
        except Exception as e:
            state["error"] = e
            player.stop()
        finally:
            state["gen_time"] = time.monotonic() - t0
            player.finish_input()
            _synthesis_lock.release()

    out = None
    if render:
        out = get_tty(tty_path)
        out.write(HIDE_CURSOR)
        spinner = Spinner(out, f"synthesizing · {provider} · {voice or 'default'}").start()
        _start_keypress_listener(tty_path)
    threading.Thread(target=produce, daemon=True).start()

    width = term_width(out) if out else 0
    started = False
    while not (player.stopped or _interrupted):
        if player.drained.wait(0.05):
            break
        if out is None or state["ttfa"] is None:
            continue
        if not started:
            spinner.stop()
            out.write(f"{render_header(provider, voice, 0, player.duration)}\n\n")
            started = True
        pos = player.position
        idx = max(0, sum(1 for ws, _ in timings if ws <= pos) - 1)
        header = render_header(provider, voice, pos, player.duration)
        karaoke = render_karaoke(words, idx, window, width)
        bar = mini_bar(idx + 1, len(words))
        out.write(f"\r\033[2A\033[K{header}\n\033[K  {karaoke}\n\033[K  {bar}")
        out.flush()

    if _interrupted:
        player.stop()
    error = state["error"]
    finished = player.drained.is_set() and not player.stopped and error is None
    if out is not None:
        _restore_terminal()
        if not started:
            spinner.stop()
    if finished:
        if started:
            header = render_header(provider, voice, player.duration, player.duration)
            bar = mini_bar(len(words), len(words))
            out.write(f"\r\033[2A\033[K{header}\n\033[K  {SPOKEN}done{RESET}\n\033[K  {bar}")
            out.flush()
            time.sleep(done_pause)
        if chime and state["ttfa"] is not None:
            play_chime_end()
    if started:
        _clear_ui(out)
    elif out is not None:
        out.write(SHOW_CURSOR)
        out.flush()

    # Report failures after clearing karaoke so the diagnostic stays visible.
    # A later sentence can fail even though the first chunk already played.
    if error is not None:
        if out is not None:
            out.write(f"  {RED}✗{RESET} {LABEL}claude-voice ({provider}):{RESET} {error}\n")
            out.flush()
        sys.stderr.write(f"claude-voice: {provider}: {error}\n")

    stats = {
        "ttfa": state["ttfa"] or 0.0,
        "gen_time": state["gen_time"] or 0.0,
        "audio_duration": player.duration,
        "total_time": time.monotonic() - t0,
        "words": len(words),
        "chars": len(text),
        "voice": voice,
        "provider": provider,
        "finished": finished,
    }
    if error is not None:
        stats["error"] = str(error)
    if not show_stats:
        outcome = "failed" if error is not None else ("done" if finished else "stopped")
        sys.stderr.write(
            f"claude-voice: ttfa={stats['ttfa']:.2f}s gen={stats['gen_time']:.2f}s "
            f"total={stats['total_time']:.2f}s words={len(words)} provider={provider} "
            f"voice={voice} {outcome}\n"
        )
    if out is not None and out is not sys.stderr:
        out.close()
    # Keep the daemon's device-recovery retry before any audio starts. Once
    # playback has begun, return the partial failure instead of replaying it.
    if error is not None and state["ttfa"] is None and not isinstance(error, ProviderError):
        raise error
    return stats


# ── hook input ──

def extract_hook_text(raw: str) -> str:
    """Pull the last assistant message from Stop-hook stdin JSON.

    Supports both the direct `last_assistant_message` field and newer
    payloads that only carry `transcript_path` (a JSONL session log).
    """
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return raw
    if not isinstance(data, dict):
        return raw
    msg = data.get("last_assistant_message")
    if msg:
        return msg
    path = data.get("transcript_path")
    if path and os.path.exists(path):
        try:
            with open(path) as f:
                lines = f.readlines()
            for line in reversed(lines):
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if obj.get("type") != "assistant":
                    continue
                content = (obj.get("message") or {}).get("content") or []
                texts = [b.get("text", "") for b in content
                         if isinstance(b, dict) and b.get("type") == "text"]
                if texts:
                    return "\n".join(texts)
        except OSError:
            pass
    return ""


def _turn_was_voice_command(data: dict) -> bool:
    """True when the turn that just ended answered a /voice command.

    Its reply only relays the command's result ("paused"), so speaking it
    would undo a pause or announce a mute out loud.
    """
    path = data.get("transcript_path")
    if not path or not os.path.exists(path):
        return False
    try:
        with open(path) as f:
            lines = f.readlines()[-200:]
    except OSError:
        return False
    for line in reversed(lines):
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if obj.get("type") != "user" or obj.get("isMeta"):
            continue
        content = (obj.get("message") or {}).get("content")
        if isinstance(content, list):
            if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
                continue
            content = " ".join(b.get("text", "") for b in content if isinstance(b, dict))
        return "<command-name>/voice</command-name>" in (content or "")
    return False


# ── daemon ──
#
# Why a daemon exists: loading Kokoro takes ~6–10s, and the Claude Code Stop
# hook fires a fresh Python process for every assistant response. Without a
# daemon, every response repays that cold-start. The daemon loads the model
# once and accepts requests over a Unix socket. Cold TTFA stays ~6–10s on the
# very first response, but warm TTFA drops to ~0.6s. Cloud providers also
# benefit: the hook client returns in ~50ms instead of blocking Claude Code.


def _daemon_log(msg: str) -> None:
    try:
        os.makedirs(RUNTIME_DIR, exist_ok=True)
        with open(LOG_PATH, "a") as f:
            f.write(f"[{time.strftime('%H:%M:%S')}] {msg}\n")
    except OSError:
        pass


def _resolve_tty() -> str:
    """Best-effort: a stable path to the user's controlling terminal.

    Hooks are launched with stdin/stdout/stderr as pipes, so `ttyname(fd)`
    on those fds raises. We fall back to opening /dev/tty (which always
    refers to the *calling* process's controlling terminal) and ttyname
    that fd — that gives a stable identifier like `/dev/ttys001`.
    """
    for fd in (2, 1, 0):
        try:
            return os.ttyname(fd)
        except OSError:
            continue
    # Claude Code runs hooks without a controlling terminal, so /dev/tty
    # fails there. Walk up to the Claude Code process and use its terminal.
    tty_path = _ancestor_tty()
    if tty_path:
        return tty_path
    fd = None
    try:
        fd = os.open("/dev/tty", os.O_RDONLY)
        return os.ttyname(fd)
    except OSError:
        return "/dev/tty"
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def _ancestor_tty() -> str | None:
    """Linux: the terminal of $CLAUDE_PID, or of the nearest ancestor that has one."""
    pids = []
    if os.environ.get("CLAUDE_PID", "").isdigit():
        pids.append(int(os.environ["CLAUDE_PID"]))
    pid = os.getppid()
    for _ in range(12):
        if pid <= 1:
            break
        pids.append(pid)
        try:
            with open(f"/proc/{pid}/stat") as f:
                pid = int(f.read().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            break
    for pid in pids:
        for fd in (0, 1, 2):
            try:
                target = os.readlink(f"/proc/{pid}/fd/{fd}")
            except OSError:
                continue
            if re.match(r"/dev/(pts/\d+|tty\w+)$", target):
                return target
    return None


# ── per-session / per-project rules ──

def _load_sessions() -> dict:
    try:
        with open(SESSIONS_PATH) as f:
            sessions = json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}
    now = time.time()
    return {k: v for k, v in sessions.items()
            if isinstance(v, dict) and now - v.get("t", 0) < SESSION_TTL}


def _save_sessions(sessions: dict) -> None:
    # The temp file sits beside its target: os.replace cannot cross filesystems.
    folder = os.path.dirname(SESSIONS_PATH)
    os.makedirs(folder, mode=0o700, exist_ok=True)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=folder,
                                         prefix="sessions-", delete=False) as f:
            tmp = f.name
            json.dump(sessions, f, indent=2)
        os.replace(tmp, SESSIONS_PATH)
    finally:
        if tmp and os.path.exists(tmp):
            os.unlink(tmp)


def _update_session(session_id: str, verb: str, value: str | None = None) -> None:
    os.makedirs(os.path.dirname(SESSIONS_PATH), mode=0o700, exist_ok=True)
    fd = os.open(SESSIONS_PATH + ".lock", os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(fd, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        sessions = _load_sessions()
        entry = sessions.setdefault(session_id, {})
        if verb in ("on", "off"):
            entry["enabled"] = verb == "on"
        elif verb in ("voice", "provider"):
            entry[verb] = value
        else:
            entry.clear()
        if entry:
            entry["t"] = time.time()
        else:
            sessions.pop(session_id, None)
        _save_sessions(sessions)


def _project_key(cwd: str | None) -> str:
    return os.path.realpath(os.path.expanduser(cwd or os.getcwd()))


def voice_rule(cfg: dict, session_id: str | None = None, cwd: str | None = None) -> dict:
    """Effective {enabled, voice, provider, source} for one Claude Code session.

    Precedence: session override > project rule (longest matching directory)
    > "default_enabled". voice/provider None means the global setting.
    """
    rule = {"enabled": cfg.get("default_enabled", True), "voice": None,
            "provider": None, "source": "default"}
    cwd = _project_key(cwd)
    best = ""
    for path, project in (cfg.get("projects") or {}).items():
        root = _project_key(path)
        if (cwd == root or cwd.startswith(root.rstrip("/") + "/")) and len(root) > len(best):
            best = root
            match = project
    if best:
        rule.update({k: v for k, v in match.items() if k in ("enabled", "voice", "provider")})
        rule["source"] = f"project {best}"
    if session_id:
        override = _load_sessions().get(session_id)
        if override:
            rule.update({k: v for k, v in override.items() if k in ("enabled", "voice", "provider")})
            rule["source"] = "this session"
    return rule


def _read_hook_json() -> dict:
    """Parse hook stdin JSON; {} when run by hand from a terminal."""
    try:
        if sys.stdin is None or sys.stdin.isatty():
            return {}
        data = json.loads(sys.stdin.read() or "{}")
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError, ValueError):
        return {}


def _daemon_alive() -> bool:
    """Return True if a daemon is reachable on the socket."""
    if not os.path.exists(SOCK_PATH):
        return False
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(0.5)
        s.connect(SOCK_PATH)
        s.sendall(json.dumps({"op": "ping"}).encode() + b"\n")
        resp = s.recv(256)
        s.close()
        return b'"ok"' in resp
    except (OSError, socket.timeout):
        return False


def _spawn_daemon() -> None:
    """Spawn the daemon process detached. Returns immediately."""
    os.makedirs(RUNTIME_DIR, exist_ok=True)
    log = open(LOG_PATH, "a")
    subprocess.Popen(
        [sys.executable, SCRIPT_PATH, "--daemon"],
        stdin=subprocess.DEVNULL,
        stdout=log,
        stderr=log,
        start_new_session=True,
        close_fds=True,
    )


def _send_to_daemon(payload: dict, timeout: float = 2.0) -> dict | None:
    """Send a request to the daemon. Returns the parsed response or None."""
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(timeout)
        s.connect(SOCK_PATH)
        s.sendall(json.dumps(payload).encode() + b"\n")
        buf = b""
        while b"\n" not in buf and len(buf) < 8192:
            chunk = s.recv(4096)
            if not chunk:
                break
            buf += chunk
        s.close()
        line = buf.split(b"\n", 1)[0]
        return json.loads(line.decode("utf-8", errors="replace"))
    except (OSError, socket.timeout, json.JSONDecodeError):
        return None


def _ensure_daemon(wait_seconds: int = DAEMON_SPAWN_WAIT) -> bool:
    """Spawn the daemon if not running and wait up to `wait_seconds` for ready.

    Returns True if a live daemon is reachable when the function returns.
    """
    if _daemon_alive():
        return True
    _spawn_daemon()
    for _ in range(wait_seconds * 5):
        time.sleep(0.2)
        if _daemon_alive():
            return True
    return False


def _handle_client(conn: socket.socket) -> None:
    """One connection's lifecycle. Runs on a daemon worker thread."""
    global _daemon_idle_t0, _interrupted, _active_tty, _active_tty_t, _speaking_tty
    try:
        conn.settimeout(2.0)
        buf = b""
        while b"\n" not in buf and len(buf) < 2_000_000:
            chunk = conn.recv(8192)
            if not chunk:
                break
            buf += chunk
        line = buf.split(b"\n", 1)[0]
        if not line:
            return
        req = json.loads(line.decode("utf-8", errors="replace"))
        _daemon_idle_t0 = time.monotonic()

        op = req.get("op", "speak")

        if op == "ping":
            conn.sendall(json.dumps({"ok": True}).encode() + b"\n")
            return

        if op == "shutdown":
            conn.sendall(json.dumps({"ok": True}).encode() + b"\n")
            _daemon_log("shutdown requested")
            os.kill(os.getpid(), signal.SIGTERM)
            return

        if op == "stop":
            # Interrupt current playback (hotkey "shut up" button).
            _interrupted = True
            if _player is not None:
                _player.stop()
            _daemon_log("stop requested")
            conn.sendall(json.dumps({"ok": True}).encode() + b"\n")
            return

        if op == "claim":
            # Sent on every prompt submit; pauses speech per "pause_on_prompt".
            mode = req.get("pause")
            mode = "any" if mode is True else (mode or "off")
            same = req.get("tty_path") == _speaking_tty
            paused = (mode == "any" or (mode == "same" and same)) \
                and _player is not None and _player.pause()
            # A session that doesn't speak still pauses its own speech but
            # doesn't take the voice away from one that does.
            if req.get("claim", True):
                _active_tty = req.get("tty_path") or _active_tty
                _active_tty_t = time.monotonic()
            _daemon_log(f"claim: {_active_tty}" + (" (paused speech)" if paused else ""))
            conn.sendall(json.dumps({"ok": True, "active_tty": _active_tty,
                                     "paused": paused}).encode() + b"\n")
            return

        if op == "unclaim":
            _daemon_log(f"unclaim (was {_active_tty})")
            _active_tty = None
            _active_tty_t = 0.0
            conn.sendall(json.dumps({"ok": True}).encode() + b"\n")
            return

        if op in ("mute", "unmute", "toggle"):
            tty_path = req.get("tty_path") or ""
            if not tty_path:
                conn.sendall(json.dumps({"error": "no tty_path"}).encode() + b"\n")
                return
            if op == "mute":
                _muted_ttys.add(tty_path)
            elif op == "unmute":
                _muted_ttys.discard(tty_path)
            else:  # toggle
                if tty_path in _muted_ttys:
                    _muted_ttys.discard(tty_path)
                else:
                    _muted_ttys.add(tty_path)
            muted = tty_path in _muted_ttys
            _daemon_log(f"{op}: {tty_path} -> {'muted' if muted else 'unmuted'}")
            conn.sendall(json.dumps({"ok": True, "muted": muted}).encode() + b"\n")
            return

        if op == "status":
            stale = _active_tty and (time.monotonic() - _active_tty_t > ACTIVE_TTY_STALE)
            conn.sendall(json.dumps({
                "ok": True,
                "pid": os.getpid(),
                "idle_s": time.monotonic() - _daemon_idle_t0,
                "active_tty": None if stale else _active_tty,
                "active_tty_age_s": (time.monotonic() - _active_tty_t) if _active_tty else None,
                "muted_ttys": sorted(_muted_ttys),
            }).encode() + b"\n")
            return

        if op in ("seek", "playpause", "pause", "resume"):
            # Act on the current or most recent message (audio only when no
            # speak call is driving it, e.g. resuming a finished message).
            if _player is None:
                err = "nothing to seek" if op == "seek" else "nothing to play"
                conn.sendall(json.dumps({"error": err}).encode() + b"\n")
                return
            if op == "seek":
                pos = float(req.get("pos", 0.0))
                if not math.isfinite(pos):
                    raise ValueError("seek position must be finite")
                _player.seek(pos)
            elif op == "pause" or (op == "playpause" and _player.active):
                _player.pause()
            else:
                _player.resume()
            _daemon_log(f"{op}: {_player.position:.1f}s / {_player.duration:.1f}s"
                        + (" paused" if _player.paused else ""))
            conn.sendall(json.dumps({"ok": True, "paused": _player.paused,
                                     "pos": _player.position}).encode() + b"\n")
            return

        if op == "playinfo":
            p = _player
            conn.sendall(json.dumps({
                "ok": True,
                "pos": p.position if p else 0.0,
                "duration": p.duration if p else 0.0,
                "playing": bool(p and p.active),
                "paused": bool(p and p.paused),
            }).encode() + b"\n")
            return

        if op == "keep":
            # A reply that stays silent still replaces the last one, so
            # `/voice more` never reads an older reply.
            tty_path = req.get("tty_path") or "/dev/tty"
            if req.get("full_text"):
                _last_full_text[tty_path] = req["full_text"]
            else:
                _last_full_text.pop(tty_path, None)
            conn.sendall(json.dumps({"ok": True}).encode() + b"\n")
            return

        if op == "more":
            # Read the whole of this terminal's last hook reply. The user asked
            # for it, so it plays like `clip`: past mute and claim gates.
            full = _last_full_text.get(req.get("tty_path") or "/dev/tty")
            if not full:
                conn.sendall(json.dumps({"error": "no reply kept for this terminal yet"}).encode()
                             + b"\n")
                return
            req = {**req, "text": full, "override": True, "record_history": False}

        # op == "speak" (or "more", rewritten above)
        # Config may have changed since daemon start (provider switch, speed,
        # theme, on/off) — always re-read it for a speak request.
        cfg = reload_config()
        text = req.get("text", "")
        provider = req.get("provider") or cfg.get("provider", "kokoro")
        voice = req.get("voice") or current_voice(cfg, provider)
        tty_path = req.get("tty_path") or "/dev/tty"
        override = bool(req.get("override"))
        record_history = bool(req.get("record_history", True))
        render = bool(req.get("render", True))

        if not text.strip():
            conn.sendall(json.dumps({"error": "empty"}).encode() + b"\n")
            return

        # Kept before the gates: a muted terminal can still ask for `/voice more`.
        if req.get("full_text"):
            _last_full_text[tty_path] = req["full_text"]

        # `override` skips both gates — user-initiated speak (e.g. `clip`) should
        # always run, regardless of which tty is claimed or muted.
        if not override:
            # Per-terminal mute: a tty explicitly toggled off never speaks.
            if tty_path in _muted_ttys:
                _daemon_log(f"skip: tty {tty_path} is muted")
                conn.sendall(json.dumps({"skipped": "muted"}).encode() + b"\n")
                return

            # Multi-terminal gating: if a fresh claim points elsewhere, skip
            # silently so two simultaneous responses don't overlap.
            stale = _active_tty and (time.monotonic() - _active_tty_t > ACTIVE_TTY_STALE)
            if _active_tty and not stale and tty_path != _active_tty:
                _daemon_log(f"skip: tty {tty_path} != active {_active_tty}")
                conn.sendall(json.dumps({"skipped": "not_active_tty"}).encode() + b"\n")
                return

        # Ack the request immediately, then play synchronously under a lock so
        # a second speak request preempts (not overlaps) the first.
        conn.sendall(json.dumps({"queued": True}).encode() + b"\n")
        try:
            conn.close()
        except OSError:
            pass

        # Preempt any in-progress (or paused) playback
        if _player is not None:
            _player.stop()

        with _playback_lock:
            _interrupted = False
            _speaking_tty = tty_path
            _daemon_log(f"speak: {tty_path} · {len(text)} chars · {provider}/{voice}")
            try:
                speak_and_highlight(text, provider=provider, voice=voice, tty_path=tty_path,
                                    record_history=record_history, render=render)
            except Exception as e:
                # The audio output device (e.g. Bluetooth headphones) likely
                # changed under us — PortAudio holds a stale handle to it.
                # Reinitialize and retry once before giving up.
                _daemon_log(f"playback error: {e} — reinitializing audio, retrying")
                try:
                    if sd is not None:
                        sd._terminate()
                        sd._initialize()
                    _interrupted = False
                    speak_and_highlight(text, provider=provider, voice=voice, tty_path=tty_path,
                                        record_history=False, render=render)
                except Exception as e2:
                    _daemon_log(f"retry failed: {e2}")
    except (json.JSONDecodeError, OSError, ValueError) as e:
        try:
            conn.sendall(json.dumps({"error": str(e)}).encode() + b"\n")
        except OSError:
            pass
    finally:
        try:
            conn.close()
        except OSError:
            pass


def cmd_daemon(args=None) -> None:
    """Run as TTS daemon. Warms the local model once, serves the Unix socket."""
    global _daemon_idle_t0

    os.makedirs(RUNTIME_DIR, exist_ok=True)
    if _daemon_alive():
        _daemon_log("daemon already running, exiting")
        return
    # Two hooks can spawn daemons at once; the socket isn't bound until the
    # model loads, so only the lock keeps the second from unlinking the first.
    lock = open(SOCK_PATH + ".lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        _daemon_log("another daemon is starting, exiting")
        return


    # Stale socket cleanup — a prior daemon that crashed without unlinking.
    try:
        os.unlink(SOCK_PATH)
    except FileNotFoundError:
        pass

    try:
        with open(PID_PATH, "w") as f:
            f.write(str(os.getpid()))
    except OSError:
        pass

    # Warm the local model only when it's the active provider; cloud
    # providers have nothing to preload and shouldn't require kokoro.
    if load_config().get("provider", "kokoro") == "kokoro":
        _daemon_log("loading kokoro model...")
        t0 = time.monotonic()
        try:
            get_pipe()
            _daemon_log(f"kokoro loaded in {time.monotonic()-t0:.2f}s")
        except ProviderError as e:
            _daemon_log(f"kokoro unavailable ({e}) — serving anyway")

    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(SOCK_PATH)
    os.chmod(SOCK_PATH, 0o600)
    srv.listen(8)
    srv.settimeout(5.0)
    _daemon_log(f"listening on {SOCK_PATH}")

    _daemon_idle_t0 = time.monotonic()

    def _cleanup(*_args):
        for path in (SOCK_PATH, PID_PATH):
            try:
                os.unlink(path)
            except OSError:
                pass
        sys.exit(0)

    signal.signal(signal.SIGTERM, _cleanup)
    signal.signal(signal.SIGINT, _cleanup)

    while True:
        if time.monotonic() - _daemon_idle_t0 > DAEMON_IDLE_TIMEOUT:
            _daemon_log("idle timeout, exiting")
            _cleanup()

        try:
            conn, _ = srv.accept()
        except socket.timeout:
            continue
        except OSError as e:
            _daemon_log(f"accept error: {e}")
            continue

        threading.Thread(target=_handle_client, args=(conn,), daemon=True).start()


# ── setup / uninstall ──

def _invoker() -> str:
    # Absolute path: hook environments don't always share the shell's PATH.
    exe = shutil.which("claude-voice")
    if exe and " " not in exe:
        return exe
    py = sys.executable
    if " " in py or " " in SCRIPT_PATH:
        return f'"{py}" "{SCRIPT_PATH}"'
    return f"{py} {SCRIPT_PATH}"


SLASH_TEMPLATE = """---
description: "Control voice output: stop, pause, resume, more, summary on|off, session|project on|off|voice <name>, default on|off, on, off, mute, status, pronounce <term> <spoken>, provider <name>, voice <name>, speed <x>, volume <x>, theme <name>, history on|off, voices"
allowed-tools: "Bash({invoker} slash:*)"
---

## Voice control result

!`{invoker} slash $ARGUMENTS`

Relay the result above to the user in one short line. It already reflects the
outcome. Do not run any other commands. If it shows an error, briefly say how
to fix it.
"""


class SettingsError(Exception):
    """~/.claude/settings.json exists but cannot be read or parsed."""


def _load_settings() -> dict:
    """Return Claude Code's settings, or {} when the file does not exist yet.

    A file that exists but cannot be parsed raises SettingsError rather than
    returning {}: setup and uninstall write the result back, and writing {}
    over a user's hand-edited settings.json would silently destroy every
    other setting in it (permissions, env, model, other hooks).
    """
    if not os.path.exists(SETTINGS_PATH):
        return {}
    try:
        with open(SETTINGS_PATH) as f:
            settings = json.load(f)
    except (json.JSONDecodeError, OSError) as e:
        raise SettingsError(f"{SETTINGS_PATH}: {e}") from e
    if not isinstance(settings, dict):
        raise SettingsError(f"{SETTINGS_PATH}: expected a JSON object at the top level")
    return settings


def _save_settings(settings: dict):
    # Atomic replace so an interrupted write cannot leave a truncated file.
    os.makedirs(os.path.dirname(SETTINGS_PATH), exist_ok=True)
    tmp = SETTINGS_PATH + ".claude-voice.tmp"
    with open(tmp, "w") as f:
        json.dump(settings, f, indent=2)
        f.write("\n")
    os.replace(tmp, SETTINGS_PATH)


def _settings_or_exit() -> dict:
    try:
        return _load_settings()
    except SettingsError as e:
        print(f"  {RED}✗{RESET} could not read Claude Code settings: {e}", file=sys.stderr)
        print(f"  {DIM}nothing was changed. Fix the JSON (or move the file aside) and re-run.{RESET}",
              file=sys.stderr)
        sys.exit(1)


def _is_our_hook(entry: dict) -> bool:
    s = str(entry)
    return "claude-voice" in s or "claude_voice" in s or "speak.py" in s


def cmd_setup(args=None):
    cfg = load_config()
    save_config(cfg)
    invoker = _invoker()

    settings = _settings_or_exit()
    hooks = settings.get("hooks", {})

    stop_hooks = [h for h in hooks.get("Stop", []) if not _is_our_hook(h)]
    stop_hooks.append({
        "matcher": "",
        "hooks": [{
            "type": "command",
            "command": invoker,
            "timeout": 120,
            "async": True,
        }],
    })
    hooks["Stop"] = stop_hooks

    # UserPromptSubmit auto-claims the current terminal so a Stop hook in a
    # different tab does not also speak when responses finish simultaneously.
    # summary-context must run synchronously: Claude Code delivers an async
    # hook's added context one turn late. It prints nothing while summary
    # mode is off.
    prompt_hooks = [h for h in hooks.get("UserPromptSubmit", []) if not _is_our_hook(h)]
    prompt_hooks.append({
        "matcher": "",
        "hooks": [{
            "type": "command",
            "command": f"{invoker} claim",
            "timeout": 5,
            "async": True,
        }, {
            "type": "command",
            "command": f"{invoker} summary-context",
            "timeout": 5,
        }],
    })
    hooks["UserPromptSubmit"] = prompt_hooks

    settings["hooks"] = hooks
    _save_settings(settings)

    os.makedirs(os.path.dirname(COMMAND_PATH), exist_ok=True)
    with open(COMMAND_PATH, "w") as f:
        f.write(SLASH_TEMPLATE.format(invoker=invoker))

    provider = cfg.get("provider", "kokoro")
    print(f"\n  {GREEN}✓{RESET} {BOLD}claude-voice v{VERSION} installed{RESET}")
    print(f"    {LABEL}hooks{RESET}          Stop (speak) + UserPromptSubmit (claim terminal, summary mode)")
    print(f"    {LABEL}slash command{RESET}  {COMMAND_PATH}  {DIM}→ /voice in Claude Code{RESET}")
    print(f"    {LABEL}config{RESET}         {CONFIG_PATH}")
    print(f"    {LABEL}provider{RESET}       {provider} · {current_voice(cfg, provider)}")
    print(f"\n  Restart Claude Code, then try {CYAN}/voice status{RESET} inside it.")
    print(f"  Test now with {CYAN}claude-voice demo{RESET}\n")


def cmd_uninstall(args=None):
    settings = _settings_or_exit()
    hooks = settings.get("hooks", {})
    removed = 0
    for event in list(hooks):
        before = len(hooks[event])
        hooks[event] = [h for h in hooks[event] if not _is_our_hook(h)]
        removed += before - len(hooks[event])
        if not hooks[event]:
            del hooks[event]
    settings["hooks"] = hooks
    _save_settings(settings)
    had_cmd = os.path.exists(COMMAND_PATH)
    if had_cmd:
        os.unlink(COMMAND_PATH)
    if _daemon_alive():
        _send_to_daemon({"op": "shutdown"}, timeout=1.0)
    print(f"  {GREEN}✓{RESET} removed {removed} hook(s)"
          + (f" and {COMMAND_PATH}" if had_cmd else ""))
    print(f"  {DIM}config kept at {CONFIG_PATH} — delete it manually if you want a clean slate{RESET}")


# ── commands ──

def cmd_toggle_state(enable: bool | None, quiet: bool = False) -> str:
    cfg = load_config()
    cfg["enabled"] = (not cfg.get("enabled", True)) if enable is None else enable
    save_config(cfg)
    state = "on" if cfg["enabled"] else "off"
    if not quiet:
        color = GREEN if cfg["enabled"] else RED
        print(f"  claude-voice is now {color}{state}{RESET}")
    return state


def _hook_installed() -> bool:
    try:
        settings = _load_settings()
    except SettingsError:
        return False  # status is read-only; an unreadable file just reads as "not installed"
    return any(_is_our_hook(h) for h in settings.get("hooks", {}).get("Stop", []))


def _summary_hook_warning() -> str:
    """A note to run setup again when summary mode lacks its prompt hook, else ""."""
    try:
        settings = _load_settings()
    except SettingsError as e:
        return f"could not check its prompt hook: {e}"
    prompt_hooks = settings.get("hooks", {}).get("UserPromptSubmit", [])
    if any("summary-context" in str(h) for h in prompt_hooks):
        return ""
    return ("its prompt hook is not installed, so Claude is not asked for a summary line: "
            "run claude-voice setup again")


def cmd_status(args=None):
    cfg = load_config()
    provider = cfg.get("provider", "kokoro")
    enabled = cfg.get("enabled", True)
    state = f"{GREEN}● on{RESET}" if enabled else f"{RED}● off{RESET}"
    keys = []
    for p in ("openai", "elevenlabs", "grok"):
        ok = bool(get_key(cfg, p))
        keys.append(f"{p} {GREEN}✓{RESET}" if ok else f"{DIM}{p} ✗{RESET}")
    if _daemon_alive():
        d = _send_to_daemon({"op": "status"}, timeout=1.0) or {}
        daemon_line = f"{GREEN}running{RESET} {DIM}(pid {d.get('pid', '?')}, warm){RESET}"
        muted_here = _resolve_tty() in (d.get("muted_ttys") or [])
    else:
        daemon_line = f"{DIM}not running (starts on first speak){RESET}"
        muted_here = False
    print(f"\n  {BOLD}claude-voice{RESET} {LABEL}v{VERSION}{RESET}")
    print(f"  {LABEL}{'─' * 44}{RESET}")
    print(f"  {LABEL}state{RESET}      {state}"
          + (f"   {RED}(this terminal muted){RESET}" if muted_here else ""))
    print(f"  {LABEL}provider{RESET}   {provider_dot(provider)} {provider}  {DIM}{PROVIDERS[provider]['blurb']}{RESET}")
    print(f"  {LABEL}voice{RESET}      {current_voice(cfg, provider) or 'system default'}")
    print(f"  {LABEL}speed{RESET}      {cfg.get('speed', 1.0)}×   {LABEL}volume{RESET} {int(cfg.get('volume', 1.0) * 100)}%")
    print(f"  {LABEL}theme{RESET}      {cfg.get('theme', 'aurora')}")
    history_state = f"{GREEN}on{RESET}" if cfg.get("history_enabled", False) else f"{DIM}off{RESET}"
    print(f"  {LABEL}history{RESET}    {history_state}  {DIM}(private, opt-in){RESET}")
    summary_state = f"{GREEN}on{RESET}" if cfg.get("summary_mode", False) else f"{DIM}off{RESET}"
    print(f"  {LABEL}summary{RESET}    {summary_state}  {DIM}(speak Claude's summary line){RESET}")
    print(f"  {LABEL}daemon{RESET}     {daemon_line}")
    print(f"  {LABEL}hook{RESET}       {'installed' if _hook_installed() else RED + 'not installed — run claude-voice setup' + RESET}")
    print(f"  {LABEL}/voice{RESET}     {'installed' if os.path.exists(COMMAND_PATH) else RED + 'not installed — run claude-voice setup' + RESET}")
    print(f"  {LABEL}keys{RESET}       {' · '.join(keys)}")
    print()


def cmd_provider(args):
    cfg = load_config()
    if not args:
        cur = cfg.get("provider", "kokoro")
        print(f"\n  {BOLD}Providers{RESET}\n")
        for name, meta in PROVIDERS.items():
            marker = f" {GREEN}◀ current{RESET}" if name == cur else ""
            keyinfo = ""
            if meta["needs_key"]:
                keyinfo = f"  {GREEN}key ✓{RESET}" if get_key(cfg, name) else f"  {YELLOW}key needed{RESET}"
            print(f"  {provider_dot(name)} {CYAN}{name:12s}{RESET} {meta['blurb']}{keyinfo}{marker}")
        print(f"\n  {DIM}switch: claude-voice provider <name>{RESET}\n")
        return
    name = resolve_provider(args[0])
    cfg["provider"] = name
    save_config(cfg)
    voice = current_voice(cfg, name)
    print(f"  {GREEN}✓{RESET} provider → {provider_dot(name)} {BOLD}{name}{RESET} (voice: {voice or 'system default'})")
    if PROVIDERS[name]["needs_key"] and not get_key(cfg, name):
        env = ENV_KEYS[name][0]
        print(f"  {YELLOW}!{RESET} no API key yet — set {CYAN}{env}{RESET} or run "
              f"{CYAN}claude-voice key {name} <key>{RESET}")


def cmd_voice(args):
    cfg = load_config()
    provider = cfg.get("provider", "kokoro")
    if not args:
        print(f"  current voice ({provider}): {CYAN}{current_voice(cfg, provider) or 'system default'}{RESET}")
        print(f"  {DIM}set: claude-voice voice <name> · list: claude-voice voices{RESET}")
        return
    voice = args[0]
    if provider == "kokoro" and voice not in KOKORO_VOICES:
        print(f"  {YELLOW}!{RESET} '{voice}' is not a known kokoro voice — setting anyway")
    cfg.setdefault("voices", {})[provider] = voice
    save_config(cfg)
    print(f"  {GREEN}✓{RESET} {provider} voice → {CYAN}{voice}{RESET}")


def _list_system_voices() -> dict:
    if sys.platform == "darwin":
        try:
            out = subprocess.run(["say", "-v", "?"], capture_output=True, text=True, timeout=10).stdout
            voices = {}
            for line in out.splitlines():
                m = re.match(r"^(\S+(?: \S+)*?)\s{2,}(\S+)\s+#\s*(.*)$", line)
                if m and m.group(2).startswith("en"):
                    voices[m.group(1)] = m.group(3)[:50]
            return dict(list(voices.items())[:14]) or {"(system default)": "leave voice unset"}
        except (OSError, subprocess.TimeoutExpired):
            pass
    return {"(system default)": "leave voice unset"}


def cmd_voices(args):
    cfg = load_config()
    target = resolve_provider(args[0]) if args else cfg.get("provider", "kokoro")
    current = current_voice(cfg, target)
    catalogs = {
        "kokoro": KOKORO_VOICES,
        "openai": OPENAI_VOICES,
        "grok": GROK_VOICES,
        "system": _list_system_voices(),
    }
    if target == "elevenlabs":
        catalog = {k.capitalize(): "premade voice" for k in ELEVEN_KNOWN}
        key = get_key(cfg, "elevenlabs")
        if key:
            try:
                raw = http_request("https://api.elevenlabs.io/v1/voices", {"xi-api-key": key}, method="GET")
                catalog = {v["name"]: (v.get("labels") or {}).get("description") or
                           ", ".join(filter(None, (v.get("labels") or {}).values())) or "voice"
                           for v in json.loads(raw).get("voices", [])}
            except ProviderError as e:
                print(f"  {YELLOW}!{RESET} couldn't fetch account voices ({e}) — showing built-ins")
    elif target == "custom":
        catalog = {"(any)": "voice names depend on your endpoint"}
    else:
        catalog = catalogs[target]
    print(f"\n  {BOLD}{target} voices{RESET}\n")
    for vid, desc in catalog.items():
        marker = f" {GREEN}◀{RESET}" if vid.lower() == (current or "").lower() else ""
        print(f"  {CYAN}{vid:18s}{RESET} {desc}{marker}")
    if target == "grok":
        print(f"\n  {DIM}xAI offers 80+ voices — any voice_id from docs.x.ai works here{RESET}")
    print(f"\n  {DIM}set: claude-voice voice <name>{RESET}\n")


def cmd_speed(args):
    cfg = load_config()
    if not args:
        print(f"  speed: {CYAN}{cfg.get('speed', 1.0)}×{RESET}")
        return
    try:
        val = float(args[0].rstrip("x×"))
        if not 0.25 <= val <= 4.0:
            raise ValueError
    except ValueError:
        print(f"  {RED}✗{RESET} speed must be a number between 0.25 and 4.0")
        return
    cfg["speed"] = val
    save_config(cfg)
    print(f"  {GREEN}✓{RESET} speed → {CYAN}{val}×{RESET}")


def cmd_volume(args):
    cfg = load_config()
    if not args:
        print(f"  volume: {CYAN}{int(cfg.get('volume', 1.0) * 100)}%{RESET}")
        return
    try:
        raw = args[0].rstrip("%")
        val = float(raw)
        if val > 2:  # treat as percentage
            val /= 100.0
        if not 0.0 <= val <= 2.0:
            raise ValueError
    except ValueError:
        print(f"  {RED}✗{RESET} volume must be 0-2 (or 0-200%)")
        return
    cfg["volume"] = val
    save_config(cfg)
    print(f"  {GREEN}✓{RESET} volume → {CYAN}{int(val * 100)}%{RESET}")


def cmd_theme(args):
    cfg = load_config()
    if not args:
        print(f"\n  {BOLD}Themes{RESET}  {DIM}(current: {cfg.get('theme', 'aurora')}){RESET}\n")
        for name, t in THEMES.items():
            sw = _rgb(t["accent"])
            print(f"  {sw}━━━━━{RESET} {name}")
        print(f"\n  {DIM}set: claude-voice theme <name>{RESET}\n")
        return
    name = args[0].lower()
    if name not in THEMES:
        print(f"  {RED}✗{RESET} unknown theme. Available: {', '.join(THEMES)}")
        return
    cfg["theme"] = name
    save_config(cfg)
    set_theme(name)
    print(f"  {GREEN}✓{RESET} theme → {HIGHLIGHT}{name}{RESET} {BAR_FILL}━━━━━━{RESET}")


def cmd_announce(args):
    cfg = load_config()
    if not args:
        state = "on" if cfg.get("announce_project", False) else "off"
        print(f"  announce project: {CYAN}{state}{RESET}")
        return
    val = args[0].lower()
    if val not in ("on", "off"):
        print(f"  {RED}✗{RESET} usage: claude-voice announce on|off")
        return
    cfg["announce_project"] = val == "on"
    save_config(cfg)
    print(f"  {GREEN}✓{RESET} announce project → {CYAN}{val}{RESET}")


def cmd_summary(args):
    cfg = load_config()
    if not args:
        state = "on" if cfg.get("summary_mode", False) else "off"
        print(f"  summary mode: {CYAN}{state}{RESET}")
        return
    val = args[0].lower()
    if val not in ("on", "off"):
        print(f"  {RED}✗{RESET} usage: claude-voice summary on|off")
        return
    cfg["summary_mode"] = val == "on"
    save_config(cfg)
    print(f"  {GREEN}✓{RESET} summary mode → {CYAN}{val}{RESET}")
    warning = _summary_hook_warning() if val == "on" else ""
    if warning:
        print(f"  {YELLOW}!{RESET} {warning}")


def cmd_key(args):
    cfg = load_config()
    keyed = [p for p in PROVIDERS if PROVIDERS[p]["needs_key"] or p == "custom"]
    if not args:
        print(f"\n  {BOLD}API keys{RESET}\n")
        for p in keyed:
            stored = (cfg.get("keys") or {}).get(p, "")
            env_hit = next((e for e in ENV_KEYS.get(p, []) if os.environ.get(e)), None)
            if stored:
                src = f"{GREEN}✓ stored{RESET} {DIM}({stored[:6]}…){RESET}"
            elif env_hit:
                src = f"{GREEN}✓ env{RESET} {DIM}({env_hit}){RESET}"
            else:
                src = f"{DIM}✗ none{RESET}"
            print(f"  {CYAN}{p:12s}{RESET} {src}")
        print(f"\n  {DIM}set: claude-voice key <provider> <api-key>{RESET}\n")
        return
    provider = resolve_provider(args[0])
    if provider not in keyed:
        print(f"  {provider} doesn't use an API key")
        return
    if len(args) < 2:
        print(f"  usage: claude-voice key {provider} <api-key>")
        return
    cfg.setdefault("keys", {})[provider] = args[1]
    save_config(cfg)
    print(f"  {GREEN}✓{RESET} {provider} key saved to {CONFIG_PATH} {DIM}(chmod 600){RESET}")


# ── per-terminal routing commands ──

def cmd_claim(args=None) -> None:
    """UserPromptSubmit hook: claim this terminal and pause current speech.

    If no daemon is running, spawn one without waiting so the model loads
    while Claude works on the reply instead of after it.
    """
    data = _read_hook_json()
    cfg = load_config()
    if (data.get("prompt") or "").lstrip().startswith("/voice"):
        return  # /voice runs its own playback command; don't pause under it
    enabled = cfg.get("enabled", True) and voice_rule(
        cfg, data.get("session_id"), data.get("cwd"))["enabled"]
    if not _daemon_alive():
        if enabled and cfg.get("use_daemon", True):
            _spawn_daemon()
        return
    _send_to_daemon({"op": "claim", "tty_path": _resolve_tty(), "claim": enabled,
                     "pause": cfg.get("pause_on_prompt", "same")}, timeout=1.0)


def cmd_summary_context(args=None) -> None:
    """UserPromptSubmit hook: in summary mode, ask Claude for a spoken summary line.

    Prints nothing, so adds no context, when summary mode or speech is off,
    when this session is silent, or for a /voice command.
    """
    data = _read_hook_json()
    cfg = load_config()
    if (data.get("prompt") or "").lstrip().startswith("/voice"):
        return
    if not (cfg.get("summary_mode", False) and cfg.get("enabled", True)):
        return
    if not voice_rule(cfg, data.get("session_id"), data.get("cwd"))["enabled"]:
        return
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
                                             "additionalContext": SUMMARY_INSTRUCTION}}))


def cmd_unclaim(args=None) -> None:
    if not _daemon_alive():
        return
    _send_to_daemon({"op": "unclaim"}, timeout=1.0)


def _mute_op(op: str) -> tuple[bool | None, str]:
    """Run a mute/unmute op against the daemon for this terminal.

    Returns (muted_state_or_None_on_error, tty_path).
    """
    tty_path = _resolve_tty()
    if not _ensure_daemon():
        return None, tty_path
    resp = _send_to_daemon({"op": op, "tty_path": tty_path}, timeout=1.5) or {}
    return resp.get("muted"), tty_path


def _print_mute_result(muted: bool | None, tty_path: str):
    if muted is True:
        print(f"  {RED}voice muted{RESET} for this terminal  {DIM}({tty_path}){RESET}")
    elif muted is False:
        print(f"  {GREEN}voice live{RESET} for this terminal  {DIM}({tty_path}){RESET}")
    else:
        print(f"  {RED}✗{RESET} daemon could not be reached")


def cmd_mute(args=None):
    _print_mute_result(*_mute_op("mute"))


def cmd_unmute(args=None):
    _print_mute_result(*_mute_op("unmute"))


def cmd_clip(args=None) -> None:
    """Speak the current clipboard contents.

    Designed to be bound to a global hotkey (see integrations/): highlight
    text anywhere, press the hotkey, hear it. Bypasses mute/claim gating
    because it's explicitly user-initiated.
    """
    text = ""
    for cmd in (["pbpaste"], ["wl-paste", "--no-newline"],
                ["xclip", "-selection", "clipboard", "-o"]):
        if shutil.which(cmd[0]):
            try:
                text = subprocess.run(cmd, capture_output=True, text=True, timeout=2.0).stdout
                break
            except (subprocess.TimeoutExpired, OSError):
                continue
    else:
        print(f"  {RED}✗{RESET} no clipboard tool found (pbpaste / wl-paste / xclip)")
        return

    text = clean_for_speech(text or "")
    if not text.strip():
        print(f"  {DIM}clipboard empty or unspeakable{RESET}")
        return

    cfg = load_config()
    max_chars = cfg.get("max_chars", MAX_CHARS) * 4  # clip explicitly opts into longer text
    if len(text) > max_chars:
        text = text[:max_chars].rsplit(" ", 1)[0] + "..."

    if not _ensure_daemon():
        # No daemon and couldn't spawn one — fall back to in-process for this one shot.
        try:
            speak_and_highlight(text, tty_path=_resolve_tty())
        except Exception:
            pass
        return

    resp = _send_to_daemon({
        "op": "speak",
        "text": text,
        "provider": cfg.get("provider", "kokoro"),
        "tty_path": _resolve_tty(),
        "override": True,
    }, timeout=3.0)
    if resp is None:
        print(f"  {RED}✗{RESET} daemon unreachable")


def cmd_history(args=None) -> None:
    """Enable, disable, or list private spoken-message history."""
    cfg = load_config()
    if args and args[0].lower() in ("on", "off", "status"):
        action = args[0].lower()
        if action in ("on", "off"):
            cfg["history_enabled"] = action == "on"
            save_config(cfg)
        state = "on" if cfg.get("history_enabled", False) else "off"
        print(f"  history: {CYAN}{state}{RESET}  {DIM}({HISTORY_PATH}, private mode 0600){RESET}")
        if action == "off" and os.path.exists(HISTORY_PATH):
            print(f"  {DIM}existing history is kept; disabling only stops new entries{RESET}")
        return

    entries = _read_history()
    if not entries:
        state = "enabled" if cfg.get("history_enabled", False) else "disabled"
        print(f"  {DIM}no spoken messages yet (history is {state}){RESET}")
        return
    n = 20
    if args:
        try:
            n = max(1, min(HISTORY_MAX_ENTRIES, int(args[0])))
        except ValueError:
            print(f"  {RED}✗{RESET} usage: claude-voice history [on|off|status|count]")
            return
    for i, e in enumerate(entries[:n], 1):
        when = time.strftime("%H:%M", time.localtime(e.get("ts", 0)))
        snippet = e.get("text", "").replace("\n", " ")
        if len(snippet) > 70:
            snippet = snippet[:70] + "…"
        print(f"  {CYAN}{i:3d}{RESET} {DIM}{when}{RESET}  {snippet}")


def cmd_replay(args=None) -> None:
    """Re-speak a message from history: claude-voice replay [n] (1 = latest)."""
    idx = 1
    if args:
        try:
            idx = max(1, int(float(args[0])))
        except ValueError:
            print(f"  {RED}✗{RESET} usage: claude-voice replay [n]")
            return
    entries = _read_history()
    if not entries:
        print(f"  {DIM}no spoken messages yet{RESET}")
        return
    if idx > len(entries):
        print(f"  {RED}✗{RESET} only {len(entries)} message(s) in history")
        return
    text = entries[idx - 1].get("text", "")
    if not text.strip():
        return

    cfg = load_config()
    if not _ensure_daemon():
        try:
            speak_and_highlight(text, tty_path=_resolve_tty(), record_history=False)
        except Exception:
            pass
        return
    resp = _send_to_daemon({
        "op": "speak",
        "text": text,
        "provider": cfg.get("provider", "kokoro"),
        "tty_path": _resolve_tty(),
        "override": True,
        "record_history": False,
    }, timeout=3.0)
    if resp is None:
        print(f"  {RED}✗{RESET} daemon unreachable")


def cmd_seek(args=None) -> None:
    """Jump within the last spoken message: claude-voice seek <seconds>."""
    try:
        pos = float(args[0])
    except (IndexError, TypeError, ValueError):
        print(f"  {RED}✗{RESET} usage: claude-voice seek <seconds>")
        return
    if not _daemon_alive():
        print(f"  {DIM}nothing to seek (daemon not running){RESET}")
        return
    resp = _send_to_daemon({"op": "seek", "pos": pos}, timeout=2.0)
    if resp and resp.get("error"):
        print(f"  {DIM}{resp['error']}{RESET}")


def cmd_playpause(args=None) -> None:
    """Toggle pause/resume of the last spoken message."""
    if not _daemon_alive():
        print(f"  {DIM}nothing playing (daemon not running){RESET}")
        return
    resp = _send_to_daemon({"op": "playpause"}, timeout=2.0) or {}
    if resp.get("error"):
        print(f"  {DIM}{resp['error']}{RESET}")
    else:
        print(f"  {GREEN}✓{RESET} {'paused' if resp.get('paused') else 'playing'}")


def cmd_playinfo(args=None) -> None:
    """Print JSON playback position of the last spoken message (for the panel)."""
    resp = _send_to_daemon({"op": "playinfo"}, timeout=1.0) if _daemon_alive() else None
    print(json.dumps(resp or {"pos": 0, "duration": 0, "playing": False}))


def cmd_stop(args=None) -> None:
    """Interrupt whatever the daemon is currently speaking."""
    if not _daemon_alive():
        print(f"  {DIM}nothing speaking (daemon not running){RESET}")
        return
    _send_to_daemon({"op": "stop"}, timeout=1.0)
    print(f"  {GREEN}✓{RESET} stopped")


def cmd_daemon_status(args=None) -> None:
    if not _daemon_alive():
        print(f"  {DIM}daemon not running (starts on first speak){RESET}")
        return
    resp = _send_to_daemon({"op": "status"}, timeout=1.0) or {}
    pid = resp.get("pid", "?")
    idle = resp.get("idle_s")
    idle_str = f"{idle:.0f}s" if isinstance(idle, (int, float)) else "?"
    active = resp.get("active_tty") or f"{DIM}(none){RESET}"
    print(f"  {GREEN}daemon running{RESET}  pid={pid}  idle={idle_str}  active_tty={active}")
    muted = resp.get("muted_ttys") or []
    if muted:
        print(f"  {RED}muted{RESET}: {', '.join(muted)}")


def cmd_daemon_stop(args=None) -> None:
    if not _daemon_alive():
        print(f"  {DIM}daemon not running{RESET}")
        return
    _send_to_daemon({"op": "shutdown"}, timeout=1.0)
    print("  daemon stopped")


def cmd_demo(args=None):
    cfg = load_config()
    provider = cfg.get("provider", "kokoro")
    voice = current_voice(cfg, provider)
    where = "local" if PROVIDERS[provider]["local"] else "cloud"
    print(f"\n  {BOLD}claude-voice demo{RESET}")
    print(f"  {LABEL}provider: {provider}  |  voice: {voice or 'default'}  |  {where}{RESET}\n")
    time.sleep(0.5)
    stats = speak_and_highlight(DEMO_TEXT, show_stats=True)
    if not stats or "error" in stats or not stats.get("finished"):
        failed = not stats or "error" in stats
        print(f"\n  {RED if failed else YELLOW}Demo {'failed' if failed else 'stopped'}.{RESET}")
        if failed:
            sys.exit(1)
        return
    print(f"\n  {GREEN}Demo complete.{RESET}")
    print(f"  {LABEL}ttfa={stats['ttfa']:.2f}s · gen={stats['gen_time']:.2f}s · "
          f"{stats['words']} words{RESET}\n")


def cmd_benchmark(args=None):
    cfg = load_config()
    provider = cfg.get("provider", "kokoro")
    voice = current_voice(cfg, provider)
    print(f"\n  {BOLD}claude-voice benchmark{RESET}")
    print(f"  {LABEL}provider: {provider}  |  voice: {voice or 'default'}{RESET}")
    print(f"  {LABEL}running 3 tests...{RESET}\n")

    labels = ["Short (2 words)", "Medium (15 words)", "Long (50 words)"]
    results = []
    for i, sentence in enumerate(BENCHMARK_SENTENCES):
        print(f"  {DIM}[{i + 1}/3] {labels[i]}...{RESET}", end="", flush=True)
        stats = speak_and_highlight(sentence, show_stats=True)
        if not stats or "error" in stats or not stats.get("finished"):
            failed = not stats or "error" in stats
            outcome = "failed" if failed else "stopped"
            print(f"\r\033[K  {RED if failed else YELLOW}[{i + 1}/3] {labels[i]} {outcome}{RESET}")
            if failed:
                sys.exit(1)
            return
        results.append(stats)
        print(f"\r\033[K  {GREEN}[{i + 1}/3] {labels[i]}{RESET}  "
              f"ttfa={stats['ttfa']:.2f}s  gen={stats['gen_time']:.2f}s  "
              f"audio={stats['audio_duration']:.1f}s  total={stats['total_time']:.2f}s")
        time.sleep(0.3)

    avg_ttfa = sum(r["ttfa"] for r in results) / len(results)
    avg_gen = sum(r["gen_time"] for r in results) / len(results)
    print(f"\n  {LABEL}{'─' * 52}{RESET}")
    print(f"  {BOLD}Results{RESET}")
    print(f"  {LABEL}Avg time to first audio:{RESET}  {CYAN}{avg_ttfa:.2f}s{RESET}")
    print(f"  {LABEL}Avg generation time:{RESET}      {CYAN}{avg_gen:.2f}s{RESET}")
    print(f"  {LABEL}Provider / voice:{RESET}          {provider} / {voice or 'default'}")
    print(f"  {LABEL}{'─' * 52}{RESET}")
    print(f"\n  {DIM}Shareable:{RESET}")
    print(f"  claude-voice benchmark: ttfa={avg_ttfa:.2f}s avg_gen={avg_gen:.2f}s "
          f"provider={provider} voice={voice or 'default'}")
    print()


def cmd_doctor(args=None):
    cfg = load_config()

    def check(label, ok, hint=""):
        mark = f"{GREEN}✓{RESET}" if ok else f"{RED}✗{RESET}"
        extra = f"  {DIM}{hint}{RESET}" if hint and not ok else ""
        print(f"  {mark} {label}{extra}")
        return ok

    print(f"\n  {BOLD}claude-voice doctor{RESET} {LABEL}v{VERSION}{RESET}\n")
    check(f"python {sys.version.split()[0]} ({sys.executable})", sys.version_info >= (3, 10))
    check("numpy + sounddevice", np is not None and sd is not None,
          "pip install sounddevice numpy")
    try:
        import kokoro  # noqa: F401
        has_kokoro = True
    except ImportError:
        has_kokoro = False
    check("kokoro (local voice)", has_kokoro, "pip install kokoro — or use another provider")
    if sd is not None:
        try:
            ok_dev = sd.query_devices(kind="output") is not None
        except Exception:
            ok_dev = False
        check("audio output device", ok_dev, "no output device found")
    check("ffmpeg (decodes cloud mp3 audio)", bool(shutil.which("ffmpeg")), "brew install ffmpeg")
    if sys.platform != "darwin":
        check("espeak-ng (system provider)", bool(shutil.which("espeak-ng") or shutil.which("espeak")),
              "apt install espeak-ng")
    check("Stop hook installed", _hook_installed(), "claude-voice setup")
    check("/voice slash command installed", os.path.exists(COMMAND_PATH), "claude-voice setup")
    provider = cfg.get("provider", "kokoro")
    if PROVIDERS[provider]["needs_key"]:
        check(f"API key for current provider ({provider})", bool(get_key(cfg, provider)),
              f"claude-voice key {provider} <key>")
    daemon = _daemon_alive()
    mark = f"{GREEN}✓{RESET}" if daemon else f"{DIM}·{RESET}"
    print(f"  {mark} daemon {'running (warm)' if daemon else 'not running — fine, spawns on first speak'}")
    print(f"\n  {LABEL}config:{RESET} {CONFIG_PATH}")
    print(f"  {LABEL}enabled:{RESET} {cfg.get('enabled', True)} · "
          f"{LABEL}provider:{RESET} {provider} · "
          f"{LABEL}voice:{RESET} {current_voice(cfg, provider) or 'default'}\n")


# ── /voice slash command backend (plain output, no ANSI) ──

def _keep_full_text(full_text: str) -> None:
    """Stop hook, silent reply: still replace this terminal's `/voice more` text.

    Skipped when no daemon runs, because then none is kept to go stale.
    """
    if _daemon_alive():
        _send_to_daemon({"op": "keep", "tty_path": _resolve_tty(), "full_text": full_text},
                        timeout=1.0)


def _read_full_reply(cfg: dict, rule: dict) -> str:
    """Ask the daemon to read this terminal's last whole reply; return a status line."""
    if not _daemon_alive():
        return "nothing to read: the daemon keeps the last reply in memory and is not running"
    provider = resolve_provider(rule["provider"]) if rule["provider"] else None
    resp = _send_to_daemon({"op": "more", "tty_path": _resolve_tty(), "provider": provider,
                            "voice": rule["voice"], "render": cfg.get("hook_karaoke", False)},
                           timeout=3.0)
    if resp is None:
        return "error: the daemon did not answer; try claude-voice daemon-status"
    return resp.get("error") or "reading the full reply"


def cmd_slash(args):
    cfg = load_config()

    def plain_status() -> str:
        provider = cfg.get("provider", "kokoro")
        state = "ON" if cfg.get("enabled", True) else "OFF"
        return (f"voice is {state} · provider: {provider} · voice: "
                f"{current_voice(cfg, provider) or 'default'} · speed: {cfg.get('speed', 1.0)}x "
                f"· volume: {int(cfg.get('volume', 1.0) * 100)}% · theme: {cfg.get('theme', 'aurora')} "
                f"· history: {'ON' if cfg.get('history_enabled', False) else 'OFF'} "
                f"· summary: {'ON' if cfg.get('summary_mode', False) else 'OFF'}")

    session_id = os.environ.get("CLAUDE_CODE_SESSION_ID")
    project_dir = _project_key(os.environ.get("CLAUDE_PROJECT_DIR"))

    def rule_status() -> str:
        rule = voice_rule(cfg, session_id, project_dir)
        provider = rule["provider"] or cfg.get("provider", "kokoro")
        voice = rule["voice"] or current_voice(cfg, provider)
        return (f"this session: {'SPEAKS' if rule['enabled'] else 'SILENT'} · {provider}/{voice} "
                f"(from {rule['source']})")

    def set_rule(scope: str, rest: list[str]) -> str:
        if not rest:
            return rule_status()
        verb = rest[0].lower()
        if scope == "session":
            if not session_id:
                return "error: CLAUDE_CODE_SESSION_ID not set; run /voice inside Claude Code"
            entry = {}
        else:
            entry = cfg.setdefault("projects", {}).setdefault(project_dir, {})
        if verb in ("on", "off"):
            entry["enabled"] = verb == "on"
        elif verb == "voice" and len(rest) > 1:
            entry["voice"] = rest[1]
        elif verb == "provider" and len(rest) > 1:
            entry["provider"] = resolve_provider(rest[1])
        elif verb in ("clear", "reset"):
            entry.clear()
        else:
            return f"usage: /voice {scope} on|off|voice <name>|provider <name>|clear"
        if scope == "session":
            _update_session(session_id, verb, entry.get(verb))
        else:
            if not entry:
                cfg["projects"].pop(project_dir, None)
            save_config(cfg)
        return f"{scope} rule updated — {rule_status()}"

    if not args or args[0] in ("status", "state"):
        print(f"{plain_status()}\n{rule_status()}")
        return
    action, rest = args[0].lower(), args[1:]
    try:
        if action in ("on", "off", "toggle"):
            state = cmd_toggle_state({"on": True, "off": False}.get(action), quiet=True)
            print(f"voice output is now {state.upper()} ({plain_status()})")
        elif action in ("mute", "unmute"):
            muted, tty_path = _mute_op(action)
            if muted is None:
                print("error: daemon unreachable")
            else:
                print(f"this terminal ({tty_path}) is now {'MUTED' if muted else 'LIVE'} "
                      "(other terminals unaffected)")
        elif action == "provider" and rest:
            name = resolve_provider(rest[0])
            cfg["provider"] = name
            save_config(cfg)
            note = ""
            if PROVIDERS[name]["needs_key"] and not get_key(cfg, name):
                note = (f" — WARNING: no API key set. User must run: "
                        f"claude-voice key {name} <key> (or set {ENV_KEYS[name][0]})")
            print(f"provider switched to {name} (voice: {current_voice(cfg, name) or 'default'}){note}")
        elif action == "voice" and rest:
            provider = cfg.get("provider", "kokoro")
            cfg.setdefault("voices", {})[provider] = rest[0]
            save_config(cfg)
            print(f"{provider} voice set to {rest[0]}")
        elif action == "speed" and rest:
            cfg["speed"] = max(0.25, min(4.0, float(rest[0].rstrip("x×"))))
            save_config(cfg)
            print(f"speed set to {cfg['speed']}x")
        elif action == "volume" and rest:
            v = float(rest[0].rstrip("%"))
            cfg["volume"] = max(0.0, min(2.0, v / 100.0 if v > 2 else v))
            save_config(cfg)
            print(f"volume set to {int(cfg['volume'] * 100)}%")
        elif action == "theme" and rest and rest[0].lower() in THEMES:
            cfg["theme"] = rest[0].lower()
            save_config(cfg)
            print(f"theme set to {cfg['theme']}")
        elif action == "announce" and rest and rest[0].lower() in ("on", "off"):
            cfg["announce_project"] = rest[0].lower() == "on"
            save_config(cfg)
            print(f"announce project set to {rest[0].lower()}")
        elif action == "history" and rest and rest[0].lower() in ("on", "off"):
            cfg["history_enabled"] = rest[0].lower() == "on"
            save_config(cfg)
            print(f"private response history set to {rest[0].lower()}")
        elif action == "summary" and rest and rest[0].lower() in ("on", "off"):
            cfg["summary_mode"] = rest[0].lower() == "on"
            save_config(cfg)
            warning = _summary_hook_warning() if cfg["summary_mode"] else ""
            print(f"summary mode set to {rest[0].lower()}" + (f" — WARNING: {warning}" if warning else ""))
        elif action == "more":
            print(_read_full_reply(cfg, voice_rule(cfg, session_id, project_dir)))
        elif action in ("stop", "pause", "resume"):
            if not _daemon_alive():
                print("nothing is playing")
            else:
                resp = _send_to_daemon({"op": action}, timeout=1.5) or {}
                done = {"stop": "stopped", "pause": "paused", "resume": "resumed"}[action]
                print(resp.get("error") or done)
        elif action in ("session", "project"):
            print(set_rule(action, rest))
        elif action == "default" and rest and rest[0].lower() in ("on", "off"):
            cfg["default_enabled"] = rest[0].lower() == "on"
            save_config(cfg)
            print(f"sessions without a rule now {'SPEAK' if cfg['default_enabled'] else 'stay SILENT'}"
                  f" — {rule_status()}")
        elif action == "pronounce":
            table = cfg.setdefault("pronunciations", {})
            if len(rest) >= 2:
                table[rest[0]] = " ".join(rest[1:])
                save_config(cfg)
                print(f"'{rest[0]}' will be spoken as '{table[rest[0]]}'")
            elif len(rest) == 1 and rest[0] in table:
                del table[rest[0]]
                save_config(cfg)
                print(f"removed pronunciation for '{rest[0]}'")
            else:
                print(f"{len(table)} custom pronunciations (config: {CONFIG_PATH}); "
                      "usage: /voice pronounce <term> <spoken form>  |  /voice pronounce <term> to remove")
        elif action == "voices":
            target = cfg.get("provider", "kokoro")
            names = {"kokoro": list(KOKORO_VOICES), "openai": list(OPENAI_VOICES),
                     "grok": list(GROK_VOICES), "elevenlabs": [k.capitalize() for k in ELEVEN_KNOWN],
                     "system": ["(system default)"], "custom": ["(depends on endpoint)"]}[target]
            print(f"{target} voices: {', '.join(names)}")
        elif action == "providers":
            print("providers: " + ", ".join(f"{p} ({PROVIDERS[p]['blurb']})" for p in PROVIDERS))
        else:
            print("usage: /voice [on|off|toggle|mute|unmute|status|stop|pause|resume|more|summary on|off|"
                  "pronounce <term> <spoken>|"
                  "session on|off|voice <v>|clear|project on|off|voice <v>|clear|default on|off|"
                  "provider <name>|voice <name>|"
                  "speed <x>|volume <x>|theme <name>|announce on|off|history on|off|voices|providers]")
    except (ProviderError, ValueError) as e:
        print(f"error: {e}")


# ── main ──

COMMANDS = {
    "setup": cmd_setup,
    "uninstall": cmd_uninstall,
    "on": lambda a: cmd_toggle_state(True),
    "off": lambda a: cmd_toggle_state(False),
    "toggle": lambda a: cmd_toggle_state(None),
    "mute": cmd_mute,
    "unmute": cmd_unmute,
    "claim": cmd_claim,
    "summary-context": cmd_summary_context,
    "unclaim": cmd_unclaim,
    "summary": cmd_summary,
    "clip": cmd_clip,
    "stop": cmd_stop,
    "history": cmd_history,
    "replay": cmd_replay,
    "seek": cmd_seek,
    "playpause": cmd_playpause,
    "pause": lambda a: _send_to_daemon({"op": "pause"}, timeout=1.0) if _daemon_alive() else None,
    "resume": lambda a: _send_to_daemon({"op": "resume"}, timeout=1.0) if _daemon_alive() else None,
    "playinfo": cmd_playinfo,
    "daemon": cmd_daemon,
    "daemon-status": cmd_daemon_status,
    "daemon-stop": cmd_daemon_stop,
    "status": cmd_status,
    "provider": cmd_provider,
    "providers": lambda a: cmd_provider([]),
    "voice": cmd_voice,
    "voices": cmd_voices,
    "speed": cmd_speed,
    "volume": cmd_volume,
    "theme": cmd_theme,
    "announce": cmd_announce,
    "key": cmd_key,
    "demo": cmd_demo,
    "benchmark": cmd_benchmark,
    "doctor": cmd_doctor,
    "slash": cmd_slash,
}


def main():
    load_config()

    if len(sys.argv) >= 2 and sys.argv[1] in COMMANDS:
        COMMANDS[sys.argv[1]](sys.argv[2:])
        sys.exit(0)

    parser = argparse.ArgumentParser(
        description="Claude Code TTS with karaoke word highlighting",
        usage="claude-voice [command] or claude-voice [options] [text]  "
              "(commands: " + ", ".join(COMMANDS) + ")",
    )
    parser.add_argument("text", nargs="*", help="Text to speak")
    parser.add_argument("--provider", "-p", default=None, help="TTS provider for this run")
    parser.add_argument("--voice", "-v", default=None, help="Voice for this run")
    parser.add_argument("--voices", action="store_true", help="List voices (legacy)")
    parser.add_argument("--long", action="store_true", help="No truncation — speak full text")
    parser.add_argument("--daemon", action="store_true", help="Run as TTS daemon (internal)")
    parser.add_argument("--no-daemon", action="store_true",
                        help="Force in-process speak; never spawn or use the daemon")
    parser.add_argument("--version", action="version", version=f"claude-voice {VERSION}")
    args = parser.parse_args()

    if args.daemon:
        cmd_daemon()
        sys.exit(0)

    if args.voices:
        cmd_voices([args.provider] if args.provider else [])
        sys.exit(0)

    cfg = load_config()
    provider = resolve_provider(args.provider) if args.provider else None

    text = None
    hook_mode = False
    max_chars = None if args.long else cfg.get("max_chars", MAX_CHARS)
    voice = args.voice
    if args.text:
        text = " ".join(args.text)
    elif not sys.stdin.isatty():
        hook_mode = True
        if not cfg.get("enabled", True):
            sys.exit(0)
        raw = sys.stdin.read().strip()
        try:
            hook = json.loads(raw)
        except json.JSONDecodeError:
            hook = None
        if isinstance(hook, dict):
            if _turn_was_voice_command(hook):
                sys.exit(0)
            rule = voice_rule(cfg, hook.get("session_id"), hook.get("cwd"))
            if not rule["enabled"]:
                _keep_full_text(hook_speech(extract_hook_text(raw), cfg, max_chars)[1])
                sys.exit(0)
            if rule["provider"] and not provider:
                provider = resolve_provider(rule["provider"])
            voice = voice or rule["voice"]
        text = extract_hook_text(raw)

    if not text or not text.strip():
        sys.exit(0)

    full_text = ""
    if hook_mode:
        text, full_text = hook_speech(text, cfg, max_chars)
        if not text:
            _keep_full_text(full_text)
            sys.exit(0)
        if cfg.get("announce_project", False):
            project = os.path.basename(os.getcwd().rstrip("/")) or "root"
            text = f"{project}. {text}"
    else:
        text = clean_for_speech(text)
    if not text:
        sys.exit(0)

    tty_path = _resolve_tty()
    use_daemon = cfg.get("use_daemon", True) and not args.no_daemon
    # Draw karaoke (and grab keypresses) only on a terminal this process owns;
    # a tty found by walking up to Claude Code belongs to its TUI.
    owns_tty = any(os.isatty(fd) for fd in (0, 1, 2))
    render = owns_tty if not hook_mode else cfg.get("hook_karaoke", False)

    if use_daemon and _ensure_daemon():
        resp = _send_to_daemon({
            "op": "speak",
            "text": text,
            "provider": provider or cfg.get("provider", "kokoro"),
            "voice": voice,
            "tty_path": tty_path,
            "render": render,
            "full_text": full_text,
        }, timeout=5.0)
        # "queued" → the daemon is speaking; "skipped" → it deliberately
        # declined (muted / another terminal owns the voice). Either way,
        # do NOT fall through to in-process playback.
        if resp is not None and ("queued" in resp or "skipped" in resp):
            sys.exit(0)
        # Daemon reachable but request errored — fall through to in-process.

    try:
        result = speak_and_highlight(text, provider=provider, voice=voice, tty_path=tty_path,
                                     render=render)
        if "error" in result and not hook_mode:
            sys.exit(1)
    except Exception as e:
        if _tty:
            _tty.write(SHOW_CURSOR)
            _tty.flush()
        if not hook_mode:
            print(f"  {RED}✗{RESET} {e}")
        sys.exit(0 if hook_mode else 1)


if __name__ == "__main__":
    main()
