// 完整命中句的纯展示测试；不访问商品、网络或业务状态。
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const context = vm.createContext({templates: {}});
vm.runInContext(fs.readFileSync(path.join(__dirname, '../static/js/modules/product_cleaning_view.js'), 'utf8'), context);
const sentence = (text, word = '原厂') => context.productCleaningKeywordSentence(text, word);

test('标题与描述分开，保留首次命中的完整句子及逗号小数', () => {
    assert.equal(sentence('普通标题\r\n价格99.5元，原厂现货，支持鉴定。后面不相关。'), '价格99.5元，<mark>原厂</mark>现货，支持鉴定。');
});
test('同一句重复关键词全部高亮，只取第一句', () => {
    assert.equal(sentence('前面无关！原厂货，原厂现货？原厂后句。'), '<mark>原厂</mark>货，<mark>原厂</mark>现货？');
});
test('没有标点的长句完整保留，HTML 与表情安全显示', () => {
    const prefix = '前文😀'.repeat(300), suffix = '后文'.repeat(600);
    assert.equal(sentence(prefix + '<script>原厂</script>' + suffix), prefix + '&lt;script&gt;<mark>原厂</mark>&lt;/script&gt;' + suffix);
});
test('归一化命中映射回原文，不替换兼容字符', () => {
    assert.equal(sentence('支持㍿定制。', '株式会社'), '支持<mark>㍿</mark>定制。');
});
test('全半角英文旧示例仍按原文显示', () => {
    assert.equal(sentence('有ＡＢＣ货，支持自提！', 'abc'), '有<mark>ＡＢＣ</mark>货，支持自提！');
});
test('问号感叹号换行作为边界，结尾无标点仍完整显示', () => {
    assert.equal(sentence('其他?不是!\n完整原厂现货'), '完整<mark>原厂</mark>现货');
});
test('不跨标题描述或句子拼接关键词', () => {
    assert.equal(sentence('工厂\n直销', '工厂直销'), '原文示例暂不可用');
    assert.equal(sentence('工厂。直销', '工厂直销'), '原文示例暂不可用');
});
test('缺失示例、空关键词、未命中均明确提示', () => {
    for (const value of [null, undefined, '', {}, '正常商品']) assert.equal(sentence(value), '原文示例暂不可用');
    assert.equal(sentence('原厂现货', ''), '原文示例暂不可用');
});
