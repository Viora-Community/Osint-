import subprocess
import tempfile
import time
from pathlib import Path

import grpc
import pytest
from fastapi.testclient import TestClient
from riva.client.proto import riva_asr_pb2 as rasr

from web import captions
from web.app import create_app
from web.config import Settings


def tone(path: Path, seconds: int, fmt: str) -> bytes:
    """A real, tiny media file made by ffmpeg."""
    subprocess.run([captions.ffmpeg_path(), "-v", "error", "-y", "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
                    "-ar", "16000", "-f", fmt, str(path)], check=True)
    return path.read_bytes()


def fake_words(piece, settings):
    return [(0.5, 0.9, "Hello"), (0.9, 1.4, "there.")]


@pytest.fixture()
def keyed(monkeypatch):
    monkeypatch.setenv("NVIDIA_API_KEY", "test-key")
    monkeypatch.setattr(captions, "transcribe_piece", fake_words)
    monkeypatch.setenv("CAPTION_CHUNK_SECONDS", "10")


def finish(client, job):
    for _ in range(100):
        if job["state"] in ("done", "error"):
            return job
        time.sleep(0.1)
        job = client.get(f"/api/tools/captions/{job['id']}").json()
    raise AssertionError("the job never finished")


# --- files are recognised by content, not by name ---------------------------------------------------------------------

@pytest.mark.parametrize("head,expected", [
    (b"\x00\x00\x00\x18ftypmp42" + b"\0" * 8, "mov"),
    (b"\x1a\x45\xdf\xa3" + b"\0" * 12, "matroska"),
    (b"RIFF\0\0\0\0WAVEfmt ", "wav"),
    (b"OggS" + b"\0" * 12, "ogg"),
    (b"ID3\x04" + b"\0" * 12, "mp3"),
    (b"#EXTM3U\n#EXT-X-VERSION:3\n", None),                      # a playlist can point ffmpeg at other files
    (b"ffconcat version 1.0\nfile '/etc/passwd'\n", None),
    (b"<html><body>not media</body></html>", None),
    (b"short", None),
])
def test_only_real_media_is_accepted(head, expected):
    assert captions.sniff(head) == expected


# --- captions ---------------------------------------------------------------------------------------------------------

def test_words_become_readable_captions():
    words = [(0.0, 0.4, "Hello"), (0.4, 0.9, "there,"), (0.9, 1.3, "friend."),
             (4.0, 4.3, "A"), (4.3, 5.0, "new"), (5.0, 5.6, "thought.")]
    cues = captions.build_cues(words)
    assert [c["text"] for c in cues] == ["Hello there, friend.", "A new thought."]
    assert cues[0]["end"] <= cues[1]["start"]
    assert captions.to_srt(cues).startswith("1\n00:00:00,000 --> 00:00:01,300\nHello there, friend.\n\n2\n00:00:04,000")


def test_long_captions_are_two_balanced_lines_and_never_longer():
    words = [(i * 0.3, i * 0.3 + 0.25, "word" + str(i)) for i in range(40)]
    for cue in captions.build_cues(words):
        lines = cue["text"].split("\n")
        assert len(lines) <= 2 and all(len(line) <= captions.LINE_CHARS + 6 for line in lines)
        assert cue["end"] - cue["start"] <= captions.CUE_SECONDS + 0.6


def test_webvtt_escapes_markup_and_uses_dots():
    vtt = captions.to_vtt([{"start": 3661.5, "end": 3662.0, "text": "a <b> & c"}])
    assert vtt == "WEBVTT\n\n01:01:01.500 --> 01:01:02.000\na &lt;b&gt; &amp; c\n\n"


def test_empty_speech_gives_empty_captions():
    assert captions.make_captions([]) == {"text": "", "cues": [], "srt": "", "vtt": "WEBVTT\n\n", "seconds": 0}


# --- the NVIDIA call, with a fake service that returns the real message types -----------------------------------------

