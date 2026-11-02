// 重复只说明文案接近；人工结论、词库与原清洗结果分别保存。
templates['duplicate-review-legacy'] = () => `<section id="duplicate-review-section" class="content-section">
    <div class="section-header"><h2>重复文案审核</h2><a href="#result-cleaning" class="control-button">返回数据清洗</a></div>
    <p>扫描全部结果，包括人工处理商品。先按文案分组，再由你确认假货并积累排除词；重复文案本身不代表假货。</p>
    <p id="duplicate-status" role="status" aria-live="polite"></p>
    <form id="duplicate-options" class="cleaning-panel"><h3>分析范围</h3>${cleaningTaskScopeTemplate('duplicate-task-scope')}<p>选择任务后点击下方分析按钮；分组审核和共同关键词提取使用这次分析的任务范围。</p><div class="cleaning-fields">
        <label>相似度（50%～100%）<input name="threshold" type="number" min="50" max="100" step="1" value="80" list="duplicate-thresholds" required><datalist id="duplicate-thresholds"><option value="60"><option value="70"><option value="80"><option value="90"><option value="100"></datalist></label>
        <label>每组最少商品数<input name="min_group_size" type="number" min="2" step="1" value="2" required></label>
    </div><p>标题与描述共同比较；缺少描述的历史商品单独按标题比较。同一商品跨任务只算一件。</p>
    <div class="cleaning-toolbar"><button class="control-button" id="duplicate-analyze">开始分析全部商品</button><button type="button" id="duplicate-cancel" class="control-button" hidden>取消分析</button></div></form>
    <div class="cleaning-fields"><label>已保存的分析<select id="duplicate-history"></select></label><label>审核状态<select id="duplicate-filter"><option value="all">全部审核组</option><option value="pending">待审核／部分已审核</option><option value="fake">全部已确认假货</option><option value="deferred">全部暂不处理</option></select></label></div>
    <p id="duplicate-summary"></p><p id="duplicate-changed" class="duplicate-caution" hidden>数据已变化。下方保留本次分析快照；请重新分析以查看最新分组，变化的商品须重新审核。</p>
    <div class="cleaning-toolbar" role="group" aria-label="分组操作模式"><button id="duplicate-review-mode" class="control-button is-active" aria-pressed="true">商品审核</button><button id="duplicate-group-keywords-mode" class="control-button" aria-pressed="false">共同关键词提取</button></div>
    <div id="group-keywords-tools" class="cleaning-panel" hidden><h3>逐组提取共同关键词</h3><p>只保留每组全部商品都包含的短语。不同组的同词分别保留；每次任务导出一张表。相同商品集合成功提取后永久不能再提取。</p>
        <div class="cleaning-toolbar"><button id="group-keywords-all" class="control-button">全选当前筛选下全部未提取组</button><button id="group-keywords-clear" class="control-button">清空提取选择</button><button id="group-keywords-start" class="control-button">提取所选组共同关键词</button><span id="group-keywords-selection"></span></div><p>中文 2～12 字，拉丁文字 1～3 个词；组内保留较完整短语。提取无需确认假货，审核状态不受影响。</p></div>
    <div id="duplicate-review-tools" class="cleaning-panel" hidden><label>原因（选填）<input id="duplicate-reason" maxlength="2000" placeholder="可以不填，直接确认"></label>
    <div class="cleaning-toolbar"><button class="control-button" data-duplicate-review="fake">确认所选为假货</button><button class="control-button" data-duplicate-review="deferred">所选暂不处理</button><button class="control-button" data-duplicate-review="pending">撤销所选假货标记</button></div><p>可勾选整组，再展开取消个别例外。选择在翻页时保留，切换分析后清空。</p><p id="duplicate-selection-count"></p></div>
    <div id="duplicate-groups"></div><div class="cleaning-toolbar"><button id="duplicate-prev" class="control-button">上一页组</button><span id="duplicate-page"></span><button id="duplicate-next" class="control-button">下一页组</button><button id="duplicate-export" class="control-button" disabled>导出全部重复文案审核 Excel</button></div>
    <div id="duplicate-outcomes" role="status"></div>
    <section id="group-keywords-result" class="cleaning-panel" hidden><h3>本次分组共同关键词</h3><p id="group-keywords-result-summary"></p><div class="cleaning-table-scroll"><table class="cleaning-table"><thead><tr><th>原组号</th><th>共同关键词</th><th>全部命中</th><th>原文示例</th><th>结果</th></tr></thead><tbody id="group-keywords-rows"></tbody></table></div><div class="cleaning-toolbar"><button id="group-keywords-prev" class="control-button">上一页关键词</button><span id="group-keywords-page"></span><button id="group-keywords-next" class="control-button">下一页关键词</button><button id="group-keywords-export" class="control-button">导出本次全部组为一张 Excel</button><a href="#data-tables" class="control-button">前往数据表中心</a></div><div id="group-keywords-download"></div></section>
    <section class="cleaning-panel"><div class="section-header"><h3>假货共同关键词</h3><button id="duplicate-mine" class="control-button" disabled>从已确认假货中提取</button></div>
        <p>候选短语来自已确认假货的标题或描述，至少命中两件假货。未标注商品仅计为未标注，不视为正常商品。请核对示例后入库。</p><p id="duplicate-keyword-hint"></p><div id="duplicate-candidates"></div>
        <div class="cleaning-toolbar"><button class="control-button" id="duplicate-terms-prev">上一页候选词</button><span id="duplicate-terms-page"></span><button class="control-button" id="duplicate-terms-next">下一页候选词</button></div>
    </section>
    <section class="cleaning-panel"><h3>假货关键词库</h3><form id="duplicate-add-word" class="cleaning-toolbar"><label>手动补充词条 <input name="word" maxlength="120" required></label><button class="control-button">确认入库</button></form>
        <p>这里的排除词按现有字面规则匹配，统一全半角和大小写，保留短语内部的空格及标点。选词后可先检查全部命中商品。</p>
        <div id="duplicate-library"></div><div class="cleaning-toolbar"><button class="control-button" id="duplicate-match">查看所选词命中</button><button class="control-button" id="duplicate-library-export">导出词库 Excel</button></div><div id="duplicate-matches"></div>
        <div id="duplicate-task-tools" hidden><div class="cleaning-fields"><label>追加排除词的任务<select id="duplicate-target-tasks" multiple size="4"></select></label></div>
        <button id="duplicate-task-preview" class="control-button">预览所选词对任务的影响</button><div id="duplicate-task-preview-result"></div><button id="duplicate-apply" class="control-button" hidden>追加并启用排除词</button><p>保留原词表和其他配置；运行中的任务跳过。不会停止任务或删除历史商品。</p></div>
    </section><div id="duplicate-downloads" class="cleaning-toolbar"></div>
</section>`;

