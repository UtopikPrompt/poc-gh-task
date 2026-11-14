const configMessage = document.getElementById('config-message');
const configAudit = document.getElementById('config-audit');
const timeoutInput = document.getElementById('completion-timeout');
const saveConfig = document.getElementById('save-config');
const inferenceMessage = document.getElementById('inference-message');
const inferenceResourceAvailability = document.getElementById('inference-resource-availability');
const inferenceMetricsBody = document.getElementById('inference-metrics-body');
const inferenceMetricsMessage = document.getElementById('inference-metrics-message');
const modelDownloadForm = document.getElementById('model-download-form');
const modelDownloadFilename = document.getElementById('model-download-filename');
const modelDownloadUrl = document.getElementById('model-download-url');
const modelCatalogStatus = document.getElementById('model-catalog-status');
const availableModels = document.getElementById('available-models');
const downloadStatus = document.getElementById('download-status');
const toastRegion = document.getElementById('toast-region');
const inferenceInstanceTemplate = document.getElementById('inference-instance-template');
const inferenceInstanceCreateForm = document.getElementById('inference-instance-create-form');
const newInferenceGpuOptions = document.getElementById('new-inference-gpu-options');
const newInferenceGpuToggle = document.getElementById('new-inference-gpu-toggle');
const newInferenceGpuPanel = document.getElementById('new-inference-gpu-panel');
const newInferenceGpuSelection = document.getElementById('new-inference-gpu-selection');
const newInferenceCpuEnabled = document.getElementById('new-inference-cpu-enabled');
const newInferenceModel = document.getElementById('new-inference-model');
const newInferenceContextSize = document.getElementById('new-inference-context-size');
const newInferenceThreads = document.getElementById('new-inference-threads');
const newInferenceMemoryRequest = document.getElementById('new-inference-memory-request');
const newInferenceMemoryField = document.getElementById('new-inference-memory-field');
const createInferenceInstanceButton = document.getElementById('create-inference-instance');
const newInferenceCreateStatus = document.getElementById('new-inference-create-status');
const rosterMessage = document.getElementById('roster-message');
const rosterAudit = document.getElementById('roster-audit');
const rosterSummary = document.getElementById('roster-summary');
const saveRoster = document.getElementById('save-roster');
const rosterForm = document.getElementById('agent-roster-form');
const addProfileRole = document.getElementById('add-profile-role');
const addProfileButton = document.getElementById('add-profile');
const roles = ['context', 'planning', 'risk', 'implementation', 'repair'];
const toolProfiles = {
    context: 'gather_context',
    planning: 'create_plan',
    risk: 'assess_risk',
    implementation: 'prepare_changes',
    repair: 'repair_changes',
};
let rosterRevision = null;
let canEditRoster = false;
let canEditConfig = false;
let savedTimeout = null;
let canEditInference = false;
let inferenceAccessLoaded = false;
let availableModelFilenames = [];
let modelInventoryLoaded = false;
let gpuCapabilitiesLoaded = false;
let memoryRequestMaxGiB = null;
let toastTimeout = null;
let inferenceMetrics = [];
const inferenceInstanceForms = new Map();
let modelDownloadFilenameManuallyEdited = false;
const savedInferenceModels = {};
let sharedDownload = { requestId: null, modelFilename: '', status: '', publicError: null };
let inferenceInstancesLoadPromise = null;
let inferenceInstancesRequestVersion = 0;
let inferenceInstancesRefreshQueued = false;
let downloadStateVersion = 0;
let downloadPollPromise = null;
let inferenceMetricsLoadPromise = null;
let inferenceMetricsRequestVersion = 0;
let inferenceMetricsRefreshQueued = false;
let inferenceMetricsPollTimer = null;
let inferenceDownloadsPollTimer = null;
let inferenceMetricsPollFailures = 0;
let inferenceDownloadsPollFailures = 0;
const INFERENCE_METRICS_REFRESH_MS = 15000;
const INFERENCE_DOWNLOAD_REFRESH_MS = 3000;
const INFERENCE_POLL_MAX_BACKOFF_MS = 60000;
let rosterDraft = null;
let rosterDirty = false;
let availableRosterInstances = [];

function setStatus(element, message, state = 'info') {
    element.textContent = message;
    element.dataset.state = state;
}

function showToast(message, state = 'info') {
    toastRegion.textContent = message;
    toastRegion.dataset.state = state;
    toastRegion.hidden = false;
    window.clearTimeout(toastTimeout);
    toastTimeout = window.setTimeout(() => {
        toastRegion.hidden = true;
    }, 5000);
}

function updateConfigSaveState() {
    saveConfig.disabled = !canEditConfig || Number(timeoutInput.value) === savedTimeout;
}

async function loadAgentConfig({ quiet = false } = {}) {
    if (!quiet) setStatus(configMessage, 'Loading configuration...', 'loading');
    try {
        const response = await fetch('/api/agent-config', { cache: 'no-store', headers: { Accept: 'application/json' } });
        if (!response.ok) throw new Error('unavailable');
        const record = await response.json();
        canEditConfig = record.can_edit === true && record.preview !== true;
        savedTimeout = record.config.completion_timeout_seconds;
        timeoutInput.value = savedTimeout;
        timeoutInput.disabled = !canEditConfig;
        updateConfigSaveState();
        if (!quiet) setStatus(configMessage, record.preview
            ? 'Local preview; live backend data is read-only.'
            : canEditConfig ? 'Organization owner access verified.' : 'Organization owner access is required to save changes.', 'ready');
        configAudit.textContent = record.version
            ? `Version ${record.version} | Updated ${record.updated_at} by ${record.updated_by}`
            : 'Using the runtime default. No saved override.';
    } catch {
        canEditConfig = false;
        timeoutInput.disabled = true;
        saveConfig.disabled = true;
        setStatus(configMessage, 'Agent configuration is unavailable.', 'error');
        configAudit.textContent = '';
    }
}

async function saveAgentConfig(event) {
    event.preventDefault();
    if (!document.getElementById('agent-config-form').reportValidity()) return;
    saveConfig.disabled = true;
    setStatus(configMessage, 'Saving configuration...', 'loading');
    try {
        const response = await fetch('/api/agent-config', {
            method: 'PUT',
            headers: { Accept: 'application/json', 'Content-Type': 'application/json' },
            body: JSON.stringify({
                completion_timeout_seconds: Number(timeoutInput.value),
            }),
        });
        if (!response.ok) throw new Error('unavailable');
        await loadAgentConfig({ quiet: true });
        setStatus(configMessage, 'Configuration saved for new workflow runs.', 'success');
        showToast('Configuration saved for new workflow runs.', 'success');
    } catch {
        setStatus(configMessage, 'Configuration could not be saved.', 'error');
        showToast('Configuration could not be saved.', 'error');
        updateConfigSaveState();
    }
}

function updateInferenceSaveState(form) {
    const instance = form.dataset.instance;
    const input = form.elements.model_filename;
    const status = form.dataset.rolloutStatus || 'not_requested';
    const active = ['pending', 'rolling_out'].includes(status);
    const workloadStatus = form.dataset.workloadStatus || 'provisioning';
    const workloadReady = workloadStatus === 'ready';
    const unchanged = input.value === savedInferenceModels[instance];
    const button = form.querySelector('button[type="submit"]');
    const help = form.querySelector('.apply-model-help');
    button.disabled = !canEditInference || (
        !workloadReady || active || !modelInventoryLoaded || !availableModelFilenames.includes(input.value)
        || (unchanged && status === 'ready')
    );
    help.textContent = !workloadReady
        ? `Inference workload ${workloadStatus.replaceAll('_', ' ')}; model changes are unavailable.`
        : active
            ? 'A model rollout is already in progress.'
            : !canEditInference
                ? 'Organization owner access is required to apply models.'
                : !modelInventoryLoaded
                    ? 'Model availability is unavailable; reload the catalog to enable Apply model.'
                    : !availableModelFilenames.includes(input.value)
                        ? 'Select an available model to enable Apply model.'
                        : unchanged && status === 'ready'
                            ? 'This filename is already selected. Choose a different available model to enable Apply model.'
                            : unchanged && status === 'failed'
                                ? 'The previous rollout failed. Apply model to retry.'
                                : unchanged && status === 'not_requested'
                                    ? 'No rollout has been requested for this selection. Apply model to request one.'
                                    : '';
}

