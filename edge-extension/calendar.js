(() => {
    const origin = 'https://bb.sustech.edu.cn';
    const pagePath = /^\/webapps\/calendar\/(?:viewPersonal|viewCourse|viewMyBb)\/?$/u;
    const dataPath = /^\/webapps\/calendar\/calendarData\/(?:selectedCalendarEvents|calendarEvents|events)\/?$/u;
    const rawGradeId = /^_\d{1,18}_\d{1,10}$/u;
    const typedGradeId = /^(?:\d{8}T\d{6}Z-)?(_blackboard\.platform\.gradebook2\.GradableItem-(_\d{1,18}_\d{1,10})(?:@bbapps(\d{1,10}))?)$/u;
    const gradeTypes = new Set(['gradebookcolumn', 'gradebookitem', 'gradableitem', 'gradebook']);
    // Keep even 200-character UTF-8 labels within the native host's 512 KB message cap.
    const maxRows = 700;

    function sameOrigin(value) {
        try {
            const url = new URL(value);
            return url.origin === origin && !url.username && !url.password ? url : null;
        } catch {
            return null;
        }
    }

    function isCalendarPage(value) {
        const url = sameOrigin(value);
        return url !== null && pagePath.test(url.pathname);
    }

    function calendarRequest(entry) {
        if (entry.initiatorType !== 'xmlhttprequest' && entry.initiatorType !== 'fetch') return null;
        const url = sameOrigin(entry.name);
        return url && !url.hash && url.href.length <= 4096 && dataPath.test(url.pathname) ? url.href : null;
    }

    function courseLabel(value) {
        if (typeof value !== 'string') return '';
        const label = value.trim().replace(/\s+/gu, ' ');
        return label.length <= 200 && !/[\x00-\x1f\x7f]/u.test(label) ? label : '';
    }

    function gradeId(item) {
        const ids = [item.itemSourceId, item.id].filter(value => typeof value === 'string');
        const typed = ids.map(id => typedGradeId.exec(id)).filter(Boolean);
        if (typed.length) {
            const full = new Set(typed.filter(match => match[3]).map(match => match[1]));
            const items = new Set(typed.map(match => match[2]));
            if (full.size > 1 || items.size > 1) return null;
            return full.values().next().value ?? typed[0][2];
        }
        const type = item.eventType ?? item.type;
        if (typeof type !== 'string' || !gradeTypes.has(type.toLowerCase().replace(/[-_ ]/gu, ''))) return null;
        return ids.find(id => rawGradeId.test(id)) ?? null;
    }

    function captureRows(data) {
        const events = Array.isArray(data) ? data : data?.events ?? data?.results;
        if (!Array.isArray(events)) throw new Error('Unexpected calendar response');
        const rows = new Map();
        for (const event of events) {
            if (!event || typeof event !== 'object') continue;
            const id = gradeId(event);
            const name = courseLabel(event.courseName);
            const calendar = courseLabel(event.calendarName);
            const course = name || calendar;
            if (!id || !course || (name && calendar && name !== calendar)) continue;
            const row = { id, course };
            rows.set(JSON.stringify(row), row);
            if (rows.size > maxRows) throw new Error('Too many calendar rows');
        }
        return [...rows.values()];
    }

    function validateRows(rows) {
        return Array.isArray(rows) && rows.length > 0 && rows.length <= maxRows && rows.every(row => {
            if (!row || typeof row !== 'object' || Object.keys(row).length !== 2 || typeof row.id !== 'string') return false;
            return (rawGradeId.test(row.id) || Boolean(typedGradeId.exec(row.id)?.[3])) &&
                Boolean(row.course) && row.course === courseLabel(row.course);
        });
    }

    globalThis.sustechDeadlineCalendar = { origin, isCalendarPage, calendarRequest, captureRows, validateRows };
})();
