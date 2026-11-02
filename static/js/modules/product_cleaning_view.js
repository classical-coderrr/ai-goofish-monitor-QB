// 统一商品清理：所有商品文案按文本展示，模型不能触发浏览器操作。
function productCleaningEscape(value) {
    return String(value ?? '').replace(/[&<>"']/g, char => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[char]));
}

function productCleaningLink(value, label = '查看商品') {
    try {
        const url = new URL(String(value || ''));
        if (!['https:', 'http:'].includes(url.protocol)) return '';
        return `<a href="${productCleaningEscape(url.href)}" target="_blank" rel="noopener noreferrer">${productCleaningEscape(label)}</a>`;
    } catch (_) { return ''; }
}

function productCleaningHighlight(text, word) {
    const source = String(text || ''), needle = String(word || '');
    if (!needle) return productCleaningEscape(source);
    const index = source.toLocaleLowerCase().indexOf(needle.toLocaleLowerCase());
    if (index < 0) return productCleaningEscape(source);
    return `${productCleaningEscape(source.slice(0, index))}<mark>${productCleaningEscape(source.slice(index, index + needle.length))}</mark>${productCleaningEscape(source.slice(index + needle.length))}`;
}

function productCleaningKeywordSentence(text, word) {
    const source = typeof text === 'string' ? text : '';
    const needle = String(word || '').normalize('NFKC').toLocaleLowerCase().trim();
    if (!needle) return '原文示例暂不可用';
    const sentences = source.match(/[^。！？!?\r\n]*[。！？!?]+|[^。！？!?\r\n]+/g) || [];
    for (const part of sentences) {
        const sentence = part.trim(), starts = [], ends = [];
        let normalized = '', offset = 0;
        for (const character of sentence) {
            const value = character.normalize('NFKC').toLocaleLowerCase();
            normalized += value;
            for (let i = 0; i < value.length; i++) { starts.push(offset); ends.push(offset + character.length); }
            offset += character.length;
        }
        const ranges = [];
        for (let hit = normalized.indexOf(needle); hit >= 0; hit = normalized.indexOf(needle, hit + needle.length)) {
            const start = starts[hit], end = ends[hit + needle.length - 1], previous = ranges.at(-1);
            if (previous && start < previous.end) previous.end = Math.max(previous.end, end);
            else ranges.push({start, end});
        }
        if (!ranges.length) continue;
        let html = '', end = 0;
        ranges.forEach(range => {
            html += `${productCleaningEscape(sentence.slice(end, range.start))}<mark>${productCleaningEscape(sentence.slice(range.start, range.end))}</mark>`;
            end = range.end;
        });
        return html + productCleaningEscape(sentence.slice(end));
    }
    return '原文示例暂不可用';
}

const productCleaningLabels = {queued: '等待分析', running: '正在处理', analyzing: '正在分析', awaiting_keywords: '等待关键词审核', processing: '正在清理', complete: '已完成', failed: '失败', cancelled: '已取消', interrupted: '已中断', cancelling: '正在取消'};
const productCleaningPager = name => `<div class="pc-pager"><button class="control-button" data-pc-page="${name}" data-direction="-1">上一页</button><span data-pc-page-label="${name}"></span><button class="control-button" data-pc-page="${name}" data-direction="1">下一页</button></div>`;

// 旧页面仍可从历史入口访问；旧地址在导航层统一转向新流程。
templates['legacy-cleaning'] = templates['result-cleaning'];
templates['legacy-organize'] = templates['duplicate-review'];
templates['product-cleaning'] = () => `<section id="product-cleaning-section" class="content-section">
    <div class="section-header"><div><h2>商品清理</h2><p class="pc-lead">先看重复文案和高频词，再留下值得查看的商品。</p></div><a class="control-button" href="#results">返回结果查看</a></div>
    <ol class="pc-steps" aria-label="商品清理流程"><li data-pc-step="0">选择任务</li><li data-pc-step="1">分析文案</li><li data-pc-step="2">确认关键词</li><li data-pc-step="3">筛选并归档</li><li data-pc-step="4">查看结果</li></ol>
    <p id="pc-status" role="status" aria-live="polite"></p>
    <p id="pc-version-notice" class="pc-notice" hidden>当前后端尚未加载财务保护规则，暂不能发起或继续清理。请在采集结束后更新后端服务，再刷新页面。</p>
    <details class="pc-panel" id="pc-settings" open><summary>任务范围与清理规则 <span data-pc-scope-summary></span></summary>
        <form id="pc-form"><fieldset data-pc-config disabled><legend class="pc-visually-hidden">清理设置</legend>
            <div class="pc-toolbar"><label><input type="radio" name="scope" value="all" checked>全部任务</label><label><input type="radio" name="scope" value="selected">指定任务</label><span>覆盖全部分页及人工处理商品</span></div>
            <div data-pc-task-selector hidden><div class="pc-toolbar"><input data-pc-task-search type="search" placeholder="搜索任务" aria-label="搜索任务"><button class="control-button" type="button" data-pc-select-all>全选筛选出的任务</button><button class="control-button" type="button" data-pc-select-none>取消全部选择</button></div><div class="pc-task-choices" data-pc-task-choices></div></div>
            <div class="pc-fields pc-shared-rule"><label>文案相似度（50%～100%）<input type="number" name="threshold" min="50" max="100" step="1" value="80" required></label></div>
            <p>差价＝得物 4.0 到手价 − 闲鱼标价，未扣额外费用。差价须达标；销量选择至少一个周期，任一已配置周期达标即可。</p>
            <div data-pc-task-rules></div>
            <details class="pc-instructions"><summary>Agent 判断说明</summary><label>补充商品相关性判断说明<textarea name="instructions" rows="3" maxlength="8000"></textarea></label></details>
            <p class="pc-notice">重复组和关键词命中商品仅在差价或销量明确不达标时清理，达标或待补全的保留。先归档，再从所选任务的结果查看和人工处理删除；后续仍会判断商品相关性。</p>
            <div class="pc-toolbar"><button type="submit" class="control-button" data-pc-write>保存规则</button><button type="button" class="control-button primary-btn" data-pc-start data-pc-write>保存并开始分析</button><span>仅手动运行</span></div>
        </fieldset></form>
    </details>
    <div id="pc-current" class="pc-panel" hidden></div>
    <section id="pc-keywords" class="pc-panel" hidden><div class="pc-panel-heading"><h3>高频关键词排行榜</h3></div>
        <div class="pc-toolbar"><label>任务 <select data-pc-term-task></select></label><label>显示 <select data-pc-term-status><option value="pending">待审核</option><option value="all">全部候选</option><option value="confirmed">已确认</option><option value="ignored">已忽略</option></select></label><button class="control-button" data-pc-refresh>刷新本轮</button></div>
        <p class="pc-keyword-note">中文分词提取连续 2～4 个汉字的完整词语，按不同商品的词频排序。确认后仅归档清理本任务内财务明确不达标的命中商品；达标和待补全商品保留，该词可能继续存在。</p>
        <div class="pc-notice" data-pc-keyword-version hidden><p data-pc-keyword-refresh-text role="status" aria-live="polite"></p><button class="control-button" data-pc-refresh-keywords hidden>按新规则更新词榜</button><button class="control-button" data-pc-cancel-keywords hidden>取消本次更新</button></div>
        <label class="pc-toolbar"><input type="checkbox" data-pc-sync-exclusions checked>同步追加到对应监控任务的排除关键词<span>仅追加，保持任务原有排除开关；运行中的任务下次启动读取。</span></label>
        <div class="pc-keyword-container"><div class="pc-keyword-grid" data-pc-terms role="list" aria-label="高频关键词"></div></div>${productCleaningPager('terms')}
        <div class="pc-review-footer"><div><p>确认词会持续应用于该任务。完成审核后，继续筛选无关商品、差价与销量，并在归档后执行清理。</p><p id="pc-continue-blocked" class="pc-notice" data-pc-continue-blocked hidden></p><p id="pc-review-status" data-pc-review-status role="status" aria-live="polite"></p><button class="control-button" data-pc-review-refresh-keywords hidden>重试更新词榜</button></div><button class="control-button primary-btn" data-pc-continue data-pc-write aria-describedby="pc-continue-blocked pc-review-status">完成关键词审核并继续</button></div>
    </section>
    <section id="pc-results" class="pc-panel" hidden><div class="pc-panel-heading"><h3>本轮结果</h3><span>删除结果以实际记录为准</span></div>
        <div class="pc-toolbar" role="tablist" aria-label="处理结果"><button class="control-button is-active" role="tab" aria-selected="true" data-pc-category="retained">保留商品</button><button class="control-button" role="tab" aria-selected="false" data-pc-category="pending">待补全／无法判断</button><button class="control-button" role="tab" aria-selected="false" data-pc-category="deleted">清理记录</button><label>任务 <select data-pc-result-task></select></label></div>
        <div data-pc-pending-toolbar hidden><p>这里可手动删除已核对的待处理商品，包括因数据不足或无法判断而自动保留的商品。先归档，再删除本批次所选任务在结果查看和人工处理中的原始记录。</p><div class="pc-toolbar"><label><input type="checkbox" data-pc-result-page>勾选本页</label><button class="control-button" data-pc-result-all>全选当前筛选全部待处理商品（跨分页）</button><button class="control-button" data-pc-result-none>取消选择</button><span data-pc-result-selection></span><button class="control-button" data-pc-result-delete>删除所选商品</button></div></div>
        <p data-pc-pending-version-notice class="pc-notice" hidden>当前后端尚未加载最新的手动删除功能，请在采集结束后更新后端，再刷新页面。</p>
        <p data-pc-result-message role="status" aria-live="polite"></p>
        <div class="pc-table-scroll"><table class="pc-table"><thead><tr><th>商品</th><th>任务</th><th>处理说明</th><th>差价与销量</th></tr></thead><tbody data-pc-results></tbody></table></div>${productCleaningPager('results')}
        <div id="pc-pending-preview" class="pc-panel" hidden aria-label="当前记录删除预览"><h3>核对当前记录后删除</h3><p data-pc-pending-preview-summary></p><p>展示当前标题、描述及原有来源。确认后以本次预览保存归档并删除；不包含新增商品或新增来源。确认后再次变化的记录会跳过。</p><div class="pc-toolbar"><button class="control-button primary-btn" data-pc-pending-confirm>确认删除当前记录</button><button class="control-button" data-pc-pending-preview-close>取消</button></div><div class="pc-table-scroll"><table class="pc-table"><thead><tr><th>当前商品信息</th><th>任务</th><th>记录状态</th></tr></thead><tbody data-pc-pending-preview-rows></tbody></table></div>${productCleaningPager('pendingPreview')}</div>
    </section>
    <details class="pc-panel" id="pc-library"><summary>任务累计词表</summary><p>每个任务使用同一张累计词表。下载当前完整表格，历史版本继续保留。</p>
        <div class="pc-toolbar"><label>任务 <select data-pc-library-task></select></label><label>状态 <select data-pc-library-status><option value="all">全部词条</option><option value="enabled">已启用</option><option value="paused">已暂停</option><option value="removed">已移除</option><option value="ignored">已忽略</option></select></label><span data-pc-library-download></span></div>
        <div class="pc-table-scroll"><table class="pc-table"><thead><tr><th>关键词</th><th>累计命中</th><th>首次确认 / 最近命中</th><th>状态与操作</th></tr></thead><tbody data-pc-library></tbody></table></div>${productCleaningPager('library')}<details><summary>词表历史版本</summary><div data-pc-versions></div></details>
    </details>
    <details class="pc-panel" id="pc-history"><summary>清理运行历史与旧版记录</summary><div data-pc-history></div>${productCleaningPager('history')}<div class="pc-toolbar"><a class="control-button" href="#data-tables">数据表中心</a><a class="control-button" href="#legacy-cleaning">原清洗报表与推送设置</a><a class="control-button" href="#legacy-organize">原分组提词记录</a><a class="control-button" href="#duplicate-review-legacy">早期审核与关键词库</a></div></details>
</section>`;

async function initializeProductCleaningView() {
    const root = document.getElementById('product-cleaning-section');
    if (!root) return;
    const $ = selector => root.querySelector(selector), esc = productCleaningEscape, form = $('#pc-form');
    const pages = {terms: 1, results: 1, library: 1, history: 1, pendingPreview: 1};
    let config, run, busy = false, continuing = false, timer, rules = {}, selected = new Set(), terms = [], library = {}, category = 'retained', lastStatus = '', lastResultSignature = '';
    let resultRows = [], resultTotal = 0, resultAll = false, resultSelected = new Set(), resultExcluded = new Set();
    const pendingRequests = new Map();
    let pendingPreview = null;
    const closePendingPreview = () => { pendingPreview = null; $('#pc-pending-preview').hidden = true; };
    const active = value => value && ['queued', 'running', 'analyzing', 'awaiting_keywords', 'processing', 'cancelling'].includes(value.status);
    const running = value => active(value) && value.status !== 'awaiting_keywords';
    const request = async (path, body) => {
        const controller = path.endsWith('/continue') ? new AbortController() : null;
        const timeout = controller ? setTimeout(() => controller.abort(), 30000) : null;
        try {
            if (body !== undefined && (path === '/runs' || path.endsWith('/continue') || path.endsWith('/keyword-cleanups')) && !financialReady()) throw new Error('后端尚未加载财务保护规则，请更新后端服务后刷新页面。');
            const response = await fetch(`/api/result-cleaning/workflows${path}`, {...(body === undefined ? {} : {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)}), ...(controller ? {signal: controller.signal} : {})});
            const value = await response.json();
            if (!response.ok) { const error = new Error(typeof value.detail === 'string' ? value.detail : '请求失败，请检查设置与权限。'); error.status = response.status; throw error; }
            return value;
        } catch (error) {
            if (error.name === 'AbortError') error = new Error('继续请求等待超时，后台可能已经开始处理。请刷新本轮核查，重试会复用原请求，不会重复启动清理。');
            console.error('商品清理请求失败', error);
            if (path.includes('/pending-deletions')) $('[data-pc-result-message]').textContent = error.message;
            throw error;
        } finally { if (timeout !== null) clearTimeout(timeout); }
    };
    const message = text => { if (root.isConnected) root.querySelectorAll('#pc-status, [data-pc-review-status]').forEach(node => { node.textContent = text; }); };
    const cleanupRequests = new Map();
    const continueRequests = new Map();
    const syncRequests = new Map();
    const keywordRefreshRequests = new Map(), keywordRefreshAttempted = new Set();
    let syncExclusions = true;
    const keywordRefreshing = value => ['queued', 'running', 'cancelling'].includes(value?.keyword_refresh?.status);
    const sameKeywordVersion = (left, right) => left && right && ['algorithm', 'package', 'dictionary'].every(key => left[key] === right[key]);
    const cleanupBusy = () => run?.keyword_cleanup_busy || run?.keyword_cleanup_blocked;
    const cleanupBlocked = () => cleanupBusy() || keywordRefreshing(run) || run?.keyword_refresh_needed;
    const pendingReady = () => config?.can_review && config?.pending_deletion_version === 2 && run?.pending_deletion_version === 2 && run?.status === 'complete';
    const resultChecked = row => resultAll ? !resultExcluded.has(row.selection_id) : resultSelected.has(row.selection_id);
    const clearResultSelection = () => { resultAll = false; resultSelected.clear(); resultExcluded.clear(); };
    function resultControls() {
        const enabled = category === 'pending' && pendingReady(), blocked = busy || cleanupBlocked();
        $('[data-pc-pending-toolbar]').hidden = !enabled;
        $('[data-pc-pending-version-notice]').hidden = !(category === 'pending' && config?.can_review && run?.status === 'complete' && !pendingReady());
        const count = resultAll ? Math.max(0, resultTotal - resultExcluded.size) : resultSelected.size;
        $('[data-pc-result-selection]').textContent = `已选 ${count} 件${resultAll ? '（跨分页）' : ''}`;
        root.querySelectorAll('[data-pc-result-check]').forEach(input => { input.checked = resultChecked(resultRows[Number(input.dataset.pcResultCheck)]); input.disabled = blocked; });
        const pageCheck = $('[data-pc-result-page]'), checked = resultRows.filter(resultChecked).length;
        pageCheck.checked = resultRows.length > 0 && checked === resultRows.length;
        pageCheck.indeterminate = checked > 0 && checked < resultRows.length;
        root.querySelectorAll('[data-pc-result-one], [data-pc-result-all], [data-pc-result-none], [data-pc-result-page]').forEach(input => { input.disabled = blocked || !enabled || !resultRows.length; });
        $('[data-pc-result-delete]').disabled = blocked || !enabled || !count;
        $('[data-pc-pending-confirm]').disabled = blocked || !pendingReady() || !pendingPreview?.token || pendingPreview.runId !== run?.id || pendingPreview.selection.expected_revision !== run?.revision;
    }
    const financialReady = () => config?.financial_protection_version === 1 && (!run || run.financial_protection_version === 1);
    const taskOptions = (tasks, all = true) => `${all ? '<option value="">全部任务</option>' : ''}${tasks.map(task => `<option value="${esc(task.key)}">${esc(task.name)}</option>`).join('')}`;
    const selectedTasks = () => (config?.tasks || []).filter(task => form.elements.scope.value === 'all' || selected.has(task.key));
    const download = (tableId, label) => tableId ? `<a class="control-button" href="/api/data-tables/${encodeURIComponent(tableId)}/download">${esc(label)}</a>` : '';
    const syncFeedback = operation => {
        const receipt = operation.exclude_keyword_sync;
        if (!receipt || !operation.sync_exclude_keywords) return '';
        const retry = config.can_manage_tasks && config.can_review && operation.library_saved && ['failed', 'unknown'].includes(receipt.status);
        return `<div data-pc-sync-status><span>任务排除词：${esc(receipt.message || receipt.status)}</span>${retry ? `<button class="control-button" data-pc-sync-retry="${esc(operation.id)}">重试同步（不重复清理）</button>` : ''}</div>`;
    };
    const pager = (name, total, size = 30) => {
        $(`[data-pc-page-label="${name}"]`).textContent = `第 ${pages[name]} 页 · 共 ${Number(total) || 0} 条`;
        $(`[data-pc-page="${name}"][data-direction="-1"]`).disabled = pages[name] <= 1;
        $(`[data-pc-page="${name}"][data-direction="1"]`).disabled = pages[name] * size >= Number(total || 0);
    };
    function updateControls() {
        const updating = keywordRefreshing(run), legacy = run?.keyword_rules_legacy;
        $('[data-pc-keyword-version]').hidden = !legacy && !updating;
        const operation = run?.keyword_refresh;
        $('[data-pc-keyword-refresh-text]').textContent = updating
            ? `${operation.stage || '正在更新完整词语榜单'} · ${Number(operation.processed || 0)} / ${Number(operation.total || 0)}；本轮分组及归档保持不变。`
            : legacy ? `${run?.status === 'awaiting_keywords' ? '当前词榜由旧规则生成，需要更新完整词语候选。' : '此历史批次使用旧提词规则，保留原始记录。'}${operation?.message ? ' ' + operation.message : ''}${!config?.can_review ? ' 更新待审核词榜需要复核权限。' : ''}` : '';
        $('[data-pc-refresh-keywords]').hidden = !config?.can_review || !run?.keyword_refresh_needed || updating;
        $('[data-pc-refresh-keywords]').disabled = busy || cleanupBusy();
        $('[data-pc-cancel-keywords]').hidden = !config?.can_review || !updating;
        $('[data-pc-cancel-keywords]').disabled = busy || operation?.status === 'cancelling';
        const retryKeywords = config?.can_review && run?.keyword_refresh_needed && !updating;
        $('[data-pc-review-refresh-keywords]').hidden = !retryKeywords;
        $('[data-pc-review-refresh-keywords]').disabled = busy || cleanupBusy();
        const blocked = run?.status !== 'awaiting_keywords' ? ''
            : updating ? `正在更新词榜：${operation.stage || '提取完整词语'} · ${Number(operation.processed || 0)} / ${Number(operation.total || 0)}。完成后才能继续。`
            : run.keyword_refresh_needed ? `词榜尚未完成更新，暂不能继续。${operation?.message || ''} 请点击“重试更新词榜”；成功后仍由你手动结束审核。`
            : cleanupBusy() ? '关键词清理尚未收尾，或有删除结果需要核查。请查看本轮清理记录并刷新本轮后继续。'
            : !financialReady() ? '当前后端尚未加载财务保护规则，暂不能继续。请在采集结束后更新后端服务，再刷新页面。' : '';
        $('[data-pc-continue-blocked]').textContent = blocked;
        $('[data-pc-continue-blocked]').hidden = !blocked;
        if (config && !config.can_manage_tasks) syncExclusions = false;
        root.querySelectorAll('[data-pc-sync-exclusions]').forEach(input => {
            input.checked = Boolean(config?.can_manage_tasks && syncExclusions);
            input.disabled = !config?.can_manage_tasks || !config?.can_review || busy || cleanupBlocked() || run?.status !== 'awaiting_keywords';
            input.title = config?.can_manage_tasks ? '只追加到该词所属任务，保留原开关' : '同步排除词需要任务管理权限';
        });
        root.querySelectorAll('[data-pc-sync-retry]').forEach(button => { button.disabled = busy || cleanupBlocked() || running(run); });
        $('#pc-version-notice').hidden = !config || financialReady();
        $('[data-pc-config]').disabled = !config?.can_review || busy || active(run) || cleanupBlocked();
        root.querySelectorAll('[data-pc-write]').forEach(button => { button.hidden = !config?.can_review; });
        $('[data-pc-continue]').hidden = !config?.can_review || run?.status !== 'awaiting_keywords';
        $('[data-pc-start]').disabled = busy || active(run) || cleanupBlocked() || !financialReady();
        $('[data-pc-continue]').disabled = busy || cleanupBlocked() || run?.status !== 'awaiting_keywords' || !financialReady();
        $('[data-pc-continue]').textContent = continuing ? '正在提交审核…' : '完成关键词审核并继续';
        root.querySelectorAll('[data-pc-instant]').forEach(button => { button.disabled = busy || cleanupBlocked(); });
        root.querySelectorAll('[data-pc-cancel]').forEach(button => { button.disabled = busy || cleanupBusy(); });
        root.querySelectorAll('[data-pc-instant]').forEach(button => { button.disabled ||= !financialReady(); });
        resultControls();
    }
    async function action(callback) {
        if (busy || !root.isConnected) return;
        busy = true; root.setAttribute('aria-busy', 'true'); updateControls();
        try { await callback(); }
        catch (error) {
            console.error('商品清理操作失败', error);
            message(error.status === 404 && error.message === 'Not Found' ? '当前服务尚未加载商品清理功能，请在采集结束后重启服务。' : `${error.message}${error.status === 409 ? ' 请刷新本轮后重新操作。' : ''}`);
        } finally { busy = false; root.removeAttribute('aria-busy'); updateControls(); }
    }
    function captureRules() {
        root.querySelectorAll('[data-pc-rule]').forEach(card => {
            const current = rules[card.dataset.pcRule] || {}, sales = {};
            card.querySelectorAll('[data-pc-sales]').forEach(input => { if (input.value !== '') sales[input.dataset.pcSales] = Number(input.value); });
            rules[card.dataset.pcRule] = {...current, target: card.querySelector('[data-pc-target]').value, min_profit: card.querySelector('[data-pc-profit]').value, sales_minimums: sales};
        });
    }
    function renderRules() {
        captureRules();
        const tasks = selectedTasks(), all = form.elements.scope.value === 'all';
        $('[data-pc-task-selector]').hidden = all;
        $('[data-pc-scope-summary]').textContent = all ? `全部 ${tasks.length} 个任务` : `已选 ${tasks.length} 个任务`;
        $('[data-pc-task-rules]').innerHTML = tasks.length ? tasks.map(task => {
            const rule = rules[task.key] || {};
            return `<fieldset class="pc-task-rule" data-pc-rule="${esc(task.key)}"><legend>${esc(task.name)}</legend><label>商品目标<textarea data-pc-target rows="2" maxlength="4000" required placeholder="例如：只要运动鞋，不要书包、衣服、鞋盒和配件">${esc(rule.target ?? task.suggested_goal ?? '')}</textarea></label><div class="pc-fields"><label>最低差价（元）<input data-pc-profit type="number" step="0.01" min="0" value="${esc(rule.min_profit ?? '')}" required></label>${[7, 30, 60].map(days => `<label>${days} 天最低销量（单）<input data-pc-sales="${days}" type="number" min="0" step="1" value="${esc(rule.sales_minimums?.[String(days)] ?? '')}" placeholder="留空不参与"></label>`).join('')}</div></fieldset>`;
        }).join('') : '<p class="pc-empty">选择至少一个任务，为它设置商品目标与门槛。</p>';
        updateControls();
    }
    async function loadSettings() {
        config = await request('/settings'); rules = structuredClone(config.settings.rules || {}); selected = new Set(config.settings.task_keys || []);
        form.elements.scope.value = config.settings.all_tasks ? 'all' : 'selected'; form.elements.threshold.value = config.settings.threshold ?? 80; form.elements.instructions.value = config.settings.instructions || '';
        $('[data-pc-task-choices]').innerHTML = config.tasks.map(task => `<label><input type="checkbox" data-pc-task="${esc(task.key)}" ${selected.has(task.key) ? 'checked' : ''}><span>${esc(task.name)}</span></label>`).join('');
        $('[data-pc-library-task]').innerHTML = taskOptions(config.tasks, false);
        renderRules();
        if (!config.can_review) message('当前可查看批次、词表和下载报表；修改设置、审核及运行需要复核权限。');
    }
    async function saveSettings() {
        if (!config.can_review) throw new Error('当前账号没有复核权限。');
        captureRules();
        const tasks = selectedTasks(), threshold = Number(form.elements.threshold.value);
        if (!tasks.length) throw new Error('请至少勾选一个任务。');
        if (!Number.isInteger(threshold) || threshold < 50 || threshold > 100) throw new Error('文案相似度须为 50%～100% 的整数。');
        tasks.forEach(task => {
            const rule = rules[task.key];
            if (!rule.target.trim() || rule.min_profit === '' || !Number.isFinite(Number(rule.min_profit)) || Number(rule.min_profit) < 0) throw new Error(`请完整填写“${task.name}”的商品目标与最低差价。`);
            if (!Object.keys(rule.sales_minimums).length || Object.values(rule.sales_minimums).some(value => !Number.isInteger(value) || value < 0)) throw new Error(`请为“${task.name}”填写至少一个销量周期，数量须为非负整数。`);
        });
        const savedRules = {...config.settings.rules};
        tasks.forEach(task => { savedRules[task.key] = rules[task.key]; });
        const response = await request('/settings', {settings: {all_tasks: form.elements.scope.value === 'all', task_keys: form.elements.scope.value === 'all' ? [] : [...selected], threshold, instructions: form.elements.instructions.value, rules: savedRules}, expected_revision: config.revision});
        config = {...config, ...response};
    }
    async function loadHistory() {
        const value = await request(`/runs?page=${pages.history}&limit=20`);
        $('[data-pc-history]').innerHTML = value.items.length ? value.items.map(row => `<button class="control-button pc-history-row" data-pc-run="${esc(row.id)}">${esc(row.created_at)} · ${esc(productCleaningLabels[row.status] || row.status)} · ${esc(row.id.slice(0, 8))}</button>`).join('') : '<p class="pc-empty">还没有清理记录。配置任务后即可开始分析。</p>';
        pager('history', value.total_items, 20); return value.items;
    }
    function renderRun(value) {
        const changed = run?.id !== value.id;
        const openDetails = changed ? [] : [...$('#pc-current').querySelectorAll('details')].map(detail => detail.open);
        run = value;
        if (changed) { pages.terms = pages.results = 1; lastStatus = ''; clearResultSelection(); closePendingPreview(); }
        const stats = value.summary || {}, deletion = value.deletion || {};
        const reasonLabels = {duplicate: '重复组', keyword: '确认词命中', irrelevant: '无关商品', profit: '差价不足', sales: '销量不足', manual_pending: '人工删除待处理商品'};
        const reasonRows = Object.entries(reasonLabels).map(([reason, label]) => `<tr><th>${label}</th><td>${Number(stats.by_reason?.[reason] || 0)}</td><td>${Number(deletion.by_reason?.[reason] || 0)}</td></tr>`).join('');
        $('#pc-current').hidden = false;
        $('#pc-current').innerHTML = `<div class="pc-panel-heading"><h3>批次 ${esc(value.id.slice(0, 8))} · ${esc(productCleaningLabels[value.status] || value.status)}</h3>${config.can_review && active(value) ? '<button class="control-button" data-pc-cancel>取消本轮</button>' : ''}</div><p>${esc(value.stage || '')} · ${Number(value.processed || 0)} / ${Number(value.total || 0)}</p><progress max="${Math.max(1, Number(value.total) || 1)}" value="${Number(value.processed || 0)}" aria-label="本轮处理进度"></progress><div class="pc-counts"><span>重复组 <strong>${Number(stats.duplicate_groups ?? stats.groups ?? 0)}</strong></span><span>候选词 <strong>${Number(stats.keywords ?? stats.terms ?? 0)}</strong></span><span>保留 <strong>${Number(stats.retained || 0)}</strong></span><span>待处理 <strong>${Number(stats.pending || 0)}</strong></span><span>实际删除 <strong>${Number(deletion.deleted_records || 0)}</strong> 条记录</span></div>${value.message ? `<p class="pc-notice">${esc(value.message)}</p>` : ''}${(value.warnings || []).map(text => `<p class="pc-notice">${esc(text)}</p>`).join('')}<div class="pc-toolbar">${download(value.export?.table_id || value.table_id, '下载本轮清理表')}<a class="control-button" href="#data-tables">数据表中心</a><button class="control-button" data-pc-refresh>刷新本轮</button></div>`;
        $('#pc-current').insertAdjacentHTML('beforeend', `<details class="pc-breakdown"><summary>查看各阶段数量与实际删除明细</summary><p>商品数量按任务分别统计；实际删除按原始记录计数。同一记录只计入一个主要清理原因。</p><div class="pc-table-scroll"><table class="pc-table"><thead><tr><th>主要原因</th><th>计划商品数</th><th>实际删除记录数</th></tr></thead><tbody>${reasonRows}</tbody></table></div><p>已不存在 ${Number(deletion.already_absent_records || 0)} 条记录 · 保留或失败 ${(deletion.errors || []).length} 项</p>${(deletion.errors || []).map(row => `<p class="pc-notice">${esc(row.task)} · ${esc(row.item_id)}：${esc(row.error || row.message)}</p>`).join('')}</details>`);
        const operation = value.keyword_cleanup;
        if (operation) {
            const result = operation.deletion || {}, changedCount = result.errors?.filter(item => String(item.error).includes('变化')).length || 0;
            $('#pc-current').insertAdjacentHTML('beforeend', `<div class="pc-notice" data-pc-cleanup-status><strong>关键词“${esc(operation.word)}” · ${esc(productCleaningLabels[operation.status] || operation.status)}</strong><p>${esc(operation.stage || '')} · ${Number(operation.processed || 0)} / ${Number(operation.total || 0)}</p><p>实际删除 ${Number(result.deleted_records || 0)} 条 · 已不存在 ${Number(result.already_absent_records || 0)} 条 · 变化跳过 ${changedCount} 项 · 其他失败 ${Math.max(0, (result.errors?.length || 0) - changedCount)} 项</p>${operation.message ? `<p>${esc(operation.message)}</p>` : ''}${download(operation.export?.table_id, '下载本次关键词清理表')}${config.can_review && ['queued', 'running', 'cancelling'].includes(operation.status) ? '<button class="control-button" data-pc-cancel-cleanup>取消本次关键词清理</button>' : ''}${config.can_review && operation.needs_acknowledgement ? '<button class="control-button" data-pc-ack-cleanup>已核查本次删除结果</button>' : ''}</div>`);
        }
        if (operation) {
            $('[data-pc-cleanup-status]').insertAdjacentHTML('beforeend', syncFeedback(operation));
            const protectedNow = Object.values(operation.deletion?.financial_protections || {});
            const note = document.createElement('p');
            note.textContent = `总命中 ${Number(operation.summary?.financial_counts?.total ?? operation.total ?? 0)} 件 · ${financialCountsText(operation.summary?.financial_counts)}；删除前新增保护 ${protectedNow.filter(row => row.financial?.status === 'passed').length} 件、待补全 ${protectedNow.filter(row => row.financial?.status !== 'passed').length} 件。受保护商品保留，本次可清理 0 条时仍会保存词表。`;
            $('[data-pc-cleanup-status]').append(note);
        }
        if (value.keyword_cleanup_history?.length > 1) {
            $('#pc-current').insertAdjacentHTML('beforeend', `<details><summary>关键词清理历史（${value.keyword_cleanup_history.length} 次）</summary>${value.keyword_cleanup_history.map(row => `<p>${esc(row.created_at)} · ${esc(row.word)} · ${esc(productCleaningLabels[row.status] || row.status)} · 实际删除 ${Number(row.deletion?.deleted_records || 0)} 条 ${download(row.export?.table_id, '下载归档表')}</p>`).join('')}</details>`);
            const history = $('#pc-current').lastElementChild;
            value.keyword_cleanup_history.forEach(row => history.insertAdjacentHTML('beforeend', syncFeedback(row)));
        }
        if (['executing', 'unknown'].includes(value.delete_chunk?.status) && !active(value)) {
            $('#pc-current').insertAdjacentHTML('beforeend', `<p class="pc-notice">部分删除结果未知，请先核查原始记录。本轮不会自动重试。${value.deletion_acknowledged ? '已登记人工核查，可以新建清理。' : ''}</p>${config.can_review && !value.deletion_acknowledged ? '<button class="control-button" data-pc-acknowledge>已核查，允许新建清理</button>' : ''}`);
        }
        $('#pc-current').querySelectorAll('details').forEach((detail, index) => { detail.open = Boolean(openDetails[index]); });
        if (Number(stats.pending) > 0) $('#pc-current').insertAdjacentHTML('beforeend', '<button class="control-button" data-pc-open-pending>查看待处理商品</button>');
        if (value.result_cleanup_history?.length) {
            $('#pc-current').insertAdjacentHTML('beforeend', `<details data-pc-pending-history><summary>待处理商品手动删除记录（${value.result_cleanup_history.length} 次）</summary>${value.result_cleanup_history.map(row => {
                const receipt = row.deletion || {}, changed = (receipt.errors || []).filter(item => String(item.error).includes('变化')).length;
                return `<div class="pc-notice"><strong>${esc(row.created_at)} · ${esc(productCleaningLabels[row.status] || row.status)}</strong><p>${esc(row.stage || '')} · ${Number(row.processed || 0)} / ${Number(row.total || 0)}</p><p>实际删除 ${Number(receipt.deleted_records || 0)} 条 · 已不存在 ${Number(receipt.already_absent_records || 0)} 条 · 变化跳过 ${changed} 项 · 其他失败 ${Math.max(0, (receipt.errors || []).length - changed)} 项</p>${row.message ? `<p>${esc(row.message)}</p>` : ''}${download(row.export?.table_id, '下载本次删除归档表')}${config.can_review && ['queued', 'running', 'cancelling'].includes(row.status) ? `<button class="control-button" data-pc-cancel-pending="${esc(row.id)}">取消本次删除</button>` : ''}${config.can_review && row.needs_acknowledgement ? `<button class="control-button" data-pc-ack-pending="${esc(row.id)}">已核查本次删除结果</button>` : ''}</div>`;
            }).join('')}</details>`);
            if (value.keyword_cleanup_busy || value.keyword_cleanup_blocked) $('[data-pc-pending-history]').open = true;
        }
        const stage = ['complete', 'failed', 'cancelled', 'interrupted'].includes(value.status) ? 4 : value.status === 'awaiting_keywords' ? 2 : value.status === 'processing' || /判断|筛选|归档|删除|清理/.test(value.stage || '') ? 3 : 1;
        root.querySelectorAll('[data-pc-step]').forEach(element => { const index = Number(element.dataset.pcStep); element.classList.toggle('is-current', index === stage); element.classList.toggle('is-done', index < stage); if (index === stage) element.setAttribute('aria-current', 'step'); else element.removeAttribute('aria-current'); });
        $('#pc-keywords').hidden = value.has_snapshot === false || !['awaiting_keywords', 'processing', 'complete', 'failed', 'cancelled', 'interrupted'].includes(value.status);
        $('[data-pc-continue]').hidden = !config.can_review || value.status !== 'awaiting_keywords';
        $('#pc-results').hidden = active(value);
        if (changed) { $('[data-pc-term-task]').innerHTML = taskOptions(value.tasks || config.tasks); $('[data-pc-result-task]').innerHTML = taskOptions(value.tasks || config.tasks); }
        updateControls();
    }
    function financialCountsText(counts) {
        if (!counts) return '财务统计待刷新';
        return `可清理 ${Number(counts.eligible || 0)} 件 · 达标保护 ${Number(counts.protected || 0)} 件 · 待补全 ${Number(counts.pending || 0)} 件`;
    }
    async function loadTerms() {
        if (!run || $('#pc-keywords').hidden) return;
        const params = new URLSearchParams({task_key: $('[data-pc-term-task]').value, status: $('[data-pc-term-status]').value, page: pages.terms, limit: 30});
        const value = await request(`/runs/${run.id}/terms?${params}`); terms = value.items;
        $('[data-pc-terms]').innerHTML = terms.length ? terms.map((row, index) => {
            const task = (run.tasks || config.tasks).find(task => task.key === row.task_key)?.name || row.task || row.task_key;
            const confirm = config.can_review && run.status === 'awaiting_keywords'
                ? `<button class="control-button primary-btn" data-pc-instant="${index}"${busy || cleanupBlocked() || !financialReady() ? ' disabled' : ''}>确认假货词并清理商品</button>` : '';
            return `<article class="pc-keyword-item" role="listitem"><div class="pc-keyword-heading"><strong>${esc(row.word)}</strong><span class="pc-keyword-task">${esc(task)}</span>${confirm}</div><p class="pc-keyword-sentence">${productCleaningKeywordSentence(row.example, row.word)}</p></article>`;
        }).join('') : '<p class="pc-empty">当前筛选没有候选词。可以切换任务或查看全部候选。</p>';
        pager('terms', value.total_items);
    }
    async function startKeywordCleanup(taskKey, word) {
        if (run.status !== 'awaiting_keywords' || cleanupBlocked()) return;
        const sync = Boolean(config.can_manage_tasks && syncExclusions);
        const key = JSON.stringify([run.id, taskKey, word, run.revision, sync]);
        if (!cleanupRequests.has(key)) cleanupRequests.set(key, crypto.randomUUID());
        await request(`/runs/${run.id}/keyword-cleanups`, {task_key: taskKey, word, expected_revision: run.revision, request_id: cleanupRequests.get(key), ...(config.can_manage_tasks !== undefined ? {sync_exclude_keywords: sync} : {})});
        pages.terms = 1;
        message('正在确认词表并归档，校验成功后仅清理本任务内明确未达标的命中商品；达标和待补全的保留。');
        await showRun(run.id, true); await loadLibrary();
    }
    async function loadResults() {
        if (!run || $('#pc-results').hidden) return;
        const params = new URLSearchParams({category, task_key: $('[data-pc-result-task]').value, page: pages.results, limit: 30});
        const value = await request(`/runs/${run.id}/results?${params}`);
        if (!value.items.length && pages.results > 1) { pages.results = Math.max(1, Math.ceil(value.total_items / 30)); return loadResults(); }
        resultRows = value.items; resultTotal = value.total_items;
        $('[data-pc-results]').innerHTML = value.items.length ? value.items.map(row => `<tr><td><strong>${esc(row.title || '无标题')}</strong><small>${esc(row.item_id)}</small>${productCleaningLink(row.link)}<details><summary>商品原文</summary><div class="pc-original">${esc(row.description)}</div></details></td><td>${esc(row.task || row.task_name || '')}</td><td>${esc(row.message || row.reason || row.action || '')}${row.action === 'delete' ? `<small>实际删除 ${Number(row.deletion?.deleted_records || 0)} 条 · 已不存在 ${Number(row.deletion?.absent_records || 0)} 条</small>` : ''}</td><td>${row.profit_cents == null ? '差价待补全' : `差价 ${(Number(row.profit_cents) / 100).toFixed(2)} 元`}<small>${Object.entries(row.sales || {}).map(([days, count]) => `${esc(days)} 天：${count == null ? '缺失' : esc(count)} 单`).join(' / ')}</small></td></tr>`).join('') : '<tr><td colspan="4" class="pc-empty">本轮没有此类商品记录。</td></tr>';
        pager('results', value.total_items);
        if (category === 'pending' && pendingReady()) root.querySelectorAll('[data-pc-results] tr').forEach((tr, index) => {
            if (!resultRows[index]?.selection_id) return;
            const label = document.createElement('label'), input = document.createElement('input');
            input.type = 'checkbox'; input.dataset.pcResultCheck = String(index); input.setAttribute('aria-label', `选择商品 ${resultRows[index].item_id}`);
            label.append(input, document.createTextNode('选择')); tr.children[0].prepend(label, document.createElement('br'));
            const button = document.createElement('button'); button.className = 'control-button'; button.dataset.pcResultOne = String(index); button.textContent = '删除此商品'; tr.children[2].append(button);
        });
        resultControls();
    }
    async function deletePending(single) {
        if (!pendingReady() || cleanupBlocked()) return;
        $('[data-pc-result-message]').textContent = '正在读取所选商品的当前记录，暂未删除。';
        const selection = {task_key: $('[data-pc-result-task]').value, selected_ids: single ? [single.selection_id] : [...resultSelected], all_matching: single ? false : resultAll, excluded_ids: single ? [] : [...resultExcluded], expected_revision: run.revision};
        closePendingPreview(); pendingPreview = {runId: run.id, selection}; pages.pendingPreview = 1;
        await loadPendingPreview();
        $('#pc-pending-preview').scrollIntoView({behavior: 'instant', block: 'start'});
    }
    async function loadPendingPreview() {
        if (!pendingPreview || pendingPreview.runId !== run.id) return;
        const current = pendingPreview;
        const checked = await request(`/runs/${run.id}/pending-deletions/preview?${new URLSearchParams({page: pages.pendingPreview, limit: 30})}`, current.selection);
        if (pendingPreview !== current || run?.id !== current.runId || !root.isConnected) return;
        if (checked.preview_version !== 2) { closePendingPreview(); throw new Error('后端尚未加载当前记录预览，请更新后端服务后重试。'); }
        if (pendingPreview.token && pendingPreview.token !== checked.preview_token) { closePendingPreview(); const text = '所选记录在核对期间有变化，请重新点击删除并核对，未开始删除。'; $('[data-pc-result-message]').textContent = text; throw new Error(text); }
        pendingPreview.token = checked.preview_token; pendingPreview.checked = checked;
        $('#pc-pending-preview').hidden = false;
        $('[data-pc-pending-preview-summary]').textContent = `所选 ${checked.products} 件商品 · 当前原始记录 ${checked.present_records} 条 · 已不存在 ${checked.absent_records} 条 · 自分析后已更新 ${checked.changed_products} 件。任务：${checked.tasks.join('、')}。`;
        $('[data-pc-pending-preview-rows]').innerHTML = checked.items.map(row => `<tr><td><strong>${esc(row.title || '无标题')}</strong><small>${esc(row.item_id)}</small>${productCleaningLink(row.link)}${(row.current_versions || []).map(version => `<details><summary>${esc(version.source)}${version.absent ? '（已不存在）' : ''} · 查看当前原文</summary><div class="pc-original">${esc(version.title)}\n${esc(version.description)}</div></details>`).join('')}</td><td>${esc(row.task)}</td><td>${row.absent_at_preview ? '原有来源已不存在，确认后登记回执' : row.changed_since_analysis ? '已更新，将按当前预览归档删除' : '与分析时一致'}${row.financial?.message ? `<small>当前财务：${esc(row.financial.message)}</small>` : ''}</td></tr>`).join('');
        pager('pendingPreview', checked.total_items); resultControls();
        $('[data-pc-result-message]').textContent = '当前记录已加载，请核对下方预览，再确认删除。';
    }
    async function confirmPendingDeletion() {
        if (!pendingPreview?.token || !pendingReady() || cleanupBlocked()) return;
        const {selection, checked, token} = pendingPreview;
        if (selection.expected_revision !== run.revision) { closePendingPreview(); throw new Error('本轮状态已变化，请重新核对待处理商品。'); }
        if (!window.confirm(`确认手动删除 ${checked.products} 件待处理商品、${checked.present_records} 条当前原始记录？\n任务：${checked.tasks.join('、')}\n已不存在 ${checked.absent_records} 条。会先保存当前记录归档，再从结果查看和人工处理中删除；预览后再次变化的记录跳过。`)) return;
        const key = JSON.stringify([run.id, selection, token]);
        if (!pendingRequests.has(key)) pendingRequests.set(key, crypto.randomUUID());
        try {
            await request(`/runs/${run.id}/pending-deletions`, {...selection, preview_token: token, request_id: pendingRequests.get(key)});
        } catch (error) { if (error.status === 409) closePendingPreview(); throw error; }
        closePendingPreview(); clearResultSelection(); message('正在归档已核对的当前记录，校验成功后删除原始记录。可在本轮手动删除记录查看进度与回执。');
        $('[data-pc-result-message]').textContent = '正在归档已核对的当前记录，校验成功后删除；以实际回执为准。';
        await showRun(run.id, true);
    }
    async function loadLibrary() {
        const taskKey = $('[data-pc-library-task]').value;
        if (!taskKey) { $('[data-pc-library]').innerHTML = '<tr><td colspan="4">还没有可查看的任务。</td></tr>'; pager('library', 0); return; }
        const params = new URLSearchParams({task_key: taskKey, status: $('[data-pc-library-status]').value, page: pages.library, limit: 30});
        library = await request(`/libraries?${params}`);
        $('[data-pc-library-download]').innerHTML = download(library.table_id, '下载当前累计词表');
        $('[data-pc-library]').innerHTML = library.items.length ? library.items.map((row, index) => {
            const status = row.status || (row.enabled === false ? 'paused' : 'enabled');
            const actionName = status === 'enabled' || status === 'confirmed' ? 'pause' : status === 'paused' ? 'enable' : 'restore';
            return `<tr><td><strong>${esc(row.word)}</strong>${row.example ? `<div class="pc-original">${esc(row.example)}</div>` : ''}</td><td>${Number(row.hit_count ?? row.total_hits ?? row.cumulative_hit_count ?? 0)} 件</td><td>${esc(row.first_confirmed_at || row.created_at || '')}<small>${esc(row.last_seen_at || row.last_hit_at || '')}</small></td><td>${esc({enabled: '已启用', confirmed: '已启用', paused: '已暂停', removed: '已移除', ignored: '已忽略'}[status] || status)}${config.can_review ? `<div class="pc-toolbar"><button class="control-button" data-pc-library-action="${actionName}" data-index="${index}">${{pause: '暂停', enable: '启用', restore: '恢复'}[actionName]}</button>${!['removed', 'ignored'].includes(status) ? `<button class="control-button" data-pc-library-action="remove" data-index="${index}">移除</button>` : ''}</div>` : ''}</td></tr>`;
        }).join('') : '<tr><td colspan="4" class="pc-empty">此任务还没有符合条件的词条。人工确认的假货词会持续累积在这里。</td></tr>';
        pager('library', library.total_items);
        const versions = await request(`/libraries/versions?${new URLSearchParams({task_key: taskKey})}`);
        $('[data-pc-versions]').innerHTML = versions.items.length ? versions.items.map(row => `<div class="pc-toolbar">版本 ${esc(String(row.version).slice(0, 8))} · ${esc(row.created_at)} ${download(row.table_id, '下载此版本')}</div>`).join('') : '<p>词表生成后可在这里查看历史版本。</p>';
    }
    async function showRun(id, refresh = false) {
        clearTimeout(timer);
        let value = await request(`/runs/${encodeURIComponent(id)}`);
        if (value.keyword_refresh && !keywordRefreshing(value)) keywordRefreshRequests.delete(JSON.stringify([id, value.revision]));
        const needsVersionAttempt = !value.keyword_refresh || (config.keyword_version && !sameKeywordVersion(value.keyword_refresh.keyword_version, config.keyword_version));
        if (value.keyword_refresh_needed && config.can_review && needsVersionAttempt && !value.keyword_cleanup_busy && !value.keyword_cleanup_blocked && !keywordRefreshAttempted.has(id)) {
            keywordRefreshAttempted.add(id);
            try { value = await requestKeywordRefresh(value); }
            catch (error) { console.error('旧词榜自动更新未启动', error); message(`词榜尚未更新：${error.message}，可点击“按新规则更新词榜”重试。`); }
        }
        if (value.keyword_cleanup && !value.keyword_cleanup.working_published) {
            await request(`/runs/${encodeURIComponent(id)}/keyword-cleanups/${encodeURIComponent(value.keyword_cleanup.id)}`);
            value = await request(`/runs/${encodeURIComponent(id)}`);
        }
        if (value.result_cleanup && !value.result_cleanup.working_published) {
            await request(`/runs/${encodeURIComponent(id)}/pending-deletions/${encodeURIComponent(value.result_cleanup.id)}`);
            value = await request(`/runs/${encodeURIComponent(id)}`);
        }
        const changed = run?.id !== value.id, statusChanged = lastStatus !== value.status || run?.revision !== value.revision;
        // 子操作回执可能先于父批次修订号被读到；完成后必须刷新商品，不能只更新统计卡片。
        const resultSignature = JSON.stringify([value.id, value.status, value.revision, value.working_snapshot,
            value.summary?.retained, value.summary?.pending, value.deletion?.deleted_records, value.deletion?.already_absent_records,
            value.deletion?.errors, ...[value.keyword_cleanup, value.result_cleanup].map(operation => operation &&
                [operation.id, operation.status, operation.working_published, operation.export?.table_id])]);
        const resultsChanged = lastResultSignature !== resultSignature;
        if (run?.id === value.id && run?.revision !== value.revision) { clearResultSelection(); closePendingPreview(); }
        if (run?.working_snapshot !== value.working_snapshot) pages.terms = 1;
        renderRun(value);
        if (changed || statusChanged || resultsChanged || refresh) {
            await loadTerms(); await loadResults();
            lastResultSignature = resultSignature;
        }
        lastStatus = value.status;
        if (running(value) || value.keyword_cleanup_busy || keywordRefreshing(value)) {
            const poll = () => { if (!root.isConnected) return; if (busy) timer = setTimeout(poll, 500); else action(() => showRun(id)); };
            timer = setTimeout(poll, 2000);
        }
    }
    async function requestKeywordRefresh(value) {
        const key = JSON.stringify([value.id, value.revision]);
        if (!keywordRefreshRequests.has(key)) keywordRefreshRequests.set(key, crypto.randomUUID());
        const result = await request(`/runs/${value.id}/refresh-keywords`, {expected_revision: value.revision, request_id: keywordRefreshRequests.get(key)});
        keywordRefreshRequests.delete(key);
        return result;
    }
    async function continueReview() {
        const key = JSON.stringify([run.id, run.revision]);
        if (!continueRequests.has(key)) continueRequests.set(key, crypto.randomUUID());
        continuing = true;
        message('正在提交关键词审核，请稍候；你可以在本轮进度中查看后续筛选状态。');
        updateControls();
        try {
            const value = await request(`/runs/${run.id}/continue`, {expected_revision: run.revision, request_id: continueRequests.get(key)});
            continueRequests.delete(key);
            message('关键词审核已结束，开始筛选与归档；保存校验成功后执行清理。');
            await showRun(value.id || run.id, true);
        } catch (error) {
            if (error.status && error.status < 500) continueRequests.delete(key);
            throw error;
        } finally { continuing = false; }
    }
    form.onsubmit = event => { event.preventDefault(); action(async () => { await saveSettings(); message('清理规则已保存。'); }); };
    form.addEventListener('change', event => {
        if (event.target.name === 'scope') renderRules();
        if (event.target.matches('[data-pc-task]')) { if (event.target.checked) selected.add(event.target.dataset.pcTask); else selected.delete(event.target.dataset.pcTask); renderRules(); }
    });
    $('[data-pc-task-search]').oninput = event => root.querySelectorAll('[data-pc-task]').forEach(input => { input.closest('label').hidden = !input.closest('label').textContent.toLocaleLowerCase().includes(event.target.value.toLocaleLowerCase()); });
    root.addEventListener('change', event => {
        if (event.target.matches('[data-pc-sync-exclusions]')) { syncExclusions = event.target.checked; updateControls(); }
        if (event.target.matches('[data-pc-term-task], [data-pc-term-status]')) action(async () => { pages.terms = 1; await loadTerms(); });
        if (event.target.matches('[data-pc-result-task]')) action(async () => { closePendingPreview(); clearResultSelection(); pages.results = 1; await loadResults(); });
        if (event.target.matches('[data-pc-result-check], [data-pc-result-page]')) {
            closePendingPreview();
            const rows = event.target.matches('[data-pc-result-page]') ? resultRows : [resultRows[Number(event.target.dataset.pcResultCheck)]];
            rows.forEach(row => { const collection = resultAll ? resultExcluded : resultSelected; if (event.target.checked !== resultAll) collection.add(row.selection_id); else collection.delete(row.selection_id); });
            resultControls();
        }
        if (event.target.matches('[data-pc-library-task], [data-pc-library-status]')) action(async () => { pages.library = 1; await loadLibrary(); });
    });
    root.addEventListener('click', event => {
        const button = event.target.closest('button'); if (!button || button.disabled) return;
        if (button.hasAttribute('data-pc-select-all')) { root.querySelectorAll('[data-pc-task]').forEach(input => { if (!input.closest('label').hidden) { input.checked = true; selected.add(input.dataset.pcTask); } }); renderRules(); }
        if (button.hasAttribute('data-pc-select-none')) { selected.clear(); root.querySelectorAll('[data-pc-task]').forEach(input => { input.checked = false; }); renderRules(); }
        if (button.hasAttribute('data-pc-start')) action(async () => { await saveSettings(); const value = await request('/runs', {request_id: crypto.randomUUID()}); $('#pc-settings').open = false; message('正在分析本轮固定快照。出现待审核词时会暂停，等待你确认。'); await loadHistory(); await showRun(value.id); });
        if (button.hasAttribute('data-pc-refresh')) action(async () => { if (run) await showRun(run.id, true); await loadHistory(); });
        if (button.hasAttribute('data-pc-refresh-keywords') || button.hasAttribute('data-pc-review-refresh-keywords')) action(async () => { keywordRefreshAttempted.add(run.id); await requestKeywordRefresh(run); await showRun(run.id, true); });
        if (button.hasAttribute('data-pc-cancel-keywords')) action(async () => { await request(`/runs/${run.id}/refresh-keywords/${run.keyword_refresh.id}/cancel`, {}); await showRun(run.id, true); });
        if (button.dataset.pcRun) action(() => showRun(button.dataset.pcRun, true));
        if (button.hasAttribute('data-pc-cancel')) action(async () => { await request(`/runs/${run.id}/cancel`, {}); message('已请求取消，将在安全边界停止。已经完成的删除以运行记录为准。'); await showRun(run.id, true); });
        if (button.hasAttribute('data-pc-acknowledge')) action(async () => {
            if (!window.confirm('确认已核查本轮原始记录？此操作只允许新建清理，不会重试本轮删除。')) return;
            await request(`/runs/${run.id}/acknowledge-deletion`, {}); await showRun(run.id, true);
        });
        if (button.hasAttribute('data-pc-continue')) action(continueReview);
        if (button.dataset.pcInstant !== undefined) action(async () => { const term = terms[Number(button.dataset.pcInstant)]; await startKeywordCleanup(term.task_key, term.word); });
        if (button.hasAttribute('data-pc-cancel-cleanup')) action(async () => { await request(`/runs/${run.id}/keyword-cleanups/${run.keyword_cleanup.id}/cancel`, {}); await showRun(run.id, true); });
        if (button.hasAttribute('data-pc-ack-cleanup')) action(async () => { await request(`/runs/${run.keyword_cleanup.id}/acknowledge-deletion`, {}); await showRun(run.id, true); });
        if (button.dataset.pcSyncRetry) action(async () => {
            const operationId = button.dataset.pcSyncRetry, key = JSON.stringify([run.id, operationId]);
            if (!syncRequests.has(key)) syncRequests.set(key, crypto.randomUUID());
            const receipt = await request(`/runs/${run.id}/keyword-cleanups/${operationId}/sync-exclusions`, {request_id: syncRequests.get(key)});
            syncRequests.delete(key);
            await showRun(run.id, true); message(`任务排除词：${receipt.message}；未重新执行商品清理。`);
        });
        if (button.dataset.pcCategory || button.hasAttribute('data-pc-open-pending')) action(async () => { closePendingPreview(); category = button.dataset.pcCategory || 'pending'; clearResultSelection(); pages.results = 1; root.querySelectorAll('[data-pc-category]').forEach(tab => { const selected = tab.dataset.pcCategory === category; tab.classList.toggle('is-active', selected); tab.setAttribute('aria-selected', String(selected)); }); await loadResults(); if (button.hasAttribute('data-pc-open-pending')) $('#pc-results').scrollIntoView({behavior: 'instant', block: 'start'}); });
        if (button.hasAttribute('data-pc-result-all')) { closePendingPreview(); clearResultSelection(); resultAll = true; resultControls(); }
        if (button.hasAttribute('data-pc-result-none')) { closePendingPreview(); clearResultSelection(); resultControls(); }
        if (button.hasAttribute('data-pc-result-delete')) action(() => deletePending());
        if (button.dataset.pcResultOne !== undefined) action(() => deletePending(resultRows[Number(button.dataset.pcResultOne)]));
        if (button.hasAttribute('data-pc-pending-confirm')) action(confirmPendingDeletion);
        if (button.hasAttribute('data-pc-pending-preview-close')) closePendingPreview();
        if (button.dataset.pcCancelPending) action(async () => { await request(`/runs/${run.id}/pending-deletions/${button.dataset.pcCancelPending}/cancel`, {}); await showRun(run.id, true); });
        if (button.dataset.pcAckPending) action(async () => { if (!window.confirm('确认已核查原始记录？此操作不会重试状态未知的删除。')) return; await request(`/runs/${button.dataset.pcAckPending}/acknowledge-deletion`, {}); await showRun(run.id, true); });
        if (button.dataset.pcLibraryAction) action(async () => { const term = library.items[Number(button.dataset.index)]; await request('/libraries', {task_key: $('[data-pc-library-task]').value, word: term.word, action: button.dataset.pcLibraryAction, expected_revision: library.revision}); await loadLibrary(); message('任务词表已更新；已归档的历史文件继续保留。'); });
        if (button.dataset.pcPage) action(async () => { const name = button.dataset.pcPage; pages[name] += Number(button.dataset.direction); const loaders = {terms: loadTerms, results: loadResults, library: loadLibrary, history: loadHistory, pendingPreview: loadPendingPreview}; await loaders[name](); });
    });
    await action(async () => { await loadSettings(); const history = await loadHistory(); if (history.length) { $('#pc-settings').open = false; await showRun(history[0].id); } await loadLibrary(); });
}
