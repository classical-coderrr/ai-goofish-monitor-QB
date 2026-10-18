const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const test = require('node:test');

function element(value = '') {
    let content = '';
    let contentIsHtml = false;
    const safe = text => text.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
    const node = {
        value, checked: true, clientHeight: 0, scrollTop: 0, children: [], style: {}, className: '',
        htmlWrites: 0,
        get scrollHeight() { return this.children.length * 20; },
        get childElementCount() { return this.children.length; },
        get firstElementChild() { return this.children[0] || null; },
        get innerHTML() { return (contentIsHtml ? content : safe(content)) + this.children.map(child => `<span class="${child.className}">${safe(child.textContent)}</span>`).join(''); },
        set innerHTML(value) { this.htmlWrites += 1; content = value; contentIsHtml = true; this.children = []; },
        get textContent() { return (contentIsHtml ? content.replace(/<[^>]*>/g, '') : content) + this.children.map(child => child.textContent).join(''); },
        set textContent(value) { content = value; contentIsHtml = false; this.children = []; },
        replaceChildren() { this.children = []; content = ''; },
        remove() { if (this.parent) this.parent.children.splice(this.parent.children.indexOf(this), 1); },
        listeners: {},
        addEventListener(name, callback) {
            (this.listeners[name] ||= []).push(callback);
        },
        appendChild(child) { this.children.push(child); child.parent = this; },
        async fire(name) {
            for (const callback of this.listeners[name] || []) await callback();
        }
    };
    return node;
}

function harness(respond, tasks = async () => []) {
    const elements = Object.fromEntries([
        'log-content-container', 'refresh-logs-btn', 'auto-refresh-logs-checkbox',
        'clear-logs-btn', 'log-task-filter', 'log-display-limit', 'log-file-selector',
        'log-level-filter', 'export-logs-btn', 'log-display-notice'
    ].map(id => [id, element()]));
    elements['log-display-limit'].value = '100';
    elements['log-file-selector'].value = 'fetcher';
    const calls = [];
    const pending = new Map();
    const notices = [];
    let nextTimer = 0;
    let interval;
    let intervalId = 0;
    let now = 0;
    const events = () => {
        const listeners = new Map();
        return {
            addEventListener(name, callback) { if (!listeners.has(name)) listeners.set(name, new Set()); listeners.get(name).add(callback); },
            removeEventListener(name, callback) { listeners.get(name)?.delete(callback); },
            async fire(name) { for (const callback of listeners.get(name) || []) await callback(); await settle(); },
            count(name) { return listeners.get(name)?.size || 0; }
        };
    };
    const doc = { ...events(), hidden: false, getElementById: id => elements[id], createElement: () => element() };
    const win = events();
    const context = vm.createContext({
        document: doc, window: win, AbortController, Date: { now: () => now },
        console, URLSearchParams, logRefreshInterval: null,
        Notification: {
            info: text => notices.push(text), error: text => notices.push(text),
            confirm: async () => ({ isConfirmed: true })
        },
        fetchTasks: tasks, clearLogs: async () => true,
        fetchLogs: (...args) => { calls.push(args); return respond(...args); },
        setInterval: callback => { interval = callback; return ++intervalId; },
        clearInterval(id) { if (id === intervalId) interval = null; },
        setTimeout: callback => { pending.set(++nextTimer, callback); return nextTimer; },
        clearTimeout: id => pending.delete(id)
    });
    for (const file of ['templates.js', 'logs_view.js']) {
        vm.runInContext(fs.readFileSync(path.join(__dirname, '../static/js/modules', file), 'utf8'), context);
    }
    return {
        elements, calls, notices, context, document: doc, window: win,
        advance: millis => { now += millis; },
        dispose: () => context.deactivateLogsView(),
        init: () => context.initializeLogsView(), tick: () => interval?.(),
        async backlog() {
            const entries = [...pending.entries()];
            pending.clear();
            for (const [, callback] of entries) await callback();
        }
    };
}