function updateInferenceContextState(form) {
    const input = form.elements.context_size;
    const button = form.querySelector('.apply-context-size');
    const status = form.querySelector('.context-size-status');
    const savedValue = Number(form.dataset.contextSize);
    const maximum = Number(form.dataset.gpuCount) > 0 ? 131072 : 65536;
    const value = Number(input.value);
    const unchanged = value === savedValue;
    const workloadStatus = form.dataset.workloadStatus || 'provisioning';
    const rolloutActive = ['pending', 'rolling_out'].includes(form.dataset.rolloutStatus);
    const busy = form.dataset.contextSaving === 'true' || workloadStatus !== 'ready' || rolloutActive;
    const valid = Number.isInteger(value) && value >= 512 && value <= maximum;
    input.max = String(maximum);
    input.disabled = !canEditInference || busy;
    button.disabled = !canEditInference || busy || !valid || unchanged;
    if (form.dataset.contextSaving === 'true') {
        status.textContent = 'Saving context size; workload restart is being requested.';
        status.dataset.state = 'loading';
    } else if (form.dataset.contextRequestError) {
        status.textContent = `${form.dataset.contextRequestError} The draft has been kept.`;
        status.dataset.state = 'error';
    } else if (form.dataset.contextApplyPending && workloadStatus === 'ready') {
        status.textContent = 'Context size applied; workload restart completed.';
        status.dataset.state = 'success';
        form.dataset.contextApplyPending = '';
    } else if (workloadStatus === 'failed') {
        status.textContent = 'Context changes are unavailable while the workload has failed. Review workload status before applying another value.';
        status.dataset.state = 'error';
        form.dataset.contextApplyPending = '';
    } else if (workloadStatus === 'provisioning') {
        status.textContent = 'Applying context size; workload restart is in progress.';
        status.dataset.state = 'loading';
    } else if (rolloutActive) {
        status.textContent = 'Context editing is unavailable while a model rollout is active.';
        status.dataset.state = 'loading';
    } else if (!canEditInference) {
        status.textContent = 'Organization owner access is required to edit context size.';
        status.dataset.state = 'info';
    } else if (!valid) {
        status.textContent = `Draft context size must be an integer from 512 to ${maximum.toLocaleString()} tokens.`;
        status.dataset.state = 'info';
    } else if (!unchanged) {
        status.textContent = 'Draft differs from the saved value. Applying it saves the value and restarts this workload.';
        status.dataset.state = 'info';
    } else {
        status.textContent = 'Context size unchanged.';
        status.dataset.state = 'ready';
    }
}

function updateInferenceDeleteState(form) {
    const active = ['pending', 'rolling_out'].includes(form.dataset.rolloutStatus);
    const workloadStatus = form.dataset.workloadStatus || 'provisioning';
    const deleting = workloadStatus === 'deleting';
    const button = form.querySelector('.delete-inference-instance');
    button.disabled = !canEditInference || active || deleting;
    button.title = active
        ? 'Wait for the active model rollout to finish.'
        : deleting
            ? 'Workload deletion is already in progress.'
            : !canEditInference
                ? 'Organization owner access is required to delete workloads.'
                : 'Delete workload';
}

function updateInferenceCreateState() {
    const availableModel = availableModelFilenames.includes(newInferenceModel.value);
    const gpuCount = newInferenceGpuOptions.querySelectorAll('input:checked').length;
    const cpuEnabled = newInferenceCpuEnabled.checked;
    const contextSize = Number(newInferenceContextSize.value);
    const threads = Number(newInferenceThreads.value);
    const memoryRequestGiB = Number(newInferenceMemoryRequest.value);
    const validComputeOptions = gpuCount > 0 || cpuEnabled;
    const maximumContextSize = gpuCount > 0 ? 131072 : 65536;
    newInferenceContextSize.max = String(maximumContextSize);
    let reason = '';
    if (!inferenceAccessLoaded) {
        reason = 'Inference permissions are loading or unavailable; reload the page to retry.';
    } else if (!canEditInference) {
        reason = 'Verified organization-owner access is required to create workloads.';
    } else if (!modelInventoryLoaded) {
        reason = 'Shared model availability is unavailable; reload the model catalog before creating a workload.';
    } else if (!gpuCapabilitiesLoaded && gpuCount > 0) {
        reason = 'GPU capacity is loading or unavailable; retry before creating a workload.';
    } else if (!availableModel) {
        reason = 'Select a model available in shared storage.';
    } else if (gpuCapabilitiesLoaded && gpuCount === 0 && !cpuEnabled) {
        reason = 'No GPU capacity is available; enable CPU resources.';
    } else if (!validComputeOptions) {
        reason = 'Select at least one GPU or enable CPU resources.';
    } else if (!Number.isInteger(contextSize) || contextSize < 512 || contextSize > maximumContextSize) {
        reason = `Context size must be an integer from 512 to ${maximumContextSize.toLocaleString()} tokens for the selected resources.`;
    } else if (cpuEnabled && (!Number.isInteger(threads) || threads < 1
        || (gpuCount > 0 && threads > 8))) {
        reason = gpuCount > 0
            ? 'CPU threads must be an integer from 1 to 8 for combined GPU/CPU workloads.'
            : 'CPU threads must be a positive integer.';
    } else if (cpuEnabled && (!Number.isInteger(memoryRequestGiB) || memoryRequestGiB < 1
        || memoryRequestGiB > 128)) {
        reason = 'RAM request must be an integer from 1 to 128 GiB.';
    }
    createInferenceInstanceButton.disabled = Boolean(reason);
    newInferenceCreateStatus.textContent = reason || 'Ready to create.';
    newInferenceCreateStatus.dataset.state = reason ? 'info' : 'ready';
}

function generateInferenceInstanceId() {
    let candidate;
    do {
        const randomBytes = crypto.getRandomValues(new Uint8Array(10));
        candidate = Array.from(randomBytes, (byte) => (
            'abcdefghijklmnopqrstuvwxyz234567'[byte & 31]
        )).join('');
    } while (Object.hasOwn(savedInferenceModels, candidate));

    return candidate;
}

function updateInferenceComputeControls() {
    const gpuCount = newInferenceGpuOptions.querySelectorAll('input:checked').length;
    const gpuInputs = newInferenceGpuOptions.querySelectorAll('input');
    const cpuEnabled = newInferenceCpuEnabled.checked;
    gpuInputs.forEach((input) => {
        input.disabled = !canEditInference;
    });
    newInferenceCpuEnabled.disabled = !canEditInference;
    newInferenceGpuToggle.disabled = !canEditInference;
    newInferenceContextSize.max = String(
        newInferenceGpuOptions.querySelectorAll('input:checked').length > 0 ? 131072 : 65536,
    );
    if (gpuCount > 0) newInferenceThreads.max = '8';
    else newInferenceThreads.removeAttribute('max');
    newInferenceThreads.disabled = !canEditInference || !cpuEnabled;
    newInferenceMemoryRequest.max = '128';
    newInferenceMemoryField.hidden = !cpuEnabled;
    newInferenceMemoryRequest.required = cpuEnabled;
    newInferenceMemoryRequest.disabled = !canEditInference || !cpuEnabled;
    newInferenceGpuToggle.textContent = gpuInputs.length
        ? `GPU resources: ${gpuCount} selected${cpuEnabled ? ', CPU selected' : ''}`
        : `CPU resources${cpuEnabled ? ': selected' : ''}`;
    updateInferenceCreateState();
}

function setGpuSelectionOpen(open, restoreFocus = false) {
    newInferenceGpuPanel.hidden = !open;
    newInferenceGpuToggle.setAttribute('aria-expanded', String(open));
    if (open) {
        newInferenceGpuPanel.querySelector('input:not(:disabled)')?.focus();
    } else if (restoreFocus) {
        newInferenceGpuToggle.focus();
    }
}

function handleGpuSelectionKeydown(event) {
    if (event.key === 'Escape' && !newInferenceGpuPanel.hidden) {
        event.preventDefault();
        setGpuSelectionOpen(false, true);
    }
}

function renderGpuOptions(count) {
    newInferenceGpuOptions.replaceChildren();
    for (let index = 0; index < count; index += 1) {
        const label = document.createElement('label');
        const checkbox = document.createElement('input');
        checkbox.type = 'checkbox';
        checkbox.name = 'gpu_resources';
        checkbox.value = String(index + 1);
        checkbox.checked = index === 0;
        checkbox.addEventListener('change', updateInferenceComputeControls);
        label.append(checkbox, ` GPU allocation unit ${index + 1}`);
        newInferenceGpuOptions.append(label);
    }
    updateInferenceComputeControls();
}

function updateModelDownloadButton() {
    const url = modelDownloadUrl.value;
    const filename = modelDownloadFilename.value;
    let validUrl = false;
    try {
        const parsed = new URL(url);
        validUrl = parsed.protocol === 'https:' && parsed.hostname === 'huggingface.co'
            && !parsed.username && !parsed.password && !parsed.port && !parsed.hash;
    } catch { /* An empty or malformed URL is not ready to submit. */ }
    const active = ['resolving', 'queued', 'downloading', 'verifying'].includes(sharedDownload.status);
    modelDownloadForm.querySelector('.download-model').disabled = !canEditInference || active
        || !validUrl
        || !/^[A-Za-z0-9][A-Za-z0-9._-]{0,199}\.gguf$/.test(filename);
}

