const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../tampermonkey/weda_bridge.user.js'), 'utf8');
const startup = source.lastIndexOf('    if (contextWorkerId) {');
assert.ok(startup > 0);
const instrumented = source.slice(0, startup) + [
    'connectorSettings.enabled = true;',
    'syncConnectorRecordingIndicator = () => {};',
    'requestJson = (...args) => fixtures.request(...args);',
    'showBadge = message => fixtures.messages.push(message);',
    'logEvent = () => {};',
    'getEditableTarget = () => fixtures.editable();',
    'insertIntoTarget = (target, text) => fixtures.insert(target, text);',
    'if (fixtures.sendContext) sendContext = options => fixtures.sendContext(options);',
    'globalThis.bridge = { readPendingConnectorJob, writePendingConnectorJob, fetchConnectorResult,',
    '    insertConnectorNote, resumeConnectorTags, checkConnectorSave, startConnectorWorkflow, stopConnectorWorkflow,',
    '    handleConnectorShortcut, triggerConnectorDocumentNowWorkflow,',
    '    sendContext, contextWorkerId, runContextWorker, transferWorkerId,',
    '    continueConnectorPendingJob, observeTransferProgress };',
    '})();',
].join('\n');

const home = 'https://secure.weda.fr/FolderMedical/PatientViewForm.aspx?PatDk=1001';
const consultation = 'https://secure.weda.fr/FolderMedical/ConsultationForm.aspx?PatDk=1001';
const note = 'Texte fictif complet pour vérifier la sauvegarde.';
const request = { id: 'result-a', patient_id: '1001', result_text: note, destination: 'connector_auto' };

function storage() {
    const values = new Map();
    return {
        getItem: key => values.get(key) ?? null,
        setItem: (key, value) => values.set(key, String(value)),
        removeItem: key => values.delete(key),
        contents: () => [...values.values()].join('\n'),
    };
}

function loadBridge({
    href = consultation,
    localStorage = storage(),
    sessionStorage = storage(),
    fixtures = {},
} = {}) {
    const messages = [];
    const location = new URL(href);
    const document = {
        body: { innerText: fixtures.bodyText || '' },
        addEventListener() {},
        removeEventListener() {},
        hasFocus: () => !!fixtures.hasFocus,
        querySelector: selector => fixtures.querySelector?.(selector) || null,
        querySelectorAll: selector => fixtures.querySelectorAll?.(selector) || [],
    };
    const window = {
        document,
        addEventListener() {},
        getComputedStyle: () => ({}),
        close: () => fixtures.close?.(),
    };
    window.top = window.self = window;
    document.defaultView = window;
    const environment = {
        window, document, location, localStorage, sessionStorage, URL, URLSearchParams,
        history: { replaceState: (_state, _title, url) => { location.href = new URL(url, location.href); } },
        setTimeout: (action, delay) => delay >= 30000 ? setTimeout(action, delay).unref() : setTimeout(action, Math.min(delay, 5)),
        clearTimeout,
        navigator: {},
        crypto: { randomUUID: () => 'fictional-worker-id' },
        GM_openInTab: fixtures.openInTab,
        fixtures: { messages, ...fixtures },
    };
    vm.createContext(environment);
    vm.runInContext(instrumented, environment);
    return { ...environment.bridge, location, messages, localStorage, sessionStorage, document };
}

function job(phase, attrs = {}) {
    return { jobId: 'dictation-a', patientId: '1001', requestId: 'result-a', phase, ...attrs };
}

