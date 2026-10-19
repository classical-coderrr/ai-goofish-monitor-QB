const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const test = require('node:test');

const document = {
    getElementById: () => null, querySelectorAll: () => [],
    createElement: () => ({ _text: '', set textContent(value) { this._text = String(value); }, get innerHTML() { return this._text; } }),
};
const context = vm.createContext({ document, console, URL, window: { location: { origin: 'https://example.test' } } });
for (const file of ['templates.js', 'dewu_comparison_view.js', 'shoe_size.js', 'render.js']) {
    vm.runInContext(fs.readFileSync(path.join(__dirname, '../static/js/modules', file), 'utf8'), context);
}

test('差价入口位于高级筛选右侧，周期为多选且最低差价必填', () => {
    const html = context.templates.results();
    assert.ok(html.indexOf('toggle-dewu-filter') > html.indexOf('toggle-advanced-filters'));
    assert.match(html, /id="dewu-min-profit"[^>]+required/);
    assert.equal([...html.matchAll(/name="dewu-days"/g)].length, 3);
    assert.match(html, /value="60"/);
    assert.match(html, /最低销量留空则不限制/);
    assert.match(html, /id="dewu-min-sales-7"[^>]+step="1"/);
    assert.match(html, /id="dewu-min-sales-30"[^>]+disabled/);
    assert.match(html, /id="dewu-min-sales-60"[^>]+disabled/);
    assert.match(html, /id="dewu-auto-calculate"[^>]+disabled/);
    assert.match(html, /自动计算差价/);
});

test('关闭自动计算的提示保留手动更新并不混淆筛选状态', () => {
    assert.match(context.dewuRuntimeText({ auto_calculate: false }), /已关闭/);
    assert.match(context.dewuRuntimeText({ auto_calculate: false }), /手动更新/);
    assert.match(context.dewuRuntimeText({ auto_calculate: true }), /后台分批比较/);
    assert.match(context.dewuRuntimeText({ auto_calculate: false, blocked_reason: '凭证失效' }), /凭证失效/);
});

test('销量参数区分零和留空，且只启用已选周期', () => {
    context.dewuFilterState = { minimum: '100', days: [7, 30], salesMinimums: { 7: 0, 30: null, 60: 99 } };
    assert.equal(JSON.stringify(context.dewuSalesParams()), JSON.stringify({ min_sales_7: 0 }));
    assert.match(context.dewuFilterSummary(), /7 天销量 ≥0/);
    assert.doesNotMatch(context.dewuFilterSummary(), /60 天销量/);
    context.dewuFilterState.salesMinimums[30] = 50;
    assert.match(context.dewuFilterSummary(), /7 天销量 ≥0；30 天销量 ≥50/);
    context.dewuFilterState = { minimum: null, days: [7], salesMinimums: { 7: null, 30: null, 60: null } };
});

test('利润紧跟鞋码，销量可多周期且零销量保留', () => {
    context.dewuFilterState.days = [7, 30, 60];
    const html = context.renderResultsGrid({ items: [{ 商品信息: {
        商品标题: '测试鞋', 商品鞋码: '42', 商品链接: 'https://example.test/?id=1',
    }, dewu_comparison: { status: 'complete', size: '42', profit_cents: 8163, net_price_cents: 28163,
        sales: { 7: 0, 30: 1, 60: null }, queried_at: '2026-10-17' } }] });
    assert.match(html, /鞋码：42<\/span><span class="result-filter-tag dewu-profit">利润（差价）：¥81.63/);
    assert.match(html, /7 天销量：0/);
    assert.match(html, /30 天销量：1/);
    assert.match(html, /60 天销量：—/);
});

test('商品文本和外部链接安全处理，人工处理提供在线修正', () => {
    assert.equal(context.dewuSafeLink('javascript:alert(1)'), '');
    assert.equal(context.dewuEscape('<img onerror="alert(1)">'), '&lt;img onerror=&quot;alert(1)&quot;&gt;');
    assert.match(context.templates['manual-processing'](), /人工处理/);
    const html = context.renderDewuCardDetails({ dewu_comparison: { status: 'manual', error: '<script>bad</script>' } });
    assert.match(html, /&lt;script&gt;bad&lt;\/script&gt;/);
    assert.match(html, /前往人工处理/);
});
