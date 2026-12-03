import pytest
import os
import sys
from unittest.mock import MagicMock, patch
import configparser

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from stream_monitor import StreamMonitor
from session import StreamSession


class TestStreamMonitorQuality:
    def _make_monitor(self, quality: str) -> StreamMonitor:
        monitor = StreamMonitor.__new__(StreamMonitor)
        config = configparser.ConfigParser()
        config.read_dict(
            {"streamlink": {"quality": quality}, "source": {"stream_source": "twitch"}}
        )
        monitor.config = config
        monitor.streamer_name = "teststreamer"
        monitor.datetime_format = "%d-%m-%Y-%H-%M-%S"
        monitor.stream_metadata = {}
        monitor.stream_source_url = "https://twitch.tv/teststreamer"
        monitor.stream_platform = None
        monitor.current_process = None
        monitor.session = None
        return monitor

    def test_single_quality_in_command(self):
        monitor = self._make_monitor("best")
        with patch("subprocess.Popen") as mock_popen:
            mock_popen.return_value.wait.return_value = 1
            monitor.download_video()
            args = mock_popen.call_args[0][0]
            assert args[-1] == "best"

    def test_fallback_quality_list_in_command(self):
        monitor = self._make_monitor("1080p60,720p,best")
        with patch("subprocess.Popen") as mock_popen:
            mock_popen.return_value.wait.return_value = 1
            monitor.download_video()
            args = mock_popen.call_args[0][0]
            assert args[-1] == "1080p60,720p,best"


class TestStreamMonitorSession:
    @pytest.fixture(autouse=True)
    def in_tmp_dir(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)

    def _make_monitor(self, metadata: dict) -> StreamMonitor:
        monitor = TestStreamMonitorQuality()._make_monitor("best")
        monitor.stream_metadata = metadata
        return monitor

    def test_no_stream_id_disables_sessions(self):
        monitor = self._make_monitor({"title": "no id"})

        assert monitor._open_session() is None
        assert not os.path.exists("recordings")

    def test_starts_then_resumes_session(self):
        monitor = self._make_monitor({"id": 123, "title": "live"})

        first = monitor._open_session()
        first.add_part("part1.ts")
        resumed = monitor._open_session()

        assert first.stream_id == "123"
        assert resumed.is_open
        assert resumed.parts == ["part1.ts"]

    def test_stale_session_is_finalized_and_processed(self):
        stale, _ = StreamSession.resume_or_create("teststreamer", "old")
        os.makedirs(stale.directory, exist_ok=True)
        part = os.path.join(stale.directory, "part1.ts")
        with open(part, "wb") as handle:
            handle.write(b"ts-data")
        stale.add_part(part)
        monitor = self._make_monitor({"id": "new"})

        with patch("stream_monitor.processor.process") as mock_process:
            session = monitor._open_session()

        mock_process.assert_called_once_with(part, "teststreamer", monitor.config)
        assert session.stream_id == "new"
        assert not StreamSession.load("teststreamer", "old").is_open

    def test_download_records_part_in_session(self):
        monitor = self._make_monitor({"id": "123", "title": "relax/study ..\\x"})
        monitor.session = monitor._open_session()

        with patch("subprocess.Popen") as mock_popen:
            mock_popen.return_value.wait.return_value = 1
            monitor.download_video()
            output_path = mock_popen.call_args[0][0][2]

        saved = StreamSession.load("teststreamer", "123")
        assert saved.parts == [os.path.basename(output_path)]
        assert os.path.dirname(output_path) == "recordings/teststreamer/123"
        assert os.path.basename(output_path).startswith("relax-study ..-x-")