function suggestModelFilenameFromUrl() {
    if (!modelDownloadFilenameManuallyEdited) {
        let filename = '';
        try {
            const parsed = new URL(modelDownloadUrl.value);
            if (parsed.protocol === 'https:' && parsed.hostname === 'huggingface.co'
                && !parsed.username && !parsed.password && !parsed.port) {
                const encodedBasename = parsed.pathname.split('/').pop();
                const basename = decodeURIComponent(encodedBasename || '');
                if (/^[A-Za-z0-9][A-Za-z0-9._-]{0,199}\.gguf$/.test(basename)) {
                    filename = basename;
                }
            }
        } catch { /* Invalid URLs and invalid percent-encoding have no suggestion. */ }
        modelDownloadFilename.value = filename;
    }
    updateModelDownloadButton();
}

function showDownloadStatus(status, error = null) {
    downloadStatus.dataset.state = ['failed', 'resolution_failed'].includes(status) ? 'error'
        : status === 'ready' ? 'success'
            : ['resolving', 'queued', 'downloading', 'verifying'].includes(status) ? 'loading' : 'info';
    const message = error || (status === 'resolving'
        ? 'Checking Hugging Face file metadata...'
        : status === 'queued'
            ? 'Download queued; checksum metadata verified.'
            : status ? `Model download ${status}.` : 'No download requested.');
    downloadStatus.textContent = sharedDownload.modelFilename
        ? `${sharedDownload.modelFilename}: ${message}`
        : message;
    updateModelDownloadButton();
}

function showRolloutStatus(form, status, error = null) {
    form.dataset.rolloutStatus = status || 'not_requested';
    form.dataset.rolloutError = error || '';
    updateInferenceSaveState(form);
    updateInferenceDeleteState(form);
    updateModelDownloadButton();
    renderInferenceMetrics(inferenceMetrics);
}

function showWorkloadStatus(form, status, error = null) {
    form.dataset.workloadStatus = status || 'provisioning';
    const safeError = error === 'Insufficient CPU is available on eligible nodes. Lower the CPU thread request and recreate the workload.'
        ? error
        : error === 'Insufficient memory is available on eligible nodes. Lower the RAM request and recreate the workload.'
            ? error
            : error === 'Inference runtime could not allocate memory for this context. Reduce context size or provide more runtime memory, then recreate the instance.'
                ? error
                : error === 'Inference workload reconciliation failed; check the inference controller and retry.'
                    ? error
                    : null;
    form.dataset.workloadError = safeError || (status === 'failed'
        ? 'Inference workload reconciliation failed; check the inference controller and retry.'
        : '');
    updateInferenceSaveState(form);
    updateInferenceContextState(form);
    updateInferenceDeleteState(form);
    renderInferenceMetrics(inferenceMetrics);
}

function createInferenceInstanceForm(instanceId) {
    const form = inferenceInstanceTemplate.content.firstElementChild.cloneNode(true);
    const prefix = `inference-${instanceId}`;
    form.dataset.instance = instanceId;
    form.querySelector('h3').textContent = instanceId;
    for (const [name, suffix] of Object.entries({
        model_filename: 'model-filename',
        context_size: 'context-size',
    })) {
        const input = form.elements[name];
        input.id = `${prefix}-${suffix}`;
        form.querySelector(`label[for="${suffix}"]`).htmlFor = input.id;
    }
    const selectionStatus = form.querySelector('.model-selection-status');
    selectionStatus.id = `${prefix}-model-selection-status`;
    form.elements.model_filename.setAttribute('aria-describedby', selectionStatus.id);
    const applyHelp = form.querySelector('.apply-model-help');
    applyHelp.id = `${prefix}-apply-model-help`;
    const applyButton = form.querySelector('button[type="submit"]');
    applyButton.textContent = 'Apply model';
    applyButton.setAttribute('aria-describedby', applyHelp.id);
    const contextHelp = form.querySelector('.field-tooltip');
    contextHelp.id = `${prefix}-context-size-help`;
    form.querySelector('.field-tooltip-trigger').setAttribute('aria-describedby', contextHelp.id);
    form.addEventListener('submit', saveInferenceInstance);
    form.elements.model_filename.addEventListener('change', () => updateInferenceSaveState(form));
    form.elements.context_size.addEventListener('input', () => {
        form.dataset.contextRequestError = '';
        form.dataset.contextDraft = String(Number(form.elements.context_size.value) !== Number(form.dataset.contextSize));
        updateInferenceContextState(form);
    });
    form.querySelector('.apply-context-size').addEventListener('click', () => {
        saveInferenceContext(form);
    });
    form.querySelector('.delete-inference-instance').addEventListener('click', () => {
        deleteInferenceInstance(instanceId);
    });
    return form;
}

function renderModelSelection(form, selectedFilename) {
    const select = form.elements.model_filename;
    select.replaceChildren();
    const available = modelInventoryLoaded && availableModelFilenames.includes(selectedFilename);
    for (const filename of availableModelFilenames) {
        const option = document.createElement('option');
        option.value = filename;
        option.textContent = filename;
        select.append(option);
    }
    if (!available) {
        const option = document.createElement('option');
        option.value = selectedFilename;
        option.disabled = true;
        option.textContent = modelInventoryLoaded
            ? `${selectedFilename} (missing from shared model storage)`
            : `${selectedFilename} (model availability unavailable)`;
        select.append(option);
    }
    select.value = selectedFilename;
    const status = form.querySelector('.model-selection-status');
    status.dataset.state = !modelInventoryLoaded ? 'error' : available ? 'ready' : 'error';
    status.textContent = !modelInventoryLoaded
        ? 'Model availability is unavailable; the configured filename is retained.'
        : available
            ? `${availableModelFilenames.length} GGUF models available.`
            : 'Configured file is missing from shared model storage. Choose an available model or request its download.';
}

function syncInferenceInstanceForms(instances) {
    const instanceIds = new Set();
    for (const instance of instances) {
        const instanceId = instance.config.instance_id;
        instanceIds.add(instanceId);
        const form = inferenceInstanceForms.get(instanceId) || createInferenceInstanceForm(instanceId);
        inferenceInstanceForms.set(instanceId, form);
        const { gpu_count: gpuCount, cpu_enabled: cpuEnabled } = instance.config;
        form.dataset.gpuCount = String(gpuCount);
        form.dataset.cpuEnabled = String(cpuEnabled);
        form.dataset.memoryRequestGiB = String(instance.config.memory_request_gib);
        form.dataset.threads = String(instance.config.threads || '');
        form.dataset.contextSize = String(instance.config.context_size);
        if (form.dataset.contextDraft !== 'true') {
            form.elements.context_size.value = String(instance.config.context_size);
        }
        const resources = [
            gpuCount ? `${gpuCount} scheduler-selected GPU${gpuCount === 1 ? '' : 's'}` : '',
            cpuEnabled ? 'CPU' : '',
        ].filter(Boolean).join(' + ');
        form.querySelector('h3').textContent = `${resources} instance · ${instanceId}`;
    }
    for (const [instanceId, form] of inferenceInstanceForms) {
        if (!instanceIds.has(instanceId)) {
            form.remove();
            inferenceInstanceForms.delete(instanceId);
        }
    }
}

function renderModelCatalog() {
    availableModels.replaceChildren();
    for (const filename of availableModelFilenames) {
        const option = document.createElement('option');
        option.value = filename;
        option.textContent = filename;
        availableModels.append(option);
    }
    setStatus(modelCatalogStatus, modelInventoryLoaded
        ? `${availableModelFilenames.length} GGUF models available across inference instances.`
        : 'Shared model catalog is unavailable.', modelInventoryLoaded ? 'ready' : 'error');
    modelDownloadFilename.disabled = !canEditInference;
    modelDownloadUrl.disabled = !canEditInference;
    updateInferenceComputeControls();
    newInferenceContextSize.disabled = !canEditInference;
    newInferenceModel.replaceChildren();
    for (const filename of availableModelFilenames) {
        const option = document.createElement('option');
        option.value = filename;
        option.textContent = filename;
        newInferenceModel.append(option);
    }
    newInferenceModel.disabled = !canEditInference || !modelInventoryLoaded;
    updateInferenceCreateState();
    updateModelDownloadButton();
}

function loadInferenceInstances(options = {}) {
    if (inferenceInstancesLoadPromise) {
        inferenceInstancesRefreshQueued = true;
        inferenceInstancesRequestVersion += 1;
        return inferenceInstancesLoadPromise.then(() => {
            if (!inferenceInstancesRefreshQueued) return;
            inferenceInstancesRefreshQueued = false;
            return loadInferenceInstances(options);
        });
    }
    const requestVersion = ++inferenceInstancesRequestVersion;
    inferenceInstancesLoadPromise = loadInferenceInstancesOnce(options, requestVersion).finally(() => {
        inferenceInstancesLoadPromise = null;
    });
    return inferenceInstancesLoadPromise;
}

