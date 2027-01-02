"""Persistent queue that analyzes one video at a time."""
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence

logger = logging.getLogger(__name__)

WAITING = "waiting"
RUNNING = "running"
DONE = "done"
FAILED = "failed"
CANCELLED = "cancelled"

VIDEO_EXTENSIONS = (".mp4", ".avi", ".mov", ".mkv")

# Options of the video-analyzer command that can be set per job
VALUE_OPTIONS = (
    "client", "ollama-url", "api-key", "api-url", "model", "duration", "max-frames",
    "whisper-model", "language", "device", "prompt", "temperature", "start-stage", "log-level",
)
FLAG_OPTIONS = ("keep-frames", "skip-audio", "brief")
# Kept in memory only, never written to disk or sent to the browser
SECRET_OPTIONS = ("api-key",)

TERMINATE_TIMEOUT_SECONDS = 5

YES = "yes"
NO = "no"


def in_folder(name: str, folder: str) -> bool:
    """Whether a video is in the folder or one of its subfolders, going by the path in its name."""
    return name.startswith(folder.rstrip("/") + "/")


def find_verdict(answer: Optional[str]) -> Optional[str]:
    """Return YES or NO if the answer starts with that word, as asked for in the brief prompt."""
    match = re.match(r"\W*(yes|no)\b", answer or "", re.IGNORECASE)
    return match.group(1).lower() if match else None


class JobStateError(Exception):
    """The requested action is not possible in the current state of the job."""


@dataclass
class Job:
    id: str
    name: str
    video: str
    options: Dict[str, str] = field(default_factory=dict)
    status: str = WAITING
    error: Optional[str] = None
    # The sentence of a brief answer, shown in the list without opening the results
    answer: Optional[str] = None
    queued_at: float = 0.0
    started_at: Optional[float] = None
    finished_at: Optional[float] = None


