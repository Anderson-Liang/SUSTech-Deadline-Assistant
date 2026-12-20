(() => {
    const { origin, isCalendarPage, calendarRequest, captureRows } = globalThis.sustechDeadlineCalendar;
    if (!isCalendarPage(location.href) || Array.from(location.ancestorOrigins).some(parent => parent !== origin)) return;

    const maxRequests = 32;
    const maxBytes = 2_000_000;
    const observed = new Set();
    let latestRequest;
    let queue = Promise.resolve();

    async function send(message) {
        try {
            await chrome.runtime.sendMessage(message);
        } catch {
            // A reloaded or removed extension cannot receive messages from this document.
        }
    }

    async function readCalendar(url) {
        const response = await fetch(url, {
            credentials: 'same-origin',
            redirect: 'error',
            cache: 'no-store',
            headers: { Accept: 'application/json', 'X-Requested-With': 'XMLHttpRequest' },
            signal: AbortSignal.timeout(10000),
        });
        if (!response.ok || !response.body || !/\bjson\b/iu.test(response.headers.get('Content-Type') ?? '')) {
            await send({ type: 'calendar-unavailable' });
            return;
        }

        const decoder = new TextDecoder('utf-8', { fatal: true });
        let bytes = 0;
        let json = '';
        for await (const chunk of response.body) {
            bytes += chunk.byteLength;
            if (bytes > maxBytes) throw new Error('Calendar response is too large');
            json += decoder.decode(chunk, { stream: true });
        }
        const rows = captureRows(JSON.parse(json + decoder.decode()));
        await send(rows.length ? { type: 'capture', rows } : { type: 'calendar-empty' });
    }

    function collect(url) {
        queue = queue.then(() => readCalendar(url)).catch(() => send({ type: 'calendar-unavailable' }));
    }

    function observe(entries) {
        for (const entry of entries) {
            const url = calendarRequest(entry);
            if (!url || observed.has(url) || observed.size >= maxRequests) continue;
            observed.add(url);
            latestRequest = url;
            collect(url);
        }
    }

    function retry() {
        if (latestRequest) collect(latestRequest);
        else void send({ type: 'calendar-unavailable' });
    }

    chrome.runtime.onMessage.addListener((message, sender, respond) => {
        if (sender.id !== chrome.runtime.id || message?.type !== 'retry-calendar') return;
        retry();
        respond({ accepted: true });
    });
    addEventListener('pageshow', event => {
        if (event.persisted) retry();
    });

    void send({ type: 'calendar-ready' });
    const observer = new PerformanceObserver(list => observe(list.getEntries()));
    observer.observe({ entryTypes: ['resource'] });
    observe(performance.getEntriesByType('resource'));
})();