async function loadInferenceInstancesOnce({ quiet = false } = {}, requestVersion) {
    if (!quiet) setStatus(inferenceMessage, 'Loading models...', 'loading');
    try {
        const modelsResponse = await fetch('/api/inference-models', {
            cache: 'no-store', headers: { Accept: 'application/json' },
        });
        if (requestVersion !== inferenceInstancesRequestVersion) return false;
        if (!modelsResponse.ok) throw new Error('unavailable');
        const modelsRecord = await modelsResponse.json();
        if (requestVersion !== inferenceInstancesRequestVersion) return false;
        if (!Array.isArray(modelsRecord.models) || modelsRecord.models.some((name) => typeof name !== 'string')) {
            throw new Error('unavailable');
        }
        availableModelFilenames = modelsRecord.models;
        modelInventoryLoaded = true;
    } catch {
        if (requestVersion !== inferenceInstancesRequestVersion) return false;
        availableModelFilenames = [];
        modelInventoryLoaded = false;
    }
    renderModelCatalog();
    try {
        const response = await fetch('/api/inference-instances', {
            cache: 'no-store', headers: { Accept: 'application/json' },
        });
        if (requestVersion !== inferenceInstancesRequestVersion) return false;
        if (!response.ok) throw new Error('unavailable');
        const record = await response.json();
        if (requestVersion !== inferenceInstancesRequestVersion) return false;
        canEditInference = record.can_edit === true && record.preview !== true;
        inferenceAccessLoaded = true;
        renderModelCatalog();
        syncInferenceInstanceForms(record.instances);
        for (const instance of record.instances) {
            const form = inferenceInstanceForms.get(instance.config.instance_id);
            const input = form.elements.model_filename;
            savedInferenceModels[instance.config.instance_id] = instance.config.model_filename;
            renderModelSelection(form, instance.config.model_filename);
            const rolloutActive = ['pending', 'rolling_out'].includes(instance.config.rollout_status);
            const workloadReady = instance.config.workload_status === 'ready';
            input.disabled = !canEditInference || !workloadReady || rolloutActive || !modelInventoryLoaded;
            form.querySelector('.audit-line').textContent = instance.version
                ? `Version ${instance.version} | Updated ${instance.updated_at} by ${instance.updated_by}`
                : 'Configured default; no saved override.';
            showRolloutStatus(
                form,
                instance.config.rollout_status,
                instance.config.rollout_error,
            );
            showWorkloadStatus(
                form,
                instance.config.workload_status,
                instance.config.workload_error,
            );
            updateInferenceSaveState(form);
            updateInferenceContextState(form);
            updateInferenceDeleteState(form);
            updateModelDownloadButton();
        }
        renderInferenceMetrics(inferenceMetrics);
        updateInferenceCreateState();
        if (!quiet) setStatus(inferenceMessage, !modelInventoryLoaded
            ? 'Model availability is unavailable; selections are read-only.'
            : record.preview ? 'Local preview; live backend data is read-only.'
                : canEditInference ? 'Organization owner access verified.'
                    : 'Organization owner access is required to save changes.',
            modelInventoryLoaded ? 'ready' : 'error');
        return modelInventoryLoaded;
    } catch {
        if (requestVersion !== inferenceInstancesRequestVersion) return false;
        canEditInference = false;
        for (const form of inferenceInstanceForms.values()) {
            form.elements.model_filename.disabled = true;
            form.elements.context_size.disabled = true;
            form.querySelector('.apply-context-size').disabled = true;
            updateInferenceSaveState(form);
            updateInferenceDeleteState(form);
        }
        modelDownloadFilename.disabled = true;
        modelDownloadUrl.disabled = true;
        newInferenceCpuEnabled.disabled = true;
        newInferenceGpuOptions.querySelectorAll('input').forEach((input) => { input.disabled = true; });
        newInferenceContextSize.disabled = true;
        newInferenceThreads.disabled = true;
        newInferenceMemoryRequest.disabled = true;
        newInferenceModel.disabled = true;
        createInferenceInstanceButton.disabled = true;
        updateModelDownloadButton();
        setStatus(inferenceMessage, 'Inference configuration is unavailable.', 'error');
        return false;
    }
}

async function loadInferenceCapabilities() {
    try {
        const response = await fetch('/api/inference-capabilities', {
            cache: 'no-store', headers: { Accept: 'application/json' },
        });
        if (!response.ok) throw new Error('unavailable');
        const record = await response.json();
        if (!Number.isInteger(record.gpu_count) || record.gpu_count < 0 || record.gpu_count > 32
            || !Number.isInteger(record.memory_request_max_gib)
            || record.memory_request_max_gib < 0 || record.memory_request_max_gib > 128) {
            throw new Error('unavailable');
        }
        gpuCapabilitiesLoaded = true;
        memoryRequestMaxGiB = record.memory_request_max_gib;
        inferenceResourceAvailability.textContent = `Scheduler-available RAM snapshot: ${memoryRequestMaxGiB} GiB. It is informational; Kubernetes decides whether a request can be scheduled. GPU allocation capacity: ${record.gpu_count} allocatable unit(s); currently free units are not measured. GPU VRAM availability: unavailable; eligible-node VRAM inventory is not exposed.`;
        renderGpuOptions(record.gpu_count);
    } catch {
        gpuCapabilitiesLoaded = false;
        memoryRequestMaxGiB = null;
        inferenceResourceAvailability.textContent = 'Scheduler-available RAM request: unavailable. GPU allocation capacity: unavailable. GPU VRAM availability: unavailable.';
        renderGpuOptions(0);
        updateInferenceComputeControls();
    }
}

async function createInferenceInstance(event) {
    event.preventDefault();
    if (!inferenceInstanceCreateForm.reportValidity()) return;
    const instanceId = generateInferenceInstanceId();
    createInferenceInstanceButton.disabled = true;
    setStatus(inferenceMessage, 'Creating inference workload...', 'loading');
    try {
        const gpuCount = newInferenceGpuOptions.querySelectorAll('input:checked').length;
        const response = await fetch('/api/inference-instances', {
            method: 'POST',
            headers: { Accept: 'application/json', 'Content-Type': 'application/json' },
            body: JSON.stringify({
                instance_id: instanceId,
                gpu_count: gpuCount,
                cpu_enabled: newInferenceCpuEnabled.checked,
                model_filename: newInferenceModel.value,
                ...(newInferenceCpuEnabled.checked
                    ? { memory_request_gib: Number(newInferenceMemoryRequest.value) } : {}),
                context_size: Number(newInferenceContextSize.value),
                ...(newInferenceCpuEnabled.checked ? { threads: Number(newInferenceThreads.value) } : {}),
            }),
        });
        if (response.status === 409) throw new Error('conflict');
        if (response.status === 422) throw new Error('rejected');
        if (!response.ok) throw new Error('unavailable');
        const record = await response.json();
        setStatus(inferenceMessage, `${record.config.instance_id} workload provisioning started.`, 'success');
        showToast(`${record.config.instance_id} workload provisioning started.`, 'success');
        updateInferenceComputeControls();
        await loadInferenceInstances({ quiet: true });
        await loadInferenceMetrics();
    } catch (error) {
        const duplicate = error.message === 'conflict';
        const rejected = error.message === 'rejected';
        setStatus(inferenceMessage, duplicate
            ? 'That generated instance ID was already in use. Retry to generate another.'
            : rejected
                ? 'Inference request was rejected; reload capacity and check the RAM request before retrying.'
                : 'Inference configuration could not be created.', 'error');
        showToast(duplicate
            ? 'That generated instance ID was already in use. Retry to generate another.'
            : rejected
                ? 'Inference request was rejected; reload capacity and check the RAM request before retrying.'
                : 'Inference configuration could not be created.', 'error');
    }
    updateInferenceCreateState();
}

async function deleteInferenceInstance(instanceId) {
    if (!window.confirm(`Delete the inference workload and saved configuration for ${instanceId}? Historical references will remain.`)) return;
    setStatus(inferenceMessage, `Deleting ${instanceId} workload...`, 'loading');
    try {
        const response = await fetch(`/api/inference-instances/${instanceId}`, {
            method: 'DELETE',
            headers: { Accept: 'application/json' },
        });
        if (response.status === 409) throw new Error('conflict');
        if (!response.ok) throw new Error('unavailable');
        delete savedInferenceModels[instanceId];
        setStatus(inferenceMessage, `${instanceId} workload deletion queued.`, 'success');
        showToast(`${instanceId} workload deletion queued.`, 'success');
        await loadInferenceInstances({ quiet: true });
        await loadInferenceMetrics();
    } catch (error) {
        const conflict = error.message === 'conflict';
        setStatus(inferenceMessage, conflict
            ? 'This configuration cannot be deleted while active.'
            : 'Inference configuration could not be deleted.', 'error');
        showToast(conflict
            ? 'This configuration cannot be deleted while active.'
            : 'Inference configuration could not be deleted.', 'error');
    }
}

