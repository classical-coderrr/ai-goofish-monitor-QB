// 主流程只整理商品文案及关键词，旧审核页面通过历史入口保留。
function organizeDeleteToolbar(kind) {
    return `<div class="cleaning-toolbar organize-delete-tools" data-delete-tools="${kind}" hidden><button class="control-button" data-delete-all="${kind}">全选当前列表（全部分页）</button><button class="control-button" data-delete-clear="${kind}">清空选择</button><button class="control-button organize-delete-button" data-delete-submit="${kind}" disabled>删除所选及原始记录</button><span data-delete-count="${kind}" aria-live="polite"></span></div>`;
}

templates['duplicate-review'] = () => `<section id="product-organize-section" class="content-section">
    <div class="section-header"><div><h2>商品分组与提词</h2><p>重复商品自动提取，单条商品由你选择关键词。</p></div><div class="cleaning-toolbar"><a href="#results" class="control-button">返回结果查看</a><a href="#data-tables" class="control-button">数据表中心</a></div></div>
    <p id="organize-status" role="status" aria-live="polite"></p>
    ${typeof organizeAgentTemplate === 'function' ? organizeAgentTemplate() : ''}
    <details id="organize-options-panel" class="cleaning-panel" open><summary>选择任务与文案相似度</summary><form id="organize-options">${cleaningTaskScopeTemplate('organize-task-scope')}
        <div class="cleaning-fields"><label>文案相似度（50%～100%）<input name="threshold" type="number" min="50" max="100" step="1" value="80" required></label></div>
        <p>按标题和描述比较，相似度默认 80%。同一商品跨任务只计一次，分析覆盖全部分页，也包括人工处理商品。</p>
        <div class="cleaning-toolbar"><button class="control-button" id="organize-start">分析并自动提词</button><button type="button" id="organize-cancel" class="control-button" hidden>取消分析</button></div>
    </form></details>
    <details id="organize-history-panel" class="cleaning-panel"><summary>历史批次与早期记录</summary><div id="organize-history"></div><div class="cleaning-toolbar"><button id="organize-history-prev" class="control-button">上一页历史</button><span id="organize-history-page"></span><button id="organize-history-next" class="control-button">下一页历史</button><a href="#duplicate-review-legacy" class="control-button">查看早期审核与提词记录</a></div></details>
    <div id="organize-result" hidden><p id="organize-summary" class="organize-summary"></p><p id="organize-scope"></p><p id="organize-delete-warning" class="duplicate-caution" hidden></p>
        <div class="cleaning-toolbar"><button id="organize-reanalyze" class="control-button">调整任务／重新分析</button><button id="organize-export" class="control-button">导出本批次关键词整理表</button><span>重复组自动词与已处理单条合并为一张表；未处理单条暂不导出。</span></div><div id="organize-download"></div>
        <div class="cleaning-toolbar" role="group" aria-label="商品列表"><button id="organize-groups-tab" class="control-button is-active" aria-pressed="true">重复商品</button><button id="organize-singles-tab" class="control-button" aria-pressed="false">单条待处理</button><button id="organize-reload" class="control-button">刷新当前列表</button></div>
        <div id="organize-groups-panel"><p>组内至少两件不同商品出现的短语会自动提取，按命中件数排序；无需逐组确认。</p>${organizeDeleteToolbar('groups')}<div id="organize-groups"></div><div class="cleaning-toolbar"><button id="organize-groups-prev" class="control-button">上一页组</button><span id="organize-groups-page"></span><button id="organize-groups-next" class="control-button">下一页组</button></div></div>
        <div id="organize-singles-panel" hidden><div class="cleaning-toolbar"><label>处理状态 <select id="organize-single-filter"><option value="pending">待处理</option><option value="all">全部单条</option><option value="extracted">已提取</option><option value="skipped">已跳过</option></select></label></div><p>划选标题或描述中的短语，或输入其中的原文，添加后确认提取；没有要保留的词可直接跳过。</p>${organizeDeleteToolbar('singles')}<div id="organize-singles"></div><div class="cleaning-toolbar"><button id="organize-singles-prev" class="control-button">上一页商品</button><span id="organize-singles-page"></span><button id="organize-singles-next" class="control-button">下一页商品</button></div></div>
    </div></section>`;

