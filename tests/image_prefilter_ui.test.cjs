const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const { test } = require('node:test');

const interactions = readFileSync(join(__dirname, '../static/js/modules/app_interactions.js'), 'utf8').replaceAll('\r\n', '\n');
const rendering = readFileSync(join(__dirname, '../static/js/modules/render.js'), 'utf8').replaceAll('\r\n', '\n');

function section(source, start, end) {
    const from = source.indexOf(start);
    const to = source.indexOf(end, from);
    assert.ok(from >= 0 && to > from, '生产代码位置改变，需复核测试');
    return source.slice(from, to);
}

test('创建任务独立提交图片预筛和推荐两个开关', () => {
    const fields = { image_prefilter_enabled: 'on', ai_recommendation_enabled: null,
        image_prefilter_requirement: '图片中清楚展示红色吊牌', max_pages: '3' };
    const context = vm.createContext({
        formData: { get: name => fields[name] ?? null },
        referenceSelector: { value: 'base_prompt.txt' }, boundAccountSelector: null,
        autoSwitchCheckbox: null, regionValue: '',
        document: { getElementById: () => null },
    });
    const block = section(interactions, 'const data = {\n                task_name: formData.get', 'const btnText = saveBtn.querySelector');
    let result = vm.runInContext(`(() => { ${block}; return data; })()`, context);
    assert.equal(result.image_prefilter_enabled, true);
    assert.equal(result.ai_recommendation_enabled, false);
    fields.image_prefilter_enabled = null;
    fields.ai_recommendation_enabled = 'on';
    result = vm.runInContext(`(() => { ${block}; return data; })()`, context);
    assert.equal(result.image_prefilter_enabled, false);
    assert.equal(result.ai_recommendation_enabled, true);
});

test('编辑旧任务默认不开图片预筛并保留原推荐能力', () => {
    const fields = Object.fromEntries(['edit-image-prefilter-enabled', 'edit-image-prefilter-requirement',
        'edit-ai-recommendation-enabled'].map(name => [name, {}]));
    const context = vm.createContext({ document: { getElementById: name => fields[name] }, taskData: {} });
    const block = interactions.split('\n').filter(line =>
        line.includes('taskData.') && /edit-(image-prefilter|ai-recommendation)/.test(line)).join('\n');
    vm.runInContext(block, context);
    assert.equal(fields['edit-image-prefilter-enabled'].checked, false);
    assert.equal(fields['edit-ai-recommendation-enabled'].checked, true);
    context.taskData = { image_prefilter_enabled: true, ai_recommendation_enabled: false,
        image_prefilter_requirement: '红色吊牌' };
    vm.runInContext(block, context);
    assert.equal(fields['edit-image-prefilter-enabled'].checked, true);
    assert.equal(fields['edit-ai-recommendation-enabled'].checked, false);
});

test('图片预筛结果展示具体证据并转义商品内容', () => {
    const context = vm.createContext({
        ai: { image_prefilter: { status: 'PASS', requirement: '红色吊牌', evidence: '<script>fixture</script>', image_indices: [2] } },
        item: {}, escapeHtml: value => value.replaceAll('<', '&lt;').replaceAll('>', '&gt;'),
    });
    const block = section(rendering, 'const buildVisualGateHtml =', '// 只存储必要的信息用于发送通知');
    const html = vm.runInContext(`(() => { ${block}; return buildVisualGateHtml(); })()`, context);
    assert.match(html, /图片预筛：已通过/);
    assert.match(html, /本次附件2/);
    assert.ok(!html.includes('<script>'));
});

test('只保存候选时明确显示未做AI推荐', () => {
    const context = vm.createContext({ ai: { analysis_stage: 'CANDIDATE_ONLY', is_recommended: false },
        recommendationLevel: '', levelTextMap: {}, confidenceText: '' });
    const block = section(rendering, 'const levelText = ai.analysis_stage', '// 尽量使用商品图片列表');
    const text = vm.runInContext(`(() => { ${block}; return recommendationText; })()`, context);
    assert.equal(text, '候选（未做AI推荐）');
});
