"""Tests for the job queue and its HTTP interface, using a fake video-analyzer command."""
import io
import json
import sys
import time
import zipfile

import pytest

from video_analyzer_ui import server
from video_analyzer_ui.job_queue import JobQueue, find_verdict

# The content of the "video" decides what the fake command does
FAKE_ANALYZER = '''
import json, pathlib, sys, time
video = pathlib.Path(sys.argv[1]).read_text()
output = next(a.split("=", 1)[1] for a in sys.argv if a.startswith("--output="))
print("start", video, flush=True)
if video == "slow":
    time.sleep(60)
if video == "crash":
    print("2027-01-01 08:00:00,000 - ERROR - Something broke", flush=True)
    sys.exit(1)
description = "Error reconstructing video: no model" if video == "no model" else "About " + video
if "--brief" in sys.argv and video != "no model":
    description = video + "\\n"
pathlib.Path(output).mkdir(parents=True)
results = {"video_description": {"response": description}, "arguments": sys.argv[2:]}
if "--brief" in sys.argv and video.startswith("Yes"):
    (pathlib.Path(output) / "reference_frame.jpg").write_bytes(b"frame of " + video.encode())
    results["reference_frame"] = {"file": "reference_frame.jpg", "timestamp": 3.0}
(pathlib.Path(output) / "analysis.json").write_text(json.dumps(results))
'''


@pytest.fixture
def create_queue(tmp_path):
    script = tmp_path / "fake_analyzer.py"
    script.write_text(FAKE_ANALYZER)
    queues = []

    def create():
        queue = JobQueue(tmp_path / "data", [sys.executable, str(script)])
        queues.append(queue)
        return queue

    yield create
    for queue in queues:
        queue.stop()


@pytest.fixture
def queue(create_queue):
    queue = create_queue()
    queue.start()
    return queue


@pytest.fixture
def client(queue):
    return server.VideoAnalyzerUI(queue=queue).app.test_client()


def add(queue, content, name="clip.mp4", **options):
    return queue.add(name, options, lambda path: path.write_text(content))


def wait_for(queue, job_id, *statuses):
    deadline = time.time() + 15
    while time.time() < deadline:
        if queue.get(job_id).status in statuses:
            return queue.get(job_id)
        time.sleep(0.02)
    raise AssertionError(f"Still {queue.get(job_id).status}, expected {statuses}")


@pytest.mark.parametrize("answer, verdict", [
    ("Yes, a person is at the door at 14 seconds.", "yes"),
    ("No.", "no"),
    (' "yes" - twice', "yes"),
    ("NO, only a parked car is visible.", "no"),
    ("A cat crosses the lawn.", None),
    ("Nobody is visible.", None),
    ("Yesterday's recording shows a car.", None),
    ("", None),
    (None, None),
])
def test_find_verdict(answer, verdict):
    assert find_verdict(answer) == verdict


def test_brief_answer_is_kept_with_the_job(client, queue):
    question = "Is there a person?"
    yes = add(queue, "Yes, at 3 seconds.", brief="on", prompt=question)
    other = add(queue, "A cat crosses the lawn.", brief="on", prompt="What happens?")
    described = add(queue, "Yes", prompt=question)
    failed = add(queue, "no model", brief="on", prompt=question)
    wait_for(queue, failed.id, "failed")

    listed = {job["id"]: job for job in client.get("/jobs").get_json()}
    assert (listed[yes.id]["answer"], listed[yes.id]["verdict"]) == ("Yes, at 3 seconds.", "yes")
    assert (listed[other.id]["answer"], listed[other.id]["verdict"]) == ("A cat crosses the lawn.", None)
    # A full description is not an answer, and neither is an error
    assert (listed[described.id]["answer"], listed[described.id]["verdict"]) == (None, None)
    assert (listed[failed.id]["answer"], listed[failed.id]["verdict"]) == (None, None)


def test_reference_frame_of_yes_answers(client, queue):
    yes = add(queue, "Yes, at 3 seconds.", "door.mp4", brief="on", prompt="Is there a person?")
    no = add(queue, "No.", "car.mp4", brief="on", prompt="Is there a person?")
    wait_for(queue, no.id, "done")

    response = client.get(f"/jobs/{yes.id}/reference-frame")
    assert (response.status_code, response.mimetype) == (200, "image/jpeg")
    assert response.data == b"frame of Yes, at 3 seconds."
    assert client.get(f"/jobs/{yes.id}/results").get_json()["reference_frame"]["timestamp"] == 3.0
    assert client.get(f"/jobs/{no.id}/reference-frame").status_code == 404
    assert client.get("/jobs/unknown/reference-frame").status_code == 404

    with zipfile.ZipFile(io.BytesIO(client.get("/results.zip").data)) as archive:
        assert sorted(archive.namelist()) == ["car.mp4.json", "door.mp4 reference frame.jpg", "door.mp4.json"]
        assert archive.read("door.mp4 reference frame.jpg") == b"frame of Yes, at 3 seconds."

    client.delete(f"/jobs/{yes.id}")
    assert not queue.reference_frame_file(yes).exists()


