import sys
from logger import logger

try:
    import torch
except ImportError:
    logger.error("PyTorch is required. Please install with:")
    logger.error("pip install torch torchaudio")
    sys.exit(1)

# Standard imports
from pathlib import Path
import json
import subprocess
import time
import numpy as np
from pydub import AudioSegment
import librosa
from settings import config

transcription_engine = config.get(
    "clipception.transcription", "engine", fallback="whisper"
)

if transcription_engine == "faster-whisper":
    try:
        from faster_whisper import WhisperModel, BatchedInferencePipeline
    except ImportError:
        logger.error("faster-whisper is not installed.")
        sys.exit(1)
else:
    try:
        import whisper
    except ImportError:
        logger.error("Whisper is not installed.")
        sys.exit(1)

# Global list for cleanup
files_to_cleanup = []
MIN_DURATION = config.getfloat("clipception", "clip_duration")
model_size = config.get("clipception.transcription", "model_size")
device = config.get("clipception.transcription", "device")
language = config.get("clipception.transcription", "language", fallback="en")
# Batched inference (faster-whisper 1.1+) transcribes multiple audio chunks per
# GPU pass, which is significantly faster than sequential decoding.
batched = config.getboolean("clipception.transcription", "batched", fallback=False)
batch_size = config.getint("clipception.transcription", "batch_size", fallback=8)


def format_time(seconds):
    """Convert seconds into human readable time string"""
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{int(hours):02d}:{int(minutes):02d}:{seconds:05.2f}"


def check_cuda():
    if torch.cuda.is_available():
        try:
            # Basic CUDA functionality test
            test_tensor = torch.tensor([1.0]).cuda()
            del test_tensor
            torch.cuda.empty_cache()
            return True
        except Exception as e:
            logger.warning(f"CUDA available but failed to initialize: {str(e)}")
            return False
    return False


def extract_audio_features(audio_segment, start_time, end_time):
    """Extract audio features for a segment including volume and characteristics"""
    start_sample = int(start_time * 1000)
    end_sample = int(end_time * 1000)
    # Downsample to 8000Hz for faster feature extraction
    segment = audio_segment[start_sample:end_sample].set_frame_rate(8000)

    samples = np.array(segment.get_array_of_samples())

    # Audio analysis
    rms = librosa.feature.rms(y=samples.astype(float))[0]
    zero_crossing_rate = librosa.feature.zero_crossing_rate(samples.astype(float))[0]
    spectral_centroid = librosa.feature.spectral_centroid(
        y=samples.astype(float), sr=segment.frame_rate
    )[0]

    avg_volume = float(np.mean(rms))
    avg_zcr = float(np.mean(zero_crossing_rate))
    avg_spectral_centroid = float(np.mean(spectral_centroid))

    # Volume classification
    if avg_volume < 0.1:
        volume_level = "quiet"
    elif avg_volume < 0.3:
        volume_level = "normal"
    else:
        volume_level = "loud"

    # Intensity classification
    intensity = "high" if avg_zcr > 0.15 and avg_spectral_centroid > 2000 else "normal"

    return {
        "volume": {"level": volume_level, "value": avg_volume},
        "characteristics": {
            "intensity": intensity,
            "zero_crossing_rate": avg_zcr,
            "spectral_centroid": avg_spectral_centroid,
        },
    }


def extract_audio(video_path):
    video_file = Path(video_path)
    audio_path = video_file.with_suffix(".wav")

    logger.info(f"Extracting audio to {audio_path}...")

    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-loglevel",
            "error",
            "-i",
            str(video_file),
            "-vn",
            "-acodec",
            "pcm_s16le",
            "-ar",
            "16000",
            "-ac",
            "1",
            str(audio_path),
        ],
        check=True,
    )

    files_to_cleanup.append(str(audio_path))
    return audio_path


def combine_segments(segments):
    """Combine multiple segments into a single segment with merged features"""
    if not segments:
        return None

    combined_text = " ".join(seg["text"].strip() for seg in segments)

    start_time = segments[0]["start"]
    end_time = segments[-1]["end"]

    # Aggregate features
    volumes = [seg["audio_features"]["volume"]["value"] for seg in segments]
    zcrs = [
        seg["audio_features"]["characteristics"]["zero_crossing_rate"]
        for seg in segments
    ]
    centroids = [
        seg["audio_features"]["characteristics"]["spectral_centroid"]
        for seg in segments
    ]

    avg_volume = np.mean(volumes)
    avg_zcr = np.mean(zcrs)
    avg_centroid = np.mean(centroids)

    # Classify combined features
    volume_level = (
        "loud" if avg_volume >= 0.3 else "normal" if avg_volume >= 0.1 else "quiet"
    )
    intensity = "high" if avg_zcr > 0.15 and avg_centroid > 2000 else "normal"

    return {
        "start": start_time,
        "end": end_time,
        "text": combined_text,
        "audio_features": {
            "volume": {"level": volume_level, "value": float(avg_volume)},
            "characteristics": {
                "intensity": intensity,
                "zero_crossing_rate": float(avg_zcr),
                "spectral_centroid": float(avg_centroid),
            },
        },
    }


_SENTENCE_ENDINGS = (".", "!", "?", "…")


def _ends_sentence(text):
    """True if ``text`` ends on a sentence boundary.

    Trailing closing quotes/brackets are ignored, so e.g. ``'... done!"'``
    still counts as a sentence end.
    """
    return text.rstrip().rstrip("\"'”’)]}").endswith(_SENTENCE_ENDINGS)