async function saveInferenceInstance(event) {
    event.preventDefault();
    const form = event.currentTarget;
    if (!form.reportValidity()) return;
    const instance = form.dataset.instance;
    const input = form.elements.model_filename;
    const button = form.querySelector('button[type="submit"]');
    button.disabled = true;
    setStatus(inferenceMessage, `Applying ${instance.toUpperCase()} model...`, 'loading');
    try {
        const response = await fetch(`/api/inference-instances/${instance}`, {
            method: 'PUT',
            headers: { Accept: 'application/json', 'Content-Type': 'application/json' },
            body: JSON.stringify({ model_filename: input.value }),
        });
        if (!response.ok) throw new Error('unavailable');
        const record = await response.json();
        savedInferenceModels[instance] = record.config.model_filename;
        form.querySelector('.audit-line').textContent = `Version ${record.version} | Updated ${record.updated_at} by ${record.updated_by}`;
        showRolloutStatus(form, record.config.rollout_status, record.config.rollout_error);
        setStatus(inferenceMessage, `${instance.toUpperCase()} model rollout requested.`, 'success');
        showToast(`${instance.toUpperCase()} model rollout requested.`, 'success');
    } catch {
        setStatus(inferenceMessage, `${instance.toUpperCase()} model could not be applied.`, 'error');
        showToast(`${instance.toUpperCase()} model could not be applied.`, 'error');
    }
    updateInferenceSaveState(form);
}

async function saveInferenceContext(form) {
    const instance = form.dataset.instance;
    const input = form.elements.context_size;
    if (!input.reportValidity()) return;
    const value = Number(input.value);
    if (!Number.isInteger(value)) return;
    form.dataset.contextSaving = 'true';
    form.dataset.contextApplyPending = '';
    form.dataset.contextRequestError = '';
    updateInferenceContextState(form);
    setStatus(inferenceMessage, `Applying ${instance.toUpperCase()} context size...`, 'loading');
    try {
        const response = await fetch(`/api/inference-instances/${instance}/context`, {
            method: 'PUT',
            headers: { Accept: 'application/json', 'Content-Type': 'application/json' },
            body: JSON.stringify({ context_size: value }),
        });
        if (response.status === 409) throw new Error('conflict');
        if (response.status === 422) throw new Error('invalid');
        if (!response.ok) throw new Error('unavailable');
        const record = await response.json();
        form.dataset.contextSize = String(record.config.context_size);
        input.value = String(record.config.context_size);
        form.dataset.contextDraft = 'false';
        form.dataset.contextSaving = 'false';
        form.dataset.contextApplyPending = 'true';
        form.querySelector('.audit-line').textContent = `Version ${record.version} | Updated ${record.updated_at} by ${record.updated_by}`;
        showRolloutStatus(form, record.config.rollout_status, record.config.rollout_error);
        showWorkloadStatus(form, record.config.workload_status, record.config.workload_error);
        setStatus(inferenceMessage, `${instance.toUpperCase()} context size update queued; workload restart started.`, 'success');
        showToast(`${instance.toUpperCase()} context size update queued.`, 'success');
        await loadInferenceInstances({ quiet: true });
    } catch (error) {
        form.dataset.contextSaving = 'false';
        const message = error.message === 'conflict'
            ? 'Wait for the current model rollout or workload update to finish.'
            : error.message === 'invalid'
                ? 'Context size is invalid for this instance.'
                : 'Context size could not be applied.';
        form.dataset.contextRequestError = message;
        setStatus(inferenceMessage, message, 'error');
        showToast(message, 'error');
    }
    updateInferenceContextState(form);
}

async function restoreActiveModelDownload() {
    if (!canEditInference) return;
    const requestVersion = ++downloadStateVersion;
    try {
        const response = await fetch('/api/inference-model-downloads/active', {
            cache: 'no-store', headers: { Accept: 'application/json' },
        });
        if (!response.ok) throw new Error('unavailable');
        let record = await response.json();
        if (!record.request) {
            const failedResponse = await fetch('/api/inference-model-downloads/latest-failed', {
                cache: 'no-store', headers: { Accept: 'application/json' },
            });
            if (!failedResponse.ok) throw new Error('unavailable');
            record = await failedResponse.json();
        }
        if (requestVersion !== downloadStateVersion) return;
        if (!record.request) {
            sharedDownload = { requestId: null, modelFilename: '', status: '', publicError: null };
            showDownloadStatus('');
            return;
        }
        sharedDownload = {
            requestId: record.request.request_id,
            modelFilename: record.request.model_filename,
            status: record.request.status,
            publicError: record.request.public_error,
        };
        showDownloadStatus(sharedDownload.status, sharedDownload.publicError);
    } catch {
        if (requestVersion === downloadStateVersion) {
            showDownloadStatus('', 'Active model download status is unavailable.');
        }
    } finally {
        scheduleInferenceDownloadsPoll(0);
    }
}

async function requestInferenceModelDownload(event) {
    event.preventDefault();
    if (!modelDownloadForm.reportValidity()) return;
    const requestVersion = ++downloadStateVersion;
    const button = modelDownloadForm.querySelector('.download-model');
    button.disabled = true;
    sharedDownload = {
        requestId: null,
        modelFilename: modelDownloadFilename.value,
        status: 'resolving',
        publicError: null,
    };
    showDownloadStatus('resolving');
    try {
        const response = await fetch('/api/inference-model-downloads', {
            method: 'POST',
            headers: { Accept: 'application/json', 'Content-Type': 'application/json' },
            body: JSON.stringify({
                model_filename: modelDownloadFilename.value,
                model_url: modelDownloadUrl.value,
            }),
        });
        if (response.status === 409) throw new Error('A shared model download is already active.');
        if (response.status === 422) throw new Error('Hugging Face file could not be verified. Check the URL and try again.');
        if (!response.ok) throw new Error('Model download request was rejected.');
        const record = await response.json();
        if (requestVersion !== downloadStateVersion) return;
        sharedDownload = {
            requestId: record.request_id,
            modelFilename: record.model_filename,
            status: record.status,
            publicError: record.public_error,
        };
        showDownloadStatus(record.status, record.public_error);
        showToast('Model download added to the shared queue.', 'success');
        await loadInferenceInstances({ quiet: true });
        await pollInferenceDownloads();
    } catch (error) {
        if (requestVersion !== downloadStateVersion) return;
        sharedDownload = {
            requestId: null,
            modelFilename: modelDownloadFilename.value,
            status: 'resolution_failed',
            publicError: error.message || 'Model download request failed.',
        };
        showDownloadStatus('failed', sharedDownload.publicError);
        showToast(sharedDownload.publicError, 'error');
    }
}

function pollInferenceDownloads() {
    if (downloadPollPromise) return downloadPollPromise;
    const requestVersion = downloadStateVersion;
    const download = sharedDownload;
    const poll = async () => {
        let downloadBecameTerminal = false;
        if (download.requestId && ['queued', 'downloading', 'verifying'].includes(download.status)) {
            try {
                const response = await fetch(`/api/inference-model-downloads/${download.requestId}`, {
                    cache: 'no-store', headers: { Accept: 'application/json' },
                });
                if (!response.ok) throw new Error('unavailable');
                const record = await response.json();
                if (requestVersion !== downloadStateVersion || record.request_id !== download.requestId) {
                    return true;
                }
                sharedDownload = {
                    requestId: record.request_id,
                    modelFilename: record.model_filename,
                    status: record.status,
                    publicError: record.public_error,
                };
                downloadBecameTerminal = !['queued', 'downloading', 'verifying'].includes(record.status);
                if (downloadBecameTerminal) {
                    showToast(record.status === 'ready'
                        ? 'Model download completed and is available in shared storage.'
                        : record.public_error || `Model download ${record.status}.`,
                        record.status === 'ready' ? 'success' : 'error');
                }
                showDownloadStatus(record.status, record.public_error);
            } catch {
                if (requestVersion === downloadStateVersion) {
                    showDownloadStatus(download.status, 'Model download status is unavailable.');
                }
                return false;
            }
        }
        const rolloutActive = [...inferenceInstanceForms.values()].some((form) =>
            ['pending', 'rolling_out'].includes(form.dataset.rolloutStatus));
        const workloadActive = [...inferenceInstanceForms.values()].some((form) =>
            ['provisioning', 'deleting'].includes(form.dataset.workloadStatus));
        if (downloadBecameTerminal || rolloutActive || workloadActive) {
            if (!await loadInferenceInstances({ quiet: true })) return false;
        }
        return true;
    };
    downloadPollPromise = poll().finally(() => {
        downloadPollPromise = null;
    });
    return downloadPollPromise;
}