test('start requests audio directly and waits for the microphone before showing REC', async () => {
    const calls = [];
    let resolveStart;
    const reply = new Promise(resolve => { resolveStart = resolve; });
    const browser = loadBridge({
        href: home,
        fixtures: {
            request(method, url, body) {
                calls.push([method, url, body?.patient_id]);
                if (url === '/connector/start') return reply;
                return { job: { id: 'dictation-a', status: 'recording', patient_id: '' } };
            },
            async sendContext({ connectorJobId, patientId, background, skipDelay }) {
                calls.push(['context', connectorJobId, patientId, background, skipDelay]);
            },
        },
    });
    const start = browser.startConnectorWorkflow();

    assert.deepEqual(calls, [['POST', '/connector/start', undefined]]);
    assert.match(browser.messages[0], /Ouverture du micro/);
    assert.equal(browser.readPendingConnectorJob(), null);

    resolveStart({ job: {
        id: 'dictation-a', status: 'recording', patient_id: '', context_capture_at: Date.now() / 1000 + 10,
    } });
    await start;

    assert.match(browser.messages[1], /^REC/);
    assert.equal(browser.readPendingConnectorJob().phase, 'recording');
    assert.equal(browser.readPendingConnectorJob().patientId, '');
    assert.equal(browser.readPendingConnectorJob().contextReady, false);
    assert.equal(calls.length, 1);
    browser.location.href = home.replace('1001', '1002');
    await browser.continueConnectorPendingJob();
    assert.equal(calls.length, 1);

    browser.writePendingConnectorJob({ ...browser.readPendingConnectorJob(), contextCaptureAt: 0 });
    await browser.continueConnectorPendingJob();
    assert.equal(browser.readPendingConnectorJob().contextReady, true);
    assert.equal(browser.readPendingConnectorJob().patientId, '1002');
    assert.deepEqual(calls[2], ['context', 'dictation-a', '1002', true, true]);
    browser.location.href = home.replace('1001', '1003');
    await browser.continueConnectorPendingJob();
    assert.equal(browser.readPendingConnectorJob().patientId, '1002');
    assert.equal(calls.length, 3);
});

test('the active WEDA tab resumes patient selection with the context after navigation', async () => {
    const shared = storage();
    const contextRequests = [];
    const recording = { id: 'dictation-a', status: 'recording', patient_id: '', context_capture_at: Date.now() / 1000 + 60 };
    const first = loadBridge({
        href: home,
        localStorage: shared,
        fixtures: { request: () => ({ job: recording }) },
    });
    await first.startConnectorWorkflow();
    const second = loadBridge({
        href: home.replace('1001', '1002'),
        localStorage: shared,
        fixtures: {
            hasFocus: true,
            request: () => ({ job: recording }),
            async sendContext(options) { contextRequests.push(options); },
        },
    });
    first.writePendingConnectorJob({ ...first.readPendingConnectorJob(), contextCaptureAt: 0 });
    await first.continueConnectorPendingJob();
    assert.equal(contextRequests.length, 0);
    assert.equal(first.readPendingConnectorJob().patientId, '');
    await second.continueConnectorPendingJob();
    assert.equal(contextRequests.length, 1);
    assert.equal(contextRequests[0].patientId, '1002');
    assert.equal(second.readPendingConnectorJob().patientId, '1002');
    assert.equal(second.readPendingConnectorJob().contextReady, true);
});

test('the stop shortcut pressed during microphone opening is sent as soon as start returns', async () => {
    const calls = [];
    let resolveStart;
    const recording = { id: 'dictation-a', patient_id: '', status: 'recording' };
    const waitingForMicro = new Promise(resolve => { resolveStart = resolve; });
    const browser = loadBridge({ href: home, fixtures: {
        request(method, url, body) {
            calls.push([method, url, body]);
            if (url === '/connector/start') return waitingForMicro;
            if (method === 'GET') return { job: { ...recording } };
            recording.status = recording.patient_id ? 'stopping' : 'recording_stopped';
            return { job: { ...recording, context_request_id: 'collection-a' } };
        },
        async sendContext({ patientId }) { recording.patient_id = patientId; },
        openInTab() { return { close() {} }; },
    } });
    const key = (name, doc) => ({
        key: name, currentTarget: doc, preventDefault() {}, stopPropagation() {},
    });
    browser.handleConnectorShortcut(key('PageUp', browser.document));
    browser.handleConnectorShortcut(key('PageDown', { URL: consultation }));
    await new Promise(setImmediate);
    assert.deepEqual(calls.map(([, url]) => url), ['/connector/start']);

    resolveStart({ job: { ...recording, context_capture_at: Date.now() / 1000 + 10 } });
    await new Promise(setImmediate);
    assert.deepEqual(calls.map(([, url]) => url), [
        '/connector/start', '/connector/stop', '/connector/status?job_id=dictation-a', '/connector/stop',
    ]);
    assert.equal(calls[1][2].stop_only, false);
    assert.equal(browser.readPendingConnectorJob().phase, 'waiting_result');
});

