const VIDEO_EXTENSIONS = ['.mp4', '.avi', '.mov', '.mkv'];
const POLL_INTERVAL_MS = 2000;
const STATUS_LABELS = {
    waiting: 'Waiting',
    running: 'Running',
    done: 'Done',
    failed: 'Failed',
    cancelled: 'Cancelled'
};
const VERDICT_LABELS = { yes: 'Yes', no: 'No' };
const MAX_VISIBLE_MESSAGES = 3;
const COLLAPSED_FOLDERS_KEY = 'video-analyzer-ui.collapsedFolders';
const OPENED_FOLDERS_KEY = 'video-analyzer-ui.openedFolders';

// Global state
let selection = [];         // {file, name} chosen, but not yet added to the queue
let uploads = [];           // {file, name, options, row} waiting for or in transfer
let uploading = false;
let jobs = [];
let paused = false;         // no other video is started until the queue is continued
let jobsVersion = 0;        // changes when a job is added without asking the server for the list
const jobRows = new Map();  // job id -> row
const messages = new Map(); // key -> {type, text, dismissible, element}, in the order they were shown
let allMessagesVisible = false;
let folderHeadings = '';    // the folders of all rows, to only rebuild the headings on changes
let jobsLoaded = false;     // the queue is known, so folders that are not in it are really gone
const collapsedFolders = loadFolders(COLLAPSED_FOLDERS_KEY);
// Finished folders that were opened again, so that they are not collapsed automatically once more
const openedFolders = loadFolders(OPENED_FOLDERS_KEY);

// DOM Elements
const $ = id => document.getElementById(id);
const dropZone = $('dropZone');
const fileInput = $('fileInput');
const folderInput = $('folderInput');
const configSection = $('configSection');
const analysisForm = $('analysisForm');
const clientSelect = $('client');

// Event Listeners
$('chooseFiles').addEventListener('click', () => fileInput.click());
$('chooseFolder').addEventListener('click', () => folderInput.click());
for (const input of [fileInput, folderInput]) {
    input.addEventListener('change', () => {
        selectFiles([...input.files].map(file => ({ file, name: file.webkitRelativePath || file.name })));
        // Allows choosing the same files again
        input.value = '';
    });
}
dropZone.addEventListener('dragover', event => {
    event.preventDefault();
    dropZone.classList.add('drag-over');
});
dropZone.addEventListener('dragleave', () => dropZone.classList.remove('drag-over'));
dropZone.addEventListener('drop', handleDrop);
analysisForm.addEventListener('submit', addToQueue);
analysisForm.addEventListener('input', updateCommandPreview);
clientSelect.addEventListener('change', toggleClientSettings);
$('skip-audio').addEventListener('change', toggleAudioSettings);
$('brief').addEventListener('change', toggleBriefAnswer);
$('clearSelection').addEventListener('click', clearSelection);
$('downloadAll').addEventListener('click', () => { window.location.href = '/results.zip'; });
$('pauseQueue').addEventListener('click', () => act(`/queue/${paused ? 'resume' : 'pause'}`, 'POST'));
$('cancelAll').addEventListener('click', cancelAll);
$('removeFinished').addEventListener('click', removeFinished);
window.addEventListener('beforeunload', event => {
    // Waiting uploads only exist in this page
    if (uploads.length > 0) event.preventDefault();
});

// Helpers
function createElement(tag, className = '', text = '') {
    const element = document.createElement(tag);
    element.className = className;
    // Names and model output are only ever inserted as text, never as HTML
    element.textContent = text;
    return element;
}

function createButton(text, onClick, className = 'secondary-button') {
    const button = createElement('button', `small-button ${className}`, text);
    button.type = 'button';
    button.addEventListener('click', onClick);
    return button;
}

// Videos of a folder have its path in their name
function folderOf(name) {
    return name.includes('/') ? name.slice(0, name.lastIndexOf('/')) : '';
}

// Collapsed folders are kept in the browser, so that they stay collapsed when the page is reloaded
function loadFolders(key) {
    try {
        const stored = JSON.parse(localStorage.getItem(key));
        return new Set(Array.isArray(stored) ? stored.filter(folder => typeof folder === 'string') : []);
    } catch (error) {
        // The storage can be unavailable or hold something else. The folders are open then.
        return new Set();
    }
}