function formatMetric(metric, formatter) {
    if (!metric || metric.status === 'unavailable' || metric.value === null) return 'Unavailable';
    const display = formatter(metric.value);
    return metric.status === 'stale' ? `${display} (stale)` : display;
}

function formatBytes(bytes) {
    if (bytes >= 1024 ** 3) return `${(bytes / 1024 ** 3).toFixed(2)} GiB`;
    return `${(bytes / 1024 ** 2).toFixed(0)} MiB`;
}

function metricCell(row, value) {
    const cell = document.createElement('td');
    cell.textContent = value;
    row.append(cell);
}

function setInferenceInstanceToggle(button, instanceId, expanded) {
    button.setAttribute('aria-expanded', String(expanded));
    button.setAttribute('aria-label', `${instanceId}; ${expanded ? 'hide' : 'show'} instance details`);
    button.textContent = instanceId.toUpperCase();
}

function renderInferenceMetrics(instances) {
    inferenceMetrics = instances;
    const expandedInstanceIds = new Set(
        [...inferenceMetricsBody.querySelectorAll('.inference-instance-toggle[aria-expanded="true"]')]
            .map((button) => button.dataset.instance),
    );
    inferenceMetricsBody.replaceChildren();
    const metricsByInstance = new Map(instances.map((instance) => [instance.instance_id, instance]));
    const instanceIds = [...new Set([...inferenceInstanceForms.keys(), ...metricsByInstance.keys()])];
    if (!instanceIds.length) {
        const row = document.createElement('tr');
        const cell = document.createElement('td');
        cell.colSpan = 4;
        cell.textContent = 'Metrics unavailable.';
        row.append(cell);
        inferenceMetricsBody.append(row);
        return;
    }
    for (const instanceId of instanceIds) {
        const instance = metricsByInstance.get(instanceId);
        const form = inferenceInstanceForms.get(instanceId);
        const expanded = expandedInstanceIds.has(instanceId);
        const row = document.createElement('tr');
        const instanceCell = document.createElement('td');
        const toggle = document.createElement('button');
        toggle.className = 'inference-instance-toggle';
        toggle.type = 'button';
        toggle.dataset.instance = instanceId;
        const detailsId = `inference-details-${instanceId}`;
        toggle.setAttribute('aria-controls', detailsId);
        setInferenceInstanceToggle(toggle, instanceId, expanded);
        instanceCell.append(toggle);
        row.append(instanceCell);
        const detailsRow = document.createElement('tr');
        detailsRow.className = 'inference-instance-details';
        detailsRow.id = detailsId;
        detailsRow.hidden = !expanded;
        const detailsCell = document.createElement('td');
        detailsCell.colSpan = 4;
        if (form) detailsCell.append(form);
        else detailsCell.textContent = 'Instance configuration is unavailable.';
        detailsRow.append(detailsCell);
        toggle.addEventListener('click', () => {
            const isExpanded = toggle.getAttribute('aria-expanded') !== 'true';
            detailsRow.hidden = !isExpanded;
            setInferenceInstanceToggle(toggle, instanceId, isExpanded);
        });
        const statusCell = document.createElement('td');
        statusCell.className = 'inference-status-cell';
        const workloadStatus = form?.dataset.workloadStatus || 'unavailable';
        const rolloutStatus = form?.dataset.rolloutStatus || 'unavailable';
        row.append(statusCell);
        const ram = formatMetric(instance?.ram_used_bytes, formatBytes);
        const used = formatMetric(instance?.vram_used_bytes, formatBytes);
        const total = formatMetric(instance?.vram_total_bytes, formatBytes);
        const hasGpu = Number(form?.dataset.gpuCount || 0) > 0;
        const cpuEnabled = form?.dataset.cpuEnabled === 'true';
        const requestedResources = [
            hasGpu ? `${form.dataset.gpuCount} GPU${Number(form.dataset.gpuCount) === 1 ? '' : 's'}` : '',
            cpuEnabled ? `${form.dataset.threads || 'Unknown'} CPU threads` : '',
            `RAM request: ${form?.dataset.memoryRequestGiB || 'Unknown'} GiB`,
        ].filter(Boolean).join(' | ');
        metricCell(row, requestedResources);
        metricCell(row, hasGpu ? `RAM: ${ram} | VRAM: ${used} / ${total}` : `RAM: ${ram}`);
        const workloadDetail = form?.dataset.workloadError
            ? `Workload failed: ${form.dataset.workloadError}`
            : `Workload ${workloadStatus.replaceAll('_', ' ')}`;
        const rolloutDetail = form?.dataset.rolloutError
            ? `Model rollout failed: ${form.dataset.rolloutError}`
            : `Model rollout ${rolloutStatus === 'not_requested' ? 'not requested' : rolloutStatus.replaceAll('_', ' ')}`;
        const statusState = workloadStatus === 'failed' || rolloutStatus === 'failed'
            || form?.dataset.workloadError || form?.dataset.rolloutError
            ? 'error'
            : ['provisioning', 'deleting'].includes(workloadStatus)
                || ['pending', 'rolling_out'].includes(rolloutStatus) ? 'loading'
                : workloadStatus === 'ready' ? 'success' : 'info';
        const statusIndicator = document.createElement('span');
        statusIndicator.className = 'inference-status-indicator';
        statusIndicator.dataset.state = statusState;
        const statusText = `${workloadDetail}. ${rolloutDetail}.`;
        const statusDetails = document.createElement('details');
        statusDetails.className = 'inference-status-details';
        const statusSummary = document.createElement('summary');
        statusSummary.title = statusText;
        statusSummary.setAttribute('aria-label', `${statusText} Activate for details`);
        statusSummary.append(statusIndicator);
        const statusDetail = document.createElement('span');
        statusDetail.className = 'inference-status-detail';
        statusDetail.textContent = statusText;
        statusDetails.append(statusSummary, statusDetail);
        statusCell.append(statusDetails);
        inferenceMetricsBody.append(row, detailsRow);
    }
}

function loadInferenceMetrics() {
    if (inferenceMetricsLoadPromise) {
        inferenceMetricsRefreshQueued = true;
        inferenceMetricsRequestVersion += 1;
        return inferenceMetricsLoadPromise.then(() => {
            if (!inferenceMetricsRefreshQueued) return false;
            inferenceMetricsRefreshQueued = false;
            return loadInferenceMetrics();
        });
    }
    const requestVersion = ++inferenceMetricsRequestVersion;
    const load = async () => {
        try {
            const response = await fetch('/api/inference-metrics', {
                cache: 'no-store', headers: { Accept: 'application/json' },
            });
            if (!response.ok) throw new Error('unavailable');
            const record = await response.json();
            if (requestVersion !== inferenceMetricsRequestVersion) return false;
            renderInferenceMetrics(record.instances);
            setStatus(inferenceMetricsMessage, 'Metrics refreshed.', 'ready');
            return true;
        } catch {
            if (requestVersion === inferenceMetricsRequestVersion) {
                renderInferenceMetrics([]);
                setStatus(inferenceMetricsMessage, 'Inference metrics are unavailable.', 'error');
            }
            return false;
        }
    };
    inferenceMetricsLoadPromise = load().finally(() => {
        inferenceMetricsLoadPromise = null;
    });
    return inferenceMetricsLoadPromise;
}

function pollBackoff(baseDelay, failures) {
    return Math.min(baseDelay * (2 ** Math.max(0, failures - 1)), INFERENCE_POLL_MAX_BACKOFF_MS);
}

function scheduleInferenceMetricsPoll(delay) {
    window.clearTimeout(inferenceMetricsPollTimer);
    if (document.hidden) return;
    inferenceMetricsPollTimer = window.setTimeout(runInferenceMetricsPoll, delay);
}

function scheduleInferenceDownloadsPoll(delay) {
    window.clearTimeout(inferenceDownloadsPollTimer);
    if (document.hidden) return;
    inferenceDownloadsPollTimer = window.setTimeout(runInferenceDownloadsPoll, delay);
}

async function runInferenceMetricsPoll() {
    if (document.hidden) return;
    if (await loadInferenceMetrics()) {
        inferenceMetricsPollFailures = 0;
        scheduleInferenceMetricsPoll(INFERENCE_METRICS_REFRESH_MS);
    } else {
        inferenceMetricsPollFailures += 1;
        scheduleInferenceMetricsPoll(
            pollBackoff(INFERENCE_METRICS_REFRESH_MS, inferenceMetricsPollFailures),
        );
    }
}

async function runInferenceDownloadsPoll() {
    if (document.hidden) return;
    if (await pollInferenceDownloads()) {
        inferenceDownloadsPollFailures = 0;
        const active = ['resolving', 'queued', 'downloading', 'verifying'].includes(sharedDownload.status);
        scheduleInferenceDownloadsPoll(active
            ? INFERENCE_DOWNLOAD_REFRESH_MS
            : INFERENCE_METRICS_REFRESH_MS);
    } else {
        inferenceDownloadsPollFailures += 1;
        scheduleInferenceDownloadsPoll(
            pollBackoff(INFERENCE_DOWNLOAD_REFRESH_MS, inferenceDownloadsPollFailures),
        );
    }
}