test('Document maintenant collects missing history in a background tab and leaves the dictation active', async () => {
    const calls = [];
    const browser = loadBridge({ href: home, fixtures: {
        async sendContext(options) {
            calls.push(options);
        },
        request(method, url, body) {
            calls.push({ method, url, body });
            if (url.startsWith('/connector/status')) {
                return { job: { id: 'dictation-a', status: 'recording', patient_id: '' } };
            }
            return { job: {
                id: 'document-a', patient_id: '1001', status: method === 'POST' ? 'waiting_transcription' : 'ready',
                clipboard_copied: method === 'GET',
            } };
        },
    } });
    browser.writePendingConnectorJob(job('recording', { patientId: '' }));
    await browser.triggerConnectorDocumentNowWorkflow();

    assert.match(browser.messages[0], /Document maintenant.*préparation/);
    assert.equal(calls[1].background, true);
    assert.equal(calls[1].skipDelay, true);
    assert.equal(calls[1].connectorJobId, 'dictation-a');
    assert.equal(calls[2].url, '/connector/document-now');
    assert.equal(calls[2].body.job_id, 'dictation-a');
    assert.equal(browser.readPendingConnectorJob().patientId, '1001');
    assert.equal(browser.location.href, home);
    assert.equal(browser.readPendingConnectorJob().phase, 'recording');
    assert.match(browser.messages.at(-1), /presse-papiers/);
});

test('the transfer waits for Interrogatoire and requests the exact result', async () => {
    let reads = 0;
    let writes = 0;
    let requested;
    let requests = 0;
    const element = { innerText: '', textContent: '' };
    const browser = loadBridge({
        fixtures: {
            request(method, url) {
                if (method === 'POST') return { ok: true };
                requests++;
                requested = new URL(url, home).searchParams;
                return { request };
            },
            editable: () => ({ element: ++reads >= 3 ? element : null }),
            insert: (target, text) => { writes++; target.element.innerText = text; },
        },
    });
    const pending = job('import_result');
    browser.writePendingConnectorJob(pending);
    const exact = await browser.fetchConnectorResult(pending);
    assert.equal(requested.get('request_id'), request.id);
    assert.equal(requested.get('patient_id'), request.patient_id);
    assert.equal(await browser.insertConnectorNote(pending, exact), true);
    assert.equal(writes, 1);
    assert.equal(element.innerText, note);
    assert.equal(browser.readPendingConnectorJob().phase, 'structured_fields');

    assert.equal(await browser.fetchConnectorResult(pending), exact);
    assert.equal(requests, 1);
    await assert.rejects(browser.fetchConnectorResult({ ...pending, requestId: 'other-result' }), /résultat exact/);
});

test('a tag click interrupted by navigation is not repeated after a reload', async () => {
    const attempted = [];
    const confirmed = new Set(['Chute']);
    let browser;
    const visible = { getBoundingClientRect: () => ({ width: 10, height: 10 }) };
    const names = ['Chute', 'Alcool', 'HTA', 'Tabac', 'DT2'];
    const rows = names.map(name => ({
        querySelector(selector) {
            if (selector.includes('LinkButtonGlossaireTitre')) return { textContent: name };
            if (!selector.includes('LinkButtonAffecterEtiquette')) return null;
            return { ...visible, click() {
                attempted.push(name);
                if (name === 'Alcool') browser.location.search = '?PatDk=1002';
                else confirmed.add(name);
            } };
        },
    }));
    const grid = {
        ...visible, querySelectorAll: () => rows, contains: () => false,
    };
    const fixtures = {
        querySelector: selector => selector.includes('GlossairesGrid') ? grid : null,
        querySelectorAll: selector => selector.includes('Etiquette')
            ? [...confirmed].map(name => ({ ...visible, textContent: name })) : [],
    };
    browser = loadBridge({ fixtures });
    const pending = job('tagging');
    browser.writePendingConnectorJob(pending);
    await assert.rejects(browser.resumeConnectorTags(pending, names), { name: 'Error' });
    assert.deepEqual(attempted, ['Alcool']);
    assert.equal(browser.readPendingConnectorJob().tagStates[1], 'attempted');

    browser = loadBridge({ fixtures, localStorage: browser.localStorage, sessionStorage: browser.sessionStorage });
    assert.equal(await browser.resumeConnectorTags(pending, names), true);
    assert.deepEqual(attempted, ['Alcool', 'HTA', 'Tabac', 'DT2']);
    assert.equal(browser.readPendingConnectorJob().tagsToCheck, 1);
    assert.equal(browser.readPendingConnectorJob().phase, 'ready_to_save');
});