function storeFolders() {
    try {
        localStorage.setItem(COLLAPSED_FOLDERS_KEY, JSON.stringify([...collapsedFolders]));
        localStorage.setItem(OPENED_FOLDERS_KEY, JSON.stringify([...openedFolders]));
    } catch (error) {
        // Still works for as long as the page is open
    }
}

// Whether a video is in the folder or one of its subfolders
function inFolder(name, folder) {
    return name.startsWith(`${folder}/`);
}

// The folder is left out of the name, as it is shown in a heading above the videos
function createJobName(name) {
    const folder = folderOf(name);
    const element = createElement('span', 'job-name', folder ? name.slice(folder.length + 1) : name);
    if (folder) element.title = name;
    return element;
}

function countVideos(count) {
    return `${count} ${count === 1 ? 'video' : 'videos'}`;
}

async function request(url, options) {
    const response = await fetch(url, options);
    if (!response.ok) {
        const data = await response.json().catch(() => ({}));
        throw new Error(data.error || `Request failed with status ${response.status}`);
    }
    return response;
}

// Messages
// Errors and warnings are shown in one place. Those about a single video of the queue
// stay in its row, next to the button to retry it.
function showMessage(key, type, text, dismissible = true) {
    const known = messages.get(key);
    if (known?.type === type && known.text === text) return;
    // Shown again as the newest one, and announced again by screen readers
    messages.delete(key);
    const element = createElement('div', `message ${type}`);
    element.setAttribute('role', type === 'error' ? 'alert' : 'status');
    element.append(createElement('span', 'message-text', text));
    if (dismissible) {
        const dismiss = createButton('×', () => clearMessage(key), 'message-dismiss');
        dismiss.setAttribute('aria-label', `Dismiss: ${text}`);
        element.append(dismiss);
    }
    messages.set(key, { type, text, dismissible, element });
    renderMessages();
}

function showError(text, key = text) {
    showMessage(key, 'error', text);
}

function clearMessage(key) {
    if (messages.delete(key)) renderMessages();
}

function renderMessages() {
    const area = $('messages');
    // Ongoing problems first, as they go away by themselves, then the newest
    const ordered = [...messages.values()].reverse().sort((a, b) => a.dismissible - b.dismissible);
    const hiddenCount = Math.max(0, ordered.length - MAX_VISIBLE_MESSAGES);
    if (hiddenCount === 0) allMessagesVisible = false;
    const visible = allMessagesVisible ? ordered : ordered.slice(0, MAX_VISIBLE_MESSAGES);
    const elements = visible.map(message => message.element);
    if (hiddenCount > 0) {
        const toggle = createButton(allMessagesVisible ? 'Show fewer' : `${hiddenCount} more`, () => {
            allMessagesVisible = !allMessagesVisible;
            renderMessages();
            area.querySelector('.message-toggle')?.focus();
        }, 'message-toggle');
        toggle.setAttribute('aria-expanded', String(allMessagesVisible));
        elements.push(toggle);
    }
    // Keeps the elements that stay, so that screen readers only announce new messages
    const current = [...area.children];
    if (current.length !== elements.length || current.some((element, index) => element !== elements[index])) {
        const hadFocus = area.contains(document.activeElement);
        area.replaceChildren(...elements);
        if (hadFocus) area.querySelector('button')?.focus();
    }
    area.hidden = elements.length === 0;
}

// File Selection
async function handleDrop(event) {
    event.preventDefault();
    dropZone.classList.remove('drag-over');
    // The items are only accessible during the event, so get all entries before waiting
    const entries = [...event.dataTransfer.items]
        .filter(item => item.kind === 'file')
        .map(item => item.webkitGetAsEntry());
    try {
        const files = [];
        for (const entry of entries) {
            if (entry) files.push(...await readEntry(entry));
        }
        selectFiles(files);
    } catch (error) {
        showError(`Could not read the dropped files: ${error.message}`);
    }
}