const page = (content, cursor, more = false) => ({
    new_content: content, next_cursor: cursor, new_pos: Number(cursor) || 0, has_more: more
});
const settle = async () => { for (let i = 0; i < 10; i++) await Promise.resolve(); };

test('得物诊断日志出现在现有下拉框', () => {
    const ui = harness(async () => page('', '0'));
    const html = ui.context.templates.logs();
    assert.match(html, /<option value="dewu_diagnostic">得物诊断日志<\/option>/);
    assert.match(html, /<option value="detail">详细日志<\/option>/);
});

test('详细日志沿用任务筛选、游标续读和清空入口', async () => {
    const replies = [page('普通日志', '1'), page('详细首批', '2'), page('详细续读', '3'), page('已清空', '4')];
    const ui = harness(async () => replies.shift());
    await ui.init();
    ui.elements['log-file-selector'].value = 'detail';
    ui.elements['log-task-filter'].value = '耐克';
    await ui.elements['log-file-selector'].fire('change');
    assert.equal(ui.calls[1][3], 'detail');
    assert.equal(ui.calls[1][1], '耐克');
    assert.equal(ui.calls[1][6], true);
    await ui.tick();
    assert.equal(ui.calls[2][5], '2');
    assert.match(ui.elements['log-content-container'].innerHTML, /详细首批.*详细续读/);
    await ui.elements['clear-logs-btn'].fire('click');
    assert.equal(ui.calls[3][3], 'detail');
    assert.equal(ui.calls[3][5], null);
});

test('首次取最近100行，新增150行按100加50连续追加', async () => {
    const replies = [page('初始', '1'), page('新增前100', '2', true), page('新增剩余50', '3')];
    const ui = harness(async () => replies.shift() || page('刷新后', '4'));
    await ui.init();
    assert.equal(ui.calls[0][6], true);
    await ui.tick();
    await ui.backlog();
    assert.equal(ui.calls[1][5], '1');
    assert.equal(ui.calls[2][5], '2');
    assert.equal(ui.calls[1][2], 100);
    assert.match(ui.elements['log-content-container'].innerHTML, /初始.*新增前100.*新增剩余50/);
    assert.equal(ui.elements['refresh-logs-btn'].listeners.click.length, 1);
    await ui.elements['refresh-logs-btn'].fire('click');
});

test('切换筛选时废弃在途结果，最多一个请求执行', async () => {
    let resolveOld;
    let invocation = 0;
    const ui = harness(async () => {
        invocation += 1;
        if (invocation === 1) return page('原始', '1');
        if (invocation === 2) return new Promise(resolve => { resolveOld = resolve; });
        return page('新筛选结果', '3');
    });
    await ui.init();
    const active = ui.tick();
    ui.elements['log-task-filter'].value = '任务乙';
    await ui.elements['log-task-filter'].fire('change');
    await ui.tick();
    assert.equal(ui.calls.length, 2);
    resolveOld(page('不应出现的旧结果', '2'));
    await active;
    await settle();
    assert.equal(ui.calls.length, 3);
    assert.equal(ui.calls[2][1], '任务乙');
    assert.equal(ui.calls[2][6], true);
    assert.doesNotMatch(ui.elements['log-content-container'].innerHTML, /不应出现/);
    assert.match(ui.elements['log-content-container'].innerHTML, /新筛选结果/);
});

test('首次请求失败后仍从最近记录重试，清空后重置游标', async () => {
    const replies = [
        { failed: true, new_content: '合成读取失败' }, page('重试成功', '1'), page('清空后的记录', '2')
    ];
    const ui = harness(async () => replies.shift());
    await ui.init();
    await ui.tick();
    assert.equal(ui.calls[1][6], true);
    await ui.elements['clear-logs-btn'].fire('click');
    assert.equal(ui.calls[2][5], null);
    assert.equal(ui.calls[2][6], true);
});