def test_restart_adds_answers_of_earlier_analyses(create_queue):
    first = create_queue()
    first.start()
    job = add(first, "No, only a car.", brief="on", prompt="Is there a person?")
    wait_for(first, job.id, "done")
    first.stop()
    # As written before answers were stored with the job
    job_file = first.jobs_dir / job.id / "job.json"
    stored = json.loads(job_file.read_text())
    del stored["answer"]
    job_file.write_text(json.dumps(stored))

    second = create_queue()
    second.start()
    assert second.get(job.id).answer == "No, only a car."
    assert json.loads(job_file.read_text())["answer"] == "No, only a car."


def upload(client, content, filename, **fields):
    return client.post("/jobs", data={"video": (io.BytesIO(content.encode()), filename), **fields})


def test_runs_in_order_and_continues_after_failures(queue):
    jobs = [add(queue, content) for content in ("one", "crash", "no model", "two")]
    wait_for(queue, jobs[-1].id, "done")
    assert [job.status for job in jobs] == ["done", "failed", "failed", "done"]
    assert jobs[1].error == "Something broke"
    assert jobs[2].error == "Error reconstructing video: no model"
    assert all(a.finished_at <= b.started_at for a, b in zip(jobs, jobs[1:]))


def test_passes_only_known_options(queue):
    job = add(queue, "x", **{"model": "m", "prompt": "--help", "keep-frames": "on", "skip-audio": "on", "brief": "on", "language": "", "evil": "1"})
    wait_for(queue, job.id, "done")
    arguments = json.loads(queue.results_file(job).read_text())["arguments"]
    assert arguments[2:] == ["--model=m", "--prompt=--help", "--keep-frames", "--skip-audio", "--brief"]


def test_cancel_running_then_continue_and_retry(queue):
    slow, waiting, last = add(queue, "slow"), add(queue, "skipped"), add(queue, "last")
    wait_for(queue, slow.id, "running")
    queue.cancel(waiting.id)
    queue.cancel(slow.id)
    wait_for(queue, last.id, "done")
    assert (slow.status, waiting.status) == ("cancelled", "cancelled")
    queue.retry(waiting.id)
    wait_for(queue, waiting.id, "done")


def test_cancel_all_keeps_finished_jobs(client, queue):
    done = add(queue, "first")
    wait_for(queue, done.id, "done")
    running = add(queue, "slow")
    waiting = [add(queue, "later"), add(queue, "last")]
    wait_for(queue, running.id, "running")

    cancelled = client.post("/jobs/cancel").get_json()
    assert [job["id"] for job in cancelled] == [running.id, *(job.id for job in waiting)]
    assert {job.status for job in queue.list()} == {"done", "cancelled"}
    assert queue.get(done.id).status == "done"
    assert client.post("/jobs/cancel").get_json() == []

    # The queue goes on with videos that are added or retried afterwards
    queue.retry(waiting[0].id)
    assert wait_for(queue, waiting[0].id, "done", "failed").status == "done"
    assert queue.get(waiting[1].id).status == "cancelled"


def test_pause_finishes_running_job_and_survives_restart(create_queue):
    first = create_queue()
    first.start()
    client = server.VideoAnalyzerUI(queue=first).app.test_client()
    assert client.get("/queue").get_json() == {"paused": False}
    running = add(first, "slow")
    wait_for(first, running.id, "running")
    assert client.post("/queue/pause").get_json() == {"paused": True}
    waiting = add(first, "later")
    assert first.get(running.id).status == "running", "The running video is not interrupted"
    first.cancel(running.id)
    retried = first.retry(wait_for(first, running.id, "cancelled").id)
    time.sleep(0.3)
    assert [job.status for job in (retried, waiting)] == ["waiting", "waiting"]
    first.stop()

    second = create_queue()
    second.start()
    assert second.paused
    time.sleep(0.3)
    assert second.get(waiting.id).status == "waiting"
    client = server.VideoAnalyzerUI(queue=second).app.test_client()
    assert client.post("/queue/resume").get_json() == {"paused": False}
    assert wait_for(second, waiting.id, "done", "failed").status == "done"


