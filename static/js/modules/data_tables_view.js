templates['data-tables'] = () => `<section id="data-tables-section" class="content-section">
    <div class="section-header"><div><h2>数据表中心</h2><p>按来源整理系统生成的表格，随时查看和下载。</p></div><button id="tables-refresh" class="control-button">刷新表格</button></div>
    <p id="tables-status" role="status" aria-live="polite"></p>
    <div id="tables-list-panel"><form id="tables-filters" class="cleaning-panel"><div class="cleaning-fields">
        <label>来源模块<select name="module"><option value="">全部模块</option><option value="organize">商品分组与提词</option><option value="cleaning">数据清洗与导出</option><option value="duplicates">重复文案审核</option><option value="keyword_library">假货关键词库</option></select></label>
        <label>表格类别<select name="category"><option value="">全部类别</option></select></label><label>表格名称<input name="q" type="search" placeholder="输入表格名称"></label>
        <label>开始日期（北京时间）<input name="start" type="date"></label><label>结束日期（北京时间）<input name="end" type="date"></label></div><button class="control-button">筛选表格</button></form>
    <p id="tables-count"></p><div class="cleaning-table-scroll"><table class="cleaning-table tables-catalog"><thead><tr><th>表格名称</th><th>来源模块／类别</th><th>批次</th><th>任务／组数</th><th>生成时间</th><th>数据行数</th><th>大小</th><th>文件状态</th><th>操作</th></tr></thead><tbody id="tables-list"></tbody></table></div>
    <div class="cleaning-toolbar"><button id="tables-prev" class="control-button">上一页表格</button><span id="tables-page"></span><button id="tables-next" class="control-button">下一页表格</button></div></div>
    <div id="tables-preview-panel" hidden><div class="cleaning-toolbar"><button id="tables-back" class="control-button">返回表格目录</button><a id="tables-download" class="control-button">下载原 Excel</a></div><h3 id="tables-preview-title"></h3><p id="tables-preview-source"></p>
        <p>每页 100 行，按原文件内容展示；长文本可在单元格内滚动查看。</p><div class="cleaning-table-scroll tables-preview-scroll"><table class="cleaning-table"><thead id="tables-preview-head"></thead><tbody id="tables-preview-rows"></tbody></table></div>
        <div class="cleaning-toolbar"><button id="tables-preview-prev" class="control-button">上一页数据</button><span id="tables-preview-page"></span><button id="tables-preview-next" class="control-button">下一页数据</button></div></div>
</section>`;