test('读取范围变化时显示提示，失败不回退已有游标', async () => {
    const replies = [page('初始', '1'), { failed: true, new_content: '合成失败' },
        { ...page('保留的记录', '2'), reset_reason: 'history_unavailable' }];
    const ui = harness(async () => replies.shift());
    await ui.init();
    await ui.tick();
    await ui.tick();
    assert.equal(ui.calls[1][5], '1');
    assert.equal(ui.calls[2][5], '1');
    assert.ok(ui.notices.some(message => message.includes('轮转保留范围')));
});

test('暂停自动刷新会停止积压读取，离开页面后不再发起请求', async () => {
    const replies = [page('初始', '1'), page('积压前100行', '2', true)];
    const ui = harness(async () => replies.shift());
    await ui.init();
    await ui.tick();
    ui.elements['auto-refresh-logs-checkbox'].checked = false;
    await ui.elements['auto-refresh-logs-checkbox'].fire('change');
    await ui.backlog();
    assert.equal(ui.calls.length, 2);
    ui.elements['log-content-container'].isConnected = false;
    await ui.tick();
    assert.equal(ui.calls.length, 2);
});

test('新增150条仍逐批读取，页面只留最后100条', async () => {
    const lines = Array.from({length: 150}, (_, i) => `合成-${i + 1}`);
    const replies = [page('初始', '0'), page(lines.slice(0, 100).join('\n'), '100', true), page(lines.slice(100).join('\n'), '150')];
    const ui = harness(async () => replies.shift());
    await ui.init();
    await ui.tick();
    await ui.backlog();
    const node = ui.elements['log-content-container'];
    assert.equal(node.childElementCount, 100);
    assert.equal(node.children[0].textContent, '合成-51');
    assert.equal(node.children.at(-1).textContent, '合成-150');
    assert.deepEqual(ui.calls.map(call => call[5]), [null, '0', '100']);
    assert.equal(node.htmlWrites, 0);
});

test('连续十万条日志保持节点上限，追加不重建已有节点', async () => {
    let sequence = 0;
    const ui = harness(async () => {
        const lines = Array.from({length: 100}, () => `[INFO] 合成-${++sequence}`);
        return page(lines.join('\n'), String(sequence));
    });
    await ui.init();
    ui.elements['log-display-limit'].value = '1000';
    await ui.elements['log-display-limit'].fire('change');
    const node = ui.elements['log-content-container'];
    const retained = node.children[0];
    await ui.tick();
    assert.equal(node.children[0], retained);
    while (sequence < 100000) {
        await ui.tick();
        assert.ok(node.childElementCount <= 1000);
    }
    assert.equal(node.childElementCount, 1000);
    assert.equal(node.children.at(-1).textContent, '[INFO] 合成-100000');
    assert.equal(node.htmlWrites, 0);
    assert.match(ui.elements['log-display-notice'].textContent, /最近 1000 条/);
});

test('自动清理使游标失效时废弃返回批次，并重新读取最近记录', async () => {
    const replies = [page('旧页面', '1'), {...page('不能重复追加', '2'), reset_reason: 'auto_pruned'}, page('清理后摘要', '3')];
    const ui = harness(async () => replies.shift());
    await ui.init();
    await ui.tick();
    await settle();
    assert.equal(ui.calls[2][5], null);
    assert.equal(ui.calls[2][6], true);
    assert.doesNotMatch(ui.elements['log-content-container'].textContent, /旧页面|不能重复追加/);
    assert.match(ui.elements['log-content-container'].textContent, /清理后摘要/);
    assert.ok(ui.notices.some(message => message.includes('正常过程日志已自动清理')));
});

