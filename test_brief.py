#!/usr/bin/env python3
"""Test script for answering a question briefly instead of describing the video."""
import sys
import tempfile
from pathlib import Path
from unittest.mock import Mock, patch

from video_analyzer import cli
from video_analyzer.analyzer import VideoAnalyzer, find_reference_frame
from video_analyzer.audio_processor import AudioTranscript
from video_analyzer.config import Config
from video_analyzer.frame import Frame
from video_analyzer.prompt import PromptLoader

QUESTION = "Is there a dog?"


def run_analyzer(brief: bool, transcript=None) -> list:
    """Analyze two frames with a fake model and return the arguments of all requests."""
    client = Mock()
    client.generate.side_effect = [{"response": "First answer"}, {"response": "Second answer"}, {"response": "Yes."}]
    prompts = Config("does-not-exist").get("prompts")
    analyzer = VideoAnalyzer(client, "model", PromptLoader("", prompts), 0.0, QUESTION, brief)
    frames = [Frame(0, Path("0.jpg"), 1.5, 0.0), Frame(1, Path("1.jpg"), 3.0, 0.0)]
    analyses = [analyzer.analyze_frame(frame) for frame in frames]
    assert analyzer.reconstruct_video(analyses, frames, transcript)["response"] == "Yes."
    return [call.kwargs for call in client.generate.call_args_list]


def test_brief_requests():
    first, second, answer = run_analyzer(True, AudioTranscript("woof", [], "en"))
    detailed = run_analyzer(False)
    for request in (first, second, answer):
        assert QUESTION in request["prompt"]
        assert "{" not in request["prompt"], "Placeholder was not replaced"
    assert "3.00 seconds" in second["prompt"]
    assert "First answer" not in second["prompt"], "Frames are answered independently"
    assert all(text in answer["prompt"] for text in ("First answer", "Second answer", "At 1.50 seconds", "woof"))
    assert "First answer" in detailed[1]["prompt"]
    for request, detailed_request in zip((first, second, answer), detailed):
        assert len(request["prompt"]) < len(detailed_request["prompt"]) / 2
        assert request["num_predict"] < detailed_request["num_predict"]


def test_brief_without_transcript():
    assert "Transcript of the audio: not available" in run_analyzer(True)[2]["prompt"]


def test_reference_frame():
    frames = [Frame(0, Path("0.jpg"), 1.5, 0.0), Frame(1, Path("1.jpg"), 3.0, 0.0), Frame(2, Path("2.jpg"), 4.5, 0.0)]
    analyses = [{"response": "No, only a cat."}, {"response": "Yes, a dog."}, {"response": "Yes."}]
    assert find_reference_frame(frames, analyses, {"response": "Yes, at 3 seconds."}) is frames[1]
    assert find_reference_frame(frames, analyses, {"response": "No."}) is None
    assert find_reference_frame(frames, analyses, {"response": "A dog and a cat."}) is None
    # The answer can also come from the transcript
    assert find_reference_frame(frames, analyses[:1], {"response": "Yes, it barks."}) is None
    assert find_reference_frame(frames, analyses, None) is None


def test_frame_answers_have_timestamps():
    client = Mock()
    client.generate.side_effect = [{"response": "Yes."}, RuntimeError("no model")]
    prompts = Config("does-not-exist").get("prompts")
    analyzer = VideoAnalyzer(client, "model", PromptLoader("", prompts), 0.0, QUESTION, True)
    frames = [Frame(0, Path("0.jpg"), 1.5, 0.0), Frame(1, Path("1.jpg"), 3.0, 0.0)]
    assert [analyzer.analyze_frame(frame)["timestamp"] for frame in frames] == [1.5, 3.0]
    assert 'start with "Yes" or "No"' in client.generate.call_args.kwargs["prompt"]


def test_brief_requires_question():
    with tempfile.TemporaryDirectory() as temp_dir:
        argv = ["video-analyzer", "video.mp4", "--brief", "--config", temp_dir]
        with patch.object(sys, "argv", argv), patch.object(cli, "create_client") as create_client:
            try:
                cli.main()
            except SystemExit as e:
                assert e.code == 2
            else:
                raise AssertionError("Missing question was accepted")
            assert not create_client.called


if __name__ == "__main__":
    test_brief_requests()
    test_brief_without_transcript()
    test_reference_frame()
    test_frame_answers_have_timestamps()
    test_brief_requires_question()
    print("All tests passed!")