async function initializeDataTablesView() {
    const root = document.getElementById('data-tables-section'), $ = selector => root.querySelector(selector), esc = dewuEscape;
    const form = $('#tables-filters');
    let page = 1, previewPage = 1, tableId, categories = {}, busy = false;
    async function request(path = '') {
        try {
            const response = await fetch(`/api/data-tables${path}`), value = await response.json();
            if (!response.ok) throw new Error(typeof value.detail === 'string' ? value.detail : '读取表格失败，请检查权限或筛选条件。');
            return value;
        } catch (error) { console.error('数据表中心请求失败', error); throw error; }
    }
    async function action(callback) {
        if (busy || !root.isConnected) return;
        busy = true; root.setAttribute('aria-busy', 'true');
        try { await callback(); $('#tables-status').textContent = ''; }
        catch (error) { console.error('数据表中心操作失败', error); $('#tables-status').textContent = error.message; }
        finally { busy = false; root.removeAttribute('aria-busy'); }
    }
    const size = value => value == null ? '—' : value < 1024 * 1024 ? `${(value / 1024).toFixed(1)} KiB` : `${(value / 1024 / 1024).toFixed(1)} MiB`;
    const time = row => row.created_at ? `${row.created_at.replace('T', ' ')}${row.time_source === 'file_mtime' ? '（文件时间）' : ''}` : '时间未记录';
    function updateCategories() {
        const previous = form.elements.category.value;
        form.elements.category.innerHTML = '<option value="">全部类别</option>' + Object.entries(categories).filter(([, value]) => !form.elements.module.value || value.module === form.elements.module.value).map(([key, value]) => `<option value="${esc(key)}">${esc(value.label)}</option>`).join('');
        if ([...form.elements.category.options].some(option => option.value === previous)) form.elements.category.value = previous;
    }
    async function load() {
        const query = new URLSearchParams({page: String(page), limit: '20'});
        for (const name of ['module', 'category', 'q', 'start', 'end']) if (form.elements[name].value) query.set(name, form.elements[name].value);
        const value = await request(`?${query}`); categories = value.categories; updateCategories();
        $('#tables-count').textContent = `共 ${value.total_items} 份表格。文件保留在原导出模块，发送失败的已生成表格也会收录。`;
        $('#tables-list').innerHTML = value.items.length ? value.items.map(row => `<tr class="tables-source-${esc(row.module)}"><td><button class="tables-name" data-table-preview="${esc(row.id)}" ${row.status !== 'available' ? 'disabled' : ''}>${esc(row.filename)}</button></td>
            <td><span class="tables-source-label">${esc(row.module_label)}</span><p>${esc(row.category_label)}</p></td><td class="tables-batch">${esc(row.batch_id || '—')}</td><td>${row.task_count == null ? '' : `${row.task_count} 个任务`}${row.group_count == null ? '' : `${row.group_count} 个组`}${row.task_count == null && row.group_count == null ? '—' : ''}</td><td>${esc(time(row))}</td><td>${row.rows ?? '—'}</td><td>${size(row.bytes)}</td><td>${row.status === 'available' ? '可预览／下载' : row.status === 'missing' ? '文件缺失' : '无法读取'}</td>
            <td>${row.status === 'available' ? `<a class="control-button" href="/api/data-tables/${encodeURIComponent(row.id)}/download">下载</a>` : esc(row.message || '')}</td></tr>`).join('') : '<tr><td colspan="9">还没有符合条件的表格。可在商品分组与提词或数据清洗页面生成 Excel，历史表格也会在这里保留。</td></tr>';
        $('#tables-page').textContent = `${page}/${Math.max(1, Math.ceil(value.total_items / 20))}`;
        $('#tables-prev').disabled = page <= 1; $('#tables-next').disabled = page * 20 >= value.total_items;
    }
    async function preview() {
        const value = await request(`/${encodeURIComponent(tableId)}/preview?page=${previewPage}`), row = value.table;
        $('#tables-list-panel').hidden = true; $('#tables-preview-panel').hidden = false;
        $('#tables-preview-title').textContent = row.filename;
        $('#tables-preview-source').textContent = `${row.module_label} / ${row.category_label} · 批次 ${row.batch_id} · ${time(row)}`;
        $('#tables-download').href = `/api/data-tables/${encodeURIComponent(tableId)}/download`;
        $('#tables-preview-head').innerHTML = `<tr><th>行</th>${value.headers.map(header => `<th>${esc(String(header ?? ''))}</th>`).join('')}</tr>`;
        $('#tables-preview-rows').innerHTML = value.rows.length ? value.rows.map((line, index) => `<tr><td>${(previewPage - 1) * 100 + index + 1}</td>${line.map(cell => `<td><div class="tables-cell-text">${esc(String(cell ?? ''))}</div></td>`).join('')}</tr>`).join('') : '<tr><td>空表，原文件已保留表头。</td></tr>';
        $('#tables-preview-page').textContent = `${previewPage}/${Math.max(1, Math.ceil(value.total_items / 100))} 页，共 ${value.total_items} 行`;
        $('#tables-preview-prev').disabled = previewPage <= 1; $('#tables-preview-next').disabled = previewPage * 100 >= value.total_items;
    }
    form.onsubmit = event => { event.preventDefault(); action(async () => { page = 1; await load(); }); };
    form.elements.module.onchange = updateCategories;
    $('#tables-refresh').onclick = () => action(async () => { if (!$('#tables-preview-panel').hidden) await preview(); else await load(); });
    $('#tables-prev').onclick = () => action(async () => { page--; await load(); });
    $('#tables-next').onclick = () => action(async () => { page++; await load(); });
    $('#tables-list').onclick = event => { const button = event.target.closest('[data-table-preview]'); if (button) action(async () => { tableId = button.dataset.tablePreview; previewPage = 1; await preview(); }); };
    $('#tables-back').onclick = () => { $('#tables-preview-panel').hidden = true; $('#tables-list-panel').hidden = false; };
    $('#tables-preview-prev').onclick = () => action(async () => { previewPage--; await preview(); });
    $('#tables-preview-next').onclick = () => action(async () => { previewPage++; await preview(); });
    await action(load);
}