def test_cancel_folder_includes_subfolders(client, queue):
    queue.pause()
    names = ["trips/a.mp4", "trips/2026/b.mp4", "trips-old/c.mp4", "d.mp4", "other/trips/e.mp4"]
    jobs = {name: add(queue, "later", name) for name in names}

    cancelled = client.post("/jobs/cancel?folder=trips").get_json()
    assert [job["name"] for job in cancelled] == ["trips/a.mp4", "trips/2026/b.mp4"]
    assert client.post("/jobs/cancel?folder=trips/").get_json() == []
    assert client.post("/jobs/cancel?folder=unknown").get_json() == []

    queue.resume()
    for name in names[2:]:
        assert wait_for(queue, jobs[name].id, "done", "failed").status == "done"
    assert [queue.get(jobs[name].id).status for name in names[:2]] == ["cancelled", "cancelled"]


def test_restart_resumes_jobs(create_queue):
    first = create_queue()
    first.start()
    done = add(first, "done")
    wait_for(first, done.id, "done")
    interrupted, waiting = add(first, "slow"), add(first, "waiting")
    wait_for(first, interrupted.id, "running")
    first.stop()
    (first.jobs_dir / "incomplete").mkdir()
    # Lets the interrupted video finish this time
    (first.jobs_dir / interrupted.id / interrupted.video).write_text("fast")

    second = create_queue()
    second.start()
    wait_for(second, waiting.id, "done")
    assert [(job.id, job.status) for job in second.list()] == [
        (done.id, "done"), (interrupted.id, "done"), (waiting.id, "done")]
    assert not (second.jobs_dir / "incomplete").exists()


def test_api_key_is_not_stored(create_queue, tmp_path):
    first = create_queue()
    job = add(first, "x", **{"client": "openai_api", "api-key": "s3cret"})
    assert "--api-key=s3cret" in first._build_command(job)
    assert not any(b"s3cret" in path.read_bytes() for path in (tmp_path / "data").rglob("*") if path.is_file())

    second = create_queue()
    second.start()
    assert second.get(job.id).status == "failed"
    assert "API key" in second.get(job.id).error


def test_upload_results_and_removal(client, queue):
    response = upload(client, "x", "clip.mp4", name="trip/day 1/clip.mp4", **{"api-key": "s3cret"})
    assert response.status_code == 201
    assert "s3cret" not in response.text
    job = response.json
    assert job["name"] == "trip/day 1/clip.mp4"
    wait_for(queue, job["id"], "done")

    log = client.get(f"/jobs/{job['id']}/log").json
    assert log["text"].splitlines() == ["start x"]
    assert client.get(f"/jobs/{job['id']}/log?offset={log['offset']}").json["text"] == ""
    assert client.get(f"/jobs/{job['id']}/results").json["video_description"]["response"] == "About x"
    assert client.get("/jobs").json[0]["has_results"]

    assert client.delete(f"/jobs/{job['id']}").status_code == 204
    assert client.get("/jobs").json == []
    assert list(queue.jobs_dir.iterdir()) == []


def test_rejects_invalid_requests(client, queue):
    assert upload(client, "x", "notes.txt").status_code == 400
    assert client.post("/jobs").status_code == 400
    assert client.get("/jobs/unknown/log").status_code == 404
    assert client.get("/results.zip").status_code == 404
    job = add(queue, "slow")
    wait_for(queue, job.id, "running")
    assert client.delete(f"/jobs/{job.id}").status_code == 409
    assert client.post(f"/jobs/{job.id}/retry").status_code == 409


def test_zip_contains_unique_safe_names(client, queue):
    names = ["a/clip.mp4", "a/clip.mp4", "../../etc/clip.mp4", "b\\c:d.mp4"]
    jobs = [add(queue, "x", name) for name in names]
    wait_for(queue, jobs[-1].id, "done")
    archive = zipfile.ZipFile(io.BytesIO(client.get("/results.zip").data))
    assert archive.namelist() == [
        "a/clip.mp4.json", "a/clip.mp4 (2).json", "etc/clip.mp4.json", "b/c_d.mp4.json"]


@pytest.mark.parametrize("devices", [["cpu"], ["cpu", "cuda"]])
def test_offers_only_available_devices(monkeypatch, queue, devices):
    monkeypatch.setattr(server, "available_devices", lambda: devices)
    page = server.VideoAnalyzerUI(queue=queue).app.test_client().get("/").text
    assert [device for device in ("cpu", "cuda", "mps") if f'value="{device}"' in page] == devices
