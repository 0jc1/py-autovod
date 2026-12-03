import sys
import os
import time
import threading
import subprocess
import datetime
from logger import logger
from utils import (
    determine_source,
    check_stream_live,
    load_config,
    fetch_metadata,
    StreamPlatform,
)
from processor import processor
from session import StreamSession


class StreamMonitor(threading.Thread):
    """Class to monitor and download streams for a single streamer."""

    def __init__(self, streamer_name: str, retry_delay: int = 60):
        super().__init__(name=f"m-{streamer_name}")
        self.streamer_name = streamer_name.lower()
        self.datetime_format = "%d-%m-%Y-%H-%M-%S"
        self.retry_delay = retry_delay
        self.running = False
        self.config = None
        self.stream_metadata = {}
        self.stream_source_url = None
        self.stream_platform: StreamPlatform | None = None
        self.current_process = None  # Store the running streamlink subprocess
        self.session: StreamSession | None = None  # Open session for the live stream
        self._load_configuration()

    def _load_configuration(self) -> bool:
        self.config = load_config(self.streamer_name) or load_config("default")
        if not self.config:
            logger.error("Failed to load configuration file.")
            return False

        # Get stream source from config
        match self.config["source"]:
            case {"stream_source": stream_source}:
                self.stream_platform = StreamPlatform.from_string(stream_source)
                self.stream_source_url = determine_source(
                    self.stream_platform, self.streamer_name
                )
                if not self.stream_source_url:
                    logger.error(
                        f"Failed to determine stream source URL for {self.streamer_name}"
                    )
                    return False
            case _:
                logger.error(f"Missing source configuration for {self.streamer_name}")
                return False

        return True

    def _get_youtube_stream_url(self, url: str) -> str | None:
        """Use yt-dlp to get the direct stream URL for YouTube live streams."""
        try:
            result = subprocess.run(
                ["yt-dlp", url, "--get-url", "-f", "best"],
                capture_output=True,
                text=True,
                timeout=60,
            )
            if result.returncode == 0 and result.stdout.strip():
                direct_url = result.stdout.strip()
                logger.debug(f"Got direct stream URL from yt-dlp: {direct_url[:80]}...")
                return direct_url
            else:
                logger.warning(f"yt-dlp failed to get stream URL: {result.stderr}")
                return None
        except subprocess.TimeoutExpired:
            logger.error("yt-dlp timed out while getting stream URL")
            return None
        except Exception:
            logger.exception("Error running yt-dlp")
            return None

    def download_video(self) -> tuple[bool, str]:
        if not self.config:
            return False, ""

        quality = self.config["streamlink"]["quality"]
        current_time = datetime.datetime.now().strftime(self.datetime_format)
        # Path separators in a title would nest (or escape) the stream folder
        stream_title = (
            self.stream_metadata.get("title", "").replace("/", "-").replace("\\", "-")
        )
        stream_id = self.stream_metadata.get("id") or current_time

        output_path = f"recordings/{self.streamer_name}/{stream_id}/{stream_title}-{self.streamer_name}-{current_time}.ts"

        output_dir = os.path.dirname(output_path)
        os.makedirs(output_dir, exist_ok=True)
        if self.session:
            self.session.add_part(output_path)

        # For YouTube, use yt-dlp to get the direct stream URL first
        # This is a workaround for YouTube Live streams that stopped working with streamlink directly
        stream_url = self.stream_source_url
        if self.stream_platform == StreamPlatform.YOUTUBE:
            logger.info(
                "YouTube source detected, using yt-dlp to get direct stream URL..."
            )
            direct_url = self._get_youtube_stream_url(self.stream_source_url)
            if direct_url:
                stream_url = direct_url
            else:
                logger.warning(
                    "Failed to get direct URL from yt-dlp, falling back to original URL"
                )

        command = ["streamlink", "-o", output_path, stream_url, quality]

        if self.config.has_option("streamlink", "flags"):
            flags = self.config.get("streamlink", "flags").strip(",").split(",")
            command.extend([flag.strip() for flag in flags if flag.strip()])

        try:
            # Start the download process
            self.current_process = subprocess.Popen(
                command, stdout=sys.stdout, stderr=subprocess.DEVNULL
            )
            success = self.current_process.wait() == 0  # Wait until the stream ends

            if success:
                if output_path and os.path.exists(output_path):
                    logger.debug(f"Found downloaded file: {output_path}")
                    return True, output_path

                logger.warning("Could not find the downloaded file")
                return False, ""
            else:
                return False, ""

        except Exception:
            logger.exception("Error running streamlink")
            return False, ""
        finally:
            self.current_process = None

    def _open_session(self) -> StreamSession | None:
        """Resume or start the session for the live stream, if it has a stream id."""
        stream_id = self.stream_metadata.get("id")
        if not stream_id:
            logger.debug(
                f"No stream id for {self.streamer_name}; session tracking disabled"
            )
            return None

        stream_id = str(stream_id)
        for stale in StreamSession.open_sessions(self.streamer_name):
            if stale.stream_id != stream_id:
                self._close_session(stale)

        session, resumed = StreamSession.resume_or_create(
            self.streamer_name, stream_id, self.stream_metadata.get("title", "")
        )
        if resumed:
            logger.info(
                f"Resuming ongoing session {stream_id} for {self.streamer_name} "
                f"({len(session.parts)} part(s) recorded)"
            )
        else:
            logger.info(f"Started new session {stream_id} for {self.streamer_name}")
        return session

    def _close_session(self, session: StreamSession) -> None:
        """Finalize an ended session and queue its VOD for processing."""
        logger.info(
            f"Session {session.stream_id} for {self.streamer_name} ended; "
            f"finalizing {len(session.recorded_parts())} part(s)"
        )
        vod_path = session.finalize()
        if vod_path:
            processor.process(vod_path, self.streamer_name, self.config)
        else:
            logger.warning(
                f"Session {session.stream_id} for {self.streamer_name} has no video to process"
            )

    def run(self) -> None:
        if not self.config or not self.stream_source_url:
            logger.error(
                f"Cannot start monitoring for {self.streamer_name}: missing configuration"
            )
            return

        self.running = True
        logger.info(f"Started monitoring {self.streamer_name}")

        while self.running:
            try:
                if check_stream_live(self.stream_source_url):
                    logger.success(f"{self.streamer_name} is live!")

                    self.stream_metadata: dict = fetch_metadata(self.stream_source_url)
                    self.session = self._open_session()
                    download_success, video_path = self.download_video()

                    if download_success:
                        logger.success(
                            f"Stream for {self.streamer_name} downloaded successfully"
                        )
                    else:
                        logger.warning(
                            f"Failed to download stream for {self.streamer_name}"
                        )

                    # Process video (a session is processed whole once the stream ends)
                    if self.session:
                        logger.info(
                            f"Session {self.session.stream_id} for {self.streamer_name} "
                            "stays open until the stream ends"
                        )
                    elif video_path:
                        processor.process(video_path, self.streamer_name, self.config)
                    else:
                        logger.error("Downloaded file path not found, cannot process")

                else:
                    for session in StreamSession.open_sessions(self.streamer_name):
                        self._close_session(session)
                    self.session = None
                    logger.info(
                        f"{self.streamer_name} is offline. Retrying in {self.retry_delay} seconds.."
                    )
            except Exception:
                logger.exception(f"Error monitoring {self.streamer_name}")

            time.sleep(self.retry_delay)

    def stop(self) -> None:
        self.running = False
        if self.current_process is not None:
            logger.debug(f"Terminating streamlink process for {self.streamer_name}")
            self.current_process.terminate()
            try:
                self.current_process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                logger.debug("Process did not terminate in time; killing it")
                self.current_process.kill()
            self.current_process = None
        logger.debug(f"Stopped monitoring {self.streamer_name}")