function handleInferenceVisibilityChange() {
    window.clearTimeout(inferenceMetricsPollTimer);
    window.clearTimeout(inferenceDownloadsPollTimer);
    if (!document.hidden) {
        scheduleInferenceMetricsPoll(0);
        scheduleInferenceDownloadsPoll(0);
    }
}

function startInferencePolling() {
    document.addEventListener('visibilitychange', handleInferenceVisibilityChange);
    scheduleInferenceMetricsPoll(0);
}

function makeField(labelText, control, className = '') {
    const wrapper = document.createElement('div');
    wrapper.className = `profile-field ${className}`.trim();
    const label = document.createElement('label');
    label.htmlFor = control.id;
    label.textContent = labelText;
    wrapper.append(label, control);
    return wrapper;
}

function updateRosterSaveState() {
    saveRoster.disabled = !canEditRoster || !rosterDirty;
    addProfileButton.disabled = !canEditRoster || rosterDraft.agents.length >= 20;
    addProfileRole.disabled = !canEditRoster || rosterDraft.agents.length >= 20;
    rosterSummary.querySelectorAll('[data-remove-agent-id]').forEach((button) => {
        const profile = rosterDraft.agents.find((agent) => agent.agent_id === button.dataset.removeAgentId);
        const assigned = Object.values(rosterDraft.assignments).includes(profile.agent_id);
        const hasAlternative = rosterDraft.agents.some((agent) => (
            agent.agent_id !== profile.agent_id && agent.tool_profile === profile.tool_profile
        ));
        button.disabled = !canEditRoster || assigned || !hasAlternative;
        button.title = assigned
            ? 'Reassign this profile before removing it.'
            : !hasAlternative ? 'Keep at least one profile for each workflow role.' : 'Remove profile';
    });
}

function updateInstanceAssignmentOptions() {
    rosterSummary.querySelectorAll('[data-role-instance-assignment]').forEach((select) => {
        const role = select.dataset.roleInstanceAssignment;
        const selected = rosterDraft.instance_assignments[role];
        select.replaceChildren();
        const placeholder = document.createElement('option');
        placeholder.value = '';
        placeholder.textContent = availableRosterInstances.length
            ? 'Not assigned'
            : 'No usable instances available';
        select.append(placeholder);
        if (selected && !availableRosterInstances.includes(selected)) {
            const unavailable = document.createElement('option');
            unavailable.value = selected;
            unavailable.textContent = `Unavailable instance (${selected})`;
            unavailable.disabled = true;
            select.append(unavailable);
        }
        for (const instanceId of availableRosterInstances) {
            const option = document.createElement('option');
            option.value = instanceId;
            option.textContent = instanceId;
            select.append(option);
        }
        select.value = selected || '';
        select.disabled = !canEditRoster;
    });
    updateRosterSaveState();
}

function updateAssignmentOptions() {
    rosterSummary.querySelectorAll('[data-role-assignment]').forEach((select) => {
        const role = select.dataset.roleAssignment;
        const selected = rosterDraft.assignments[role];
        const compatible = rosterDraft.agents.filter((agent) => agent.tool_profile === toolProfiles[role]);
        select.replaceChildren();
        const placeholder = document.createElement('option');
        placeholder.value = '';
        placeholder.textContent = compatible.length ? 'Select a profile' : 'Add a compatible profile';
        placeholder.disabled = true;
        select.append(placeholder);
        for (const profile of compatible) {
            const option = document.createElement('option');
            option.value = profile.agent_id;
            option.textContent = `${profile.name} (${profile.agent_id})`;
            select.append(option);
        }
        select.value = compatible.some((profile) => profile.agent_id === selected) ? selected : '';
        if (!select.value) rosterDraft.assignments[role] = '';
        select.disabled = !canEditRoster;
    });
    updateRosterSaveState();
}

function createProfileEditor(profile) {
    const details = document.createElement('details');
    details.className = 'roster-profile';
    const summary = document.createElement('summary');
    const identity = document.createElement('span');
    identity.className = 'profile-identity';
    const title = document.createElement('strong');
    title.textContent = profile.name;
    const id = document.createElement('code');
    id.textContent = profile.agent_id;
    identity.append(title, id);
    const metadata = document.createElement('span');
    metadata.className = 'profile-meta';
    metadata.textContent = `${profile.model_profile} · ${profile.tool_profile}`;
    summary.append(identity, metadata);

    const fields = document.createElement('div');
    fields.className = 'profile-fields';
    const prefix = `profile-${profile.agent_id}`;
    const name = document.createElement('input');
    name.id = `${prefix}-name`;
    name.type = 'text';
    name.maxLength = 100;
    name.required = true;
    name.value = profile.name;
    name.disabled = !canEditRoster;
    name.addEventListener('input', () => {
        profile.name = name.value;
        title.textContent = profile.name || 'Unnamed profile';
        updateAssignmentOptions();
        markRosterChanged();
    });
    fields.append(makeField('Profile name', name));

    const description = document.createElement('input');
    description.id = `${prefix}-description`;
    description.type = 'text';
    description.maxLength = 500;
    description.required = true;
    description.value = profile.description;
    description.disabled = !canEditRoster;
    description.addEventListener('input', () => {
        profile.description = description.value;
        markRosterChanged();
    });
    fields.append(makeField('Description', description));

    const model = document.createElement('input');
    model.id = `${prefix}-model`;
    model.type = 'text';
    model.value = profile.model_profile;
    model.readOnly = true;
    model.disabled = !canEditRoster;
    fields.append(makeField('Model profile', model));

    const tool = document.createElement('select');
    tool.id = `${prefix}-tool`;
    for (const role of roles) {
        const option = document.createElement('option');
        option.value = toolProfiles[role];
        option.textContent = `${role} · ${toolProfiles[role]}`;
        tool.append(option);
    }
    tool.value = profile.tool_profile;
    tool.disabled = !canEditRoster;
    tool.addEventListener('change', () => {
        profile.tool_profile = tool.value;
        metadata.textContent = `${profile.model_profile} · ${profile.tool_profile}`;
        updateAssignmentOptions();
        markRosterChanged();
    });
    fields.append(makeField('Tool profile', tool));

    const skills = document.createElement('input');
    skills.id = `${prefix}-skills`;
    skills.type = 'text';
    skills.value = profile.skill_ids.join(', ');
    skills.disabled = !canEditRoster;
    skills.setAttribute('aria-describedby', `${prefix}-skills-help`);
    skills.addEventListener('input', () => {
        profile.skill_ids = skills.value.split(',').map((skill) => skill.trim()).filter(Boolean);
        markRosterChanged();
    });
    const skillField = makeField('Skill IDs', skills);
    const skillHelp = document.createElement('small');
    skillHelp.id = `${prefix}-skills-help`;
    skillHelp.textContent = 'Comma-separated metadata identifiers';
    skillField.append(skillHelp);
    fields.append(skillField);

    const prompt = document.createElement('textarea');
    prompt.id = `${prefix}-prompt`;
    prompt.rows = 5;
    prompt.maxLength = 4000;
    prompt.value = profile.prompt_content;
    prompt.disabled = !canEditRoster;
    prompt.addEventListener('input', () => {
        profile.prompt_content = prompt.value;
        markRosterChanged();
    });
    fields.append(makeField('Prompt content', prompt, 'profile-prompt-field'));

    const footer = document.createElement('div');
    footer.className = 'profile-footer';
    const remove = document.createElement('button');
    remove.type = 'button';
    remove.className = 'remove-profile';
    remove.dataset.removeAgentId = profile.agent_id;
    remove.textContent = 'Remove profile';
    remove.addEventListener('click', () => {
        rosterDraft.agents = rosterDraft.agents.filter((agent) => agent.agent_id !== profile.agent_id);
        details.remove();
        updateAssignmentOptions();
        markRosterChanged();
    });
    footer.append(remove);
    details.append(summary, fields, footer);
    return details;
}

function markRosterChanged() {
    rosterDirty = true;
    setStatus(rosterMessage, 'Unsaved changes.', 'dirty');
    updateRosterSaveState();
}