test('等级、异常续行和HTML文本安全保留', async () => {
    const replies = [page('[ERROR] 合成错误\nTraceback:', '1'), page('  <script>合成异常</script>', '2')];
    const ui = harness(async () => replies.shift());
    await ui.init();
    await ui.tick();
    const nodes = ui.elements['log-content-container'].children;
    assert.ok(nodes.every(node => node.className.includes('log-level-error')));
    assert.equal(nodes[2].textContent, '  <script>合成异常</script>');
    assert.doesNotMatch(ui.elements['log-content-container'].innerHTML, /<script>/);
});

test('四种条数同时控制请求和页面上限，向上查看不强制回到底部', async () => {
    let sequence = 0;
    const ui = harness(async (_pos, _task, limit) => page(
        Array.from({length: limit}, () => `[WARNING] 行-${++sequence}`).join('\n'), String(sequence)));
    await ui.init();
    const container = ui.elements['log-content-container'];
    for (const limit of [100, 200, 500, 1000]) {
        ui.elements['log-display-limit'].value = String(limit);
        await ui.elements['log-display-limit'].fire('change');
        assert.equal(ui.calls.at(-1)[2], limit);
        assert.equal(container.childElementCount, limit);
        container.clientHeight = 200;
        container.scrollTop = 300;
        await ui.tick();
        assert.equal(container.childElementCount, limit);
        assert.equal(container.scrollTop, 0); // 原阅读行已被限量淘汰，停在最早保留行。
        assert.ok(container.children.every(node => node.className.includes('log-level-warning')));
    }
});

test('后台一小时不轮询，回来只读取最近日志，不追赶旧游标', async () => {
    const replies = [page('一小时前', '1'), page('现在的最近100条', '3600')];
    const ui = harness(async () => replies.shift());
    await ui.init();
    ui.document.hidden = true;
    await ui.document.fire('visibilitychange');
    ui.advance(3600000);
    await ui.tick();
    await ui.backlog();
    assert.equal(ui.calls.length, 1);
    ui.document.hidden = false;
    await ui.document.fire('visibilitychange');
    assert.equal(ui.calls.length, 2);
    assert.equal(ui.calls[1][5], null);
    assert.equal(ui.calls[1][6], true);
    assert.equal(ui.elements['log-content-container'].textContent, '现在的最近100条');
});

test('隐藏时取消在途读取及积压回调，旧响应不会追加到恢复页面', async () => {
    let resolveOld;
    let invocation = 0;
    const ui = harness(async () => {
        invocation++;
        if (invocation === 1) return page('最初', '1');
        if (invocation === 2) return new Promise(resolve => { resolveOld = resolve; });
        return page('恢复后最新', '1000');
    });
    await ui.init();
    const oldRequest = ui.tick();
    const signal = ui.calls[1][7];
    ui.document.hidden = true;
    await ui.document.fire('visibilitychange');
    assert.equal(signal.aborted, true);
    ui.advance(3600000);
    ui.document.hidden = false;
    await ui.document.fire('visibilitychange');
    resolveOld(page('不许补读的旧批次', '2', true));
    await oldRequest;
    await settle();
    await ui.backlog();
    assert.equal(ui.calls.length, 3);
    assert.equal(ui.calls[2][5], null);
    assert.equal(ui.calls[2][6], true);
    assert.equal(ui.elements['log-content-container'].textContent, '恢复后最新');
});

test('休眠没有隐藏事件时，长时间恢复同样重置游标', async () => {
    const ui = harness(async () => page('最新', '1'));
    await ui.init();
    ui.advance(3600000);
    await ui.tick();
    assert.equal(ui.calls[1][5], null);
    assert.equal(ui.calls[1][6], true);
});

