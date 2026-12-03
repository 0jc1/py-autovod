import json
import os
import shutil
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import session as session_module
from session import SessionStatus, StreamSession


@pytest.fixture(autouse=True)
def in_tmp_dir(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)


def _add_part(session: StreamSession, name: str, data: bytes = b"ts-data") -> str:
    os.makedirs(session.directory, exist_ok=True)
    path = os.path.join(session.directory, name)
    with open(path, "wb") as handle:
        handle.write(data)
    session.add_part(path)
    return path


def _fail_if_called(cmd):
    raise AssertionError(f"ffmpeg should not run: {cmd}")


class TestPersistence:
    def test_save_and_load_roundtrip(self):
        session = StreamSession("streamer", "123", title="My stream")
        session.add_part("recordings/streamer/123/part.ts")

        loaded = StreamSession.load("streamer", "123")

        assert loaded == session
        assert os.path.isfile("recordings/streamer/123/session.json")
        assert not os.path.exists("recordings/streamer/123/session.json.tmp")

    def test_load_missing_returns_none(self):
        assert StreamSession.load("streamer", "missing") is None

    def test_load_invalid_file_returns_none(self):
        os.makedirs("recordings/streamer/bad")
        with open("recordings/streamer/bad/session.json", "w") as handle:
            handle.write("{not json")

        assert StreamSession.load("streamer", "bad") is None

    def test_status_is_stored_as_its_value(self):
        StreamSession("streamer", "123").save()

        with open("recordings/streamer/123/session.json") as handle:
            assert json.load(handle)["status"] == "open"
        assert StreamSession.load("streamer", "123").status is SessionStatus.OPEN

    def test_unknown_status_is_invalid(self):
        os.makedirs("recordings/streamer/123")
        with open("recordings/streamer/123/session.json", "w") as handle:
            json.dump(
                {"streamer_name": "streamer", "stream_id": "123", "status": "x"}, handle
            )

        assert StreamSession.load("streamer", "123") is None

    def test_add_part_is_idempotent(self):
        session = StreamSession("streamer", "123")
        session.add_part("a.ts")
        session.add_part("a.ts")

        assert StreamSession.load("streamer", "123").parts == ["a.ts"]


class TestResume:
    def test_creates_new_session(self):
        session, resumed = StreamSession.resume_or_create("streamer", "123", "title")

        assert not resumed
        assert session.is_open
        assert StreamSession.load("streamer", "123") == session

    def test_resumes_open_session(self):
        first, _ = StreamSession.resume_or_create("streamer", "123")
        first.add_part("part1.ts")

        session, resumed = StreamSession.resume_or_create("streamer", "123")

        assert resumed
        assert session.parts == ["part1.ts"]

    def test_closed_session_starts_new(self):
        old, _ = StreamSession.resume_or_create("streamer", "123")
        old.status = SessionStatus.CLOSED
        old.save()

        session, resumed = StreamSession.resume_or_create("streamer", "123")

        assert not resumed
        assert session.is_open
        assert session.parts == []

    def test_open_sessions_skips_closed_and_other_streamers(self):
        StreamSession.resume_or_create("streamer", "open1")
        closed, _ = StreamSession.resume_or_create("streamer", "closed1")
        closed.status = SessionStatus.CLOSED
        closed.save()
        StreamSession.resume_or_create("other", "open2")

        ids = [s.stream_id for s in StreamSession.open_sessions("streamer")]

        assert ids == ["open1"]

    def test_open_sessions_without_recordings(self):
        assert StreamSession.open_sessions("nobody") == []


class TestFinalize:
    def test_no_parts(self, monkeypatch):
        monkeypatch.setattr(session_module, "run_command", _fail_if_called)
        session, _ = StreamSession.resume_or_create("streamer", "123")

        assert session.finalize() is None
        assert StreamSession.load("streamer", "123").status == SessionStatus.CLOSED

    def test_single_part_is_the_vod(self, monkeypatch):
        monkeypatch.setattr(session_module, "run_command", _fail_if_called)
        session, _ = StreamSession.resume_or_create("streamer", "123")
        part = _add_part(session, "part1.ts")

        assert session.finalize() == part
        assert os.path.isfile(part)
        saved = StreamSession.load("streamer", "123")
        assert saved.status == SessionStatus.CLOSED
        assert saved.vod == "part1.ts"

    def test_empty_and_missing_parts_are_ignored(self, monkeypatch):
        monkeypatch.setattr(session_module, "run_command", _fail_if_called)
        session, _ = StreamSession.resume_or_create("streamer", "123")
        part = _add_part(session, "part1.ts")
        _add_part(session, "empty.ts", data=b"")
        session.add_part("gone.ts")

        assert session.finalize() == part

    def test_merges_parts_and_deletes_them(self, monkeypatch):
        concat_lists = []

        def fake_ffmpeg(cmd):
            with open(cmd[cmd.index("-i") + 1], encoding="utf-8") as handle:
                concat_lists.append(handle.read())
            with open(cmd[-1], "wb") as handle:
                handle.write(b"merged")
            return subprocess.CompletedProcess(cmd, 0)

        monkeypatch.setattr(session_module, "run_command", fake_ffmpeg)
        session, _ = StreamSession.resume_or_create("streamer", "123")
        part1 = _add_part(session, "it's live-streamer-1.ts")
        part2 = _add_part(session, "it's live-streamer-2.ts")

        vod = session.finalize()

        assert vod == os.path.join(session.directory, "it's live-streamer-1-merged.ts")
        assert open(vod, "rb").read() == b"merged"
        assert not os.path.exists(part1) and not os.path.exists(part2)
        assert concat_lists == [
            "file 'it'\\''s live-streamer-1.ts'\nfile 'it'\\''s live-streamer-2.ts'\n"
        ]
        assert sorted(os.listdir(session.directory)) == [
            "it's live-streamer-1-merged.ts",
            "session.json",
        ]
        saved = StreamSession.load("streamer", "123")
        assert saved.status == SessionStatus.CLOSED
        assert saved.vod == "it's live-streamer-1-merged.ts"

    def test_merge_failure_keeps_parts(self, monkeypatch):
        monkeypatch.setattr(
            session_module,
            "run_command",
            lambda cmd: subprocess.CompletedProcess(cmd, -1),
        )
        session, _ = StreamSession.resume_or_create("streamer", "123")
        part1 = _add_part(session, "part1.ts")
        part2 = _add_part(session, "part2.ts")

        assert session.finalize() is None
        assert os.path.isfile(part1) and os.path.isfile(part2)
        assert sorted(os.listdir(session.directory)) == [
            "part1.ts",
            "part2.ts",
            "session.json",
        ]
        saved = StreamSession.load("streamer", "123")
        assert saved.status == SessionStatus.CLOSED
        assert saved.vod is None

    @pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
    def test_real_ffmpeg_merge(self):
        session, _ = StreamSession.resume_or_create("streamer", "123")
        os.makedirs(session.directory, exist_ok=True)
        for name in ("a part-1.ts", "a part-2.ts"):
            path = os.path.join(session.directory, name)
            subprocess.run(
                ["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi"]
                + ["-i", "testsrc=duration=1:size=64x64:rate=10"]
                + ["-c:v", "mpeg2video", "-f", "mpegts", path],
                check=True,
            )
            session.add_part(path)

        vod = session.finalize()

        assert vod and os.path.getsize(vod) > 0
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration"]
            + ["-of", "json", vod],
            capture_output=True,
            text=True,
            check=True,
        )
        assert float(json.loads(probe.stdout)["format"]["duration"]) > 1.5
