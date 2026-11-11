const test = require('node:test');
const assert = require('node:assert/strict');
const {advance} = require('../static/js/modules/dify_delivery.js');

const complete = (id, created = 100) => ({id, status: 'completed', created_at: new Date(created).toISOString(), download_url: `/download/${id}`});

test('首次打开只展示旧报表，不批量下载历史文件', () => {
    const state = {};
    assert.deepEqual(advance(state, [complete('old')], 1000), []);
});

test('采集中不下载，停止收尾与导出后自动交付一次', () => {
    const state = {};
    for (const status of ['collecting', 'draining', 'exporting']) {
        assert.deepEqual(advance(state, [{...complete('current'), status, download_url: undefined}], 1000), []);
    }
    assert.equal(advance(state, [complete('current')], 2000).length, 1);
    assert.deepEqual(advance(state, [complete('current')], 3000), []);
    const restored = JSON.parse(JSON.stringify(state));
    assert.deepEqual(advance(restored, [complete('current')], 4000), []);
});

test('页面关闭后再打开，仍可交付已跟踪的完成报表', () => {
    const state = {};
    advance(state, [{...complete('current'), status: 'draining', download_url: undefined}], 1000);
    assert.equal(advance(JSON.parse(JSON.stringify(state)), [complete('current')], 10000).length, 1);
});

test('两次轮询之间已经完成的新会话也会交付', () => {
    const state = {};
    advance(state, [], 1000);
    assert.equal(advance(state, [complete('fast', 1500)], 2000).length, 1);
});

test('失败不下载，重试导出成功再下载；下一轮独立交付', () => {
    const state = {};
    advance(state, [{...complete('failed'), status: 'export_failed', download_url: undefined}], 1000);
    assert.equal(advance(state, [complete('failed')], 2000).length, 1);
    assert.equal(advance(state, [complete('next', 2500), complete('failed')], 3000).length, 1);
});

test('页面自动更新后接收附件，重复轮询不创建第二次下载', async () => {
    const vm = require('node:vm');
    const fs = require('node:fs');
    const frames = [], saved = new Map(), panel = {hidden: true, innerHTML: ''};
    const id = '12345678-1234-4234-8234-123456789abc';
    let row = {...complete(id), task_name: '<卫衣>', status: 'collecting', download_url: undefined, counts: {pass: 1}};
    const events = {}, scheduled = [];
    const window = {navigator: {}, addEventListener(name, callback) {events[name] = callback;}};
    const context = {
        window, console, Date, setTimeout(callback, delay) {scheduled.push(delay); return 1;}, clearTimeout() {},
        localStorage: {getItem(key) {return saved.get(key);}, setItem(key, value) {saved.set(key, value);}},
        document: {hidden: false, getElementById() {return panel;}, addEventListener() {},
            createElement() {return {remove() {}};}, body: {appendChild(frame) {frames.push(frame);}}},
        fetch: async () => ({ok: true, status: 200, json: async () => ({enabled: true, owner_id: 'owner-a', items: [row]})})
    };
    vm.runInNewContext(fs.readFileSync(require.resolve('../static/js/modules/dify_delivery.js'), 'utf8'), context);
    window.DifyDelivery.init();
    await new Promise(setImmediate);
    assert.equal(frames.length, 0);
    row = {...row, status: 'completed', download_url: `/api/dify-workflows/sessions/${id}/excel`};
    await window.DifyDelivery.refresh();
    assert.equal(frames.length, 1);
    assert.equal(frames[0].src, row.download_url);
    assert.match(panel.innerHTML, /&lt;卫衣&gt;/);
    assert.match(panel.innerHTML, /下载 Excel/);
    await window.DifyDelivery.refresh();
    assert.equal(frames.length, 1);
    events.pagehide();
    const before = scheduled.length;
    events.pageshow();
    await new Promise(setImmediate);
    assert.ok(scheduled.length > before, '返回页面后必须继续自动更新，无需再点 Execute');
    assert.equal(frames.length, 1);
});