class FakeCall:
    def __init__(self, reply=None, problem=None):
        self.reply, self.problem = reply, problem

    def result(self, timeout=None):
        if self.problem:
            raise self.problem
        return self.reply

    def cancel(self):
        pass


class Denied(grpc.RpcError):
    def code(self):
        return grpc.StatusCode.UNAUTHENTICATED


def fake_service(monkeypatch, call, seen=None):
    class Service:
        def __init__(self, auth):
            if seen is not None:
                seen["metadata"] = dict(auth.get_auth_metadata())

        def offline_recognize(self, audio, config, future=False):
            if seen is not None:
                seen["config"], seen["bytes"] = config, len(audio)
            return call

    monkeypatch.setattr("riva.client.ASRService", Service)


def test_nvidia_words_and_times_are_read_correctly(monkeypatch, tmp_path):
    word = lambda text, start, end: rasr.WordInfo(word=text, start_time=start, end_time=end)
    reply = rasr.RecognizeResponse(results=[rasr.SpeechRecognitionResult(alternatives=[
        rasr.SpeechRecognitionAlternative(transcript="Hello there.", words=[word("Hello", 500, 900), word("there.", 900, 1400)])])])
    seen = {}
    fake_service(monkeypatch, FakeCall(reply), seen)
    piece = tmp_path / "p.wav"
    tone(piece, 1, "wav")
    settings = Settings.__new__(Settings)
    settings.nvidia_asr_server, settings.nvidia_asr_function_id = "grpc.example:443", "fn-123"
    settings.nvidia_api_key, settings.nvidia_asr_language = "secret", "en-US"
    assert captions.transcribe_piece(piece, settings) == [(0.5, 0.9, "Hello"), (0.9, 1.4, "there.")]
    assert seen["metadata"]["function-id"] == "fn-123" and seen["metadata"]["authorization"] == "Bearer secret"
    assert seen["config"].enable_word_time_offsets and seen["config"].enable_automatic_punctuation
    assert seen["config"].sample_rate_hertz == 16000 and seen["config"].audio_channel_count == 1


def test_a_rejected_key_is_reported_without_leaking_it(monkeypatch, tmp_path):
    fake_service(monkeypatch, FakeCall(problem=Denied()))
    piece = tmp_path / "p.wav"
    tone(piece, 1, "wav")
    settings = Settings.__new__(Settings)
    settings.nvidia_asr_server, settings.nvidia_asr_function_id = "grpc.example:443", "fn"
    settings.nvidia_api_key, settings.nvidia_asr_language = "secret-key-value", "en-US"
    with pytest.raises(captions.CaptionError) as caught:
        captions.transcribe_piece(piece, settings)
    assert "secret-key-value" not in str(caught.value)


def test_text_without_times_is_spread_over_the_piece(monkeypatch, tmp_path):
    reply = rasr.RecognizeResponse(results=[rasr.SpeechRecognitionResult(alternatives=[
        rasr.SpeechRecognitionAlternative(transcript="one two three four")])])
    fake_service(monkeypatch, FakeCall(reply))
    piece = tmp_path / "p.wav"
    tone(piece, 2, "wav")
    settings = Settings.__new__(Settings)
    settings.nvidia_asr_server, settings.nvidia_asr_function_id = "grpc.example:443", "fn"
    settings.nvidia_api_key, settings.nvidia_asr_language = "k", "en-US"
    words = captions.transcribe_piece(piece, settings)
    assert [w[2] for w in words] == ["one", "two", "three", "four"] and abs(words[-1][1] - 2.0) < 0.05


# --- the API, with real ffmpeg ----------------------------------------------------------------------------------------

def test_it_is_off_without_a_key(monkeypatch):
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
    client = TestClient(create_app(Settings()))
    assert client.get("/api/config").json()["captions"]["enabled"] is False
    assert client.post("/api/tools/captions", content=b"x" * 100).status_code == 503