// 未加载新主页面的独立旧客户端仍可使用原模板和初始化函数。
templates['duplicate-review'] = templates['duplicate-review-legacy'];

async function initializeDuplicateReviewView() {
    const root = document.getElementById('duplicate-review-section');
    const $ = selector => root.querySelector(selector), esc = dewuEscape;
    const request = (path, body) => cleaningRequest(`/duplicates${path}`, body);
    const labels = {pending: '待审核', fake: '已确认假货', deferred: '暂不处理', queued: '等待分析', running: '分析中', cancelling: '正在取消', cancelled: '已取消', complete: '已完成', failed: '分析失败', interrupted: '上次分析中断'};
    let settings, job, keywordJob, groupPage = 1, groupTotal = 0, termsPage = 1, termsTotal = 0, candidates = [], words = [], busy = false, preview, watching;
    const taskScope = initializeCleaningTaskScope($('#duplicate-task-scope'), {onChange: () => {
        const count = taskScope.count();
        $('#duplicate-analyze').textContent = count === null ? '开始分析全部商品' : `分析所选 ${count} 个任务的商品`;
    }});
    const selections = new Map(), groupSizes = new Map(), groupVersions = new Map();
    const extractionSelected = new Set(), extractionExcluded = new Set();
    let extractionMode = false, extractionAll = false, extractableTotal = 0, extractionJob, extractionPage = 1;
    const message = value => { if (root.isConnected) $('#duplicate-status').textContent = value; };
    const action = async callback => {
        if (busy || !root.isConnected) return;
        busy = true; root.setAttribute('aria-busy', 'true');
        try { await callback(); } catch (error) { console.error('重复文案审核操作失败', error); message(error.message); }
        finally { busy = false; root.removeAttribute('aria-busy'); }
    };
    const safeLink = (url, label) => /^https?:\/\//i.test(url || '') ? `<a href="${dewuSafeLink(url)}" target="_blank" rel="noopener noreferrer">${esc(label)}</a>` : '';
    const normalizedWord = text => text.normalize('NFKC').toLowerCase().trim();
    // 逐字映射归一化后的命中位置，使全角、大小写变化仍能在原文中高亮。
    const highlight = (text, word) => {
        const points = [], source = Array.from(text || ''); let normalized = '';
        source.forEach((character, index) => { const part = character.normalize('NFKC').toLowerCase(); normalized += part; for (let i = 0; i < part.length; i++) points.push(index); });
        const target = normalizedWord(word), marked = new Set(); let start = target ? normalized.indexOf(target) : -1;
        while (start >= 0) { for (let i = points[start]; i <= points[start + target.length - 1]; i++) marked.add(i); start = normalized.indexOf(target, start + target.length); }
        return source.map((character, index) => marked.has(index) ? `<mark>${esc(character)}</mark>` : esc(character)).join('');
    };
    const diff = parts => parts.map(part => part.kind === 'equal' ? esc(part.text) : `<del>${esc(part.before)}</del><ins>${esc(part.text)}</ins>`).join('');
    const selectedWords = () => [...root.querySelectorAll('[data-library-select]:checked')].map(input => words[Number(input.dataset.librarySelect)].word);
    const extractionCount = () => { $('#group-keywords-selection').textContent = `已选择 ${extractionAll ? Math.max(0, extractableTotal - extractionExcluded.size) : extractionSelected.size} 组${extractionAll ? '（包含全部分页）' : '（跨页保留）'}`; };
    function extractionModeSet(enabled) {
        extractionMode = enabled; root.classList.toggle('group-keywords-mode', enabled);
        $('#group-keywords-tools').hidden = !enabled;
        $('#duplicate-review-tools').hidden = enabled || !settings.can_review;
        $('#duplicate-review-mode').classList.toggle('is-active', !enabled); $('#duplicate-review-mode').setAttribute('aria-pressed', String(!enabled));
        $('#duplicate-group-keywords-mode').classList.toggle('is-active', enabled); $('#duplicate-group-keywords-mode').setAttribute('aria-pressed', String(enabled));
        root.querySelectorAll('[data-extraction-only]').forEach(element => { element.hidden = !enabled; });
        root.querySelectorAll('[data-review-only]').forEach(element => { element.hidden = enabled; });
        $('#group-keywords-result').hidden = !enabled || !extractionJob;
    }
    function clearExtraction() { extractionSelected.clear(); extractionExcluded.clear(); extractionAll = false; extractionCount(); }
    function syncExtraction() {
        root.querySelectorAll('[data-extract-group]').forEach(input => { input.checked = !input.disabled && (extractionAll ? !extractionExcluded.has(input.dataset.extractGroup) : extractionSelected.has(input.dataset.extractGroup)); });
        extractionCount();
    }
    const resetPreview = () => { preview = null; $('#duplicate-apply').hidden = true; $('#duplicate-task-preview-result').textContent = ''; };
    const selectionCount = () => {
        let count = 0;
        selections.forEach((value, key) => { count += value.all ? (groupSizes.get(key) || 0) - value.excluded.size : value.ids.size; });
        $('#duplicate-selection-count').textContent = `已选择 ${count} 件商品（跨页保留）`;
    };
    function groupSelection(id) {
        if (!selections.has(id)) selections.set(id, {all: false, ids: new Set(), excluded: new Set()});
        return selections.get(id);
    }
    function syncSelection(card) {
        const value = groupSelection(card.dataset.group), check = card.querySelector('[data-select-group]');
        const count = value.all ? groupSizes.get(card.dataset.group) - value.excluded.size : value.ids.size;
        check.checked = count === groupSizes.get(card.dataset.group); check.indeterminate = count > 0 && !check.checked;
        card.querySelectorAll('[data-select-item]').forEach(input => { input.checked = value.all ? !value.excluded.has(input.dataset.selectItem) : value.ids.has(input.dataset.selectItem); });
        selectionCount();
    }
    async function history(selected) {
        const value = await request('/jobs');
        value.items = value.items.filter(row => !['organize', 'organize_agent'].includes(row.kind));
        $('#duplicate-history').innerHTML = '<option value="">选择已保存的分析</option>' + value.items.map(row => `<option value="${esc(row.id)}">${esc(row.created_at)} · ${row.kind === 'group_keywords' ? '分组共同关键词' : row.kind === 'keywords' ? '提取假货关键词' : `重复文案 ${row.options.threshold}%`} · ${esc(labels[row.status] || row.status)}</option>`).join('');
        if (selected) $('#duplicate-history').value = selected;
        return value.items;
    }
    async function poll(id) {
        if (!root.isConnected || watching !== id) return;
        try {
            const value = await request(`/jobs/${encodeURIComponent(id)}`);
            if (!root.isConnected || watching !== id) return;
            message(`${value.stage || labels[value.status]}${value.total ? `（${value.processed}/${value.total}）` : ''}。${value.message || ''}`);
            if (['queued', 'running', 'cancelling'].includes(value.status)) {
                $('#duplicate-cancel').hidden = false; $('#duplicate-cancel').dataset.job = id;
                setTimeout(() => poll(id), 1500);
            } else {
                $('#duplicate-cancel').hidden = true; await history(id);
                if (value.status === 'complete') await showJob(value);
            }
        } catch (error) { console.error('读取重复文案进度失败', error); message(`${error.message}；重新选择分析可继续查看进度。`); }
    }
    async function showJob(value) {
        if (value.kind === 'group_keywords') {
            if (!job || job.id !== value.parent) await showJob(await request(`/jobs/${value.parent}`));
            extractionJob = value.id; extractionPage = 1; extractionModeSet(true); clearExtraction();
            await loadGroups(); await loadExtraction(); return;
        }
        if (value.kind === 'keywords') {
            if (!job || job.id !== value.parent) await showJob(await request(`/jobs/${value.parent}`));
            keywordJob = value.id; termsPage = 1;
            await loadCandidates(); return;
        }
        if (!job || job.id !== value.id) {
            selections.clear(); groupSizes.clear(); groupVersions.clear(); groupPage = 1;
            clearExtraction(); extractionJob = null; $('#group-keywords-result').hidden = true;
            keywordJob = null; candidates = []; termsPage = 1; termsTotal = 0;
            $('#duplicate-candidates').textContent = ''; $('#duplicate-keyword-hint').textContent = '从当前分析中的已确认假货重新提取候选词。';
            $('#duplicate-terms-page').textContent = ''; $('#duplicate-terms-prev').disabled = true; $('#duplicate-terms-next').disabled = true;
        }
        job = value;
        const form = $('#duplicate-options'); form.elements.threshold.value = value.options.threshold; form.elements.min_group_size.value = value.options.min_group_size;
        taskScope.set(settings.result_tasks, value.options.tasks);
        $('#duplicate-analyze').textContent = value.options.tasks.length ? `分析所选 ${value.options.tasks.length} 个任务的商品` : '开始分析全部商品';
        const summary = value.summary || {};
        $('#duplicate-summary').textContent = `本次分析范围：${value.options.tasks.length ? value.options.tasks.join('、') : '全部任务'}。扫描 ${summary.total_documents || 0} 件不同商品 · ${summary.group_count || 0} 组 · 涉及 ${summary.grouped_documents || 0} 件 · 空文案 ${summary.empty_documents || 0} 件`;
        $('#duplicate-export').disabled = false; $('#duplicate-library-export').disabled = false;
        $('#duplicate-mine').disabled = !settings.can_review;
        await loadGroups();
    }
    async function loadGroups() {
        if (!job) return;
        const value = await request(`/jobs/${job.id}/groups?page=${groupPage}&limit=10&status=${$('#duplicate-filter').value}`);
        groupTotal = value.total_items; $('#duplicate-changed').hidden = !value.data_changed;
        extractableTotal = value.extractable_groups ?? groupTotal;
        $('#duplicate-groups').innerHTML = value.items.length ? value.items.map(group => {
            groupSizes.set(group.id, group.size);
            groupVersions.set(group.id, group.review_versions);
            const extraction = group.extraction || {status: 'unextracted'}, extracted = extraction.status === 'extracted', unavailable = extraction.status !== 'unextracted';
            if (unavailable) extractionSelected.delete(group.id);
            return `<article class="duplicate-group cleaning-panel" data-group="${esc(group.id)}"><div class="duplicate-group-heading"><label data-review-only ${extractionMode ? 'hidden' : ''}><input type="checkbox" data-select-group ${settings.can_review ? '' : 'disabled'}> 第 ${group.number} 组 · ${group.size} 件商品</label><label data-extraction-only ${extractionMode ? '' : 'hidden'}><input type="checkbox" data-extract-group="${esc(group.id)}" ${!settings.can_review || unavailable ? 'disabled' : ''}> 第 ${group.number} 组 · ${group.size} 件商品</label><span>${esc(group.mode === 'combined' ? '标题与描述' : '仅标题比较')} · 最低 ${group.min_similarity}% · 假货 ${group.fake_count}/${group.size}</span></div>
                <div data-extraction-only ${extractionMode ? '' : 'hidden'} class="cleaning-toolbar"><span>${extracted ? `已提取 ${extraction.keyword_count} 个词 · ${esc(extraction.extracted_at)}` : unavailable ? '提取中，暂不可选择' : '尚未提取'}</span>${extracted ? `<button class="control-button" data-extraction-result="${esc(extraction.job_id)}">查看历史提取结果</button>` : ''}</div>
                <p class="duplicate-representative">${esc(group.representative.title || '无标题')}</p><p>共同文案：<span class="duplicate-common">${esc([...group.common_title, ...group.common_description].join(' … ') || '无完整共同短句，请展开查看差异')}</span></p>
                <div class="cleaning-toolbar"><span>${esc(labels[group.review_status])}</span><button type="button" class="control-button" data-expand>展开商品与差异</button></div><div class="duplicate-members" hidden></div></article>`;
        }).join('') : '<p>本次筛选没有审核组。可调整相似度、最低组大小或审核状态。</p>';
        $('#duplicate-page').textContent = `${groupPage} / ${Math.max(1, Math.ceil(groupTotal / 10))} 页，共 ${groupTotal} 组`;
        $('#duplicate-prev').disabled = groupPage <= 1; $('#duplicate-next').disabled = groupPage * 10 >= groupTotal;
        root.querySelectorAll('.duplicate-group').forEach(syncSelection);
        syncExtraction();
    }
    async function loadMembers(card, page = 1) {
        const value = await request(`/jobs/${job.id}/groups/${card.dataset.group}?page=${page}&limit=20`), panel = card.querySelector('.duplicate-members');
        panel.hidden = false; panel.dataset.page = String(page);
        panel.innerHTML = `<p>差异相对代表文案展示：<del>代表中的文字</del> <ins>本商品中的文字</ins>。原文可完整展开查看。</p>` + value.items.map(row => `<div class="duplicate-member"><label><input type="checkbox" data-select-item="${esc(row.item_id)}" ${settings.can_review && !extractionMode ? '' : 'disabled'}> ${esc(row.item_id)} · 与代表 ${row.similarity}% · ${esc(labels[row.review_status])}</label>
            ${row.review_stale ? '<p class="duplicate-caution">内容已变化，须重新审核</p>' : ''}<div class="duplicate-evidence">${/^https?:\/\//i.test(row.image_link) ? `<a href="${dewuSafeLink(row.image_link)}" target="_blank" rel="noopener noreferrer"><img loading="lazy" referrerpolicy="no-referrer" src="${dewuSafeLink(row.image_link)}" alt="商品图片"></a>` : ''}<div><p class="duplicate-diff">${diff(row.title_diff)}</p><div class="duplicate-diff duplicate-description">${diff(row.description_diff)}</div>
            <details><summary>查看完整原文</summary><p class="duplicate-original">${esc(row.title)}</p><div class="duplicate-original">${esc(row.description || '该历史商品没有保存描述')}</div></details>
            <p>卖家：${esc(row.seller || '未保存')} · 来源：${esc(row.tasks.join('；'))}</p><p>${safeLink(row.link, '打开商品')} ${safeLink(row.image_link, '打开图片')}</p><p>审核：${esc(row.reviewed_by || '—')} ${esc(row.reviewed_at || '')}${row.review_reason ? ` · ${esc(row.review_reason)}` : ''}</p></div></div></div>`).join('') + `<div class="cleaning-toolbar"><button class="control-button" data-member-prev ${page <= 1 ? 'disabled' : ''}>上一页商品</button><span>${page}/${Math.max(1, Math.ceil(value.total_items / 20))} 页</span><button class="control-button" data-member-next ${page * 20 >= value.total_items ? 'disabled' : ''}>下一页商品</button></div>`;
        syncSelection(card);
    }
    async function loadCandidates() {
        if (!keywordJob) return;
        const value = await request(`/keywords/jobs/${keywordJob}/terms?page=${termsPage}`); candidates = value.items; termsTotal = value.total_items;
        $('#duplicate-keyword-hint').textContent = value.data_changed ? '商品或假货标记已变化，请重新提取后再确认候选词。' : `共 ${termsTotal} 个候选短语；可编辑后确认入库，示例中的命中内容已高亮。`;
        $('#duplicate-candidates').innerHTML = candidates.map((row, index) => `<article class="duplicate-term"><div class="cleaning-fields"><label>候选短语<input value="${esc(row.word)}" data-candidate-text="${index}" maxlength="120" ${settings.can_review ? '' : 'disabled'}></label><p>命中假货 ${row.fake_count} 件 · 覆盖假货组 ${row.fake_group_count} 组 · 未标注命中 ${row.unmarked_count} 件</p></div>
            <details><summary>查看原文命中示例</summary>${row.examples.map(example => `<p class="duplicate-original">${highlight(example.title, row.word)}</p><p class="duplicate-original">${highlight(example.description, row.word)}</p>`).join('')}</details>
            <div class="cleaning-toolbar"><button class="control-button" data-candidate-confirm="${index}" ${!settings.can_review || value.data_changed ? 'disabled' : ''}>确认入库</button><button class="control-button" data-candidate-ignore="${index}" ${!settings.can_review || value.data_changed ? 'disabled' : ''}>忽略</button><span>${esc(words.find(word => normalizedWord(word.word) === normalizedWord(row.word))?.status === 'confirmed' ? '已入库' : words.find(word => normalizedWord(word.word) === normalizedWord(row.word))?.status === 'ignored' ? '已忽略' : '')}</span></div></article>`).join('');
        $('#duplicate-terms-page').textContent = `${termsPage}/${Math.max(1, Math.ceil(termsTotal / 20))}`;
        $('#duplicate-terms-prev').disabled = termsPage <= 1; $('#duplicate-terms-next').disabled = termsPage * 20 >= termsTotal;
    }
    async function loadLibrary() {
        words = (await request('/keywords/library')).items; resetPreview();
        $('#duplicate-library').innerHTML = words.length ? words.map((word, index) => `<div class="duplicate-library-row"><label><input type="checkbox" data-library-select="${index}" ${word.status !== 'confirmed' ? 'disabled' : ''}> ${esc(word.word)}</label><span>${word.status === 'confirmed' ? '已入库' : '已忽略'}</span>${settings.can_review ? `<button class="control-button" data-word-edit="${index}">编辑</button><button class="control-button" data-word-toggle="${index}">${word.status === 'confirmed' ? '忽略' : '恢复入库'}</button>` : ''}</div>`).join('') : '<p>还没有词条。确认候选词入库，或手动补充。</p>';
    }
    $('#duplicate-options').onsubmit = event => { event.preventDefault(); action(async () => {
        const form = event.target, value = await request('/jobs', {request_id: crypto.randomUUID(), options: {tasks: taskScope.value(), threshold: Number(form.elements.threshold.value), min_group_size: Number(form.elements.min_group_size.value)}});
        watching = value.id; message('已开始分析，可取消；离开页面不会丢失已完成的结果。'); await history(value.id); await poll(value.id);
    }); };
    $('#duplicate-cancel').onclick = () => action(async () => { await request(`/jobs/${$('#duplicate-cancel').dataset.job}/cancel`, {}); message('已请求取消，正在等待当前处理收尾。'); });
    $('#duplicate-history').onchange = event => action(async () => { watching = event.target.value; if (!event.target.value) return; const value = await request(`/jobs/${event.target.value}`); if (value.status === 'complete') await showJob(value); else await poll(value.id); });
    $('#duplicate-filter').onchange = () => action(async () => { groupPage = 1; clearExtraction(); await loadGroups(); });
    $('#duplicate-prev').onclick = () => action(async () => { groupPage--; await loadGroups(); });
    $('#duplicate-next').onclick = () => action(async () => { groupPage++; await loadGroups(); });
    $('#duplicate-groups').onchange = event => {
        if (event.target.matches('[data-extract-group]')) {
            const id = event.target.dataset.extractGroup;
            if (extractionAll) { if (event.target.checked) extractionExcluded.delete(id); else extractionExcluded.add(id); }
            else if (event.target.checked) extractionSelected.add(id); else extractionSelected.delete(id);
            extractionCount(); return;
        }
        const card = event.target.closest('[data-group]'); if (!card) return;
        const value = groupSelection(card.dataset.group);
        if (event.target.matches('[data-select-group]')) { value.all = event.target.checked; value.ids.clear(); value.excluded.clear(); }
        if (event.target.matches('[data-select-item]')) {
            const id = event.target.dataset.selectItem;
            if (value.all) { if (event.target.checked) value.excluded.delete(id); else value.excluded.add(id); }
            else if (event.target.checked) value.ids.add(id); else value.ids.delete(id);
        }
        syncSelection(card);
    };
    $('#duplicate-groups').onclick = event => action(async () => {
        const card = event.target.closest('[data-group]'); if (!card) return;
        const panel = card.querySelector('.duplicate-members');
        if (event.target.dataset.extractionResult) { extractionJob = event.target.dataset.extractionResult; extractionPage = 1; await loadExtraction(); }
        if (event.target.matches('[data-expand]')) { if (!panel.hidden) panel.hidden = true; else await loadMembers(card, Number(panel.dataset.page || 1)); }
        if (event.target.matches('[data-member-prev]')) await loadMembers(card, Number(panel.dataset.page) - 1);
        if (event.target.matches('[data-member-next]')) await loadMembers(card, Number(panel.dataset.page) + 1);
    });
    root.querySelectorAll('[data-duplicate-review]').forEach(button => { button.onclick = () => action(async () => {
        const selected = [...selections.entries()].filter(([, value]) => value.all || value.ids.size).map(([id, value]) => ({group_id: id, all_members: value.all, item_ids: [...value.ids], exclude_ids: [...value.excluded], review_versions: groupVersions.get(id) || {}}));
        if (!selected.length) throw new Error('请勾选审核组或具体商品。');
        const result = await request('/review', {job_id: job.id, selections: selected, status: button.dataset.duplicateReview, reason: $('#duplicate-reason').value});
        const failed = result.items.filter(row => !row.success);
        $('#duplicate-outcomes').textContent = `已保存 ${result.saved} 件，失败 ${failed.length} 件。` + failed.map(row => `${row.item_id}：${row.error || row.sources.filter(source => !source.success).map(source => source.error).join('；')}`).join('\n');
        message(`审核已保存 ${result.saved} 件；${failed.length} 件需核查。`); selections.clear(); await loadGroups();
    }); });
    $('#duplicate-mine').onclick = () => action(async () => { const value = await request('/keywords/jobs', {request_id: crypto.randomUUID(), parent_job: job.id}); watching = value.id; await history(value.id); await poll(value.id); });
    $('#duplicate-review-mode').onclick = () => action(async () => { extractionModeSet(false); await loadGroups(); });
    $('#duplicate-group-keywords-mode').onclick = () => action(async () => { extractionModeSet(true); await loadGroups(); });
    $('#group-keywords-all').onclick = () => { extractionAll = true; extractionSelected.clear(); extractionExcluded.clear(); syncExtraction(); };
    $('#group-keywords-clear').onclick = () => { clearExtraction(); syncExtraction(); };
    $('#group-keywords-start').onclick = () => action(async () => {
        if (!job || (!extractionAll && !extractionSelected.size)) throw new Error('请选择尚未提取的组。');
        const value = await request('/group-keywords/jobs', {request_id: crypto.randomUUID(), parent_job: job.id, selection: {
            all_filtered: extractionAll, group_ids: extractionAll ? [] : [...extractionSelected], exclude_ids: [...extractionExcluded], review_status: $('#duplicate-filter').value}});
        watching = value.id; await history(value.id); await poll(value.id);
    });
    async function loadExtraction() {
        const value = await request(`/group-keywords/jobs/${extractionJob}/terms?page=${extractionPage}`);
        if ($('#group-keywords-download').dataset.job !== extractionJob) {
            $('#group-keywords-download').textContent = ''; $('#group-keywords-download').dataset.job = extractionJob;
        }
        $('#group-keywords-result').hidden = false;
        $('#group-keywords-result-summary').textContent = `批次 ${extractionJob} · 来源分析 ${value.parent} · ${value.groups.length} 组 · ${value.groups.reduce((sum, group) => sum + group.keyword_count, 0)} 个词。组号沿用原分析，不同组同词分别保留。`;
        $('#group-keywords-rows').innerHTML = value.items.map(row => `<tr><td>第 ${row.group_number} 组<br>${row.member_count} 件商品</td><td>${esc(row.word || '—')}</td><td>${row.hit_count == null ? '—' : `${row.hit_count}/${row.member_count}（100%）`}</td><td><div class="duplicate-description">${highlight(row.example, row.word)}</div>${safeLink(row.example_link, '查看示例商品')}</td><td>${esc(row.message)}</td></tr>`).join('');
        $('#group-keywords-page').textContent = `${extractionPage}/${Math.max(1, Math.ceil(value.total_items / 100))}`;
        $('#group-keywords-prev').disabled = extractionPage <= 1; $('#group-keywords-next').disabled = extractionPage * 100 >= value.total_items;
    }
    $('#group-keywords-prev').onclick = () => action(async () => { extractionPage--; await loadExtraction(); });
    $('#group-keywords-next').onclick = () => action(async () => { extractionPage++; await loadExtraction(); });
    $('#group-keywords-export').onclick = () => action(async () => {
        const value = await request(`/group-keywords/jobs/${extractionJob}/export`, {});
        $('#group-keywords-download').innerHTML = `<a class="control-button" href="/api/result-cleaning/duplicates/exports/${encodeURIComponent(value.id)}/download">下载本次全部组的一张 Excel</a>`;
        message('本次提取已保存为一张 Excel，可在数据表中心预览和下载。');
    });
    $('#duplicate-terms-prev').onclick = () => action(async () => { termsPage--; await loadCandidates(); });
    $('#duplicate-terms-next').onclick = () => action(async () => { termsPage++; await loadCandidates(); });
    $('#duplicate-candidates').onclick = event => action(async () => {
        const confirm = event.target.dataset.candidateConfirm, ignore = event.target.dataset.candidateIgnore;
        if (confirm === undefined && ignore === undefined) return;
        const index = Number(confirm ?? ignore), row = candidates[index];
        await request('/keywords/library', {word: ignore !== undefined ? row.word : $(`[data-candidate-text="${index}"]`).value, original_word: row.word, status: ignore !== undefined ? 'ignored' : 'confirmed', source_job: keywordJob});
        await loadLibrary(); await loadCandidates(); message('词库已保存。');
    });
    $('#duplicate-add-word').onsubmit = event => { event.preventDefault(); action(async () => { await request('/keywords/library', {word: event.target.elements.word.value}); event.target.reset(); await loadLibrary(); message('词条已入库。'); }); };
    $('#duplicate-library').onchange = resetPreview;
    $('#duplicate-library').onclick = event => action(async () => {
        const edit = event.target.dataset.wordEdit, toggle = event.target.dataset.wordToggle;
        if (edit === undefined && toggle === undefined) return;
        const row = words[Number(edit ?? toggle)]; let word = row.word;
        if (edit !== undefined) { word = window.prompt('编辑词条（保留字面空格与标点）', row.word); if (word === null) return; }
        await request('/keywords/library', {word, original_word: row.word, status: toggle !== undefined ? (row.status === 'confirmed' ? 'ignored' : 'confirmed') : row.status});
        await loadLibrary(); message('词库已更新，请重新预览任务影响。');
    });
    async function showMatches(page = 1) {
        const selected = selectedWords(); if (!selected.length) throw new Error('请选择已入库词条。');
        const result = await request(`/keywords/matches?page=${page}`, {words: selected, tasks: []});
        $('#duplicate-matches').innerHTML = `<p>命中 ${result.total_items} 件，其中未标注 ${result.unmarked_count} 件。</p>` + result.items.map(row => `<p>${safeLink(row.link, row.title) || esc(row.title)} · ${esc(labels[row.review_status])} · ${esc(row.matched_words.join('；'))}</p>`).join('') + `<div class="cleaning-toolbar"><button class="control-button" data-matches-page="${page - 1}" ${page <= 1 ? 'disabled' : ''}>上一页命中</button><span>${page}/${Math.max(1, Math.ceil(result.total_items / 20))}</span><button class="control-button" data-matches-page="${page + 1}" ${page * 20 >= result.total_items ? 'disabled' : ''}>下一页命中</button></div>`;
    }
    $('#duplicate-match').onclick = () => action(() => showMatches());
    $('#duplicate-matches').onclick = event => { if (event.target.dataset.matchesPage) action(() => showMatches(Number(event.target.dataset.matchesPage))); };
    $('#duplicate-target-tasks').onchange = resetPreview;
    $('#duplicate-task-preview').onclick = () => action(async () => {
        const selected = selectedWords(), keys = [...$('#duplicate-target-tasks').selectedOptions].map(option => option.value);
        if (!selected.length || !keys.length) throw new Error('请选择已入库词条和接收排除词的任务。');
        preview = await request('/keywords/task-preview', {words: selected, task_keys: keys});
        $('#duplicate-task-preview-result').innerHTML = preview.tasks.map(task => `<div class="duplicate-term"><p><strong>${esc(task.name)}</strong> · 命中 ${task.hit_count} 件 · 未标注 ${task.unmarked_count} 件${task.running ? ' · 正在运行，将跳过' : ''}</p><p>已有排除词：${esc(task.existing_words.join('；') || '无')}</p><p>新增排除词：${esc(task.added_words.join('；') || '词条均已存在；将启用排除词')}</p>${task.examples.map(example => `<p>${esc(example.title)} · 命中：${esc(example.words.join('；'))}</p>`).join('')}</div>`).join('');
        $('#duplicate-apply').hidden = false; message('预览已生成。点击“追加并启用排除词”后才会修改任务。');
    });
    $('#duplicate-apply').onclick = () => action(async () => {
        if (!preview) throw new Error('请先预览任务影响。');
        const value = await request('/keywords/apply', {preview_id: preview.id});
        $('#duplicate-task-preview-result').textContent = (value.results || []).map(row => `${row.name}：${row.message}`).join('\n') + (value.message || '') + (value.scheduler_message || '');
        $('#duplicate-apply').hidden = true; preview = null; message('应用结果已显示，请核查跳过或失败的任务。');
    });
    async function exportFile(kind) {
        const value = await request('/exports', {job_id: job?.id || null, kind}), link = document.createElement('a');
        link.href = `/api/result-cleaning/duplicates/exports/${value.id}/download`; link.className = 'control-button'; link.textContent = `下载${kind === 'groups' ? '重复文案审核表' : '词库表'}`;
        $('#duplicate-downloads').append(link); link.click(); message('Excel 已生成，下载入口保留在页面底部。');
    }
    $('#duplicate-export').onclick = () => action(() => exportFile('groups'));
    $('#duplicate-library-export').onclick = () => action(() => exportFile('library'));
    await action(async () => {
        settings = await request('/settings');
        taskScope.set(settings.result_tasks);
        $('#duplicate-target-tasks').innerHTML = settings.tasks.map(task => `<option value="${esc(task.key)}">${esc(task.name)}${task.running ? '（运行中，将跳过）' : ''}</option>`).join('');
        $('#duplicate-task-tools').hidden = !settings.can_manage_tasks;
        $('#duplicate-review-tools').hidden = !settings.can_review; $('#duplicate-add-word').hidden = !settings.can_review;
        $('#group-keywords-start').disabled = !settings.can_review; $('#group-keywords-all').disabled = !settings.can_review;
        await loadLibrary(); const records = await history();
        const active = records.find(row => ['queued', 'running', 'cancelling'].includes(row.status));
        const previous = records.find(row => row.status === 'complete' && row.kind === 'duplicates');
        if (previous) await showJob(previous);
        const terms = records.find(row => row.status === 'complete' && row.kind === 'keywords' && previous && row.parent === previous.id);
        if (terms) { keywordJob = terms.id; await loadCandidates(); }
        const extraction = records.find(row => row.status === 'complete' && row.kind === 'group_keywords' && previous && row.parent === previous.id);
        if (extraction && records[0]?.id === extraction.id) await showJob(extraction);
        if (active) { watching = active.id; $('#duplicate-history').value = active.id; await poll(active.id); }
        else if (previous) $('#duplicate-history').value = previous.id;
        else message('设置分析范围后开始分析，无需先准备假货样本。');
    });
}
