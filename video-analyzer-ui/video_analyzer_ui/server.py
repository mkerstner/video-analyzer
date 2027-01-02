#!/usr/bin/env python3
import argparse
import logging
import os
import re
import signal
import subprocess
import sys
import tempfile
import zipfile
from dataclasses import asdict
from pathlib import Path
from typing import List, Set
from flask import Flask, render_template, request, jsonify, send_file

from .job_queue import Job, JobQueue, JobStateError, find_verdict

# Initialize logger
logger = logging.getLogger(__name__)

MAX_LOG_CHUNK_BYTES = 256 * 1024

def default_data_dir() -> Path:
    """Directory for videos and results, which are kept until they are removed in the UI."""
    return Path(os.environ.get('VIDEO_ANALYZER_UI_DATA')
                or Path(tempfile.gettempdir()) / 'video-analyzer-ui')

def available_devices() -> List[str]:
    """Devices that Whisper can use on this machine."""
    try:
        import ctranslate2
        if ctranslate2.get_cuda_device_count() > 0:
            return ['cpu', 'cuda']
    except Exception as e:
        logger.debug(f"Could not check for CUDA devices: {e}")
    return ['cpu']

def archive_name(name: str, used: Set[str]) -> str:
    """Turn the name of a video into a unique and safe path inside a ZIP file."""
    parts = [re.sub(r'[<>:"|?*\x00-\x1f]', '_', part)
             for part in re.split(r'[\\/]+', name) if part not in ('', '.', '..')]
    base = '/'.join(parts) or 'video'
    unique, number = base, 2
    while unique.lower() in used:
        unique = f'{base} ({number})'
        number += 1
    used.add(unique.lower())
    return unique

