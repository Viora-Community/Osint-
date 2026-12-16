"""Captions for a video or audio file, made with NVIDIA's hosted Parakeet speech model.

The upload is saved to a private temporary folder, its sound track is cut into short 16 kHz mono pieces with ffmpeg,
and each piece is sent to NVIDIA for transcription. The result is plain text plus SRT and WebVTT captions. The
temporary files are deleted as soon as the job ends, and the finished captions are kept in memory for a short time.
"""
from __future__ import annotations

import html
import logging
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
import wave
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable, Optional

log = logging.getLogger("sherlock.captions")

SAMPLE_RATE = 16_000
LINE_CHARS = 42          # one caption line, the usual broadcast limit
CUE_SECONDS = 6.0        # longest a single caption stays on screen
PAUSE_SECONDS = 0.8      # a silence this long ends a caption
RETRIES = 2


class CaptionError(Exception):
    """A problem the person can act on. The message is safe to show."""


class Busy(Exception):
    pass


# --- Reading the upload ----------------------------------------------------------------------------------------------

def sniff(head: bytes) -> Optional[str]:
    """The ffmpeg demuxer for a file, from its first bytes; None if it is not a recognised audio or video file.

    ffmpeg is told exactly which demuxer to use. That keeps playlist and script formats (which can point ffmpeg at
    other files or at the network) out of reach, whatever the file is called.
    """
    if len(head) < 12:
        return None
    if head[4:8] in (b"ftyp", b"moov", b"mdat", b"free", b"wide"):
        return "mov"                                  # MP4, MOV, M4A, 3GP
    if head[:4] == b"\x1a\x45\xdf\xa3":
        return "matroska"                             # MKV, WebM
    if head[:4] == b"RIFF" and head[8:12] == b"AVI ":
        return "avi"
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "wav"
    if head[:4] == b"OggS":
        return "ogg"
    if head[:4] == b"fLaC":
        return "flac"
    if head[:3] == b"FLV":
        return "flv"
    if head[:4] == bytes.fromhex("3026b275"):
        return "asf"                                  # WMV, WMA
    if head[:3] == b"ID3":
        return "mp3"
    if head[0] == 0xFF and head[1] & 0xE0 == 0xE0:
        return "aac" if head[1] & 0x06 == 0 else "mp3"
    if head[0] == 0x47 and len(head) > 188 and head[188] == 0x47:
        return "mpegts"
    return None


def ffmpeg_path() -> str:
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        raise CaptionError("Captions are not available on this server (ffmpeg is missing).") from None


def extract_audio(source: Path, demuxer: str, folder: Path, chunk_seconds: int, max_seconds: int) -> list[Path]:
    """Cuts the sound track into consecutive WAV pieces of about chunk_seconds each."""
    command = [
        ffmpeg_path(), "-nostdin", "-v", "error", "-protocol_whitelist", "file",
        "-f", demuxer, "-i", str(source),
        "-vn", "-sn", "-dn", "-ac", "1", "-ar", str(SAMPLE_RATE), "-t", str(max_seconds + 1),
        "-f", "segment", "-segment_format", "wav", "-segment_time", str(chunk_seconds), "-reset_timestamps", "1",
        str(folder / "piece%04d.wav"),
    ]
    try:
        run = subprocess.run(command, capture_output=True, timeout=240, cwd=folder)
    except subprocess.TimeoutExpired:
        raise CaptionError("Reading that file took too long. Try a shorter one.") from None
    pieces = sorted(folder.glob("piece*.wav"))
    if run.returncode != 0 or not pieces:
        log.info("ffmpeg could not read an upload: %s", run.stderr[-300:].decode("utf-8", "replace"))
        raise CaptionError("We couldn't find any sound in that file.")
    return pieces


def piece_seconds(path: Path) -> float:
    with wave.open(str(path), "rb") as handle:
        return handle.getnframes() / float(handle.getframerate())


# --- NVIDIA -----------------------------------------------------------------------------------------------------------

Word = tuple[float, float, str]   # start seconds, end seconds, text


