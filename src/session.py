"""Stream sessions.

A session groups every TS part recorded for one livestream (keyed by the
platform's stream id) so that a restart can resume it and the parts can be
combined into a single VOD once the stream ends. State lives in
recordings/<streamer>/<stream_id>/session.json next to the parts.
"""

import glob
import json
import os
from dataclasses import asdict, dataclass, field
from datetime import datetime
from enum import Enum
from logger import logger
from utils import run_command

RECORDINGS_DIR = "recordings"
SESSION_FILE = "session.json"


class SessionStatus(str, Enum):
    """Lifecycle of a session (a str, so session.json stores its value)."""

    OPEN = "open"
    CLOSED = "closed"


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


@dataclass
class StreamSession:
    """One livestream and the TS parts recorded for it."""

    streamer_name: str
    stream_id: str
    title: str = ""
    status: SessionStatus = SessionStatus.OPEN
    started_at: str = field(default_factory=_now)
    parts: list[str] = field(default_factory=list)  # basenames, in recording order
    vod: str | None = None  # basename of the final VOD once closed

    def __post_init__(self) -> None:
        # Loaded from JSON as a plain string; an unknown value raises ValueError
        self.status = SessionStatus(self.status)

    @property
    def directory(self) -> str:
        return os.path.join(RECORDINGS_DIR, self.streamer_name, self.stream_id)

    @property
    def path(self) -> str:
        return os.path.join(self.directory, SESSION_FILE)

    @property
    def is_open(self) -> bool:
        return self.status is SessionStatus.OPEN

    @classmethod
    def load(cls, streamer_name: str, stream_id: str) -> "StreamSession | None":
        return cls._read(
            os.path.join(RECORDINGS_DIR, streamer_name, stream_id, SESSION_FILE)
        )

    @classmethod
    def open_sessions(cls, streamer_name: str) -> list["StreamSession"]:
        """Return the streamer's sessions that have not been finalized yet."""
        streamer_dir = glob.escape(os.path.join(RECORDINGS_DIR, streamer_name))
        paths = glob.glob(os.path.join(streamer_dir, "*", SESSION_FILE))
        sessions = [s for s in map(cls._read, paths) if s and s.is_open]
        return sorted(sessions, key=lambda s: s.started_at)

    @classmethod
    def resume_or_create(
        cls, streamer_name: str, stream_id: str, title: str = ""
    ) -> tuple["StreamSession", bool]:
        """Return (session, resumed). Resumes the open session for stream_id if any."""
        session = cls.load(streamer_name, stream_id)
        if session and session.is_open:
            return session, True

        session = cls(streamer_name=streamer_name, stream_id=stream_id, title=title)
        session.save()
        return session, False

    def add_part(self, part_path: str) -> None:
        """Record a TS part. Call before the download starts so a crash keeps it."""
        name = os.path.basename(part_path)
        if name not in self.parts:
            self.parts.append(name)
            self.save()

    def recorded_parts(self) -> list[str]:
        """Paths of the recorded parts that exist on disk and are not empty."""
        paths = (os.path.join(self.directory, name) for name in self.parts)
        return [p for p in paths if os.path.isfile(p) and os.path.getsize(p) > 0]

    def finalize(self) -> str | None:
        """Close the session and return the path of its VOD, or None if there is none.

        A single part is the VOD as-is. Several parts are merged, and the parts are
        deleted only once the merged file is safely written and recorded.
        """
        parts = self.recorded_parts()
        if len(parts) > 1:
            vod = self._merge(parts)
        else:
            vod = parts[0] if parts else None

        self.vod = os.path.basename(vod) if vod else None
        self.status = SessionStatus.CLOSED
        self.save()

        if vod and len(parts) > 1:
            self._delete_files(parts)
        return vod

    def save(self) -> None:
        tmp_path = f"{self.path}.tmp"
        try:
            os.makedirs(self.directory, exist_ok=True)
            with open(tmp_path, "w", encoding="utf-8") as handle:
                json.dump(asdict(self), handle, indent=2, ensure_ascii=False)
            os.replace(tmp_path, self.path)
        except Exception:
            logger.exception(f"Failed to save session file {self.path}")

    @classmethod
    def _read(cls, path: str) -> "StreamSession | None":
        if not os.path.isfile(path):
            return None
        try:
            with open(path, encoding="utf-8") as handle:
                return cls(**json.load(handle))
        except Exception:
            logger.exception(f"Ignoring invalid session file: {path}")
            return None

    def _merge(self, parts: list[str]) -> str | None:
        """Concatenate parts with ffmpeg's concat demuxer (keeps timestamps continuous)."""
        output_path = f"{os.path.splitext(parts[0])[0]}-merged.ts"
        tmp_path = f"{output_path}.tmp"
        list_path = os.path.join(self.directory, "concat.txt")

        try:
            with open(list_path, "w", encoding="utf-8") as handle:
                for part in parts:
                    name = os.path.basename(part).replace("'", "'\\''")
                    handle.write(f"file '{name}'\n")

            command = ["ffmpeg", "-y", "-loglevel", "error", "-f", "concat"]
            command += ["-safe", "0", "-i", list_path]
            command += ["-c", "copy", "-f", "mpegts", tmp_path]
            result = run_command(command)
            if (
                result.returncode == 0
                and os.path.isfile(tmp_path)
                and os.path.getsize(tmp_path) > 0
            ):
                os.replace(tmp_path, output_path)
                logger.success(f"Merged {len(parts)} parts into {output_path}")
                return output_path
        except Exception:
            logger.exception(f"Error merging session parts in {self.directory}")
        finally:
            self._delete_files([list_path, tmp_path])

        logger.error(f"Failed to merge session parts in {self.directory}; kept parts")
        return None

    @staticmethod
    def _delete_files(paths: list[str]) -> None:
        for path in paths:
            try:
                if os.path.exists(path):
                    os.remove(path)
            except OSError:
                logger.exception(f"Failed to delete {path}")
