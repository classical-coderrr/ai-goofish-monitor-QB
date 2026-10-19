// 得物差价筛选、查询状态和人工修正。页面刷新只读取保存的数据。
var dewuFilterState = { minimum: null, days: [7], salesMinimums: { 7: null, 30: null, 60: null } };
var dewuCanManage = false;
var dewuManualTimer = null;
var dewuManualPage = 1;

function dewuSalesParams() {
    const params = {};
    for (const day of dewuFilterState.days) {
        const minimum = dewuFilterState.salesMinimums?.[day];
        if (minimum !== null && minimum !== undefined) params[`min_sales_${day}`] = minimum;
    }
    return params;
}

function dewuFilterSummary() {
    if (dewuFilterState.minimum === null) return '';
    const conditions = [`差价 ≥${Number(dewuFilterState.minimum).toFixed(2)} 元`];
    for (const [name, minimum] of Object.entries(dewuSalesParams())) {
        conditions.push(`${name.replace('min_sales_', '')} 天销量 ≥${minimum}`);
    }
    return `已应用筛选：${conditions.join('；')}。未设置门槛的销量仅供参考。`;
}

function dewuEscape(value) {
    return String(value ?? '').replace(/[&<>"']/g, character => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[character]));
}

function dewuSafeLink(value) {
    try {
        const url = new URL(String(value || ''), window.location.origin);
        return ['https:', 'http:'].includes(url.protocol) ? dewuEscape(url.href) : '';
    } catch (error) {
        console.error('商品链接格式无效', error);
        return '';
    }
}

function dewuMoney(cents) {
    return Number.isSafeInteger(cents) ? `¥${(cents / 100).toFixed(2)}` : '—';
}

async function dewuRequest(path, body) {
    try {
        const response = await fetch(`/api/dewu-comparison${path}`, body === undefined ? {} : {
            method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
        });
        const result = await response.json();
        if (!response.ok) throw new Error(typeof result.detail === 'string' ? result.detail : '请求失败，请检查输入或稍后重试。');
        return result;
    } catch (error) {
        console.error('得物比较请求失败', error);
        throw error;
    }
}

function dewuRuntimeText(runtime) {
    const automatic = runtime.auto_calculate === false
        ? '自动计算差价已关闭；已有结果仍可筛选，可手动更新。正在进行的一次比较会完成。'
        : '新旧商品在后台分批比较；价格更新请使用更新入口。';
    if (runtime.blocked_reason) return `${automatic} 得物查询已暂停：${runtime.blocked_reason}。修复登录或配置后可点击“恢复查询”。`;
    if (runtime.paused) return `${automatic} 得物查询正在暂停，等待当前操作完成。`;
    return automatic;
}

function renderDewuCardDetails(item) {
    const data = item.dewu_comparison || {};
    const days = dewuFilterState.days;
    const labels = { queued: '等待比较', running: '正在比较', manual: '待人工处理', partial: '部分销量未取得', complete: '比较完成' };
    let content = '';
    if (Number.isSafeInteger(data.net_price_cents)) {
        const sales = days.map(day => `${day} 天销量：${data.sales?.[day] ?? '—'}`).join('　');
        const errors = (data.errors || []).map(error => error.message).filter(Boolean).join('；');
        content = `<p>4.0 到手价：${dewuMoney(data.net_price_cents)}${data.color ? ` · ${dewuEscape(data.color)}` : ''}</p>
            <p>${dewuEscape(sales)}</p><p>查询时间：${dewuEscape(data.queried_at || '—')}</p>
            ${errors ? `<p class="dewu-error">${dewuEscape(errors)}</p>` : ''}`;
    }
    const source = String(data.source || '');
    const itemId = String(data.item_id || item.商品信息?.商品ID || item.商品信息?.item_id || item.item_id ||
        String(item.商品信息?.商品链接 || '').match(/[?&]id=(\d+)/)?.[1] || '');
    return `<div class="dewu-card-details"><p>${dewuEscape(labels[data.status] || '等待比较')}${data.error ? `：${dewuEscape(data.error)}` : ''}</p>
        ${content}${dewuCanManage && source && itemId ? `<button type="button" class="dewu-refresh-item control-button" data-source="${dewuEscape(source)}" data-item-id="${dewuEscape(itemId)}">更新得物数据</button>` : ''}
        ${data.status === 'manual' ? '<a href="#manual-processing">前往人工处理</a>' : ''}</div>`;
}

async function initializeDewuResults() {
    const panel = document.getElementById('dewu-filter-panel');
    if (!panel || panel.dataset.initialized) return;
    panel.dataset.initialized = 'true';
    const toggle = document.getElementById('toggle-dewu-filter');
    const minimum = document.getElementById('dewu-min-profit');
    const status = document.getElementById('dewu-results-status');
    const autoCalculate = document.getElementById('dewu-auto-calculate');
    let currentAutomatic = true;
    let currentRuntime = {};
    autoCalculate.addEventListener('change', async () => {
        const requested = autoCalculate.checked;
        autoCalculate.disabled = true;
        try {
            const saved = await dewuRequest('/settings', { auto_calculate: requested });
            currentAutomatic = saved.auto_calculate;
            autoCalculate.checked = currentAutomatic;
            currentRuntime = { ...currentRuntime, auto_calculate: currentAutomatic };
            status.textContent = [dewuFilterSummary(), dewuRuntimeText(currentRuntime)].filter(Boolean).join(' ');
        } catch (error) {
            autoCalculate.checked = currentAutomatic;
            status.textContent = error.message;
        } finally {
            autoCalculate.disabled = !dewuCanManage;
        }
    });
    minimum.value = dewuFilterState.minimum ?? '';
    panel.querySelectorAll('[name="dewu-days"]').forEach(input => {
        const day = Number(input.value);
        input.checked = dewuFilterState.days.includes(day);
        const salesInput = document.getElementById(`dewu-min-sales-${day}`);
        salesInput.disabled = !input.checked;
        salesInput.value = dewuFilterState.salesMinimums?.[day] ?? '';
        input.addEventListener('change', () => {
            salesInput.disabled = !input.checked;
            if (!input.checked) salesInput.value = '';
        });
    });
    toggle.classList.toggle('is-active', dewuFilterState.minimum !== null);
    toggle.addEventListener('click', () => {
        panel.hidden = !panel.hidden;
        toggle.setAttribute('aria-expanded', String(!panel.hidden));
    });
    panel.addEventListener('submit', async event => {
        event.preventDefault();
        const days = [...panel.querySelectorAll('[name="dewu-days"]:checked')].map(input => Number(input.value));
        if (!days.length || !/^\d+(?:\.\d{1,2})?$/.test(minimum.value)) {
            status.textContent = '请填写非负最低差价（最多两位小数），并至少选择一个销量周期。';
            return;
        }
        const salesMinimums = { 7: null, 30: null, 60: null };
        for (const day of days) {
            const raw = document.getElementById(`dewu-min-sales-${day}`).value.trim();
            if (!raw) continue;
            if (!/^[0-9]+$/.test(raw) || !Number.isSafeInteger(Number(raw))) {
                status.textContent = `${day} 天最低销量须为非负整数，留空表示不限制。`;
                return;
            }
            salesMinimums[day] = Number(raw);
        }
        dewuFilterState = { minimum: minimum.value, days, salesMinimums };
        toggle.classList.add('is-active');
        status.textContent = dewuFilterSummary();
        await fetchAndRenderResults({ force: true });
    });
    document.getElementById('cancel-dewu-filter').addEventListener('click', async () => {
        dewuFilterState.minimum = null;
        dewuFilterState.salesMinimums = { 7: null, 30: null, 60: null };
        minimum.value = '';
        for (const day of [7, 30, 60]) {
            const checkbox = panel.querySelector(`[name="dewu-days"][value="${day}"]`);
            const input = document.getElementById(`dewu-min-sales-${day}`);
            checkbox.checked = dewuFilterState.days.includes(day);
            input.disabled = !checkbox.checked;
            input.value = '';
        }
        toggle.classList.remove('is-active');
        status.textContent = '已取消差价及销量限制，保留参考销量展示。';
        await fetchAndRenderResults({ force: true });
    });
    document.getElementById('refresh-dewu-range').addEventListener('click', async event => {
        const button = event.currentTarget;
        button.disabled = true;
        try {
            const value = id => document.getElementById(id)?.value || 'all';
            const result = await dewuRequest('/refresh', {
                filename: value('result-file-selector'), recommended_only: document.getElementById('recommended-only-checkbox').checked,
                task_name: value('task-name-filter'), keyword: value('keyword-filter'), ai_criteria: value('ai-criteria-filter'),
                manual_keyword: document.getElementById('manual-keyword-filter').value,
                min_profit: dewuFilterState.minimum,
                ...dewuSalesParams(),
            });
            status.textContent = `已将当前筛选范围的 ${result.queued_count} 件商品加入更新队列（包含尚未显示的商品）。`;
        } catch (error) { status.textContent = error.message; }
        finally { button.disabled = false; }
    });
    document.getElementById('results-grid-container').addEventListener('click', async event => {
        const button = event.target.closest('.dewu-refresh-item');
        if (!button) return;
        button.disabled = true;
        try {
            await dewuRequest('/refresh-item', { source: button.dataset.source, item_id: button.dataset.itemId });
            status.textContent = '商品已加入得物更新队列。';
            await fetchAndRenderResults({ force: true });
        } catch (error) { status.textContent = error.message; }
        finally { button.disabled = false; }
    });
    try {
        const runtime = await dewuRequest('/status');
        currentRuntime = runtime;
        dewuCanManage = runtime.can_manage;
        currentAutomatic = runtime.auto_calculate !== false;
        autoCalculate.checked = currentAutomatic;
        autoCalculate.disabled = !dewuCanManage;
        document.getElementById('refresh-dewu-range').hidden = !dewuCanManage;
        status.textContent = [dewuFilterSummary(), dewuRuntimeText(runtime)].filter(Boolean).join(' ');
        // 权限请求可能晚于商品列表，完成后重新呈现按钮。
        if (document.getElementById('results-section')) await fetchAndRenderResults({ force: true, silent: true });
    } catch (error) { status.textContent = error.message; }
}

templates['manual-processing'] = () => `<section id="manual-processing-section" class="content-section">
    <div class="section-header"><h2>人工处理</h2></div>
    <p>核对原商品后修正货号和欧码；多个得物规格须明确选择。成功后回到结果页参与差价筛选。</p>
    <div class="dewu-manual-toolbar"><button id="dewu-manual-reload" class="control-button">刷新列表</button>
        <button id="dewu-resume" class="control-button" hidden>恢复查询</button></div>
    <p id="dewu-manual-status" role="status" aria-live="polite"></p>
    <p id="dewu-manual-counts"></p><div id="dewu-manual-grid" class="dewu-manual-grid"></div>
    <div class="dewu-manual-toolbar"><button id="dewu-manual-prev" class="control-button">上一页</button>
        <span id="dewu-manual-page"></span><button id="dewu-manual-next" class="control-button">下一页</button></div>
    </section>`;

async function initializeManualProcessingView() {
    clearInterval(dewuManualTimer);
    const grid = document.getElementById('dewu-manual-grid');
    const status = document.getElementById('dewu-manual-status');
    let busy = false;
    const load = async (automatic = false) => {
        if (busy || (automatic && grid.querySelector('form:focus-within'))) return;
        busy = true;
        try {
            const report = await dewuRequest(`?page=${dewuManualPage}`);
            if (!grid.isConnected) return;
            dewuCanManage = report.can_manage;
            document.getElementById('dewu-resume').hidden = !report.can_manage || !report.runtime.blocked_reason;
            document.getElementById('dewu-manual-counts').textContent = `等待：${report.counts.queued} · 处理中：${report.counts.running} · 待人工：${report.counts.manual} · 已完成：${report.counts.complete + report.counts.partial}`;
            status.textContent = dewuRuntimeText(report.runtime);
            document.getElementById('dewu-manual-page').textContent = `第 ${dewuManualPage} 页 · 共 ${report.total_items} 件`;
            document.getElementById('dewu-manual-prev').disabled = dewuManualPage <= 1;
            document.getElementById('dewu-manual-next').disabled = dewuManualPage * 20 >= report.total_items;
            if (automatic && grid.querySelector('[data-dirty="true"]')) return;
            grid.innerHTML = report.items.length ? report.items.map(item => {
                const recognition = item.recognition || {};
                return `<article class="dewu-manual-card"><a href="${dewuSafeLink(item.link)}" target="_blank" rel="noopener noreferrer">${item.image_url ? `<img src="${dewuSafeLink(item.image_url)}" alt="原商品图片" loading="lazy">` : ''}<h3>${dewuEscape(item.title)}</h3></a>
                    <p>闲鱼标价：${dewuEscape(item.price)} · 原识别货号：${dewuEscape(recognition.sku || '—')}</p>
                    <p>识别依据：${dewuEscape(recognition.evidence || '—')}</p><p class="dewu-error">${dewuEscape(item.reason)}</p>
                    <form data-source="${dewuEscape(item.source)}" data-item-id="${dewuEscape(item.item_id)}" data-article="${dewuEscape(item.article_no)}" data-size="${dewuEscape(item.size)}">
                    <label>货号<input name="article_no" value="${dewuEscape(item.article_no)}" required maxlength="100" ${report.can_manage ? '' : 'disabled'}></label>
                    <label>鞋码（欧码）<input name="size" value="${dewuEscape(item.size)}" required maxlength="30" ${report.can_manage ? '' : 'disabled'}></label>
                    <label>得物规格<select name="sku_id" ${report.can_manage ? '' : 'disabled'}><option value="">重新查询候选规格</option>${item.candidates.map(candidate => `<option value="${dewuEscape(candidate.sku_id)}">${dewuEscape(candidate.size)} · ${dewuEscape(candidate.color || '未标颜色／版本')} · ${dewuMoney(candidate.net_price_cents)}</option>`).join('')}</select></label>
                    ${report.can_manage ? '<button class="control-button primary-btn" type="submit">修正并重新查询</button>' : ''}<p class="dewu-form-status" role="status"></p></form></article>`;
            }).join('') : '<p>暂无待人工处理的商品。</p>';
        } catch (error) { status.textContent = error.message; }
        finally { busy = false; }
    };
    grid.addEventListener('input', event => {
        const form = event.target.closest('form');
        if (form) form.dataset.dirty = 'true';
        if (form && ['article_no', 'size'].includes(event.target.name)) {
            form.elements.sku_id.value = '';
            for (const option of [...form.elements.sku_id.options].slice(1)) option.disabled = true;
        }
    });
    grid.addEventListener('submit', async event => {
        event.preventDefault();
        const form = event.target;
        const button = form.querySelector('button');
        const message = form.querySelector('.dewu-form-status');
        button.disabled = true;
        try {
            const data = new FormData(form);
            await dewuRequest('/correct', { source: form.dataset.source, item_id: form.dataset.itemId,
                article_no: data.get('article_no'), size: data.get('size'), sku_id: data.get('sku_id') ? Number(data.get('sku_id')) : null });
            message.textContent = '已加入查询队列；完成后会重新判断是否需要人工处理。';
            form.dataset.dirty = 'false';
        } catch (error) { message.textContent = error.message; }
        finally { button.disabled = false; }
    });
    document.getElementById('dewu-manual-reload').addEventListener('click', () => load());
    document.getElementById('dewu-resume').addEventListener('click', async () => {
        try { await dewuRequest('/resume', {}); await load(); }
        catch (error) { status.textContent = error.message; }
    });
    document.getElementById('dewu-manual-prev').addEventListener('click', () => { dewuManualPage = Math.max(1, dewuManualPage - 1); load(); });
    document.getElementById('dewu-manual-next').addEventListener('click', () => { dewuManualPage += 1; load(); });
    await load();
    if (!grid.isConnected) return;
    const timer = setInterval(() => {
        if (!grid.isConnected) { clearInterval(timer); return; }
        load(true);
    }, 5000);
    dewuManualTimer = timer;
}