def group_segments(segments, min_duration, max_duration=None):
    """Group enhanced segments into clips spanning a target duration window.

    Whisper segments average ~5 s, so cutting the moment ``min_duration`` is
    reached makes every clip land at almost exactly the minimum. Instead,
    once the running clip reaches ``min_duration`` it is only cut at the
    next sentence boundary, unless it grows to ``max_duration`` first
    (``max_duration`` defaults to ``2 * min_duration``). The leftover tail
    below ``min_duration`` is still emitted, as before.

    Passing ``max_duration == min_duration`` reproduces the old behaviour
    exactly: a clip is cut as soon as it reaches the minimum.
    """
    if max_duration is None:
        max_duration = 2 * min_duration
    if max_duration < min_duration:
        raise ValueError(
            f"max_duration ({max_duration}) must be >= min_duration ({min_duration})"
        )

    grouped_segments = []
    current_segments = []

    for segment in segments:
        current_segments.append(segment)
        current_duration = current_segments[-1]["end"] - current_segments[0]["start"]

        if current_duration < min_duration:
            continue
        # Cut at the first sentence boundary past the minimum, or at the
        # hard cap when the speaker runs on without one.
        if current_duration >= max_duration or _ends_sentence(segment["text"]):
            combined_segment = combine_segments(current_segments)
            if combined_segment:
                grouped_segments.append(combined_segment)
            current_segments = []

    if current_segments:
        combined_segment = combine_segments(current_segments)
        if combined_segment:
            grouped_segments.append(combined_segment)

    return grouped_segments


def transcribe_with_features(
    model, audio_path, device: str, min_duration=MIN_DURATION, max_duration=None
):
    """Get transcription with timestamps and audio features.

    Raw Whisper segments are grouped into clips by :func:`group_segments`:
    each clip spans roughly ``min_duration`` to ``max_duration`` (default
    ``2 * min_duration``) and is cut at a sentence boundary where possible.
    Pass ``max_duration=min_duration`` for the previous behaviour of
    cutting every clip as soon as it reaches ``min_duration``.
    """
    logger.info("Generating enhanced transcription...")
    enhanced_segments = []

    audio = AudioSegment.from_wav(str(audio_path))

    transcribe_start = time.time()

    # Transcribe based on engine type
    if transcription_engine == "faster-whisper":
        # faster-whisper returns segments directly
        if batched:
            segments, info = model.transcribe(
                str(audio_path), language=language, batch_size=batch_size
            )
        else:
            segments, info = model.transcribe(str(audio_path), language=language)
        result = {"segments": list(segments)}
    else:
        # Original whisper with FP16 support
        fp16 = device == "cuda" and (
            torch.cuda.is_bf16_supported()
            or torch.cuda.get_device_capability(0)[0] >= 5
        )
        if device == "cuda":
            torch.cuda.init()
        result = model.transcribe(str(audio_path), language=language, fp16=fp16)

    for segment in result["segments"]:
        # Handle both faster-whisper (object attributes) and whisper (dict access)
        start = segment.start if hasattr(segment, "start") else segment["start"]
        end = segment.end if hasattr(segment, "end") else segment["end"]
        text = segment.text if hasattr(segment, "text") else segment["text"]

        audio_features = extract_audio_features(audio, start, end)

        enhanced_segments.append(
            {"start": start, "end": end, "text": text, "audio_features": audio_features}
        )

    grouped_segments = group_segments(
        enhanced_segments, min_duration, max_duration=max_duration
    )

    transcribe_end = time.time()
    logger.info(
        f"Enhanced transcription processing took: {format_time(transcribe_end - transcribe_start)}"
    )

    return grouped_segments


def build_faster_whisper_model(device: str):
    """Create a faster-whisper model, wrapping it in a batched inference
    pipeline when batching is enabled (faster-whisper 1.1+)."""
    model = WhisperModel(
        model_size,
        device=device,
        compute_type="float16" if device == "cuda" else "float32",
    )
    if batched:
        logger.info(f"Enabling batched inference pipeline (batch_size={batch_size})")
        return BatchedInferencePipeline(model=model)
    return model


def process_video(video_path):
    global device

    device = "cpu" if not check_cuda() else device

    process_start = time.time()
    video_file = Path(video_path)
    transcription_path = video_file.with_suffix(".enhanced_transcription.json")

    try:
        # Audio extraction
        audio_path = extract_audio(video_path)

        # Model loading
        logger.info(
            f"Loading {transcription_engine} {model_size} model for {device}..."
        )
        if transcription_engine == "faster-whisper":
            model = build_faster_whisper_model(device)
        else:
            model = whisper.load_model(model_size, device=device)
            # Verify model device
            logger.info(f"Model is on device: {next(model.parameters()).device}")

        if device == "cuda":
            logger.info(
                f"GPU Memory allocated: {torch.cuda.memory_allocated()/1024**2:.2f} MB"
            )
            logger.info(
                f"GPU Memory reserved: {torch.cuda.memory_reserved()/1024**2:.2f} MB"
            )

        # Transcription
        enhanced_transcription = transcribe_with_features(model, audio_path, device)

        # Save results
        with open(transcription_path, "w", encoding="utf-8") as f:
            json.dump(enhanced_transcription, f, indent=2, ensure_ascii=False)

        process_end = time.time()
        logger.info(f"\n{'='*40}")
        logger.info(
            f"Total processing time: {format_time(process_end - process_start)}"
        )
        logger.info(f"Enhanced transcription saved to {transcription_path}")
        logger.info(f"{'='*40}")

    except Exception:
        logger.error(f"\n{'!'*40}")
        logger.exception("Error processing video")
        logger.error(f"{'!'*40}")
        raise
    finally:
        # Cleanup operations
        if device == "cuda":
            torch.cuda.empty_cache()
