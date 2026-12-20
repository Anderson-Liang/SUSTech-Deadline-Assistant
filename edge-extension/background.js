importScripts('calendar.js');

const { origin, isCalendarPage, validateRows } = globalThis.sustechDeadlineCalendar;
const host = 'edu.sustech.ddl_assistant';

function status(tabId, badge, title, color = '#136b4b') {
    void Promise.allSettled([
        chrome.action.setBadgeText({ tabId, text: badge }),
        chrome.action.setBadgeBackgroundColor({ tabId, color }),
        chrome.action.setTitle({ tabId, title }),
    ]);
}

async function relay(tabId, rows) {
    let result;
    try {
        result = await chrome.runtime.sendNativeMessage(host, { version: 1, rows });
    } catch {
        status(tabId, '!', '无法启动本地 Python。请检查 Native Messaging 安装后重试。', '#b3261e');
        return { ok: false };
    }
    if (result?.ok !== true) {
        status(tabId, '!', '本地 Python 未能验证科目。请检查配置和 ICS 后重试。', '#b3261e');
        return { ok: false };
    }
    if (result.publish === 'failed') {
        status(tabId, '!', '科目已在本机验证，私有仓库更新失败。点击重试。', '#b3261e');
        return { ok: false };
    }
    const matched = Number.isInteger(result.matched) && result.matched >= 0 ? result.matched : 0;
    const saved = Number.isInteger(result.saved) && result.saved >= 0 ? result.saved : 0;
    const conflicts = Number.isInteger(result.conflicts) && result.conflicts >= 0 ? result.conflicts : 0;
    const coverage = Number.isInteger(result.covered) && Number.isInteger(result.upcoming)
        ? `待交覆盖 ${result.covered}/${result.upcoming} 项。` : '';
    const publishing = {
        disabled: '仅本机预演',
        unchanged: '私有仓库已是最新',
        published: '私有仓库已更新',
    }[result.publish] ?? '已处理';
    status(tabId, conflicts ? '!' : matched ? String(matched) : '0',
        `本次匹配 ${matched} 项，新增 ${saved} 项，冲突 ${conflicts} 项。${coverage}${publishing}。`,
        conflicts ? '#935600' : '#136b4b');
    return { ok: true };
}

chrome.runtime.onMessage.addListener((message, sender, respond) => {
    const tabId = sender.tab?.id;
    if (sender.id !== chrome.runtime.id || sender.origin !== origin || !isCalendarPage(sender.url) || typeof tabId !== 'number') return;

    if (message?.type === 'capture' && validateRows(message.rows)) {
        void relay(tabId, message.rows).then(respond);
        return true;
    }
    if (message?.type === 'calendar-ready') {
        status(tabId, '…', '正在等待 Blackboard 日历加载。');
    } else if (message?.type === 'calendar-empty') {
        status(tabId, '0', '此日历范围没有带科目名称的可核对作业。');
    } else if (message?.type === 'calendar-unavailable') {
        status(tabId, '!', '未读取到日历数据。确认已登录后刷新日历，再点击重试。', '#935600');
    }
});

chrome.action.onClicked.addListener(async tab => {
    if (typeof tab.id !== 'number') return;
    try {
        await chrome.tabs.sendMessage(tab.id, { type: 'retry-calendar' });
    } catch {
        status(tab.id, '', '打开南科大 Blackboard 日历后会自动采集。');
    }
});