def test_a_video_becomes_captions_and_nothing_is_left_behind(keyed, tmp_path):
    before = set(Path(tempfile.gettempdir()).glob("captions-*"))
    client = TestClient(create_app(Settings()))
    assert client.get("/api/config").json()["captions"]["enabled"] is True
    video = tmp_path / "clip.mp4"
    subprocess.run([captions.ffmpeg_path(), "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=64x48:rate=5:duration=25",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=25", "-shortest", "-pix_fmt", "yuv420p", str(video)], check=True)
    started = client.post("/api/tools/captions", content=video.read_bytes())
    assert started.status_code == 202
    job = finish(client, started.json())
    assert job["state"] == "done", job
    result = job["result"]
    assert result["text"].count("Hello there.") == 3                 # 25 s in 10 s pieces is three pieces
    starts = [c["start"] for c in result["cues"]]
    assert starts == sorted(starts) and 10 < starts[1] < 11 and 20 < starts[2] < 21   # each piece is shifted by what came before
    assert result["srt"].startswith("1\n00:00:00,500 -->") and result["vtt"].startswith("WEBVTT")
    assert set(Path(tempfile.gettempdir()).glob("captions-*")) == before


@pytest.mark.parametrize("body,status", [
    (b"#EXTM3U\n#EXTINF:1,\nfile:///etc/passwd\n", 422),
    (b"just some text, not a video at all", 422),
    (b"", 422),
])
def test_other_files_are_refused(keyed, body, status):
    before = set(Path(tempfile.gettempdir()).glob("captions-*"))
    client = TestClient(create_app(Settings()))
    assert client.post("/api/tools/captions", content=body).status_code == status
    assert set(Path(tempfile.gettempdir()).glob("captions-*")) == before


def test_a_file_with_no_sound_is_reported(keyed, tmp_path):
    silent = tmp_path / "silent.mkv"
    subprocess.run([captions.ffmpeg_path(), "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=64x48:rate=5:duration=2",
                    "-an", "-pix_fmt", "yuv420p", str(silent)], check=True)
    client = TestClient(create_app(Settings()))
    job = finish(client, client.post("/api/tools/captions", content=silent.read_bytes()).json())
    assert job["state"] == "error" and "sound" in job["error"]


def test_a_clip_over_the_time_limit_is_refused(keyed, monkeypatch, tmp_path):
    monkeypatch.setenv("CAPTION_MAX_MINUTES", "1")
    client = TestClient(create_app(Settings()))
    job = finish(client, client.post("/api/tools/captions", content=tone(tmp_path / "long.wav", 90, "wav")).json())
    assert job["state"] == "error" and "longer than 1 minutes" in job["error"]


def test_the_size_limit_is_enforced_while_uploading(keyed, monkeypatch, tmp_path):
    monkeypatch.setenv("CAPTION_MAX_MB", "1")
    client = TestClient(create_app(Settings()))
    wav = tone(tmp_path / "big.wav", 60, "wav")                         # about 1.9 MB
    before = set(Path(tempfile.gettempdir()).glob("captions-*"))
    assert client.post("/api/tools/captions", content=wav).status_code == 413
    chunked = client.post("/api/tools/captions", content=iter([wav[:600_000], wav[600_000:]]))
    assert chunked.status_code == 413
    assert set(Path(tempfile.gettempdir()).glob("captions-*")) == before


def test_people_are_limited_and_bad_uploads_do_not_count(keyed, monkeypatch, tmp_path):
    monkeypatch.setenv("CAPTION_RATE_LIMIT", "2")
    client = TestClient(create_app(Settings()))
    wav = tone(tmp_path / "a.wav", 1, "wav")
    for _ in range(5):
        assert client.post("/api/tools/captions", content=b"not media at all, sorry").status_code == 422
    first, second = (client.post("/api/tools/captions", content=wav) for _ in range(2))
    assert first.status_code == second.status_code == 202
    assert client.post("/api/tools/captions", content=wav).status_code == 429
    assert finish(client, first.json())["state"] == finish(client, second.json())["state"] == "done"  # before the fake is undone


def test_unknown_or_expired_jobs_are_not_found(keyed):
    assert TestClient(create_app(Settings())).get("/api/tools/captions/nope").status_code == 404