async function initializeProductOrganizeView() {
    const root = document.getElementById('product-organize-section'), $ = selector => root.querySelector(selector), esc = dewuEscape;
    root.addEventListener('error', event => { if (event.target.tagName === 'IMG') { console.error('商品图片加载失败'); event.target.hidden = true; } }, true);
    const request = (path, body) => cleaningRequest(`/duplicates/organize${path}`, body);
    const shared = (path, body) => cleaningRequest(`/duplicates${path}`, body);
    let settings, job, watching, busy = false, tab = 'groups', groupsPage = 1, singlesPage = 1, historyPage = 1;
    const drafts = new Map(), singleRows = new Map();
    const deletionSelections = {groups: {all: false, ids: new Set(), excluded: new Set(), total: 0}, singles: {all: false, ids: new Set(), excluded: new Set(), total: 0}};
    let batchVersion = null, deleteBlocked = false;
    const message = text => { if (root.isConnected) $('#organize-status').textContent = text; };
    const scope = initializeCleaningTaskScope($('#organize-task-scope'));
    const labels = {queued: '等待分析', running: '分析中', cancelling: '取消中', complete: '已完成', failed: '失败', interrupted: '已中断', cancelled: '已取消'};
    const processingLabels = {pending: '待处理', extracted: '已提取', skipped: '已跳过'};
    const normalize = text => text.normalize('NFKC').toLowerCase().trim();
    const link = (url, text) => /^https?:\/\//i.test(url || '') ? `<a href="${dewuSafeLink(url)}" target="_blank" rel="noopener noreferrer">${esc(text)}</a>` : '';
    const highlight = (text, word) => {
        const source = Array.from(text || ''), points = [], marked = new Set(); let normalized = '';
        source.forEach((character, index) => { const part = character.normalize('NFKC').toLowerCase(); normalized += part; for (let i = 0; i < part.length; i++) points.push(index); });
        const target = normalize(word || ''); let start = target ? normalized.indexOf(target) : -1;
        while (start >= 0) { for (let i = points[start]; i <= points[start + target.length - 1]; i++) marked.add(i); start = normalized.indexOf(target, start + target.length); }
        return source.map((character, index) => marked.has(index) ? `<mark>${esc(character)}</mark>` : esc(character)).join('');
    };
    async function action(callback) {
        if (busy || !root.isConnected) return;
        busy = true; root.setAttribute('aria-busy', 'true');
        try { await callback(); } catch (error) { console.error('商品分组与提词操作失败', error); message(error.message === 'Not Found' ? '当前服务尚未加载商品分组与提词功能。请在采集结束后重启服务，再刷新页面。' : error.message); }
        finally { busy = false; root.removeAttribute('aria-busy'); }
    }
    function syncDeleteSelection(kind) {
        const selected = deletionSelections[kind], count = selected.all ? Math.max(0, selected.total - selected.excluded.size) : selected.ids.size;
        root.querySelectorAll(`[data-delete-select="${kind}"]`).forEach(input => { input.checked = selected.all ? !selected.excluded.has(input.value) : selected.ids.has(input.value); });
        $(`[data-delete-count="${kind}"]`).textContent = `已选择 ${count} ${kind === 'groups' ? '组' : '件'}${selected.all ? '（包含全部分页）' : '（跨页保留）'}`;
        $(`[data-delete-submit="${kind}"]`).disabled = !settings?.can_review || deleteBlocked || !count;
    }
    function clearDeleteSelection(kind) {
        const value = deletionSelections[kind]; value.all = false; value.ids.clear(); value.excluded.clear(); syncDeleteSelection(kind);
    }
    function updateVersion(version) {
        if (batchVersion !== null && batchVersion !== version) { clearDeleteSelection('groups'); clearDeleteSelection('singles'); }
        batchVersion = version;
    }
    function summary(value) {
        updateVersion(value.version);
        deleteBlocked = Boolean(value.delete_active);
        $('#organize-delete-warning').hidden = !value.delete_active && !value.requires_reanalysis;
        $('#organize-delete-warning').textContent = value.delete_active ? '删除正在执行或上次结果尚未确认。请核查原始记录；若服务曾中断，请重新分析。不会自动重复删除。' : '部分原始记录未完成删除，请核查后重新分析。该批次暂不生成新导出，历史 Excel 保留。';
        $('#organize-export').disabled = Boolean(value.delete_active || value.requires_reanalysis);
        syncDeleteSelection('groups'); syncDeleteSelection('singles');
        $('#organize-summary').textContent = `共 ${value.total_documents} 件商品 · 重复 ${value.group_count} 组 / ${value.grouped_documents} 件 · 自动关键词 ${value.keyword_count} 条 · 单条 ${value.single_count} 件（待处理 ${value.pending}，已提取 ${value.extracted}，已跳过 ${value.skipped}）`;
        $('#organize-groups-tab').textContent = `重复商品（${value.group_count} 组）`;
        $('#organize-singles-tab').textContent = `单条待处理（${value.pending} 件）`;
    }
    function switchTab(value) {
        tab = value; $('#organize-groups-panel').hidden = value !== 'groups'; $('#organize-singles-panel').hidden = value !== 'singles';
        for (const name of ['groups', 'singles']) { $(`#organize-${name}-tab`).classList.toggle('is-active', value === name); $(`#organize-${name}-tab`).setAttribute('aria-pressed', String(value === name)); }
    }
    async function history() {
        const value = await request(`/jobs?page=${historyPage}&limit=20`);
        $('#organize-history').innerHTML = value.items.length ? value.items.map(row => `<button class="control-button organize-history-row" data-history="${esc(row.id)}">${esc(row.created_at)} · 相似度 ${row.options.threshold}% · ${esc(labels[row.status])} · ${esc(row.id.slice(0, 8))}</button>`).join('') : '<p>还没有整理批次。</p>';
        $('#organize-history-page').textContent = `第 ${historyPage} 页 · 共 ${value.total_items} 批`;
        $('#organize-history-prev').disabled = historyPage <= 1; $('#organize-history-next').disabled = historyPage * 20 >= value.total_items;
        return value.items;
    }
    const termRows = terms => terms.map(term => `<tr><td><strong>${esc(term.word)}</strong></td><td>${term.hit_count} 件 · ${term.coverage}%</td><td><div class="organize-example">${highlight(term.example, term.word)}</div>${link(term.example_link, '查看示例商品')}</td></tr>`).join('');
    async function loadGroups() {
        const value = await request(`/jobs/${job.id}/groups?page=${groupsPage}&limit=10`);
        if (!value.items.length && groupsPage > 1 && value.total_items <= (groupsPage - 1) * 10) { groupsPage = Math.max(1, Math.ceil(value.total_items / 10)); return loadGroups(); }
        if (value.version != null) updateVersion(value.version);
        deletionSelections.groups.total = value.total_items;
        $('#organize-groups').innerHTML = value.items.length ? value.items.map(group => `<article class="cleaning-panel organize-group" data-group="${esc(group.id)}"><div class="duplicate-group-heading"><h3><label><input type="checkbox" data-delete-select="groups" value="${esc(group.id)}" aria-label="选择删除第 ${group.number} 组全部商品" ${settings.can_review ? '' : 'disabled'}> 第 ${group.number} 组 · ${group.size} 件商品</label></h3><span>${group.mode === 'combined' ? '标题与描述' : '仅标题比较'} · 与代表文案最低相似度 ${group.min_similarity}%</span></div><p>${esc(group.representative.title || '无标题')}</p>
            ${group.keyword_count ? `<div class="cleaning-table-scroll"><table class="cleaning-table organize-terms"><thead><tr><th>重复关键词</th><th>命中商品 / 组内占比</th><th>原文示例</th></tr></thead><tbody>${termRows(group.keywords)}</tbody></table></div>` : '<p>未发现重复关键词，导出时会保留说明。</p>'}
            <button class="control-button" data-more-terms="${esc(group.id)}" data-page="2" ${group.keyword_count <= 20 ? 'hidden' : ''}>更多关键词（共 ${group.keyword_count} 条）</button><details><summary data-open-items="${esc(group.id)}">查看组内商品与原文（${group.size} 件）</summary><div data-member-list></div><button class="control-button" data-more-items="${esc(group.id)}" data-page="1" hidden>更多商品</button></details></article>`).join('') : '<p class="cleaning-panel">没有相似商品组成重复组，可在“单条待处理”逐条选择关键词。</p>';
        $('#organize-groups-page').textContent = `第 ${groupsPage} 页 · 共 ${value.total_items} 组`;
        $('#organize-groups-prev').disabled = groupsPage <= 1; $('#organize-groups-next').disabled = groupsPage * 10 >= value.total_items;
        syncDeleteSelection('groups');
    }
    const originals = (row, selectable = false) => `<div class="organize-evidence">${/^https?:\/\//i.test(row.image_link || '') ? `<img loading="lazy" src="${dewuSafeLink(row.image_link)}" alt="商品图片">` : ''}<div><h4>标题</h4><div class="organize-original" ${selectable ? 'data-original' : ''}>${esc(row.title || '')}</div><h4>描述</h4><div class="organize-original" ${selectable ? 'data-original' : ''}>${esc(row.description || '')}</div></div></div><p>来源任务：${esc(row.tasks.join('；'))} · ${link(row.link, '查看商品')} ${link(row.image_link, '查看图片')}</p>`;
    function renderDraft(card) {
        const words = drafts.get(card.dataset.single) || [];
        card.querySelector('[data-draft-words]').innerHTML = words.length ? words.map((word, index) => `<span class="organize-word">${esc(word)}${settings.can_review ? `<button type="button" data-remove-word="${index}" aria-label="移除 ${esc(word)}">×</button>` : ''}</span>`).join('') : '<span>尚未选择关键词</span>';
    }
    async function loadSingles() {
        const value = await request(`/jobs/${job.id}/singles?page=${singlesPage}&limit=20&status=${$('#organize-single-filter').value}`);
        if (!value.items.length && singlesPage > 1 && value.total_items <= (singlesPage - 1) * 20) { singlesPage = Math.max(1, Math.ceil(value.total_items / 20)); return loadSingles(); }
        summary(value.summary); singleRows.clear();
        deletionSelections.singles.total = value.total_items;
        $('#organize-singles').innerHTML = value.items.length ? value.items.map(row => {
            singleRows.set(row.item_id, row); if (!drafts.has(row.item_id)) drafts.set(row.item_id, [...row.processing.words]);
            const editable = settings.can_review && !row.stale;
            return `<article class="cleaning-panel organize-single" data-single="${esc(row.item_id)}"><div class="duplicate-group-heading"><h3><label><input type="checkbox" data-delete-select="singles" value="${esc(row.item_id)}" aria-label="选择删除商品 ${esc(row.item_id)}" ${settings.can_review ? '' : 'disabled'}> 商品 ${esc(row.item_id)}</label></h3><strong>${esc(processingLabels[row.processing.status])}</strong></div>${row.stale ? '<p class="duplicate-caution">该商品文案已变化或已不可访问，请重新分析后处理。本页保留历史快照。</p>' : ''}${!row.title && !row.description ? '<p>没有有效文案，可直接跳过。</p>' : ''}${originals(row, editable)}
                ${(row.agent_decisions || []).map(decision => `<p class="organize-agent-badge">Agent · ${esc(decision.task)}：${esc({related: '相关', irrelevant: '无关', uncertain: '无法判断', error: '调用或格式错误', manual: '已有人工处理'}[decision.conclusion] || decision.conclusion)} · ${esc(decision.reason)}</p>`).join('')}
                <div class="cleaning-toolbar"><label>原文关键词 <input data-word-input maxlength="120" placeholder="划选或输入原文中的短语" ${editable ? '' : 'disabled'}></label><button class="control-button" data-add-word ${editable ? '' : 'disabled'}>添加关键词</button></div><div class="organize-draft" data-draft-words></div><div class="cleaning-toolbar"><button class="control-button" data-save-single="extracted" ${editable ? '' : 'disabled'}>确认提取</button><button class="control-button" data-save-single="skipped" ${editable ? '' : 'disabled'}>不提取，跳过</button></div></article>`;
        }).join('') : '<p class="cleaning-panel">当前状态没有单条商品，可切换处理状态查看。</p>';
        root.querySelectorAll('[data-single]').forEach(renderDraft);
        $('#organize-singles-page').textContent = `第 ${singlesPage} 页 · 共 ${value.total_items} 件`;
        $('#organize-singles-prev').disabled = singlesPage <= 1; $('#organize-singles-next').disabled = singlesPage * 20 >= value.total_items;
        syncDeleteSelection('singles');
    }
    async function show(value) {
        if (job?.id !== value.id) { drafts.clear(); groupsPage = singlesPage = 1; batchVersion = null; clearDeleteSelection('groups'); clearDeleteSelection('singles'); }
        job = value; watching = null; $('#organize-start').disabled = false; $('#organize-cancel').hidden = true;
        $('#organize-options-panel').open = false;
        scope.set(settings.result_tasks, value.options.tasks); $('#organize-options').elements.threshold.value = value.options.threshold;
        $('#organize-result').hidden = false; $('#organize-download').textContent = '';
        $('#organize-scope').textContent = `当前批次 ${value.id.slice(0, 8)} · ${value.options.tasks.length ? value.options.tasks.join('、') : '全部任务'} · 相似度 ${value.options.threshold}% · ${value.created_at} 的固定快照。更改范围后需重新分析。`;
        summary(value.summary); await loadGroups(); await loadSingles(); switchTab(tab);
    }
    async function poll(id) {
        if (!root.isConnected || watching !== id) return;
        try {
            const value = await request(`/jobs/${id}`);
            if (!root.isConnected || watching !== id) return;
            const active = ['queued', 'running', 'cancelling'].includes(value.status);
            message(`${active ? value.stage || labels[value.status] : labels[value.status]}${active && value.total ? `（${value.processed}/${value.total}）` : ''}${value.message ? `：${value.message}` : ''}`);
            $('#organize-start').disabled = active; $('#organize-cancel').hidden = !active;
            if (active) $('#organize-options-panel').open = true;
            if (active) setTimeout(() => poll(id), 1200);
            else { await history(); if (value.status === 'complete') await show(value); }
        } catch (error) { console.error('读取整理进度失败', error); message(`${error.message}；可从历史记录重新查看进度。`); $('#organize-start').disabled = false; }
    }
    $('#organize-options').onsubmit = event => { event.preventDefault(); action(async () => {
        const value = await request('/jobs', {request_id: crypto.randomUUID(), options: {tasks: scope.value(), threshold: Number(event.target.elements.threshold.value)}});
        historyPage = 1; watching = value.id; $('#organize-start').disabled = true; message('正在读取整批结果并自动提词。'); await poll(value.id);
    }); };
    $('#organize-cancel').onclick = () => action(async () => { if (watching) { await shared(`/jobs/${watching}/cancel`, {}); message('已请求取消，等待分析收尾。'); } });
    $('#organize-groups-tab').onclick = () => switchTab('groups'); $('#organize-singles-tab').onclick = () => switchTab('singles');
    $('#organize-reanalyze').onclick = () => { $('#organize-options-panel').open = true; $('#organize-options-panel').scrollIntoView({block: 'start', behavior: 'instant'}); };
    $('#organize-single-filter').onchange = () => action(async () => { clearDeleteSelection('singles'); singlesPage = 1; await loadSingles(); });
    $('#organize-reload').onclick = () => action(async () => { summary((await request(`/jobs/${job.id}`)).summary); await (tab === 'groups' ? loadGroups() : loadSingles()); });
    for (const kind of ['groups', 'singles']) for (const direction of ['prev', 'next']) $(`#organize-${kind}-${direction}`).onclick = () => action(async () => {
        const delta = direction === 'prev' ? -1 : 1; if (kind === 'groups') { groupsPage += delta; await loadGroups(); } else { singlesPage += delta; await loadSingles(); }
    });
    $('#organize-history').onclick = event => { const button = event.target.closest('[data-history]'); if (button) action(async () => { watching = button.dataset.history; await poll(watching); }); };
    $('#organize-history-prev').onclick = () => action(async () => { historyPage--; await history(); });
    $('#organize-history-next').onclick = () => action(async () => { historyPage++; await history(); });
    root.addEventListener('change', event => {
        const kind = event.target.dataset.deleteSelect; if (!kind || !settings.can_review) return;
        const selected = deletionSelections[kind], id = event.target.value;
        if (selected.all) { if (event.target.checked) selected.excluded.delete(id); else selected.excluded.add(id); }
        else if (event.target.checked) selected.ids.add(id); else selected.ids.delete(id);
        syncDeleteSelection(kind);
    });
    root.addEventListener('click', event => {
        const button = event.target.closest('button'); if (!button || !settings?.can_review) return;
        if (button.dataset.deleteAll) { const kind = button.dataset.deleteAll; deletionSelections[kind].all = true; deletionSelections[kind].ids.clear(); deletionSelections[kind].excluded.clear(); syncDeleteSelection(kind); }
        if (button.dataset.deleteClear) clearDeleteSelection(button.dataset.deleteClear);
        if (button.dataset.deleteSubmit) action(async () => {
            const kind = button.dataset.deleteSubmit, chosen = deletionSelections[kind];
            const selection = {kind, all_filtered: chosen.all, ids: [...chosen.ids], exclude_ids: [...chosen.excluded], status: kind === 'singles' ? $('#organize-single-filter').value : 'all', expected_version: batchVersion};
            const preview = await request(`/jobs/${job.id}/delete-preview`, {request_id: crypto.randomUUID(), selection});
            const confirmed = window.confirm(`将删除 ${preview.product_count} 件商品（${preview.unit_count} ${kind === 'groups' ? '组' : '条'}），涉及 ${preview.record_count} 条原始记录。\n任务范围：${preview.tasks.join('、') || '原始记录已不存在'}。\n这会同时影响“结果查看”，并从当前整理批次移除；已生成的历史 Excel 保留。确认删除？`);
            if (!confirmed) { message('已取消删除，数据未删除。'); return; }
            const value = await request(`/jobs/${job.id}/delete`, {preview_id: preview.id});
            clearDeleteSelection('groups'); clearDeleteSelection('singles'); $('#organize-download').textContent = '';
            summary((await request(`/jobs/${job.id}`)).summary); await loadGroups(); await loadSingles();
            message(`已从本批次删除 ${value.deleted_products} 件商品，移除 ${value.deleted_records} 条原始记录。${value.errors.length ? `部分记录未删除：${value.errors.map(row => row.error).join('；')}。请核查后重新分析。` : value.requires_reanalysis ? '本批次仍有未完成的删除，请核查后重新分析。历史 Excel 保留。' : '后续导出已同步更新，历史 Excel 保留。'}`);
        });
    });
    async function members(button) {
        const page = Number(button.dataset.page), card = button.closest('[data-group]');
        const value = await request(`/jobs/${job.id}/groups/${button.dataset.moreItems}/items?page=${page}&limit=20`);
        card.querySelector('[data-member-list]').insertAdjacentHTML('beforeend', value.items.map(row => `<div class="duplicate-member"><strong>商品 ${esc(row.item_id)} · 与代表相似度 ${row.similarity}%</strong>${originals(row)}</div>`).join(''));
        button.dataset.page = page + 1; button.hidden = page * 20 >= value.total_items;
    }
    $('#organize-groups').addEventListener('toggle', event => {
        if (event.target.tagName === 'DETAILS' && event.target.open && !event.target.dataset.loaded) action(async () => {
            await members(event.target.querySelector('[data-more-items]')); event.target.dataset.loaded = 'true';
        });
    }, true);
    $('#organize-groups').onclick = event => {
        const button = event.target.closest('button'); if (!button) return;
        if (button.dataset.moreItems) action(() => members(button));
        if (button.dataset.moreTerms) action(async () => {
            const page = Number(button.dataset.page), value = await request(`/jobs/${job.id}/groups/${button.dataset.moreTerms}/terms?page=${page}&limit=20`);
            button.closest('[data-group]').querySelector('tbody').insertAdjacentHTML('beforeend', termRows(value.items));
            button.dataset.page = page + 1; button.hidden = page * 20 >= value.total_items;
        });
    };
    const selectPhrase = event => {
        const card = event.target.closest('[data-single]'); if (!card || !settings.can_review) return;
        const selected = window.getSelection(); if (!selected || selected.isCollapsed) return;
        const element = node => node?.nodeType === Node.ELEMENT_NODE ? node : node?.parentElement;
        const start = element(selected.anchorNode)?.closest('[data-original]'), end = element(selected.focusNode)?.closest('[data-original]');
        if (start && start === end && card.contains(start)) {
            const input = card.querySelector('[data-word-input]'), word = selected.toString().trim();
            if (word.length > 120) { message('划选的短语超过 120 字，请缩小选择范围。'); return; }
            if (!input.disabled) input.value = word;
        }
    };
    $('#organize-singles').addEventListener('mouseup', selectPhrase); $('#organize-singles').addEventListener('keyup', selectPhrase);
    function addWord(card) {
        const input = card.querySelector('[data-word-input]'), word = input.value.trim(), row = singleRows.get(card.dataset.single);
        if (!word) throw new Error('请先划选或输入原文中的关键词。');
        if (![row.title, row.description].some(text => normalize(text).includes(normalize(word)))) throw new Error('关键词必须存在于标题或描述中，不能跨字段拼接。');
        const words = drafts.get(row.item_id); if (!words.some(value => normalize(value) === normalize(word))) words.push(word);
        input.value = ''; renderDraft(card);
    }
    $('#organize-singles').onkeydown = event => { if (event.key === 'Enter' && event.target.matches('[data-word-input]')) { event.preventDefault(); action(() => addWord(event.target.closest('[data-single]'))); } };
    $('#organize-singles').onclick = event => {
        const button = event.target.closest('button'), card = button?.closest('[data-single]'); if (!card || !settings.can_review) return;
        if (button.hasAttribute('data-add-word')) action(() => addWord(card));
        if (button.hasAttribute('data-remove-word')) { drafts.get(card.dataset.single).splice(Number(button.dataset.removeWord), 1); renderDraft(card); }
        if (button.dataset.saveSingle) action(async () => {
            const row = singleRows.get(card.dataset.single), status = button.dataset.saveSingle;
            await request(`/jobs/${job.id}/singles/${encodeURIComponent(row.item_id)}/terms`, {status, words: status === 'skipped' ? [] : drafts.get(row.item_id), fingerprint: row.text_fingerprint, expected_revision: row.processing.revision});
            drafts.delete(row.item_id); $('#organize-download').textContent = ''; await loadSingles(); message(status === 'skipped' ? '已跳过，可在处理状态中重新编辑。' : '关键词已保存，可统一导出。');
        });
    };
    $('#organize-export').onclick = () => action(async () => {
        const value = await request(`/jobs/${job.id}/export`, {});
        $('#organize-download').innerHTML = `<a class="control-button" href="/api/result-cleaning/duplicates/exports/${encodeURIComponent(value.id)}/download">下载 ${esc(value.filename)}</a>`;
        message('本批次关键词已合并为一张 Excel，并登记到数据表中心。');
    });
    await action(async () => {
        settings = await shared('/settings'); root.querySelectorAll('[data-delete-tools]').forEach(element => { element.hidden = !settings.can_review; }); scope.set(settings.result_tasks); const records = await history();
        const previous = records.find(row => row.status === 'complete'), active = records.find(row => ['queued', 'running', 'cancelling'].includes(row.status));
        if (previous) await show(await request(`/jobs/${previous.id}`));
        if (active) { watching = active.id; await poll(active.id); }
        else if (!previous) message('选择任务后开始分析：重复组自动提词，未匹配商品进入单条待处理。');
    });
    if (typeof initializeOrganizeAgentView === 'function') await initializeOrganizeAgentView(root, id => action(async () => { await show(await request(`/jobs/${id}`)); switchTab('singles'); await loadSingles(); }));
}
