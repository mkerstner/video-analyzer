# Video Analyzer UI

A lightweight web interface for the video-analyzer tool.

## Features
- Simple, intuitive interface for video analysis
- Upload of multiple videos and whole folders, also by drag and drop
- Persistent queue that analyzes one video at a time, also while the page is closed
- Live log and results for each video
- Download of single results as JSON or all results as ZIP

## Prerequisites
- Python 3.8 or higher
- video-analyzer package installed
- FFmpeg (required by video-analyzer)

## Installation

```bash
pip install video-analyzer-ui
```

## Quick Start

1. Start the server:
   ```bash
   video-analyzer-ui
   ```

2. Open in browser:
   http://localhost:5000

## Usage

### Development Mode
```bash
video-analyzer-ui --dev
```
- Auto-reload on code changes
- Debug logging
- Development error pages

### Production Mode
```bash
video-analyzer-ui --host 0.0.0.0 --port 5000
```
- Optimized for performance
- Error logging to file
- Production-ready security

### Command Line Options
- `--dev`: Enable development mode
- `--host`: Bind address (default: localhost)
- `--port`: Port number (default: 5000)
- `--log-file`: Log file path

### Environment Variables
- `VIDEO_ANALYZER_UI_DATA`: Directory for the queue, videos and results (default: `video-analyzer-ui` in the system's temporary directory)
- `OLLAMA_URL`, `VISION_MODEL`, `WHISPER_MODEL`: Defaults for the settings in the form

## Development Setup

1. Clone the repository:
   ```bash
   git clone https://github.com/username/video-analyzer-ui.git
   cd video-analyzer-ui
   ```

2. Create virtual environment:
   ```bash
   python -m venv venv
   source venv/bin/activate  # or venv\Scripts\activate on Windows
   ```

3. Install dependencies:
   ```bash
   pip install -e .
   ```

4. Run development server:
   ```bash
   video-analyzer-ui --dev
   ```

5. Run the tests:
   ```bash
   pip install pytest
   pytest tests
   ```

## How It Works

1. Select Videos:
   - Choose or drop multiple videos or folders, including their subfolders
   - Files that are not supported videos are skipped
   - In the queue, the videos of a folder are listed below a heading with its path. Click the heading to collapse the folder, together with the subfolders that follow it. A collapsed folder shows how many of its videos were answered with Yes, are running or have failed. A folder collapses by itself once all its videos are done or cancelled, unless one of them failed or has its results open. If it is opened again, it stays open. This is remembered by the browser. On wide screens, the heading stays visible while scrolling through the videos of the folder.
   - Warnings and errors, such as skipped files or a server that cannot be reached, are shown below the upload area. Errors of a single video are shown in its row of the queue.

2. Configure Analysis:
   - The settings apply to all selected videos
   - Optional parameters can be left empty
   - Skip Audio analyzes only the video images, which also saves the time for the transcription
   - Brief Answer only answers the question in the prompt instead of describing the video, which is faster
   - With Brief Answer, the queue shows the answer below the name of the video. For a yes/no question, a Yes or No label in front of the name makes the matching videos quick to spot. Hover over the label to see the question.
   - The command preview shows what will be executed

3. Add to Queue:
   - Keep the page open until the uploads are finished. The analysis itself does not need the page.
   - One video is analyzed at a time, and the queue continues if one fails
   - Waiting and running videos can be cancelled, failed and cancelled ones can be retried
   - The title of the queue with its status and actions stays at the top of the window while scrolling through the queue
   - Pause finishes the video that is being analyzed and starts no other one until Continue is pressed. This is kept across restarts of the server.
   - Cancel folder, next to the heading of a folder, cancels the videos of this folder and its subfolders that are not finished yet
   - Cancel All cancels every video that is not finished yet, including uploads. Finished videos and their results are kept.
   - After a restart of the server, waiting videos continue and an interrupted one starts over
   - API keys are never stored, so videos waiting for an OpenAI-compatible API have to be added again after a restart

4. View Results:
   - See the description, transcript and frame analyses in the page
   - If a yes/no question asked with Brief Answer is answered with Yes, the results show the first frame that led to this answer, with its time in the video
   - Download them as JSON or ZIP. The ZIP also contains these reference frames, and the extracted frames if kept
   - Videos and results are kept until you remove them

## License

Apache License