def transcribe_piece(path: Path, settings) -> list[Word]:
    """Sends one piece to NVIDIA and returns its words with times counted from the start of the piece."""
    import grpc
    import riva.client

    auth = riva.client.Auth(
        use_ssl=True, uri=settings.nvidia_asr_server,
        metadata_args=[["function-id", settings.nvidia_asr_function_id],
                       ["authorization", f"Bearer {settings.nvidia_api_key}"]],
    )
    service = riva.client.ASRService(auth)
    config = riva.client.RecognitionConfig(
        language_code=settings.nvidia_asr_language, max_alternatives=1,
        enable_automatic_punctuation=True, verbatim_transcripts=False, enable_word_time_offsets=True,
    )
    riva.client.add_audio_file_specs_to_config(config, path)
    audio = path.read_bytes()

    last: Optional[Exception] = None
    for attempt in range(RETRIES + 1):
        call = service.offline_recognize(audio, config, future=True)
        try:
            reply = call.result(timeout=120)
            break
        except grpc.FutureTimeoutError:
            call.cancel()
            last = TimeoutError()
        except grpc.RpcError as problem:
            code = problem.code() if hasattr(problem, "code") else None
            if code in (grpc.StatusCode.UNAUTHENTICATED, grpc.StatusCode.PERMISSION_DENIED):
                log.error("NVIDIA rejected the API key (%s)", code)
                raise CaptionError("The captioning service is not set up correctly. Try again later.") from None
            if code == grpc.StatusCode.RESOURCE_EXHAUSTED:
                raise CaptionError("The captioning service is busy. Try again in a few minutes.") from None
            if code == grpc.StatusCode.INVALID_ARGUMENT:
                raise CaptionError("The captioning service couldn't understand that audio.") from None
            last = problem
        time.sleep(2 * (attempt + 1))
    else:
        log.warning("NVIDIA did not answer: %r", last)
        raise CaptionError("The captioning service didn't answer. Try again shortly.")

    words: list[Word] = []
    spoken = ""
    for result in reply.results:
        if not result.alternatives:
            continue
        best = result.alternatives[0]
        spoken += " " + best.transcript
        words += [(w.start_time / 1000.0, max(w.end_time, w.start_time) / 1000.0, w.word) for w in best.words if w.word]
    if not words and spoken.strip():
        # The service gave text without times: spread it evenly over the piece.
        tokens = spoken.split()
        length = piece_seconds(path)
        step = length / len(tokens)
        words = [(i * step, (i + 1) * step, token) for i, token in enumerate(tokens)]
    return words


# --- Captions ---------------------------------------------------------------------------------------------------------

def balance(text: str) -> str:
    """Splits a long caption into two lines of similar length."""
    if len(text) <= LINE_CHARS:
        return text
    middle, best = len(text) / 2, None
    for match in re.finditer(" ", text):
        if best is None or abs(match.start() - middle) < abs(best - middle):
            best = match.start()
    return text if best is None else text[:best] + "\n" + text[best + 1:]


def build_cues(words: list[Word]) -> list[dict]:
    """Groups timed words into readable captions: at most two lines, six seconds, ending at sentence ends and pauses."""
    cues: list[dict] = []
    group: list[Word] = []

    def flush() -> None:
        if group:
            start, end = group[0][0], max(group[-1][1], group[0][0] + 0.4)
            cues.append({"start": round(start, 3), "end": round(end, 3),
                         "text": balance(" ".join(w[2] for w in group))})
            group.clear()

    for word in words:
        if group:
            length = len(" ".join(w[2] for w in group)) + 1 + len(word[2])
            if (length > LINE_CHARS * 2 or word[1] - group[0][0] > CUE_SECONDS
                    or word[0] - group[-1][1] > PAUSE_SECONDS):
                flush()
        group.append(word)
        if word[2].endswith((".", "?", "!")) and len(" ".join(w[2] for w in group)) >= 20:
            flush()
    flush()
    for before, after in zip(cues, cues[1:]):          # captions never overlap
        before["end"] = min(before["end"], after["start"])
    return cues


