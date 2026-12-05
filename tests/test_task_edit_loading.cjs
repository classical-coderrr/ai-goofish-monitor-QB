const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');

function harness() {
    const elements = new Map(), requests = [], timers = new Map(), saved = [];
    let timerId = 0;
    class Element {
        constructor(value = '') {
            this.value = value; this.style = {}; this.dataset = {}; this.events = {};
            this.options = []; this.checked = false; this.disabled = false;
            this.classList = {add() {}, remove() {}, toggle() {}};
        }
        set innerHTML(value) {this.options = []; if (value.includes('<option')) this.add(new Element(''));}
        add(option) {this.options.push(option); if (option.selected) this.value = option.value;}
        appendChild(option) {this.add(option);}
        replaceChildren(...options) {this.options = options; this.value = options[0]?.value || '';}
        get selectedOptions() {return this.options.filter(option => option.value === this.value);}
        addEventListener(name, fn) {this.events[name] = fn;}
        querySelector(selector) {return selector === '.form-hint' ? this.hint : new Element();}
        closest() {return this;}
        setAttribute() {}
        setCustomValidity() {}
        reportValidity() {return true;}
        reset() {this.resets = (this.resets || 0) + 1;}
    }
    const get = id => {
        if (id.startsWith('edit-image-prefilter-')) return null;
        if (!id.startsWith('edit-') && !['close-edit-task-modal-btn', 'cancel-edit-task-btn', 'save-edit-task-btn'].includes(id)) return null;
        if (!elements.has(id)) elements.set(id, new Element());
        return elements.get(id);
    };
    const context = {
        document: {body: new Element(), getElementById: get, querySelectorAll: () => [], querySelector: () => null, createElement: () => new Element(), addEventListener() {}},
        window: {}, console: {error() {}}, AbortController, Event,
        Option: function (text, value) {const option = new Element(value); option.textContent = text; return option;},
        setTimeout(fn, delay) {timers.set(++timerId, {fn, delay}); return timerId;},
        clearTimeout(id) {timers.delete(id);},
        fetch(url, options) {return new Promise(resolve => requests.push({url, options, resolve}));},
        getAccountColorByName: () => '#ccc',
        Notification: {warning() {}, error() {}, success() {}},
        async updateTask(id, data) {saved.push({id, data}); return true;},
        fetchTasks: async () => [], renderTasksInto() {},
        refreshLoginStatusWidget() {},
    };
    vm.createContext(context);
    for (const file of ['region.js', 'app_interactions.js']) {
        vm.runInContext(fs.readFileSync(path.join(__dirname, '../static/js/modules', file), 'utf8'), context);
    }
    context.initAppInteractions({addEventListener() {}, querySelectorAll: () => []});
    const respond = (request, data, ok = true) => request.resolve({ok, json: async () => data});
    const settle = async (start = 0, fail = false) => {
        for (const request of requests.slice(start)) {
            const data = request.url.includes('dify-workflows') ? {items: []}
                : request.url.includes('/criteria/') ? {content: `标准${start}`}
                : request.url.includes('/china/') ? [] : [];
            respond(request, data, !fail);
        }
        await new Promise(setImmediate);
    };
    return {context, get, requests, respond, settle, timers, saved};
}

const task = name => ({task_name: name, region: '', bound_account: `账号${name}`,
    bayes_profile: `参数${name}`, ai_prompt_base_file: `prompts/${name}.txt`,
    ai_prompt_criteria_file: `criteria/${name}.txt`, workflow_binding: {enabled: true, workflow_id: name}});

test('编辑框立即显示，各选项并行发起请求', async () => {
    const h = harness();
    const pending = h.context.window.openEditTaskModal(task('甲'), 1);
    assert.equal(h.get('edit-task-modal').style.display, 'flex');
    assert.equal(h.get('edit-task-name').value, '甲');
    assert.equal(h.requests.length, 6);
    assert.equal(h.get('save-edit-task-btn').disabled, false);
    assert.equal(h.get('edit-bound-account').disabled, true);
    await h.settle(); await pending;
    assert.equal(h.get('edit-bound-account').disabled, false);
    assert.equal(h.get('edit-bound-account').value, '账号甲');
    assert.equal(h.get('edit-bayes-profile').value, '参数甲');
    assert.equal(h.get('edit-reference-file-selector').value, '甲.txt');
});