test('a save is confirmed only for the current patient with the note visible on the home page', async () => {
    for (const [text, alreadyVisible, expected] of [
        [note, false, 'saved'],
        ['Autre note fictive', false, 'save_unconfirmed'],
        [note, true, 'save_unconfirmed'],
    ]) {
        const statuses = [];
        const browser = loadBridge({
            href: home,
            fixtures: { bodyText: text, request: (_method, _url, body) => { statuses.push(body.status); } },
        });
        const pending = job('saving', {
            saveRequestedAt: Date.now() - 30000,
            homeAlreadyShowsNote: alreadyVisible,
        });
        browser.writePendingConnectorJob(pending);
        browser.location.search = '?PatDk=1002';
        await assert.rejects(browser.checkConnectorSave(pending, request));
        assert.equal(statuses.length, 0);
        browser.location.search = '?PatDk=1001';
        await browser.checkConnectorSave(pending, request);
        assert.deepEqual(statuses, [expected]);
        assert.equal(browser.readPendingConnectorJob()?.phase, expected === 'saved' ? undefined : 'save_unconfirmed');
    }
});

test('a context worker reads the same patient in the background and closes', async () => {
    const shared = storage();
    const posted = [];
    let closed = false;
    const href = 'https://secure.weda.fr/VitalZen/FSE.aspx?PatDk=1001';
    const browser = loadBridge({
        href,
        localStorage: shared,
        fixtures: {
            openInTab(url, options) {
                assert.equal(options.active, false);
                assert.equal(new URL(url).searchParams.get('PatDk'), '1001');
                const worker = loadBridge({
                    href: url,
                    localStorage: shared,
                    fixtures: {
                        bodyText: 'Historique fictif du dossier',
                        request: (method, path, body) => { posted.push({ method, path, body }); },
                        close: () => { closed = true; },
                    },
                });
                void worker.runContextWorker(worker.contextWorkerId);
                return { close() {} };
            },
        },
    });
    await browser.sendContext({ skipDelay: true, connectorJobId: 'dictation-a', contextRequestId: 'collection-a' });
    assert.equal(browser.location.href, href);
    assert.equal(posted[0].path, '/weda/context');
    assert.equal(posted[0].body.patient_id, '1001');
    assert.equal(posted[0].body.connector_context_request_id, 'collection-a');
    assert.equal(closed, true);
    assert.ok(!shared.contents().includes('Historique fictif'));
});

test('manual delayed context reads the patient when collection begins', async () => {
    const posted = [];
    let resolveSettings;
    const settings = new Promise(resolve => { resolveSettings = resolve; });
    const shared = storage();
    const browser = loadBridge({
        href: home,
        localStorage: shared,
        fixtures: {
            request: () => settings,
            openInTab(url) {
                assert.equal(new URL(url).searchParams.get('PatDk'), '1002');
                const worker = loadBridge({
                    href: url, localStorage: shared,
                    fixtures: {
                        bodyText: 'Historique fictif B',
                        request(_method, _url, body) { posted.push(body); },
                    },
                });
                void worker.runContextWorker(worker.contextWorkerId);
                return { close() {} };
            },
        },
    });
    const collection = browser.sendContext({ background: true });
    browser.location.href = home.replace('1001', '1002');
    resolveSettings({ settings: { context_capture_delay_seconds: 0 } });
    await collection;
    assert.equal(posted.length, 1);
    assert.equal(posted[0].patient_id, '1002');
    assert.match(posted[0].visible_text, /Historique fictif B/);
});

test('stop recovers the recording after a reload and never transfers from a different patient', async () => {
    const calls = [];
    const opened = [];
    const browser = loadBridge({
        href: home.replace('1001', '1002'),
        fixtures: {
            request(method, url, body) {
                calls.push({ method, url, body });
                const status = !body ? 'recording' : body.stop_only ? 'recording_stopped' : 'stopping';
                return { job: { id: 'dictation-a', patient_id: '1001', status } };
            },
            openInTab(url) { opened.push(url); return { close() {} }; },
        },
    });
    await browser.stopConnectorWorkflow();
    assert.deepEqual(calls.map(call => call.url), ['/connector/status', '/connector/stop']);
    assert.equal(calls[1].body.job_id, 'dictation-a');
    assert.equal(calls[1].body.patient_id, '1002');
    assert.equal(calls[1].body.stop_only, true);
    assert.equal(calls[1].body.collect_after_stop, false);
    assert.equal(browser.readPendingConnectorJob().phase, 'recording_stopped');
    assert.match(browser.messages.at(-1), /Micro arrêté/);
    assert.equal(opened.length, 0);

    browser.location.href = home;
    await browser.stopConnectorWorkflow();
    assert.equal(calls[2].body.patient_id, '1001');
    assert.equal(calls[2].body.stop_only, false);
    assert.equal(calls[2].body.collect_after_stop, true);
    assert.equal(opened.length, 1);
    assert.equal(new URL(opened[0]).searchParams.get('PatDk'), '1001');
});

