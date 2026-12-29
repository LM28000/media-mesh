"""Sessions HLS ffmpeg : remux (vidéo copiée) et transcodage H.264 (processeur).

Remux : ffmpeg produit sa propre playlist (type EVENT) ; copier la vidéo est rapide, le film entier
est disponible en une à deux minutes.

Transcodage : la playlist VOD complète est générée d'avance (segments de SEG_SEC secondes, images clés
forcées aux mêmes instants). Un segment demandé loin de la position de ffmpeg relance ffmpeg à cet
endroit (-ss) : on peut donc avancer n'importe où dans le film sans attendre.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
import shutil
import signal
import time
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger("mesh.hls")

SEG_SEC = 4
NAME_RE = re.compile(r"^(index\.m3u8|init\.mp4|seg\d{5}\.(ts|m4s))$")
SEGMENT_RE = re.compile(r"^seg(\d{5})\.(ts|m4s)$")
# L'identifiant de session sert de nom de dossier (supprimé à la fin) : UUID strict, jamais « .. ».
SESSION_ID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
WAIT_SEGMENT_SEC = 30
LOOKAHEAD_SEGMENTS = 4  # au-delà, on relance ffmpeg plutôt que d'attendre
KEEP_BEHIND_SEGMENTS = 30  # segments déjà servis conservés (retour arrière court) en transcodage
IDLE_TIMEOUT_SEC = {"remux": 120, "transcode": 60}

PROFILES = {
    "h264-1080": {"max_width": 1920, "maxrate": "8M", "bufsize": "16M", "crf": "21"},
    "h264-720": {"max_width": 1280, "maxrate": "4M", "bufsize": "8M", "crf": "22"},
}


class SlotsFull(Exception):
    pass


class UnknownSession(Exception):
    pass


@dataclass
class HlsSession:
    id: str
    source_id: str
    abs_path: str
    mode: str  # remux | transcode
    profile: str
    duration: float
    video_codec: str | None
    audio_codec: str | None
    audio_index: int | None
    dir: Path
    proc: asyncio.subprocess.Process | None = None
    start_seg: int = 0
    last_access: float = field(default_factory=time.monotonic)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    @property
    def segment_ext(self) -> str:
        # HEVC copié : segments fMP4 (exigés par Safari) ; sinon MPEG-TS.
        return "m4s" if self.mode == "remux" and self.video_codec == "hevc" else "ts"

    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.returncode is None


def default_audio(summary: dict, wanted: int | None = None) -> tuple[int | None, str | None]:
    """Piste audio : celle demandée par la gateway si elle existe, sinon celle par défaut."""
    audio = [t for t in summary.get("tracks", []) if t["kind"] == "audio"]
    track = next((t for t in audio if wanted is not None and t["idx"] == wanted), None)
    track = track or next((t for t in audio if t.get("is_default")), audio[0] if audio else None)
    return (track["idx"], track["codec"]) if track else (None, None)


def remux_command(s: HlsSession, threads: int) -> list[str]:
    cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-i", s.abs_path, "-map", "0:v:0"]
    if s.audio_index is not None:
        cmd += ["-map", f"0:{s.audio_index}"]
        cmd += ["-c:a", "copy"] if s.audio_codec == "aac" else ["-c:a", "aac", "-ac", "2", "-b:a", "192k"]
    cmd += ["-c:v", "copy", "-threads", str(threads), "-f", "hls", "-hls_time", "6", "-hls_list_size", "0",
            "-hls_playlist_type", "event", "-hls_flags", "independent_segments+temp_file"]
    if s.segment_ext == "m4s":
        cmd += ["-hls_segment_type", "fmp4", "-hls_fmp4_init_filename", "init.mp4", "-tag:v", "hvc1"]
    cmd += ["-hls_segment_filename", str(s.dir / f"seg%05d.{s.segment_ext}"), str(s.dir / "index.m3u8")]
    return cmd


def transcode_command(s: HlsSession, start_seg: int, threads: int) -> list[str]:
    p = PROFILES[s.profile]
    start = start_seg * SEG_SEC
    cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error"]
    if start:
        cmd += ["-ss", str(start)]
    cmd += ["-i", s.abs_path, "-map", "0:v:0"]
    if s.audio_index is not None:
        cmd += ["-map", f"0:{s.audio_index}", "-c:a", "aac", "-ac", "2", "-b:a", "160k"]
    cmd += [
        "-c:v", "libx264", "-preset", "veryfast", "-profile:v", "high", "-pix_fmt", "yuv420p",
        "-vf", f"scale='min({p['max_width']},iw)':-2",
        "-crf", p["crf"], "-maxrate", p["maxrate"], "-bufsize", p["bufsize"],
        "-force_key_frames", f"expr:gte(t,n_forced*{SEG_SEC})", "-sc_threshold", "0",
        "-threads", str(threads),
        "-output_ts_offset", str(start),
        "-f", "hls", "-hls_time", str(SEG_SEC), "-hls_list_size", "0", "-start_number", str(start_seg),
        "-hls_flags", "independent_segments+temp_file",
        "-hls_segment_filename", str(s.dir / "seg%05d.ts"), str(s.dir / "ffmpeg.m3u8"),
    ]
    return cmd


def vod_playlist(duration: float) -> str:
    count = max(1, math.ceil(duration / SEG_SEC))
    lines = ["#EXTM3U", "#EXT-X-VERSION:3", f"#EXT-X-TARGETDURATION:{SEG_SEC + 1}", "#EXT-X-PLAYLIST-TYPE:VOD",
             "#EXT-X-MEDIA-SEQUENCE:0", "#EXT-X-INDEPENDENT-SEGMENTS"]
    for i in range(count):
        seg_len = min(SEG_SEC, duration - i * SEG_SEC) if duration else SEG_SEC
        lines += [f"#EXTINF:{max(seg_len, 0.1):.3f},", f"seg{i:05d}.ts"]
    lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines) + "\n"


class HlsManager:
    def __init__(self, tmp_root: str, max_transcodes: int, max_remux: int, threads: int):
        self.root = Path(tmp_root)
        shutil.rmtree(self.root, ignore_errors=True)  # restes d'une exécution précédente
        self.root.mkdir(parents=True, exist_ok=True)
        self.max_transcodes, self.max_remux, self.threads = max_transcodes, max_remux, threads
        self.sessions: dict[str, HlsSession] = {}

    @property
    def active_transcodes(self) -> int:
        return sum(1 for s in self.sessions.values() if s.mode == "transcode")

    def _count(self, mode: str) -> int:
        return sum(1 for s in self.sessions.values() if s.mode == mode)

    async def create(
        self, session_id: str, source_id: str, abs_path: str, summary: dict, mode: str, profile: str, audio_index: int | None = None
    ) -> HlsSession:
        if not SESSION_ID_RE.match(session_id):
            raise ValueError("identifiant de session invalide")
        existing = self.sessions.get(session_id)
        if existing:
            existing.last_access = time.monotonic()
            return existing
        if mode == "transcode" and self._count("transcode") >= self.max_transcodes:
            raise SlotsFull(f"{self.max_transcodes} transcodage(s) déjà en cours")
        if mode == "remux" and self._count("remux") >= self.max_remux:
            raise SlotsFull(f"{self.max_remux} remux déjà en cours")
        if mode == "transcode" and profile not in PROFILES:
            raise ValueError(f"profil inconnu : {profile}")
        audio_index, audio_codec = default_audio(summary, audio_index)
        s = HlsSession(
            id=session_id, source_id=source_id, abs_path=abs_path, mode=mode, profile=profile,
            duration=float(summary.get("duration_sec") or 0), video_codec=summary.get("video_codec"),
            audio_codec=audio_codec, audio_index=audio_index, dir=self.root / session_id,
        )
        s.dir.mkdir(parents=True, exist_ok=True)
        self.sessions[session_id] = s
        if mode == "remux":
            await self._spawn(s, remux_command(s, self.threads))
        log.info("session HLS %s : %s %s (%s)", session_id, mode, profile, Path(abs_path).name)
        return s

    async def _spawn(self, s: HlsSession, cmd: list[str]) -> None:
        await self._kill(s)
        stderr = open(s.dir / "ffmpeg.log", "ab")  # noqa: SIM115 — fermé avec le processus
        try:
            s.proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.DEVNULL, stderr=stderr)
        finally:
            stderr.close()

    async def _kill(self, s: HlsSession) -> None:
        if not s.running:
            return
        s.proc.send_signal(signal.SIGTERM)
        try:
            await asyncio.wait_for(s.proc.wait(), timeout=5)
        except TimeoutError:
            s.proc.kill()
            await s.proc.wait()

    def get(self, session_id: str) -> HlsSession:
        s = self.sessions.get(session_id)
        if s is None:
            raise UnknownSession(session_id)
        s.last_access = time.monotonic()
        return s

    async def playlist(self, session_id: str) -> str:
        s = self.get(session_id)
        if s.mode == "transcode":
            return vod_playlist(s.duration)
        path = s.dir / "index.m3u8"
        deadline = time.monotonic() + WAIT_SEGMENT_SEC
        while time.monotonic() < deadline:
            if path.exists():
                text = path.read_text()
                if "#EXTINF" in text:
                    return text
            if not s.running and not path.exists():
                break
            await asyncio.sleep(0.2)
        raise TimeoutError("ffmpeg n'a produit aucun segment")

    def _highest_segment(self, s: HlsSession) -> int:
        indices = [int(m.group(1)) for p in s.dir.iterdir() if (m := SEGMENT_RE.match(p.name))]
        return max(indices, default=s.start_seg - 1)

    async def segment(self, session_id: str, name: str) -> Path:
        s = self.get(session_id)
        path = s.dir / name
        if path.exists():
            return path
        m = SEGMENT_RE.match(name)
        if s.mode == "transcode" and m:
            index = int(m.group(1))
            async with s.lock:
                if not path.exists():
                    produced = self._highest_segment(s)
                    if not (s.running and s.start_seg <= index <= produced + LOOKAHEAD_SEGMENTS):
                        log.info("session %s : ffmpeg (re)lancé au segment %d", session_id, index)
                        s.start_seg = index
                        await self._spawn(s, transcode_command(s, index, self.threads))
            self._prune(s, index)
        deadline = time.monotonic() + WAIT_SEGMENT_SEC
        while time.monotonic() < deadline:
            if path.exists():
                return path
            if not s.running:
                break
            await asyncio.sleep(0.1)
        if path.exists():
            return path
        raise FileNotFoundError(name)

    def _prune(self, s: HlsSession, current: int) -> None:
        for p in s.dir.iterdir():
            m = SEGMENT_RE.match(p.name)
            if m and int(m.group(1)) < current - KEEP_BEHIND_SEGMENTS:
                p.unlink(missing_ok=True)

    async def close(self, session_id: str, reason: str = "fin") -> None:
        s = self.sessions.pop(session_id, None)
        if s is None:
            return
        await self._kill(s)
        shutil.rmtree(s.dir, ignore_errors=True)
        log.info("session HLS %s fermée (%s)", session_id, reason)

    async def reap_loop(self) -> None:
        while True:
            await asyncio.sleep(5)
            now = time.monotonic()
            for sid, s in list(self.sessions.items()):
                if now - s.last_access > IDLE_TIMEOUT_SEC[s.mode]:
                    await self.close(sid, "inactive")

    async def shutdown(self) -> None:
        for sid in list(self.sessions):
            await self.close(sid, "arrêt de l'agent")
