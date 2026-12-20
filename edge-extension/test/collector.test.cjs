const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const root = join(__dirname, '..');
const calendar = 'https://bb.sustech.edu.cn/webapps/calendar/viewPersonal';
const embeddedCalendar = 'https://bb.sustech.edu.cn/webapps/calendar/viewMyBb?globalNavigation=false';
const endpoint = 'https://bb.sustech.edu.cn/webapps/calendar/calendarData/selectedCalendarEvents?start=1796112000';
const stable = '_blackboard.platform.gradebook2.GradableItem-_123_1@bbapps10';

function run(context, file) {
    const source = readFileSync(join(root, file), 'utf8');
    return vm.runInContext(source, context, { filename: file });
}

function collector() {
    const context = vm.createContext({ URL });
    run(context, 'calendar.js');
    return context.sustechDeadlineCalendar;
}

function plain(value) {
    return JSON.parse(JSON.stringify(value));
}

test('only normal same-origin calendar page and calendar event requests qualify', () => {
    const api = collector();
    assert.equal(api.isCalendarPage(`${calendar}?mode=personal`), true);
    assert.equal(api.isCalendarPage('https://bb.sustech.edu.cn/webapps/login/'), false);
    assert.equal(api.isCalendarPage('https://example.com/webapps/calendar/viewPersonal'), false);
    assert.equal(api.calendarRequest({ name: endpoint, initiatorType: 'xmlhttprequest' }), endpoint);
    assert.equal(api.calendarRequest({ name: endpoint, initiatorType: 'img' }), null);
    assert.equal(api.calendarRequest({ name: 'https://bb.sustech.edu.cn/webapps/calendar/ical/secret.ics', initiatorType: 'fetch' }), null);
    assert.equal(api.calendarRequest({ name: endpoint.replace('bb.sustech.edu.cn', 'bb.sustech.edu.cn.example.com'), initiatorType: 'fetch' }), null);
});

test('the global Blackboard calendar iframe matches the manifest and collector', () => {
    const manifest = JSON.parse(readFileSync(join(root, 'manifest.json'), 'utf8'));
    const script = manifest.content_scripts.find(entry => entry.js.includes('content.js'));
    assert.equal(script.all_frames, true);
    assert.ok(script.matches.some(pattern => embeddedCalendar.startsWith(pattern.slice(0, -1))));
    assert.equal(collector().isCalendarPage(embeddedCalendar), true);
});

test('only source gradebook IDs and the corresponding course label enter the message', () => {
    const api = collector();
    const rows = api.captureRows([
        { id: `20261201T020101Z-${stable}`, courseName: ' DEMO201B  示例力学 ', title: 'Homework', start: '2026-12-07', description: 'private' },
        { id: '_77_1', itemSourceId: '_124_1', eventType: 'GradebookColumn', calendarName: 'CS304 软件工程', title: 'Homework' },
        { id: '_125_1', calendarName: 'Personal', type: 'Personal', title: 'Assignment' },
        { id: '_126_1', calendarName: 'CS304 软件工程', eventType: 'Course', title: 'Assignment' },
        { id: '_127_1', calendarName: 'CS304 软件工程', title: 'Homework' },
        { id: stable, calendarName: 'DEMO201B 示例力学' },
        { id: '_blackboard.platform.gradebook2.GradableItem-_128_1', calendarName: 'DEMO201B 示例力学' },
        { id: '_129_1', eventType: 'GradebookColumn', calendarName: 'CS304 软件工程', courseName: 'DEMO201B 示例力学' },
    ]);
    assert.deepEqual(plain(rows), [
        { id: stable, course: 'DEMO201B 示例力学' },
        { id: '_124_1', course: 'CS304 软件工程' },
        { id: '_128_1', course: 'DEMO201B 示例力学' },
    ]);
});

test('loading a calendar collects automatically and an observed replay is deduplicated', async () => {
    const entries = [{ name: endpoint, initiatorType: 'xmlhttprequest' }];
    const requests = [];
    const messages = [];
    let observer;
    const context = vm.createContext({
        URL, AbortSignal, TextDecoder,
        location: { href: embeddedCalendar, ancestorOrigins: ['https://bb.sustech.edu.cn'] },
        PerformanceObserver: class {
            constructor(callback) { observer = callback; }
            observe() {}
        },
        performance: { getEntriesByType: () => entries },
        async fetch(url, options) {
            requests.push({ url, options });
            return new Response(JSON.stringify([{ id: stable, courseName: 'DEMO201B 示例力学' }]), {
                headers: { 'Content-Type': 'application/json' },
            });
        },
        chrome: { runtime: {
            onMessage: { addListener() {} },
            async sendMessage(message) { messages.push(plain(message)); },
        } },
        addEventListener() {},
    });
    run(context, 'calendar.js');
    run(context, 'content.js');
    observer({ getEntries: () => entries });
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(requests.length, 1);
    assert.equal(requests[0].url, endpoint);
    assert.equal(requests[0].options.credentials, 'same-origin');
    assert.equal(requests[0].options.redirect, 'error');
    assert.deepEqual(messages.filter(message => message.type === 'capture'), [
        { type: 'capture', rows: [{ id: stable, course: 'DEMO201B 示例力学' }] },
    ]);
});

test('the worker relays only narrow capture rows from the Blackboard Calendar', async () => {
    const native = [];
    const titles = [];
    let receive;
    const context = vm.createContext({
        URL,
        importScripts(file) { run(context, file); },
        chrome: {
            runtime: {
                id: 'test-id',
                onMessage: { addListener(callback) { receive = callback; } },
                async sendNativeMessage(...args) {
                    native.push(plain(args));
                    return { ok: true, matched: 1, covered: 3, upcoming: 6, publish: 'disabled' };
                },
            },
            action: {
                setBadgeText() {}, setBadgeBackgroundColor() {}, setTitle({ title }) { titles.push(title); },
                onClicked: { addListener() {} },
            },
        },
    });
    run(context, 'background.js');
    const message = { type: 'capture', rows: [{ id: stable, course: 'DEMO201B 示例力学' }] };
    const sender = { id: 'test-id', url: calendar, origin: 'https://bb.sustech.edu.cn', tab: { id: 1 } };
    receive(message, { ...sender, url: 'https://example.com' }, () => {});
    receive({ ...message, rows: [{ ...message.rows[0], title: 'private' }] }, sender, () => {});
    const result = await new Promise(resolve => receive(message, sender, resolve));
    assert.deepEqual(plain(result), { ok: true });
    assert.deepEqual(native, [['edu.sustech.ddl_assistant', { version: 1, rows: message.rows }]]);
    assert.match(titles.at(-1), /待交覆盖 3\/6 项/u);
});
