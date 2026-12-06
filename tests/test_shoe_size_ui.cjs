const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const root = path.resolve(__dirname, '..');
const grid = { innerHTML: '', querySelectorAll: () => [] };
const document = {
    getElementById: id => id === 'article-grid' ? grid : null,
    querySelectorAll: () => [],
    createElement: () => ({
        _text: '',
        set textContent(value) { this._text = String(value); },
        get innerHTML() { return this._text; },
    }),
};
const context = vm.createContext({ document, window: { location: { origin: 'https://example.test' } } });
for (const file of ['shoe_size.js', 'render.js', 'article_recognition_view.js']) {
    try {
        vm.runInContext(fs.readFileSync(path.join(root, 'static/js/modules', file), 'utf8'), context, { filename: file });
    } catch (error) {
        console.error(`读取或加载 ${file} 失败`, error);
        throw error;
    }
}

test('只显示明确的鞋码，不把年份当作鞋码', () => {
    assert.equal(context.shoeSizeFromProduct({ 商品标题: 'AJ 2024 鞋码42.5' }), '42.5 码');
    assert.equal(context.shoeSizeFromProduct({ 商品标题: '球鞋 EU 40-42' }), '40-42 码');
    assert.equal(context.shoeSizeFromProduct({ 商品鞋码: '41', 商品标题: '球鞋 2024' }), '41 码');
    assert.equal(context.shoeSizeFromProduct({ 商品标题: '球鞋 US 9.5' }), 'US 9.5');
    assert.equal(context.shoeSizeFromProduct({ 商品标题: '球鞋 2024 新款' }), '');
});

test('结果卡片把鞋码放在个人闲置和全新标签右侧', () => {
    const html = context.renderResultsGrid({ items: [{
        商品信息: { 商品标题: '球鞋 42码', 商品链接: 'https://example.test/item?id=1' },
        personal_only: true, brand_new: true,
    }] });
    const tags = [...html.matchAll(/<span class="result-filter-tag">([^<]+)<\/span>/g)].map(match => match[1]);
    assert.deepEqual(tags.slice(0, 3), ['个人闲置', '全新', '鞋码：42 码']);
});

test('历史融合评分和反馈标记不再出现在结果卡片', () => {
    const html = context.renderResultsGrid({ items: [{
        商品信息: { 商品标题: '历史商品', 商品链接: 'https://example.test/item?id=2' },
        feedback_status: 'trusted',
        ml_precalc: { bayes: { profile: '旧模型' } },
        ai_analysis: {
            is_recommended: true, recommendation_level: 'CAUTIOUS_BUY',
            confidence_score: 0.8, reason: '保留的 AI 分析',
            recommendation_score_v2: { recommendation_score: 99, bayesian: { score: 1 } },
        },
    }] });
    assert.match(html, /保留的 AI 分析/);
    assert.doesNotMatch(html, /data-feedback|overlay-fb|score-detail|99\.0分|贝叶斯/);
});

test('货号识别卡片把鞋码放在 UPC 下方', () => {
    context.renderArticleCards([{ title: '球鞋 42码', sku: 'ABC-123', upc: '123456789012', status: 'found' }]);
    assert.match(grid.innerHTML, /<strong>UPC：<\/strong><span>123456789012<\/span><\/p>\s*<p><strong>鞋码：<\/strong><span>42 码<\/span>/);
});
