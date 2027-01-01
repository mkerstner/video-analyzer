#!/usr/bin/env python3
"""Test script for analyzing videos without their audio."""
import json
import sys
import tempfile
from pathlib import Path
from typing import List, Optional
from unittest.mock import Mock, patch

import cv2
import numpy as np

from video_analyzer import cli


def analyze(arguments: List[str], audio_config: Optional[dict] = None) -> tuple:
    """Run the command with a fake model and fake audio, return the results and the audio mock."""
    with tempfile.TemporaryDirectory() as temp_dir:
        directory = Path(temp_dir)
        video_path = directory / "video.avi"
        writer = cv2.VideoWriter(str(video_path), cv2.VideoWriter_fourcc(*"MJPG"), 10, (64, 64))
        for value in [50] * 20 + [200] * 20:
            writer.write(np.full((64, 64, 3), value, np.uint8))
        writer.release()
        settings = json.loads((Path(cli.__file__).parent / "config/default_config.json").read_text())
        settings["output_dir"] = str(directory / "output")
        settings["audio"].update(audio_config or {})
        (directory / "config.json").write_text(json.dumps(settings))

        client = Mock()
        client.generate.return_value = {"response": "text"}
        argv = ["video-analyzer", str(video_path), "--config", str(directory), *arguments]
        with patch.object(cli, "create_client", return_value=client), \
                patch.object(cli, "AudioProcessor") as audio, \
                patch.object(sys, "argv", argv):
            audio.return_value.transcribe.return_value = cli.AudioTranscript("spoken", [], "en")
            cli.main()
        return json.loads((directory / "output" / "analysis.json").read_text()), audio


def test_audio_is_used_by_default():
    results, audio = analyze([])
    assert audio.called
    assert results["transcript"]["text"] == "spoken"
    assert results["metadata"]["audio_enabled"] is True


def test_skip_audio():
    for arguments, audio_config in ((["--skip-audio"], None), ([], {"enabled": False})):
        results, audio = analyze(arguments, audio_config)
        assert not audio.called, "Whisper must not be loaded"
        assert results["transcript"] is None
        assert results["metadata"]["audio_enabled"] is False
        assert results["metadata"]["whisper_model"] is None
        assert len(results["frame_analyses"]) == 1
        assert results["video_description"]["response"] == "text"


if __name__ == "__main__":
    test_audio_is_used_by_default()
    test_skip_audio()
    print("All tests passed!")