function renderRoster() {
    rosterSummary.replaceChildren();
    const assignmentHeading = document.createElement('h3');
    assignmentHeading.textContent = 'Role assignments';
    const assignmentTableWrap = document.createElement('div');
    assignmentTableWrap.className = 'roster-table-wrap';
    const assignments = document.createElement('table');
    assignments.className = 'roster-table';
    assignments.innerHTML = '<thead><tr><th scope="col">Workflow role</th><th scope="col">Assigned profile</th><th scope="col">Inference instance</th><th scope="col">Required tool profile</th></tr></thead>';
    const assignmentBody = document.createElement('tbody');
    for (const role of roles) {
        const row = document.createElement('tr');
        const roleCell = document.createElement('th');
        roleCell.scope = 'row';
        roleCell.textContent = role;
        const profileCell = document.createElement('td');
        const select = document.createElement('select');
        select.className = 'role-assignment';
        select.dataset.roleAssignment = role;
        select.setAttribute('aria-label', `Assigned profile for ${role}`);
        select.required = true;
        select.addEventListener('change', () => {
            rosterDraft.assignments[role] = select.value;
            updateRosterSaveState();
            markRosterChanged();
        });
        profileCell.append(select);
        const instanceCell = document.createElement('td');
        const instanceSelect = document.createElement('select');
        instanceSelect.className = 'role-assignment';
        instanceSelect.dataset.roleInstanceAssignment = role;
        instanceSelect.setAttribute('aria-label', `Inference instance for ${role}`);
        instanceSelect.addEventListener('change', () => {
            if (instanceSelect.value) {
                rosterDraft.instance_assignments[role] = instanceSelect.value;
            } else {
                delete rosterDraft.instance_assignments[role];
            }
            markRosterChanged();
        });
        instanceCell.append(instanceSelect);
        const toolCell = document.createElement('td');
        const toolCode = document.createElement('code');
        toolCode.textContent = toolProfiles[role];
        toolCell.append(toolCode);
        row.append(roleCell, profileCell, instanceCell, toolCell);
        assignmentBody.append(row);
    }
    assignments.append(assignmentBody);
    assignmentTableWrap.append(assignments);

    const profileHeading = document.createElement('h3');
    profileHeading.textContent = 'Profiles';
    const profileIntro = document.createElement('p');
    profileIntro.className = 'profile-intro';
    profileIntro.textContent = 'Select a profile to inspect or edit its configuration.';
    const profiles = document.createElement('div');
    profiles.className = 'roster-profiles';
    for (const profile of rosterDraft.agents) profiles.append(createProfileEditor(profile));
    if (rosterDraft.agents.length === 0) {
        const empty = document.createElement('p');
        empty.className = 'empty-roster';
        empty.textContent = 'No roster configured. Add one profile for each workflow role to begin.';
        profiles.append(empty);
    }
    rosterSummary.append(assignmentHeading, assignmentTableWrap, profileHeading, profileIntro, profiles);
    updateAssignmentOptions();
    updateInstanceAssignmentOptions();
}

function applyRosterRecord(record) {
    canEditRoster = record.can_edit === true && record.preview !== true;
    rosterRevision = record.revision;
    availableRosterInstances = record.available_instances;
    rosterDraft = record.roster
        ? JSON.parse(JSON.stringify(record.roster))
        : {
            agents: [],
            assignments: Object.fromEntries(roles.map((role) => [role, ''])),
            instance_assignments: {},
        };
    rosterDraft.instance_assignments ??= {};
    rosterDirty = false;
    renderRoster();
    updateRosterSaveState();
    rosterAudit.textContent = record.revision
        ? `Revision ${record.revision} | Updated ${record.updated_at} by ${record.updated_by}`
        : 'No saved roster. Revision 0 is ready for initial setup.';
}

async function loadAgentRoster() {
    rosterMessage.textContent = 'Loading roster...';
    try {
        const response = await fetch('/api/agent-roster', { cache: 'no-store', headers: { Accept: 'application/json' } });
        if (!response.ok) throw new Error('unavailable');
        const record = await response.json();
        applyRosterRecord(record);
        setStatus(rosterMessage, record.preview
            ? 'Local preview; live roster data is read-only.'
            : canEditRoster ? 'Organization owner access verified.' : 'Organization owner access is required to save changes.', 'ready');
    } catch {
        canEditRoster = false;
        availableRosterInstances = [];
        rosterDraft = { agents: [], assignments: {}, instance_assignments: {} };
        saveRoster.disabled = true;
        addProfileButton.disabled = true;
        addProfileRole.disabled = true;
        setStatus(rosterMessage, 'Agent roster is unavailable.', 'error');
        rosterAudit.textContent = '';
        rosterSummary.replaceChildren();
    }
}

function addProfile() {
    if (rosterDraft.agents.length >= 20) return;
    const role = addProfileRole.value;
    let suffix = 1;
    let agentId = `${role}-profile`;
    while (rosterDraft.agents.some((profile) => profile.agent_id === agentId)) {
        suffix += 1;
        agentId = `${role}-profile-${suffix}`;
    }
    const profile = {
        agent_id: agentId,
        name: `${role[0].toUpperCase()}${role.slice(1)} profile`,
        description: `Profile for the ${role} workflow role.`,
        prompt_content: '',
        model_profile: 'local_llama_cpp',
        skill_ids: [],
        tool_profile: toolProfiles[role],
    };
    rosterDraft.agents.push(profile);
    if (!rosterDraft.assignments[role]) rosterDraft.assignments[role] = agentId;
    renderRoster();
    markRosterChanged();
    const editor = [...rosterSummary.querySelectorAll('.roster-profile')].at(-1);
    editor.open = true;
    editor.querySelector('input').focus();
}

async function saveAgentRoster(event) {
    event.preventDefault();
    if (!rosterForm.reportValidity()) return;
    if (!Number.isInteger(rosterRevision) || rosterRevision < 0) {
        setStatus(rosterMessage, 'Roster revision is unavailable; reload this page before saving.', 'error');
        return;
    }

    saveRoster.disabled = true;
    setStatus(rosterMessage, 'Saving roster...', 'loading');
    try {
        const response = await fetch('/api/agent-roster', {
            method: 'PUT',
            headers: { Accept: 'application/json', 'Content-Type': 'application/json' },
            body: JSON.stringify({ roster: rosterDraft, expected_revision: rosterRevision }),
        });
        if (response.status === 409) {
            setStatus(rosterMessage, 'The roster changed since it was loaded. Reload this page before editing.', 'error');
            showToast('The roster changed. Reload this page before editing.', 'error');
            updateRosterSaveState();
            return;
        }
        if (response.status === 422) {
            setStatus(rosterMessage, 'Roster validation failed. Check profile fields and select a usable inference instance for every role.', 'error');
            showToast('Select a usable inference instance for every role.', 'error');
            updateRosterSaveState();
            return;
        }
        if (!response.ok) throw new Error('unavailable');
        const record = await response.json();
        applyRosterRecord(record);
        setStatus(rosterMessage, `Roster saved as revision ${record.revision}.`, 'success');
        showToast(`Roster saved as revision ${record.revision}.`, 'success');
    } catch {
        setStatus(rosterMessage, 'Roster could not be saved; the workflow service may be unavailable.', 'error');
        showToast('Agent roster could not be saved.', 'error');
        updateRosterSaveState();
    }
}

if (timeoutInput) {
    timeoutInput.addEventListener('input', () => {
        updateConfigSaveState();
        if (Number(timeoutInput.value) !== savedTimeout) setStatus(configMessage, 'Unsaved changes.', 'dirty');
    });
    document.getElementById('agent-config-form').addEventListener('submit', saveAgentConfig);
    rosterForm.addEventListener('submit', saveAgentRoster);
    addProfileButton.addEventListener('click', addProfile);
    loadAgentConfig();
    loadAgentRoster();
}

if (inferenceInstanceCreateForm) {
    inferenceInstanceCreateForm.addEventListener('submit', createInferenceInstance);
    newInferenceGpuToggle.addEventListener('click', () => {
        setGpuSelectionOpen(newInferenceGpuPanel.hidden);
    });
    newInferenceGpuSelection.addEventListener('focusout', (event) => {
        if (!newInferenceGpuSelection.contains(event.relatedTarget)) setGpuSelectionOpen(false);
    });
    document.addEventListener('pointerdown', (event) => {
        if (!newInferenceGpuSelection.contains(event.target)) setGpuSelectionOpen(false);
    });
    document.addEventListener('keydown', handleGpuSelectionKeydown);
    newInferenceCpuEnabled.addEventListener('change', updateInferenceComputeControls);
    newInferenceModel.addEventListener('change', updateInferenceCreateState);
    newInferenceContextSize.addEventListener('input', updateInferenceCreateState);
    newInferenceThreads.addEventListener('input', updateInferenceCreateState);
    newInferenceMemoryRequest.addEventListener('input', updateInferenceCreateState);
    modelDownloadForm.addEventListener('submit', requestInferenceModelDownload);
    modelDownloadFilename.addEventListener('input', () => {
        modelDownloadFilenameManuallyEdited = true;
        updateModelDownloadButton();
    });
    modelDownloadUrl.addEventListener('input', suggestModelFilenameFromUrl);
    loadInferenceInstances().then(() => {
        if (canEditInference) restoreActiveModelDownload();
    });
    loadInferenceCapabilities();
    startInferencePolling();
}