test('持续查看时接口慢不当作休眠，仍保留顺序游标', async () => {
    let resolveSlow;
    const replies = [page('最初', '1'), null, page('后续', '3')];
    const ui = harness(async () => {
        const next = replies.shift();
        return next || new Promise(resolve => { resolveSlow = resolve; });
    });
    await ui.init();
    const reading = ui.tick();
    for (let i = 0; i < 40; i++) {
        ui.advance(1000);
        await ui.tick();
    }
    assert.equal(ui.calls.length, 2);
    assert.equal(ui.calls[1][7].aborted, false);
    resolveSlow(page('慢请求返回', '2'));
    await reading;
    await ui.tick();
    assert.equal(ui.calls[2][5], '2');
    assert.equal(ui.calls[2][6], false);
    assert.match(ui.elements['log-content-container'].textContent, /最初.*慢请求返回.*后续/);
});

test('销毁日志页释放节点、监听器和请求，旧初始化不会重新启动轮询', async () => {
    let resolveTasks;
    const ui = harness(async () => page('日志', '1'), () => new Promise(resolve => { resolveTasks = resolve; }));
    const initializing = ui.init();
    ui.dispose();
    resolveTasks([]);
    await initializing;
    await ui.tick();
    await ui.document.fire('visibilitychange');
    await ui.window.fire('pageshow');
    assert.equal(ui.calls.length, 0);
    assert.equal(ui.document.count('visibilitychange'), 0);
    assert.equal(ui.window.count('pageshow'), 0);
    assert.equal(ui.elements['log-content-container'].childElementCount, 0);
});

test('反复进入和离开不会累积监听器或积压请求', async () => {
    const ui = harness(async () => page('当前日志', '1', true));
    for (let i = 0; i < 30; i++) {
        await ui.init();
        assert.equal(ui.document.count('visibilitychange'), 1);
        assert.equal(ui.window.count('pagehide'), 1);
        ui.dispose();
        await ui.backlog();
        assert.equal(ui.elements['log-content-container'].childElementCount, 0);
        assert.equal(ui.document.count('visibilitychange'), 0);
    }
    assert.equal(ui.calls.length, 30);
});

test('日志请求允许取消且不缓存，取消不弹出读取失败', async () => {
    let options;
    const errors = [];
    const context = vm.createContext({
        URLSearchParams,
        console: {error: error => errors.push(error)},
        fetch: async (_url, settings) => { options = settings; const error = new Error('已取消'); error.name = 'AbortError'; throw error; }
    });
    vm.runInContext(fs.readFileSync(path.join(__dirname, '../static/js/modules/api.js'), 'utf8'), context);
    const controller = new AbortController();
    const result = await context.fetchLogs(0, '', 100, 'fetcher', '', null, true, controller.signal);
    assert.equal(options.signal, controller.signal);
    assert.equal(options.cache, 'no-store');
    assert.equal(result.aborted, true);
    assert.equal(errors.length, 0);
});

test('导航离开先销毁日志，迟到的导航不会重新打开旧日志页', async () => {
    const ui = harness(async () => page('当前日志', '1'));
    await ui.init();
    vm.runInContext(fs.readFileSync(path.join(__dirname, '../static/js/modules/navigation.js'), 'utf8'), ui.context);
    let resolvePermissions;
    const gate = new Promise(resolve => { resolvePermissions = resolve; });
    Object.assign(ui.context, {
        articleRecognitionRefreshInterval: null, taskRefreshInterval: null, resultsRefreshInterval: null,
        ensureNavPagePermissionsLoaded: () => gate,
        applyNavigationPermissions() {}, canAccessSection: () => true,
        navMainContent: {innerHTML: '', querySelector: () => null},
        initializeSettingsView: async () => {},
    });
    const first = ui.context.navigateTo('#logs');
    const second = ui.context.navigateTo('#settings');
    assert.equal(ui.document.count('visibilitychange'), 0);
    assert.equal(ui.elements['log-content-container'].childElementCount, 0);
    resolvePermissions();
    await Promise.all([first, second]);
    await ui.tick();
    assert.equal(ui.calls.length, 1);
    assert.match(ui.context.navMainContent.innerHTML, /settings/);
});