test('快速切换后，旧响应不能覆盖新任务、绑定或标准', async () => {
    const h = harness();
    const first = h.context.window.openEditTaskModal(task('甲'), 1);
    const second = h.context.window.openEditTaskModal(task('乙'), 2);
    await h.settle(6); await second;
    await h.settle(0); await first;
    assert.equal(h.get('edit-task-name').value, '乙');
    assert.equal(h.get('edit-bound-account').value, '账号乙');
    assert.equal(h.get('edit-workflow-id').value, '乙');
    assert.equal(h.get('edit-criteria-content').value, '标准6');
});

test('加载中或加载失败时保存，只更新基本字段，保留所有未加载配置', async () => {
    for (const fail of [false, true]) {
        const h = harness();
        const pending = h.context.window.openEditTaskModal(task('甲'), 1);
        if (fail) {await h.settle(0, true); await pending;}
        h.get('edit-task-name').value = '修改名称';
        await h.get('save-edit-task-btn').events.click();
        assert.equal(h.saved.length, 1);
        const {data} = h.saved[0];
        assert.equal(data.task_name, '修改名称');
        for (const field of ['bound_account', 'workflow_binding', 'region', 'bayes_profile', 'ai_prompt_base_file']) {
            assert.equal(Object.hasOwn(data, field), false, field);
        }
        assert.equal(h.requests.some(r => r.options?.method === 'PUT'), false);
        if (!fail) {await h.settle(); await pending;}
    }
});

test('关闭后重新打开，不被旧的关闭延时或加载响应隐藏与重置', async () => {
    const h = harness();
    const first = h.context.window.openEditTaskModal(task('甲'), 1);
    h.get('cancel-edit-task-btn').events.click();
    const second = h.context.window.openEditTaskModal(task('乙'), 2);
    for (const {fn, delay} of [...h.timers.values()]) if (delay === 300) fn();
    await h.settle(6); await second;
    await h.settle(0); await first;
    assert.equal(h.get('edit-task-modal').style.display, 'flex');
    assert.equal(h.get('edit-task-form').resets || 0, 0);
    assert.equal(h.get('edit-task-name').value, '乙');
});

test('选项加载完成后，修改后的账号、工作流、参数和AI标准正常保存', async () => {
    const h = harness();
    const pending = h.context.window.openEditTaskModal({
        ...task('甲'), image_prefilter_enabled: true, image_prefilter_requirement: '红色吊牌',
    }, 1);
    await h.settle(); await pending;
    h.get('edit-bound-account').value = '新账号';
    h.get('edit-workflow-id').value = '新工作流';
    h.get('edit-bayes-profile').value = '新参数';
    h.get('edit-criteria-content').value = '新标准';
    const saving = h.get('save-edit-task-btn').events.click();
    await new Promise(setImmediate);
    assert.equal(h.saved[0].data.bound_account, '新账号');
    assert.equal(h.saved[0].data.workflow_binding.enabled, true);
    assert.equal(h.saved[0].data.workflow_binding.workflow_id, '新工作流');
    assert.equal(Object.hasOwn(h.saved[0].data, 'image_prefilter_enabled'), false);
    assert.equal(Object.hasOwn(h.saved[0].data, 'image_prefilter_requirement'), false);
    assert.equal(h.saved[0].data.bayes_profile, '新参数');
    const put = h.requests.find(r => r.options?.method === 'PUT');
    assert.ok(put);
    assert.deepEqual(JSON.parse(put.options.body), {content: '新标准'});
    h.respond(put, {}); await saving;
});

test('旧任务的AI生成结束后，不能关闭或重置后来打开的任务', async () => {
    const h = harness();
    const first = h.context.window.openEditTaskModal(task('甲'), 1);
    await h.settle(); await first;
    let finish;
    h.context.updateTask = () => new Promise(resolve => {finish = resolve;});
    h.get('edit-task-description').value = '原任务的需求';
    const generating = h.get('edit-regenerate-criteria-btn').events.click();
    const secondStart = h.requests.length;
    const second = h.context.window.openEditTaskModal(task('乙'), 2);
    await h.settle(secondStart); await second;
    finish({task: {}}); await generating;
    assert.equal(h.get('edit-task-modal').style.display, 'flex');
    assert.equal(h.get('edit-task-name').value, '乙');
    assert.equal(h.get('edit-regenerate-criteria-btn').disabled, false);
});