class VideoAnalyzerUI:
    def __init__(self, host='localhost', port=5000, dev_mode=False, queue=None):
        self.app = Flask(__name__)
        self.host = host
        self.port = port
        self.dev_mode = dev_mode
        self.queue = queue or JobQueue(default_data_dir())
        self.devices = available_devices()
        
        self.setup_routes()
        
    def describe(self, job: Job) -> dict:
        return {**asdict(job), 'has_results': self.queue.results_file(job).exists(),
                'verdict': find_verdict(job.answer)}
        
    def setup_routes(self):
        @self.app.errorhandler(KeyError)
        def unknown_job(_error):
            return jsonify({'error': 'Video not found'}), 404
            
        @self.app.errorhandler(JobStateError)
        def invalid_state(error):
            return jsonify({'error': str(error)}), 409
            
        @self.app.route('/')
        def index():
            return render_template(
                'index.html',
                ollama_url=os.environ.get('OLLAMA_URL', 'http://localhost:11434'),
                vision_model=os.environ.get('VISION_MODEL', ''),
                whisper_model=os.environ.get('WHISPER_MODEL', 'medium'),
                devices=self.devices
            )
            
        @self.app.route('/jobs')
        def list_jobs():
            return jsonify([self.describe(job) for job in self.queue.list()])
            
        @self.app.route('/jobs', methods=['POST'])
        def add_job():
            file = request.files.get('video')
            if file is None or not file.filename:
                return jsonify({'error': 'No video file provided'}), 400
                
            options = request.form.to_dict()
            # Browsers only send the plain file name, so the path within a folder comes separately
            name = options.pop('name', '') or file.filename
            try:
                job = self.queue.add(name, options, file.save)
            except ValueError as e:
                return jsonify({'error': str(e)}), 400
            except OSError as e:
                logger.error(f"Upload error: {e}")
                return jsonify({'error': f'Could not store the video: {e.strerror}'}), 500
            return jsonify(self.describe(job)), 201
            
        @self.app.route('/queue')
        def get_queue():
            return jsonify({'paused': self.queue.paused})
            
        @self.app.route('/queue/pause', methods=['POST'])
        def pause_queue():
            self.queue.pause()
            return jsonify({'paused': self.queue.paused})
            
        @self.app.route('/queue/resume', methods=['POST'])
        def resume_queue():
            self.queue.resume()
            return jsonify({'paused': self.queue.paused})
            
        @self.app.route('/jobs/cancel', methods=['POST'])
        def cancel_all_jobs():
            # Optionally only the videos of a folder, including its subfolders
            jobs = self.queue.cancel_all(request.args.get('folder'))
            return jsonify([self.describe(job) for job in jobs])
            
        @self.app.route('/jobs/<job_id>/cancel', methods=['POST'])
        def cancel_job(job_id):
            return jsonify(self.describe(self.queue.cancel(job_id)))
            
        @self.app.route('/jobs/<job_id>/retry', methods=['POST'])
        def retry_job(job_id):
            return jsonify(self.describe(self.queue.retry(job_id)))
            
        @self.app.route('/jobs/<job_id>', methods=['DELETE'])
        def remove_job(job_id):
            self.queue.remove(job_id)
            return '', 204
            
        @self.app.route('/jobs/<job_id>/log')
        def get_log(job_id):
            """Return the log from a byte offset on, and the offset for the next request."""
            log_file = self.queue.log_file(self.queue.get(job_id))
            offset = max(0, request.args.get('offset', 0, type=int))
            if not log_file.exists():
                return jsonify({'text': '', 'offset': 0})
            with open(log_file, 'rb') as log:
                # The log is shorter than before if the video was analyzed again
                if offset > log_file.stat().st_size:
                    offset = 0
                log.seek(offset)
                data = log.read(MAX_LOG_CHUNK_BYTES)
            # Only complete lines, as the end may be in the middle of a character
            data = data[:data.rfind(b'\n') + 1]
            return jsonify({'text': data.decode('utf-8', errors='replace'),
                            'start': offset, 'offset': offset + len(data)})
            
        @self.app.route('/jobs/<job_id>/results')
        def get_results(job_id):
            job = self.queue.get(job_id)
            results_file = self.queue.results_file(job)
            if not results_file.exists():
                return jsonify({'error': 'No results available'}), 404
            return send_file(
                results_file.absolute(),
                mimetype='application/json',
                as_attachment='download' in request.args,
                download_name=f"{Path(archive_name(job.name, set())).name}.json"
            )
            
        @self.app.route('/jobs/<job_id>/reference-frame')
        def get_reference_frame(job_id):
            frame_file = self.queue.reference_frame_file(self.queue.get(job_id))
            if not frame_file.exists():
                return jsonify({'error': 'No reference frame available'}), 404
            return send_file(frame_file.absolute(), mimetype='image/jpeg')
            
        @self.app.route('/results.zip')
        def download_all():
            archive_file = tempfile.TemporaryFile()
            used = set()
            with zipfile.ZipFile(archive_file, 'w', zipfile.ZIP_DEFLATED) as archive:
                for job in self.queue.list():
                    if not self.queue.results_file(job).exists():
                        continue
                    name = archive_name(job.name, used)
                    archive.write(self.queue.results_file(job), f'{name}.json')
                    if self.queue.reference_frame_file(job).exists():
                        archive.write(self.queue.reference_frame_file(job), f'{name} reference frame.jpg')
                    for frame in self.queue.frame_files(job):
                        archive.write(frame, f'{name} frames/{frame.name}')
            if not used:
                archive_file.close()
                return jsonify({'error': 'No results available'}), 404
            archive_file.seek(0)
            return send_file(archive_file, mimetype='application/zip', as_attachment=True,
                             download_name='video-analyzer-results.zip')
    
    def run(self):
        # In development mode, this runs in two processes and only the reloaded one serves requests
        if not self.dev_mode or os.environ.get('WERKZEUG_RUN_MAIN') == 'true':
            self.queue.start()
        try:
            self.app.run(
                host=self.host,
                port=self.port,
                debug=self.dev_mode
            )
        finally:
            self.queue.stop()

def main():
    parser = argparse.ArgumentParser(description="Video Analyzer UI Server")
    parser.add_argument('--host', default='localhost', help='Host to bind to')
    parser.add_argument('--port', type=int, default=5000, help='Port to listen on')
    parser.add_argument('--dev', action='store_true', help='Enable development mode')
    parser.add_argument('--log-file', help='Log file path')
    
    args = parser.parse_args()
    
    # Configure logging
    log_config = {
        'level': logging.DEBUG if args.dev else logging.INFO,
        'format': '%(asctime)s - %(levelname)s - %(message)s',
    }
    if args.log_file:
        log_config['filename'] = args.log_file
    logging.basicConfig(**log_config)
    
    try:
        # Check if video-analyzer is installed
        subprocess.run(['video-analyzer', '--help'], capture_output=True, check=True)
    except subprocess.CalledProcessError:
        logger.error("video-analyzer command not found. Please install video-analyzer package.")
        sys.exit(1)
    except FileNotFoundError:
        logger.error("video-analyzer command not found. Please install video-analyzer package.")
        sys.exit(1)
    
    # Stop a running analysis in an orderly way, e.g. on "docker stop"
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    
    # Start server
    server = VideoAnalyzerUI(
        host=args.host,
        port=args.port,
        dev_mode=args.dev
    )
    server.run()

if __name__ == '__main__':
    main()