test('one background tab takes over from the FSE and reads the context itself', async () => {
    const fse = 'https://secure.weda.fr/VitalZen/FSE.aspx?PatDk=1001';
    const originCalls = [];
    const workerCalls = [];
    const opened = [];
    const origin = loadBridge({
        href: fse,
        fixtures: {
            request(method, url, body) {
                originCalls.push({ method, url, body });
                if (url === '/connector/stop') {
                    return { job: {
                        id: 'dictation-a', patient_id: '1001', status: 'stopping', context_request_id: 'collection-a',
                    } };
                }
                assert.fail('Unexpected request from the original tab: ' + url);
            },
            openInTab(url, options) {
                opened.push({ url, options });
                return { close() {} };
            },
        },
    });
    origin.writePendingConnectorJob(job('recording', { requestId: undefined }));
    await origin.stopConnectorWorkflow();
    await origin.stopConnectorWorkflow();
    assert.equal(opened.length, 1);
    assert.equal(opened[0].options.active, false);
    assert.equal(new URL(opened[0].url).pathname, new URL(home).pathname);
    assert.equal(new URL(opened[0].url).searchParams.get('PatDk'), '1001');
    assert.equal(originCalls[0].url, '/connector/stop');
    assert.equal(originCalls[0].body.job_id, 'dictation-a');
    assert.equal(origin.location.href, fse);
    await origin.continueConnectorPendingJob();
    assert.equal(originCalls.length, 1);

    const worker = loadBridge({
        href: opened[0].url,
        localStorage: origin.localStorage,
        fixtures: {
            bodyText: 'Historique fictif dans l’onglet de travail.',
            request(method, url, body) {
                workerCalls.push({ method, url, body });
                if (url === '/weda/context') return { ok: true };
                return { job: { status: 'generating' } };
            },
        },
    });
    await worker.continueConnectorPendingJob();
    await worker.continueConnectorPendingJob();
    const collections = workerCalls.filter(call => call.url === '/weda/context');
    assert.equal(collections.length, 1);
    assert.equal(collections[0].body.patient_id, '1001');
    assert.equal(collections[0].body.connector_context_request_id, 'collection-a');
    assert.equal(origin.readPendingConnectorJob().transferWorkerReady, true);
    assert.equal(worker.location.hash, '');
});

test('the transfer survives reload and closes only after a verified save', async () => {
    for (const [visibleText, expectedPhase] of [[note, 'saved'], ['Historique sans la note', 'save_unconfirmed']]) {
        let closed = false;
        const statuses = [];
        const origin = loadBridge();
        const workerUrl = home + '#DRFLOW_WEDA_TRANSFER=transfer-a';
        const boot = loadBridge({ href: workerUrl, localStorage: origin.localStorage });
        origin.writePendingConnectorJob(job('saving', {
            transferWorkerId: 'transfer-a', saveRequestedAt: Date.now() - 30000,
        }));
        const worker = loadBridge({
            href: home,
            localStorage: origin.localStorage,
            sessionStorage: boot.sessionStorage,
            fixtures: {
                bodyText: visibleText,
                request(_method, url, body) {
                    if (url === '/weda/import-status') { statuses.push(body.status); return { ok: true }; }
                    return { request };
                },
                close() { closed = true; },
            },
        });
        assert.equal(worker.transferWorkerId, 'transfer-a');
        await worker.continueConnectorPendingJob();
        assert.deepEqual(statuses, [expectedPhase]);
        assert.equal(worker.readPendingConnectorJob().phase, expectedPhase);
        assert.equal(closed, expectedPhase === 'saved');
    }
});

test('a dedicated tab on another patient pauses the transfer before any write', async () => {
    let closed = false;
    const worker = loadBridge({
        href: home.replace('1001', '1002') + '#DRFLOW_WEDA_TRANSFER=transfer-a',
        fixtures: { request: () => assert.fail('No request allowed'), close: () => { closed = true; } },
    });
    worker.writePendingConnectorJob(job('waiting_result', { transferWorkerId: 'transfer-a' }));
    await worker.continueConnectorPendingJob();
    assert.equal(worker.readPendingConnectorJob().phase, 'manual_review');
    assert.equal(closed, false);
});
