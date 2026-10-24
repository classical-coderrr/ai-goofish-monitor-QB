// 验证系统设置能展示多个 Codex 模型，并回显已保存的速度选择。
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const { test } = require('node:test');

const source = readFileSync(join(__dirname, '../static/js/modules/render.js'), 'utf8');
const view = readFileSync(join(__dirname, '../static/js/modules/settings_view.js'), 'utf8');
const start = source.indexOf('function renderAISettings(');
const end = source.indexOf('\nfunction ', start);
assert.ok(start >= 0 && end > start);
const context = vm.createContext({ escapeHtml: value => value });
vm.runInContext(source.slice(start, end), context);

test('Codex 模型候选和速度档位按保存值回显', () => {
    context.settings = {
        AI_PROVIDER: 'codex', CODEX_MODEL_NAME: 'gpt-6.1-sol', CODEX_SERVICE_TIER: 'fast',
    };
    const html = vm.runInContext('renderAISettings(settings)', context);
    for (const id of ['gpt-6-astra', 'gpt-6.1-sol', 'gpt-6-sol', 'gpt-6-luna', 'gpt-5.6-terra']) {
        assert.ok(html.includes(`<option value="${id}"`), id);
    }
    assert.match(html, /value="gpt-6\.1-sol" selected>GPT-6\.1 Sol/);
    assert.match(html, /value="fast" selected>快速/);
    assert.match(html, /可能消耗更多额度/);
});

test('列表外的模型 ID 保留在自定义入口', () => {
    context.settings = {
        AI_PROVIDER: 'codex', CODEX_MODEL_NAME: 'future-model', CODEX_SERVICE_TIER: 'default',
    };
    const html = vm.runInContext('renderAISettings(settings)', context);
    assert.match(html, /value="custom" selected>自定义模型 ID/);
    assert.match(html, /id="codex-custom-model-name" value="future-model"/);
    assert.match(html, /value="default" selected>标准/);
});

test('Codex 表单提交模型与速度，并与 API 配置隔离', async () => {
    const from = view.indexOf("aiForm.addEventListener('submit',");
    const to = view.indexOf('const testBtn =', from);
    assert.ok(from >= 0 && to > from);
    for (const provider of ['codex', 'openai_compatible']) {
        let submit;
        let payload;
        const entries = [
            ['AI_PROVIDER', provider], ['CODEX_MODEL_NAME', 'gpt-6.1-sol'],
            ['CODEX_SERVICE_TIER', 'fast'], ['OPENAI_MODEL_NAME', 'api-model'],
        ];
        const button = { disabled: false, textContent: '保存' };
        const sandbox = vm.createContext({
            aiForm: {
                addEventListener: (_name, handler) => { submit = handler; },
                querySelector: () => button,
            },
            FormData: class {
                entries() { return entries; }
                get(name) { return entries.find(([key]) => key === name)?.[1] ?? null; }
            },
            aiGenericToggleKeys: new Set(),
            aiSettings: {},
            buildAiGenericToggleSettings: () => ({}),
            isPortableRevision: () => false,
            updateAISettings: async value => { payload = value; return { message: '已保存' }; },
            updateAiGenericToggleSettings: async () => {},
            checkAIHealth: async () => {},
            refreshSystemStatusPanel: async () => {},
            Notification: { success: () => {}, error: message => assert.fail(message) },
        });
        vm.runInContext(view.slice(from, to), sandbox);
        await submit({ preventDefault() {} });
        assert.equal(payload.CODEX_MODEL_NAME, provider === 'codex' ? 'gpt-6.1-sol' : undefined);
        assert.equal(payload.CODEX_SERVICE_TIER, provider === 'codex' ? 'fast' : undefined);
    }
});