async function readEntry(entry) {
    if (entry.isFile) {
        const file = await new Promise((resolve, reject) => entry.file(resolve, reject));
        return [{ file, name: entry.fullPath.replace(/^\//, '') }];
    }
    const reader = entry.createReader();
    const files = [];
    while (true) {
        // Returns the content in batches, and an empty one at the end
        const batch = await new Promise((resolve, reject) => reader.readEntries(resolve, reject));
        if (batch.length === 0) return files;
        for (const child of batch) files.push(...await readEntry(child));
    }
}

function selectFiles(files) {
    const isVideo = ({ name }) => VIDEO_EXTENSIONS.some(extension => name.toLowerCase().endsWith(extension));
    const key = ({ file, name }) => `${name}|${file.size}|${file.lastModified}`;
    const known = new Set(selection.map(key));
    const skipped = files.filter(file => !isVideo(file)).map(({ name }) => name);
    
    selection.push(...files.filter(file => isVideo(file) && !known.has(key(file))));
    selection.sort((a, b) => a.name.localeCompare(b.name, undefined, { numeric: true }));
    
    const more = skipped.length > 5 ? ` and ${skipped.length - 5} more` : '';
    if (skipped.length > 0) {
        showMessage('skipped', 'warning', `Skipped, not a supported video: ${skipped.slice(0, 5).join(', ')}${more}`);
    } else {
        clearMessage('skipped');
    }
    renderSelection();
}

function clearSelection() {
    selection = [];
    clearMessage('skipped');
    renderSelection();
}

function renderSelection() {
    configSection.style.display = selection.length > 0 ? 'block' : 'none';
    $('selectedSummary').textContent = `${countVideos(selection.length)} selected`;
    $('selectedFiles').replaceChildren(...selection.map(item => {
        const row = createElement('li', '', item.name);
        row.append(createButton('Remove', () => {
            selection = selection.filter(other => other !== item);
            renderSelection();
        }));
        return row;
    }));
    updateCommandPreview();
}

// Settings
function toggleClientSettings() {
    const isOllama = clientSelect.value === 'ollama';
    $('ollamaSettings').style.display = isOllama ? 'block' : 'none';
    $('openaiSettings').style.display = isOllama ? 'none' : 'block';
    updateCommandPreview();
}

function toggleAudioSettings() {
    // Disabled fields are not submitted either
    $('audioSettings').disabled = $('audioSettings').hidden = $('skip-audio').checked;
    updateCommandPreview();
}

function toggleBriefAnswer() {
    // There has to be a question to answer
    $('prompt').required = $('brief').checked;
}

function getOptions() {
    return [...new FormData(analysisForm)].filter(([, value]) => value);
}

function updateCommandPreview() {
    $('commandPreview').textContent = ['video-analyzer <video_path>', ...getOptions().map(([key, value]) => {
        if (['keep-frames', 'skip-audio', 'brief'].includes(key)) return `--${key}`;
        return `--${key} ${key === 'api-key' ? '***' : value}`;
    })].join(' ');
}

// Uploads
function addToQueue(event) {
    event.preventDefault();
    const options = getOptions();
    for (const { file, name } of selection) {
        const upload = { file, name, options, row: createElement('li', 'job') };
        upload.status = createElement('span', 'job-status', 'Waiting for upload');
        upload.actions = createElement('span', 'job-actions');
        upload.actions.append(createButton('Cancel', () => cancelUpload(upload)));
        const header = createElement('div', 'job-header');
        // The empty verdict keeps the names aligned with those of the analyzed videos
        header.append(createElement('span', 'job-verdict'), createJobName(name), upload.status, upload.actions);
        upload.row.dataset.folder = folderOf(name);
        upload.row.append(header);
        $('uploadList').append(upload.row);
        uploads.push(upload);
    }
    clearSelection();
    updateQueueSummary();
    processUploads();
}

function cancelUpload(upload) {
    uploads = uploads.filter(other => other !== upload);
    upload.row.remove();
    upload.request?.abort();
    updateQueueSummary();
}

async function processUploads() {
    if (uploading) return;
    uploading = true;
    while (uploads.length > 0) {
        const upload = uploads[0];
        let job;
        try {
            job = await sendUpload(upload);
            upload.row.remove();
        } catch (error) {
            upload.status.textContent = `Upload failed: ${error.message}`;
            upload.status.classList.add('failed');
            upload.actions.replaceChildren(
                createButton('Retry', () => {
                    upload.row.remove();
                    selectFiles([{ file: upload.file, name: upload.name }]);
                }),
                createButton('Dismiss', () => {
                    upload.row.remove();
                    updateQueueSummary();
                })
            );
        }
        uploads = uploads.filter(other => other !== upload);
        if (job) addJob(job);
        await refreshJobs();
    }
    uploading = false;
}

// XMLHttpRequest, because fetch does not report the progress of uploads
function sendUpload(upload) {
    return new Promise((resolve, reject) => {
        const data = new FormData();
        for (const [key, value] of upload.options) data.append(key, value);
        data.append('name', upload.name);
        data.append('video', upload.file);
        
        const xhr = new XMLHttpRequest();
        upload.request = xhr;
        xhr.upload.onprogress = event => {
            if (event.lengthComputable) {
                upload.status.textContent = `Uploading ${Math.round(event.loaded / event.total * 100)}%`;
            }
        };
        xhr.onload = () => {
            if (xhr.status === 201) {
                resolve(JSON.parse(xhr.responseText));
                return;
            }
            let message = `status ${xhr.status}`;
            try {
                message = JSON.parse(xhr.responseText).error || message;
            } catch {
                // Not a JSON response
            }
            reject(new Error(message));
        };
        xhr.onerror = () => reject(new Error('Connection to server lost'));
        xhr.onabort = () => resolve();
        xhr.open('POST', '/jobs');
        xhr.send(data);
    });
}

// Queue
function addJob(job) {
    // Shown right away, so that the row does not disappear until the next update
    jobsVersion++;
    if (!jobs.some(other => other.id === job.id)) jobs.push(job);
    renderJobs();
}

async function refreshJobs() {
    const version = jobsVersion;
    try {
        const [current, queue] = await Promise.all(
            ['/jobs', '/queue'].map(async url => (await request(url)).json()));
        // The list may have been created before the new job was added
        if (version !== jobsVersion) return refreshJobs();
        jobs = current;
        jobsLoaded = true;
        paused = queue.paused;
        clearMessage('connection');
    } catch (error) {
        showMessage('connection', 'error', 'The server cannot be reached. Trying again…', false);
        return;
    }
    renderJobs();
}

function renderJobs() {
    // Without the headings of folders. Changes along with the list.
    const jobElements = $('jobList').getElementsByClassName('job');
    const ids = new Set(jobs.map(job => job.id));
    for (const [id, row] of jobRows) {
        if (!ids.has(id)) {
            clearMessage(`log ${id}`);
            clearMessage(`results ${id}`);
            row.element.remove();
            jobRows.delete(id);
        }
    }
    jobs.forEach((job, index) => {
        if (!jobRows.has(job.id)) jobRows.set(job.id, createJobRow(job));
        const row = jobRows.get(job.id);
        updateJobRow(row, job);
        // Moving an element resets its scroll position, so only do it if needed
        const current = jobElements[index];
        if (current !== row.element) $('jobList').insertBefore(row.element, current || null);
    });
    // Only takes up space if there is an answer to a yes/no question
    $('queueSection').classList.toggle('has-verdicts', jobs.some(job => job.verdict));
    updateQueueSummary();
}

async function poll() {
    await refreshJobs();
    setTimeout(poll, POLL_INTERVAL_MS);
}

// A heading wherever the folder changes, over the analyzed videos and the uploads. The order of the
// queue is kept, so a folder has several headings if other videos are in between.
function renderFolderHeadings() {
    const lists = [$('jobList'), $('uploadList')].map(list => [...list.getElementsByClassName('job')]);
    const rows = lists.flat();
    const folders = rows.map(row => row.dataset.folder);
    // Per list, as an uploaded video moves to the other list and the heading has to follow
    const current = JSON.stringify(lists.map(list => list.map(row => row.dataset.folder)));
    if (folderHeadings === current) return;
    folderHeadings = current;
    
    document.querySelectorAll('.folder-heading').forEach(heading => heading.remove());
    // A queue of single videos needs no headings
    if (!folders.some(Boolean)) return;
    let start = 0;
    folders.forEach((folder, index) => {
        if (folder === folders[index + 1]) return;
        const name = folders[start];
        const heading = createElement('li', 'folder-heading');
        heading.dataset.folder = name;
        // Collapses and expands the folder. The state and the number of videos are set afterwards.
        const toggle = createElement('button', 'folder-toggle', name || 'Single videos');
        toggle.type = 'button';
        toggle.addEventListener('click', () => toggleFolder(name));
        heading.append(toggle, createElement('span', 'folder-count'));
        if (name) {
            const cancel = createButton('Cancel folder', () => cancelFolder(name), 'secondary-button folder-cancel');
            cancel.dataset.folder = name;
            heading.append(cancel);
        }
        rows[start].before(heading);
        start = index + 1;
    });
    scheduleStickyLayout();
}

function toggleFolder(folder) {
    if (collapsedFolders.delete(folder)) {
        openedFolders.add(folder);
    } else {
        collapsedFolders.add(folder);
        openedFolders.delete(folder);
    }
    storeFolders();
    updateFolders();
    scheduleStickyLayout();
}

// Collapses the folders whose videos are all done or cancelled. Returns whether something changed.
function collapseFinishedFolders(elements, jobsByElement) {
    // The videos below each heading: whether they are through without needing attention, and
    // whether the results of one of them are open
    const sections = [];
    for (const element of elements) {
        if (element.classList.contains('folder-heading')) {
            sections.push({ folder: element.dataset.folder, finished: true, reading: false });
        } else if (sections.length > 0) {
            const section = sections.at(-1);
            const job = jobsByElement.get(element);
            // Uploads are not in the queue yet, and failed videos stay visible to be retried
            if (!job || !['done', 'cancelled'].includes(job.status)) section.finished = false;
            if (job && !jobRows.get(job.id).details.hidden) section.reading = true;
        }
    }
    // A folder can have several headings, and collapsing it also hides the subfolders that follow
    const states = new Map();
    sections.forEach(({ folder }, index) => {
        const state = states.get(folder) || { finished: true, reading: false };
        states.set(folder, state);
        for (let next = index; next === index || (next < sections.length
                && inFolder(`${sections[next].folder}/`, folder)); next++) {
            state.finished = state.finished && sections[next].finished;
            state.reading = state.reading || sections[next].reading;
        }
    });
    
    let changed = false;
    for (const folders of [collapsedFolders, openedFolders]) {
        // A folder that is added again later starts over
        for (const folder of folders) {
            if (!states.has(folder)) changed = folders.delete(folder) || changed;
        }
    }
    for (const [folder, { finished, reading }] of states) {
        if (!finished) {
            // Collapsed again once it is finished the next time, e.g. after a retry
            changed = openedFolders.delete(folder) || changed;
        } else if (folder && !reading && !openedFolders.has(folder) && !collapsedFolders.has(folder)) {
            // Not the single videos, which do not belong together
            collapsedFolders.add(folder);
            changed = true;
        }
    }
    return changed;
}

// Hides the videos of collapsed folders, and says in their headings what is not visible anymore.
// A collapsed folder also hides the subfolders that follow it, with their headings.
function updateFolders() {
    const elements = [$('jobList'), $('uploadList')].flatMap(list => [...list.children]);
    const jobsByElement = new Map(jobs.map(job => [jobRows.get(job.id)?.element, job]));
    if (jobsLoaded && collapseFinishedFolders(elements, jobsByElement)) storeFolders();
    
    let collapsed = null;   // the collapsed folder that hides the current elements, if there is one
    let counts = null;      // of the heading the current videos are below
    const summaries = [];
    for (const element of elements) {
        const folder = element.dataset.folder;
        if (element.classList.contains('folder-heading')) {
            element.hidden = collapsed !== null && inFolder(`${folder}/`, collapsed);
            if (element.hidden) continue;
            collapsed = collapsedFolders.has(folder) ? folder : null;
            counts = { videos: 0, yes: 0, running: 0, failed: 0 };
            summaries.push([element, counts, collapsed !== null]);
        } else {
            element.hidden = collapsed !== null;
            if (!counts) continue;
            const job = jobsByElement.get(element);
            counts.videos++;
            if (job?.verdict === 'yes') counts.yes++;
            if (job?.status === 'running') counts.running++;
            if (job?.status === 'failed') counts.failed++;
        }
    }
    for (const [heading, { videos, yes, running, failed }, isCollapsed] of summaries) {
        const parts = [countVideos(videos)];
        if (isCollapsed) {
            // What the hidden videos would show
            if (yes) parts.push(`${yes} yes`);
            if (running) parts.push(`${running} running`);
            if (failed) parts.push(`${failed} failed`);
        }
        const text = parts.join(' · ');
        const count = heading.querySelector('.folder-count');
        if (count.textContent !== text) count.textContent = text;
        heading.classList.toggle('collapsed', isCollapsed);
        heading.querySelector('.folder-toggle').setAttribute('aria-expanded', String(!isCollapsed));
    }
}

function unfinishedInFolder(folder) {
    return {
        uploads: uploads.filter(upload => inFolder(upload.name, folder)),
        count: jobs.filter(job => inFolder(job.name, folder) && !isFinished(job)).length
    };
}

function updateQueueSummary() {
    renderFolderHeadings();
    updateFolders();
    // Only offered while there is something to cancel in the folder
    for (const button of document.querySelectorAll('.folder-cancel')) {
        const unfinished = unfinishedInFolder(button.dataset.folder);
        button.hidden = unfinished.count + unfinished.uploads.length === 0;
    }
    const counts = ['done', 'failed', 'cancelled', 'running', 'waiting']
        .map(status => [STATUS_LABELS[status].toLowerCase(), jobs.filter(job => job.status === status).length])
        .filter(([, count]) => count > 0)
        .map(([label, count]) => `${count} ${label}`);
    if (uploads.length > 0) counts.push(`${uploads.length} uploading`);
    if (paused) {
        counts.unshift(jobs.some(job => job.status === 'running') ? 'Pausing after this video' : 'Paused');
    }
    $('queueSummary').textContent = counts.join(', ');
    $('queueSummary').classList.toggle('paused', paused);
    const pauseButton = $('pauseQueue');
    // Also offered while paused with an empty queue, as new videos would not start otherwise
    pauseButton.hidden = !paused && uploads.length === 0 && jobs.every(isFinished);
    pauseButton.textContent = paused ? 'Continue' : 'Pause';
    pauseButton.className = `small-button ${paused ? 'primary-button' : 'secondary-button'}`;
    $('emptyQueue').hidden = jobs.length > 0 || $('uploadList').children.length > 0;
    $('downloadAll').hidden = !jobs.some(job => job.has_results);
    $('cancelAll').hidden = uploads.length === 0 && jobs.every(isFinished);
    $('removeFinished').hidden = !jobs.some(isFinished);
}

function isFinished(job) {
    return !['waiting', 'running'].includes(job.status);
}

function formatDuration(job) {
    if (!job.started_at) return '';
    const seconds = Math.max(0, Math.round((job.finished_at || Date.now() / 1000) - job.started_at));
    return seconds < 60 ? `${seconds} s` : `${Math.floor(seconds / 60)} min ${seconds % 60} s`;
}

function createJobRow(job) {
    const row = { id: job.id, element: createElement('li', 'job'), logOffset: 0 };
    row.verdict = createElement('span', 'job-verdict');
    row.answer = createElement('p', 'job-answer');
    row.status = createElement('span', 'job-status');
    row.actions = createElement('span', 'job-actions');
    row.error = createElement('p', 'results-notice');
    row.details = createElement('div', 'job-details');
    row.details.hidden = true;
    row.results = createElement('div', 'results');
    row.log = createElement('pre');
    row.logContainer = createElement('div', 'output-container');
    row.logContainer.append(row.log);
    row.details.append(row.results, createElement('h3', '', 'Log'), row.logContainer);
    
    const header = createElement('div', 'job-header');
    const title = createElement('div', 'job-title');
    title.append(createJobName(job.name), row.answer);
    row.element.dataset.folder = folderOf(job.name);
    header.append(row.verdict, title, row.status, row.actions);
    row.element.append(header, row.error, row.details);
    return row;
}

function updateJobRow(row, job) {
    row.status.textContent = [STATUS_LABELS[job.status], formatDuration(job)].filter(Boolean).join(', ');
    row.status.className = `job-status ${job.status}`;
    row.error.textContent = job.error || '';
    row.verdict.textContent = VERDICT_LABELS[job.verdict] || '';
    row.verdict.className = `job-verdict ${job.verdict || ''}`.trim();
    row.verdict.title = job.verdict ? job.options?.prompt || '' : '';
    row.answer.textContent = job.answer || '';
    // The opened results show the answer as well
    row.answer.hidden = !job.answer || (!row.details.hidden && job.has_results);
    
    if (row.startedAt !== job.started_at) {
        // Analyzed again, so there is a new log
        row.startedAt = job.started_at;
        row.logOffset = 0;
    }
    
    // Rebuild the buttons only on changes, so that they keep the focus
    const state = [job.status, job.has_results, row.details.hidden].join();
    if (row.state !== state) {
        row.state = state;
        row.actions.replaceChildren(...createJobActions(row, job));
    }
    if (!row.details.hidden) {
        updateLog(row);
        updateResults(row, job);
    }
}

function createJobActions(row, job) {
    const url = `/jobs/${job.id}`;
    const buttons = [];
    if (job.status !== 'waiting') {
        const toggle = createButton(row.details.hidden ? 'Show' : 'Hide', () => {
            row.details.hidden = !row.details.hidden;
            updateJobRow(row, jobs.find(other => other.id === job.id) || job);
        }, 'primary-button');
        toggle.setAttribute('aria-expanded', String(!row.details.hidden));
        buttons.push(toggle);
    }
    if (job.has_results) {
        buttons.push(createButton('Download', () => { window.location.href = `${url}/results?download`; }));
    }
    if (['failed', 'cancelled'].includes(job.status)) {
        buttons.push(createButton('Retry', () => act(`${url}/retry`, 'POST', job.name)));
    }
    if (isFinished(job)) {
        buttons.push(createButton('Remove', () => {
            if (confirm(`Remove "${job.name}" and its results?`)) act(url, 'DELETE', job.name);
        }));
    } else {
        buttons.push(createButton('Cancel', () => act(`${url}/cancel`, 'POST', job.name)));
    }
    return buttons;
}

// The name says which video an error is about, as the message is not shown in its row
async function act(url, method, name = '') {
    try {
        await request(url, { method });
    } catch (error) {
        showError(describeError(error, name));
    }
    await refreshJobs();
}

function describeError(error, name = '') {
    // Requests that do not reach the server are already covered by the message on the connection
    const text = error instanceof TypeError ? 'The server could not be reached' : error.message;
    return name ? `${name}: ${text}` : text;
}

async function cancelAll() {
    const count = uploads.length + jobs.filter(job => !isFinished(job)).length;
    if (count === 0 || !confirm(`Cancel ${countVideos(count)}? Finished videos are kept.`)) return;
    // Uploads first, so that they do not arrive as new videos afterwards
    [...uploads].forEach(cancelUpload);
    await act('/jobs/cancel', 'POST');
}

// Includes the subfolders, and the videos of the folder further down in the queue
async function cancelFolder(folder) {
    const unfinished = unfinishedInFolder(folder);
    const count = unfinished.count + unfinished.uploads.length;
    if (count === 0 || !confirm(`Cancel ${countVideos(count)} in "${folder}"? Finished videos are kept.`)) return;
    unfinished.uploads.forEach(cancelUpload);
    await act(`/jobs/cancel?folder=${encodeURIComponent(folder)}`, 'POST', folder);
}

async function removeFinished() {
    const finished = jobs.filter(isFinished);
    if (!confirm(`Remove ${countVideos(finished.length)} and all their results?`)) return;
    let current;
    try {
        for (current of finished) await request(`/jobs/${current.id}`, { method: 'DELETE' });
    } catch (error) {
        showError(describeError(error, current.name));
    }
    await refreshJobs();
}

// Details
async function updateLog(row) {
    if (row.loadingLog) return;
    row.loadingLog = true;
    try {
        let hasMore = true;
        while (hasMore) {
            const { text, start, offset } = await (await request(`/jobs/${row.id}/log?offset=${row.logOffset}`)).json();
            // The server starts over if the video is analyzed again
            if (!start) row.log.textContent = '';
            const box = row.logContainer;
            const atEnd = box.scrollHeight - box.scrollTop - box.clientHeight < 10;
            row.log.textContent += text;
            row.logOffset = offset;
            if (atEnd) box.scrollTop = box.scrollHeight;
            hasMore = text !== '';
        }
        clearMessage(`log ${row.id}`);
    } catch (error) {
        // Tried again with the next update
        showRowError(row, 'log', error);
    } finally {
        row.loadingLog = false;
    }
}

async function updateResults(row, job) {
    const version = job.has_results ? job.finished_at : null;
    if (row.resultsVersion === version) return;
    row.resultsVersion = version;
    row.results.replaceChildren();
    if (version === null) return;
    try {
        const data = await (await request(`/jobs/${job.id}/results`)).json();
        if (row.resultsVersion === version) renderResults(row.results, data, job);
        clearMessage(`results ${row.id}`);
    } catch (error) {
        // Try again with the next update
        row.resultsVersion = undefined;
        showRowError(row, 'results', error);
    }
}

function showRowError(row, what, error) {
    // Without a connection, there is already a message and everything fails
    if (messages.has('connection') || error instanceof TypeError) return;
    const job = jobs.find(other => other.id === row.id);
    // A removed video has nothing to load anymore
    if (job) showError(`${job.name}: Could not load the ${what} (${error.message})`, `${what} ${row.id}`);
}

function formatTimestamp(seconds) {
    const rounded = Math.max(0, Math.round(seconds));
    return `${Math.floor(rounded / 60)}:${String(rounded % 60).padStart(2, '0')}`;
}

function createReferenceFrame(reference, job) {
    const time = formatTimestamp(reference.timestamp);
    const figure = createElement('figure', 'reference-frame');
    const image = createElement('img');
    // The time of the analysis makes the browser load the frame again after a retry
    image.src = `/jobs/${job.id}/reference-frame?${job.finished_at}`;
    image.alt = `Frame of ${job.name} at ${time}`;
    figure.append(image, createElement('figcaption', '', `At ${time}`));
    return figure;
}

function renderResults(container, data, job) {
    const frames = data.frame_analyses || [];
    const noTranscript = data.metadata?.audio_enabled === false ? 'Audio was skipped' : 'No transcript available';
    const summary = createElement('div', 'results-summary');
    const description = createElement('div', 'results-description');
    description.append(createElement('h3', '', data.metadata?.brief ? 'Answer' : 'Video Description'));
    if (data.metadata?.prompt) {
        description.append(createElement('p', 'results-question', data.metadata.prompt));
    }
    if (frames.length === 0) {
        description.append(createElement('p', 'results-notice',
            'No key frames were extracted, so this description is not based on the video images.'));
    }
    description.append(
        createElement('p', 'results-text', data.video_description?.response?.trim() || 'No description generated'));
    if (data.reference_frame) summary.append(createReferenceFrame(data.reference_frame, job));
    summary.append(description);
    container.replaceChildren(summary);
    container.append(
        createElement('h3', '', 'Transcript'),
        createElement('p', 'results-text', data.transcript?.text?.trim() || noTranscript),
        createElement('h3', '', 'Frame Analyses'),
        ...frames.map((frame, index) => {
            const details = createElement('details');
            const time = frame.timestamp === undefined ? '' : ` (${formatTimestamp(frame.timestamp)})`;
            details.append(
                createElement('summary', '', `Frame ${index + 1}${time}`),
                createElement('p', 'results-text', frame.response?.trim() || 'No analysis available')
            );
            return details;
        })
    );
    if (frames.length === 0) container.append(createElement('p', '', 'No frames analyzed'));
}

// Sticky bar of the queue, and the headings of folders below it
function updateStickyLayout() {
    const bar = $('queueBar');
    // The part of the bar that stays visible while it sticks
    const barHeight = Math.max(0, bar.offsetHeight + parseFloat(getComputedStyle(bar).top));
    $('queueSection').style.setProperty('--queue-bar-height', `${barHeight}px`);
    
    let headingHeight = 0;
    for (const heading of document.querySelectorAll('.folder-heading:not([hidden])')) {
        const style = getComputedStyle(heading);
        // Not on small screens, and only while its videos are scrolled below the bar
        const stuck = style.position === 'sticky'
            && heading.getBoundingClientRect().top <= parseFloat(style.top) + 1
            && heading.parentElement.getBoundingClientRect().bottom > barHeight;
        heading.classList.toggle('stuck', stuck);
        if (style.position === 'sticky') headingHeight = heading.offsetHeight + parseFloat(style.top) - barHeight;
    }
    // Keeps rows that are scrolled to, e.g. with the Tab key, from ending up below the bar
    document.documentElement.style.scrollPaddingTop = `${Math.ceil(bar.offsetHeight + Math.max(0, headingHeight))}px`;
}

let stickyLayoutPending = false;
function scheduleStickyLayout() {
    if (stickyLayoutPending) return;
    stickyLayoutPending = true;
    requestAnimationFrame(() => {
        stickyLayoutPending = false;
        updateStickyLayout();
    });
}
window.addEventListener('scroll', scheduleStickyLayout, { passive: true });
window.addEventListener('resize', scheduleStickyLayout);
new ResizeObserver(scheduleStickyLayout).observe($('queueBar'));

// Initialize UI
// Browsers may restore the checkbox when the page is reloaded
toggleAudioSettings();
toggleBriefAnswer();
toggleClientSettings();
renderSelection();
poll();
