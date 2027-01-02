#!/usr/bin/env python3
"""Test script for key frame extraction."""
import tempfile
from pathlib import Path
from typing import List, Optional

import cv2
import numpy as np

from video_analyzer.frame import Frame, VideoProcessor, save_reference_frame

FPS = 10


def extract(brightness: List[int], max_frames: Optional[int] = None) -> List[Frame]:
    """Extract key frames from a video with the given brightness per frame."""
    with tempfile.TemporaryDirectory() as temp_dir:
        video_path = Path(temp_dir) / "video.avi"
        writer = cv2.VideoWriter(str(video_path), cv2.VideoWriter_fourcc(*"MJPG"), FPS, (64, 64))
        assert writer.isOpened(), "Could not create test video"
        for value in brightness:
            writer.write(np.full((64, 64, 3), value, np.uint8))
        writer.release()

        processor = VideoProcessor(video_path, Path(temp_dir) / "frames", "model")
        frames = processor.extract_keyframes(frames_per_minute=60, max_frames=max_frames)
        assert all(frame.path.exists() for frame in frames), "Frame image is missing"
        return frames


def test_changing_video_uses_threshold():
    """Only frames above the threshold are used if there are any."""
    frames = extract([50] * 40 + [150] * 40 + [250] * 40)
    assert len(frames) == 2
    assert all(frame.score > VideoProcessor.FRAME_DIFFERENCE_THRESHOLD for frame in frames)


def test_mostly_still_video_uses_most_distinct_frames():
    """Small changes are found and returned in chronological order."""
    frames = extract([100] * 40 + [106] * 40 + [110] * 40)
    assert len(frames) == VideoProcessor.MAX_FALLBACK_FRAMES
    assert [frame.timestamp for frame in frames] == sorted(frame.timestamp for frame in frames)
    changes = sorted(frames, key=lambda frame: frame.score)[-2:]
    assert sorted(frame.timestamp for frame in changes) == [4.0, 8.0]


def test_still_video_respects_max_frames():
    """A video without any change still yields frames, up to max_frames."""
    frames = extract([100] * 100, max_frames=2)
    assert len(frames) == 2


def test_reference_frame_is_scaled_down():
    with tempfile.TemporaryDirectory() as temp_dir:
        large, small = Path(temp_dir) / "large.jpg", Path(temp_dir) / "small.jpg"
        cv2.imwrite(str(large), np.zeros((1080, 1920, 3), np.uint8))
        cv2.imwrite(str(small), np.zeros((48, 64, 3), np.uint8))
        output_dir = Path(temp_dir) / "output"

        path = save_reference_frame(Frame(0, large, 0.0, 0.0), output_dir)
        assert cv2.imread(str(path)).shape[:2] == (720, 1280)
        assert large.exists(), "The extracted frame has to stay for --keep-frames"
        path = save_reference_frame(Frame(1, small, 0.0, 0.0), output_dir)
        assert cv2.imread(str(path)).shape[:2] == (48, 64)
        assert save_reference_frame(Frame(2, Path(temp_dir) / "missing.jpg", 0.0, 0.0), output_dir) is None


if __name__ == "__main__":
    test_changing_video_uses_threshold()
    test_mostly_still_video_uses_most_distinct_frames()
    test_still_video_respects_max_frames()
    test_reference_frame_is_scaled_down()
    print("All tests passed!")