class JobQueue:
    """Stores jobs below data_dir and runs them one after the other.

    Every job has its own directory with the video, job.json, log.txt and a work
    directory. A job directory without job.json is an incomplete upload.

    While the queue is paused, a running job is finished, but no other one is started.
    This is kept across restarts as a file named "paused" in data_dir.
    """

    def __init__(self, data_dir: Path, command: Sequence[str] = ("video-analyzer",)):
        self.jobs_dir = Path(data_dir) / "jobs"
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self._paused_file = Path(data_dir) / "paused"
        self._paused = self._paused_file.exists()
        self.command = list(command)
        # The command runs in the work directory of the job, so resolve this beforehand
        self.config_dir = Path("config").absolute()
        self._jobs: Dict[str, Job] = {}
        self._secrets: Dict[str, Dict[str, str]] = {}
        self._process: Optional[subprocess.Popen] = None
        self._running_id: Optional[str] = None
        self._stopping = False
        self._changed = threading.Condition(threading.RLock())
        self._thread: Optional[threading.Thread] = None

    # Lifecycle

    def start(self) -> None:
        """Restore the jobs of the previous run and start working."""
        with self._changed:
            self._restore()
        self._thread = threading.Thread(target=self._work, name="job-queue", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Stop working. A running job starts over the next time."""
        with self._changed:
            self._stopping = True
            process = self._process
            self._changed.notify_all()
        if process:
            self._terminate(process)
        if self._thread:
            self._thread.join(TERMINATE_TIMEOUT_SECONDS)

    def _restore(self) -> None:
        for job_dir in self.jobs_dir.iterdir():
            job_file = job_dir / "job.json"
            if not job_file.exists():
                logger.info(f"Removing incomplete upload {job_dir.name}")
                shutil.rmtree(job_dir, ignore_errors=True)
                continue
            try:
                job = Job(**json.loads(job_file.read_text(encoding="utf-8")))
            except (OSError, ValueError, TypeError) as e:
                logger.error(f"Ignoring unreadable job {job_dir.name}: {e}")
                continue
            self._jobs[job.id] = job
            if job.status == RUNNING:
                job.status = WAITING
                job.started_at = None
                self._save(job)
            if job.status == DONE and job.answer is None:
                # Analyzed before answers were stored with the job
                job.answer = self._read_answer(job)
                if job.answer:
                    self._save(job)
            if job.status == WAITING and job.options.get("client") == "openai_api":
                job.status = FAILED
                job.error = "The API key is not kept across restarts. Please add the video again."
                self._save(job)

    # Access

    def list(self) -> List[Job]:
        with self._changed:
            return sorted(self._jobs.values(), key=lambda job: job.queued_at)

    def get(self, job_id: str) -> Job:
        """Return the job or raise KeyError."""
        with self._changed:
            return self._jobs[job_id]

    @property
    def paused(self) -> bool:
        return self._paused

    def log_file(self, job: Job) -> Path:
        return self._job_dir(job.id) / "log.txt"

    def results_file(self, job: Job) -> Path:
        return self._output_dir(job) / "analysis.json"

    def reference_frame_file(self, job: Job) -> Path:
        """The frame that shows why a yes/no question was answered with yes, if there is one."""
        return self._output_dir(job) / "reference_frame.jpg"

    def frame_files(self, job: Job) -> List[Path]:
        return sorted((self._output_dir(job) / "frames").glob("*.jpg"))

    # Actions

    def pause(self) -> None:
        """Do not start another job until resume() is called. A running job is finished."""
        with self._changed:
            self._paused_file.touch()
            self._paused = True

    def resume(self) -> None:
        with self._changed:
            self._paused_file.unlink(missing_ok=True)
            self._paused = False
            self._changed.notify_all()

    def add(self, name: str, options: Dict[str, str], save_video: Callable[[Path], None]) -> Job:
        """Store a video using save_video and append it to the queue."""
        extension = Path(name).suffix.lower()
        if extension not in VIDEO_EXTENSIONS:
            raise ValueError("Invalid file type")

        known = {key: value for key, value in options.items()
                 if value and key in VALUE_OPTIONS + FLAG_OPTIONS}
        job = Job(
            id=str(uuid.uuid4()),
            name=name,
            video=f"video{extension}",
            options={key: value for key, value in known.items() if key not in SECRET_OPTIONS},
        )
        job_dir = self._job_dir(job.id)
        job_dir.mkdir()
        try:
            save_video(job_dir / job.video)
            with self._changed:
                job.queued_at = time.time()
                self._save(job)
                self._jobs[job.id] = job
                self._secrets[job.id] = {key: known[key] for key in SECRET_OPTIONS if key in known}
                self._changed.notify_all()
        except BaseException:
            shutil.rmtree(job_dir, ignore_errors=True)
            raise
        return job

    def cancel(self, job_id: str) -> Job:
        with self._changed:
            job = self._jobs[job_id]
            if job.status not in (WAITING, RUNNING):
                raise JobStateError("Only waiting or running videos can be cancelled")
            process = self._process if job.status == RUNNING else None
            self._finish(job, CANCELLED)
        if process:
            self._terminate(process)
        return job

    def cancel_all(self, folder: Optional[str] = None) -> List[Job]:
        """Cancel all waiting and running jobs at once, so that none of them starts in between.

        With a folder, only the videos in it and in its subfolders are cancelled.
        """
        with self._changed:
            jobs = [job for job in self.list() if job.status in (WAITING, RUNNING)
                    and (not folder or in_folder(job.name, folder))]
            process = self._process if any(job.status == RUNNING for job in jobs) else None
            for job in jobs:
                self._finish(job, CANCELLED)
        if process:
            self._terminate(process)
        return jobs

    def retry(self, job_id: str) -> Job:
        with self._changed:
            job = self._jobs[job_id]
            # A cancelled job can still be shutting down
            if job.status not in (FAILED, CANCELLED) or job_id == self._running_id:
                raise JobStateError("Only failed or cancelled videos can be retried")
            if job.options.get("client") == "openai_api" and not self._secrets.get(job_id):
                raise JobStateError("The API key is not available anymore. Please add the video again.")
            job.status = WAITING
            job.error = job.answer = job.started_at = job.finished_at = None
            job.queued_at = time.time()
            self._save(job)
            self._changed.notify_all()
            return job

    def remove(self, job_id: str) -> None:
        """Delete the job with its video and results."""
        with self._changed:
            if self._jobs[job_id].status == RUNNING or job_id == self._running_id:
                raise JobStateError("A running video has to be cancelled first")
            shutil.rmtree(self._job_dir(job_id))
            del self._jobs[job_id]
            self._secrets.pop(job_id, None)

    # Worker

    def _work(self) -> None:
        while True:
            with self._changed:
                job = None
                while not self._stopping:
                    job = None if self._paused else next(
                        (job for job in self.list() if job.status == WAITING), None)
                    if job:
                        break
                    self._changed.wait()
                if self._stopping:
                    return
                job.status = RUNNING
                job.started_at = time.time()
                self._running_id = job.id
            try:
                self._run(job)
            except Exception as e:
                logger.exception(f"Error analyzing {job.name}")
                with self._changed:
                    if job.status == RUNNING and not self._stopping:
                        self._finish(job, FAILED, str(e))
            finally:
                with self._changed:
                    self._process = None
                    self._running_id = None

    def _run(self, job: Job) -> None:
        work_dir = self._job_dir(job.id) / "work"
        shutil.rmtree(work_dir, ignore_errors=True)
        work_dir.mkdir()

        with open(self.log_file(job), "wb") as log:
            with self._changed:
                if job.status != RUNNING or self._stopping:
                    return
                self._save(job)
                # In a session of its own, so that Ctrl+C reaches only the server, which
                # then stops the job in an orderly way
                self._process = subprocess.Popen(
                    self._build_command(job), cwd=work_dir, stdin=subprocess.DEVNULL,
                    stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
                )
            logger.info(f"Analyzing {job.name}")
            return_code = self._process.wait()

        with self._changed:
            if job.status != RUNNING or self._stopping:
                return
            error = self._find_error(job, return_code)
            job.answer = None if error else self._read_answer(job)
            self._finish(job, FAILED if error else DONE, error)
            logger.info(f"Finished {job.name}: {job.status}")

    def _build_command(self, job: Job) -> List[str]:
        # The "--name=value" form keeps values starting with a dash from being read as options
        options = {**job.options, **self._secrets.get(job.id, {})}
        arguments = [f"--{key}" if key in FLAG_OPTIONS else f"--{key}={value}"
                     for key, value in options.items()]
        return [
            *self.command, str((self._job_dir(job.id) / job.video).absolute()),
            f"--config={self.config_dir}", f"--output={self._output_dir(job).absolute()}", *arguments,
        ]

    def _find_error(self, job: Job, return_code: int) -> Optional[str]:
        if return_code != 0:
            return self._last_log_error(job) or f"Analysis failed with code {return_code}"
        try:
            results = json.loads(self.results_file(job).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return "The analysis did not produce any results"
        # The analyzer also exits successfully if the model could not be reached
        description = (results.get("video_description") or {}).get("response") or ""
        return description if description.startswith("Error reconstructing video") else None

    def _read_answer(self, job: Job) -> Optional[str]:
        """Return the answer of a brief analysis, which is a single sentence."""
        if not job.options.get("brief"):
            return None
        try:
            results = json.loads(self.results_file(job).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return ((results.get("video_description") or {}).get("response") or "").strip() or None

    def _last_log_error(self, job: Job) -> Optional[str]:
        errors = re.findall(r" - ERROR - (.+)", self.log_file(job).read_text(encoding="utf-8", errors="replace"))
        return errors[-1].strip() if errors else None

    @staticmethod
    def _terminate(process: subprocess.Popen) -> None:
        process.terminate()
        try:
            process.wait(TERMINATE_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            process.kill()

    # Storage

    def _job_dir(self, job_id: str) -> Path:
        return self.jobs_dir / job_id

    def _output_dir(self, job: Job) -> Path:
        # Also the default of the command, relative to its work directory
        return self._job_dir(job.id) / "work" / "output"

    def _finish(self, job: Job, status: str, error: Optional[str] = None) -> None:
        job.status = status
        job.error = error
        job.finished_at = time.time()
        self._save(job)

    def _save(self, job: Job) -> None:
        job_file = self._job_dir(job.id) / "job.json"
        temporary_file = job_file.with_suffix(".tmp")
        temporary_file.write_text(json.dumps(asdict(job), indent=2), encoding="utf-8")
        os.replace(temporary_file, job_file)