def stamp(seconds: float, comma: bool) -> str:
    millis = int(round(seconds * 1000))
    hours, rest = divmod(millis, 3_600_000)
    minutes, rest = divmod(rest, 60_000)
    secs, millis = divmod(rest, 1000)
    return f"{hours:02}:{minutes:02}:{secs:02}{',' if comma else '.'}{millis:03}"


def to_srt(cues: list[dict]) -> str:
    return "".join(f"{n}\n{stamp(c['start'], True)} --> {stamp(c['end'], True)}\n{c['text']}\n\n"
                   for n, c in enumerate(cues, 1))


def to_vtt(cues: list[dict]) -> str:
    body = "".join(f"{stamp(c['start'], False)} --> {stamp(c['end'], False)}\n{html.escape(c['text'], quote=False)}\n\n"
                   for c in cues)
    return "WEBVTT\n\n" + body


def make_captions(words: list[Word]) -> dict:
    cues = build_cues(words)
    return {"text": " ".join(w[2] for w in words), "cues": cues, "srt": to_srt(cues), "vtt": to_vtt(cues),
            "seconds": round(words[-1][1], 1) if words else 0}


# --- Jobs -------------------------------------------------------------------------------------------------------------

class Job:
    def __init__(self) -> None:
        self.id = secrets.token_urlsafe(16)
        self.state = "queued"           # queued, extracting, transcribing, done, error
        self.done = 0
        self.total = 0
        self.result: Optional[dict] = None
        self.error = ""
        self.finished = 0.0

    def snapshot(self) -> dict:
        data: dict = {"id": self.id, "state": self.state, "progress": {"done": self.done, "total": self.total}}
        if self.state == "done":
            data["result"] = self.result
        if self.state == "error":
            data["error"] = self.error
        return data


class CaptionJobs:
    def __init__(self, settings, transcribe: Optional[Callable] = None) -> None:
        self.settings = settings
        self.transcribe = transcribe or (lambda path, config: transcribe_piece(path, config))
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="captions")  # one at a time: the plan is small
        self.jobs: dict[str, Job] = {}
        self.lock = threading.Lock()

    def prune(self) -> None:
        now = time.monotonic()
        with self.lock:
            for key in [k for k, j in self.jobs.items() if j.finished and now - j.finished > self.settings.result_ttl]:
                del self.jobs[key]

    def get(self, job_id: str) -> Optional[Job]:
        self.prune()
        return self.jobs.get(job_id)

    def start(self, folder: Path, source: Path, demuxer: str) -> Job:
        """Takes over the temporary folder, which is deleted when the job ends."""
        self.prune()
        with self.lock:
            waiting = sum(1 for j in self.jobs.values() if j.state in ("queued", "extracting", "transcribing"))
            if waiting >= self.settings.caption_queue:
                raise Busy()
            job = Job()
            self.jobs[job.id] = job
        self.pool.submit(self._run, job, folder, source, demuxer)
        return job

    def _run(self, job: Job, folder: Path, source: Path, demuxer: str) -> None:
        try:
            job.state = "extracting"
            pieces = extract_audio(source, demuxer, folder, self.settings.caption_chunk_seconds,
                                   self.settings.caption_max_minutes * 60)
            lengths = [piece_seconds(p) for p in pieces]
            if sum(lengths) > self.settings.caption_max_minutes * 60:
                raise CaptionError(f"That's longer than {self.settings.caption_max_minutes} minutes. Try a shorter clip.")
            source.unlink(missing_ok=True)
            job.total, job.state = len(pieces), "transcribing"
            words: list[Word] = []
            offset = 0.0
            for piece, length in zip(pieces, lengths):
                words += [(s + offset, e + offset, t) for s, e, t in self.transcribe(piece, self.settings)]
                offset += length
                job.done += 1
            if not words:
                raise CaptionError("No speech was found in that file.")
            job.result = make_captions(words)
            job.state = "done"
        except CaptionError as problem:
            job.state, job.error = "error", str(problem)
        except Exception:
            log.exception("Caption job failed")
            job.state, job.error = "error", "The captions couldn't be made. Try again."
        finally:
            shutil.rmtree(folder, ignore_errors=True)
            job.finished = time.monotonic()


def new_workspace() -> Path:
    return Path(tempfile.mkdtemp(prefix="captions-"))
