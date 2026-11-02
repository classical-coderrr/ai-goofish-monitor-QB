// 清洗规则独立于结果页临时筛选；未填写的人工拒绝原因原样保存为空。
function cleaningTaskScopeTemplate(id) {
    return `<div id="${id}" class="cleaning-task-scope">
        <div class="cleaning-toolbar" role="group" aria-label="任务范围">
            <button type="button" class="control-button is-active" data-task-mode="all" aria-pressed="true">全部任务</button>
            <button type="button" class="control-button" data-task-mode="selected" aria-pressed="false" aria-expanded="false" aria-controls="${id}-choices">选择指定任务</button>
            <span data-task-summary aria-live="polite">全部任务</span>
        </div><div id="${id}-choices" data-task-panel hidden>
            <div class="cleaning-toolbar"><label>搜索任务 <input type="search" data-task-search placeholder="输入任务名称" aria-label="搜索任务"></label>
                <button type="button" class="control-button" data-task-select-all>全选任务</button><button type="button" class="control-button" data-task-clear>清空选择</button></div>
            <div class="cleaning-task-list" data-task-list></div><p data-task-empty hidden>没有匹配的任务。</p>
        </div></div>`;
}

// 两个页面共用显式范围选择，指定范围为空时不能退回“全部任务”。
function initializeCleaningTaskScope(root, {disabled = false, onChange = () => {}} = {}) {
    let choices = [], selected = new Set(), specified = false;
    const $ = selector => root.querySelector(selector);
    const filter = () => {
        const query = $('[data-task-search]').value.normalize('NFKC').toLowerCase().trim();
        let visible = 0;
        root.querySelectorAll('[data-task-choice]').forEach(input => {
            const matched = input.value.normalize('NFKC').toLowerCase().includes(query);
            input.closest('label').hidden = !matched; if (matched) visible++;
        });
        $('[data-task-empty]').hidden = visible > 0;
        $('[data-task-empty]').textContent = choices.length ? '没有匹配的任务。' : '暂无有结果的任务；请先到结果查看确认商品数据。';
    };
    const sync = () => {
        root.querySelectorAll('[data-task-mode]').forEach(button => {
            const active = (button.dataset.taskMode === 'selected') === specified;
            button.classList.toggle('is-active', active); button.setAttribute('aria-pressed', String(active));
        });
        $('[data-task-mode="selected"]').setAttribute('aria-expanded', String(specified));
        $('[data-task-panel]').hidden = !specified;
        $('[data-task-summary]').textContent = specified ? `已选择 ${selected.size} / ${choices.length} 个任务` : '当前范围：全部任务';
        root.querySelectorAll('[data-task-choice]').forEach(input => { input.checked = selected.has(input.value); });
        root.querySelectorAll('input,button').forEach(control => { control.disabled = disabled; });
    };
    root.addEventListener('click', event => {
        const button = event.target.closest('button'); if (!button || disabled) return;
        if (button.dataset.taskMode) specified = button.dataset.taskMode === 'selected';
        else if (button.hasAttribute('data-task-select-all')) selected = new Set(choices);
        else if (button.hasAttribute('data-task-clear')) selected.clear();
        else return;
        sync(); onChange();
    });
    root.addEventListener('change', event => {
        if (!event.target.matches('[data-task-choice]') || disabled) return;
        if (event.target.checked) selected.add(event.target.value); else selected.delete(event.target.value);
        sync(); onChange();
    });
    // 搜索只改变可见项，不改变已选范围或未保存状态。
    root.addEventListener('input', event => { event.stopPropagation(); if (event.target.matches('[data-task-search]')) filter(); });
    return {
        set(names, values = []) {
            choices = [...new Set([...names, ...values])]; selected = new Set(values); specified = selected.size > 0;
            $('[data-task-list]').innerHTML = choices.map(name => `<label class="cleaning-task-choice"><input type="checkbox" data-task-choice value="${dewuEscape(name)}"><span>${dewuEscape(name)}</span></label>`).join('');
            sync(); filter();
        },
        value() {
            if (specified && !selected.size) throw new Error('请至少勾选一个任务，或切换到“全部任务”。');
            return specified ? [...selected] : [];
        },
        count: () => specified ? selected.size : null,
    };
}

templates['result-cleaning'] = () => `<section id="result-cleaning-section" class="content-section">
    <div class="section-header"><h2>数据清洗与导出</h2><div class="cleaning-toolbar"><a href="#duplicate-review" class="control-button">商品分组与提词</a><a href="#results" class="control-button">返回结果查看</a></div></div>
    <p>先按利润和一个销量周期筛选，再人工核对。人工处理商品不参与；待复核商品不导出。利润为得物到手价减闲鱼标价，未扣额外费用。</p>
    <p id="cleaning-status" role="status" aria-live="polite"></p>
    <form id="cleaning-rule" class="cleaning-panel"><h3>清洗规则</h3>${cleaningTaskScopeTemplate('cleaning-task-scope')}<p>选择任务后点击“保存规则并重新计算”，列表、导出和发送才会使用新的范围。</p><div class="cleaning-fields">
        <label>最低利润（元）<input name="min_profit" type="number" min="0" step="0.01" required></label>
        <label>销量周期<select name="sales_days"><option value="7">7 天</option><option value="30">30 天</option><option value="60">60 天</option></select></label>
        <label>最低销量（单）<input name="min_sales" type="number" min="0" step="1" required></label>
    </div><button class="control-button" type="submit">保存规则并重新计算</button><span id="cleaning-rule-hint"> 导出和发送使用已保存的规则。</span></form>
    <div id="cleaning-tabs" class="cleaning-toolbar">
        <button class="control-button" data-category="all">全部商品</button>
        <button class="control-button" data-category="pending">待复核</button><button class="control-button" data-category="approved">通过</button>
        <button class="control-button" data-category="rejected">不通过</button><button class="control-button" id="cleaning-reload">刷新列表</button>
    </div><p id="cleaning-counts"></p>
    <div id="cleaning-review-tools" class="cleaning-panel" hidden><div class="cleaning-fields">
        <label>不通过原因（选填）<select id="cleaning-reason-kind"><option value="">不填写原因</option><option value="假货">假货</option><option value="疑似假货">疑似假货</option><option value="other">其他原因</option></select></label>
        <label>补充说明（选填）<input id="cleaning-reason" maxlength="1900" placeholder="可以留空，直接标记不通过"></label>
    </div><div class="cleaning-toolbar"><button type="button" class="control-button" data-batch-review="approved">所选标记通过</button>
        <button type="button" class="control-button" data-batch-review="rejected">所选标记不通过</button><button type="button" class="control-button" data-batch-review="pending">所选恢复待复核</button></div></div>
    <p>窄屏可左右滑动查看完整表格。</p><div class="cleaning-table-scroll"><table class="cleaning-table"><thead><tr><th><input type="checkbox" id="cleaning-select-all" aria-label="全选当前页"></th><th>商品与证据</th><th>价格与销量</th><th>判定与复核</th><th>操作</th></tr></thead><tbody id="cleaning-items"></tbody></table></div>
    <div class="cleaning-toolbar"><button id="cleaning-prev" class="control-button">上一页</button><span id="cleaning-page"></span><button id="cleaning-next" class="control-button">下一页</button></div>
    <details id="cleaning-delivery-panel" class="cleaning-panel" hidden><summary>企业微信／飞书发送设置</summary>
        <form id="cleaning-delivery"><div class="cleaning-fields">
            <label>发送模式<select name="mode"><option value="off">关闭发送</option><option value="manual">手动发送</option><option value="scheduled">定时发送</option></select></label>
            <label>定时方式<select name="kind"><option value="daily">每天</option><option value="weekly">每周</option><option value="once">单次</option></select></label>
            <label>北京时间（多个时间用逗号分隔）<input name="times" value="09:00" placeholder="09:00,18:00"></label>
            <label>单次发送时间（北京时间）<input name="once_at" type="datetime-local"></label>
        </div><fieldset><legend>每周发送日期</legend><div class="cleaning-toolbar">${['一', '二', '三', '四', '五', '六', '日'].map((day, index) => `<label><input type="checkbox" name="weekdays" value="${index}" ${index === 0 ? 'checked' : ''}>周${day}</label>`).join('')}</div></fieldset>
        <fieldset><legend><label><input name="wecom_enabled" type="checkbox">企业微信群机器人</label></legend><div class="cleaning-fields">
            <label>复用已有配置<select name="wecom_config"></select></label><label>或填写 Webhook 地址<input type="password" autocomplete="new-password" name="wecom_url" placeholder="留空复用已保存或现有配置"></label>
        </div></fieldset>
        <fieldset><legend><label><input name="feishu_enabled" type="checkbox">飞书应用机器人</label></legend>
            <p>请启用应用机器人，开通文件上传和消息发送权限，并将机器人加入目标群；普通群 Webhook 不能直接发送 Excel 附件。</p><div class="cleaning-fields">
            <label>App ID<input name="app_id" maxlength="128"></label><label>App Secret<input name="app_secret" type="password" autocomplete="new-password" placeholder="留空保留已保存密钥"></label>
            <label>接收目标类型<select name="receive_id_type"><option value="chat_id">群聊 chat_id</option><option value="open_id">用户 open_id</option><option value="user_id">用户 user_id</option><option value="email">用户邮箱</option></select></label>
            <label>接收目标<input name="receive_id" maxlength="255"></label></div></fieldset>
        <p>关闭发送仍可生成和下载。定时发送需要程序保持运行，停机错过的任务不补发；每次发送通过、不通过两份文件。</p>
        <button class="control-button" type="submit">保存发送设置</button></form>
    </details>
    <div class="cleaning-panel"><h3>Excel 报表与发送记录</h3><div class="cleaning-toolbar"><button id="cleaning-export" class="control-button">生成两份 Excel</button>
        <button id="cleaning-send" class="control-button" hidden>生成并立即发送两份 Excel</button><button id="cleaning-history-reload" class="control-button">刷新记录</button></div>
        <p>文件按批次保留，商品图片以链接展示；未填写的人工拒绝原因在 Excel 中留空。</p><div id="cleaning-history"></div>
        <div class="cleaning-toolbar"><button id="cleaning-history-prev" class="control-button">上一页记录</button><span id="cleaning-history-page"></span><button id="cleaning-history-next" class="control-button">下一页记录</button></div>
    </div></section>`;

async function cleaningRequest(path, body) {
    try {
        const response = await fetch(`/api/result-cleaning${path}`, body === undefined ? {} : {
            method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
        });
        const value = await response.json();
        if (!response.ok) throw new Error(typeof value.detail === 'string' ? value.detail : '请求失败，请检查输入及权限。');
        return value;
    } catch (error) {
        console.error('数据清洗请求失败', error);
        throw error;
    }
}

async function initializeResultCleaningView() {
    const root = document.getElementById('result-cleaning-section');
    const status = root.querySelector('#cleaning-status');
    const ruleForm = root.querySelector('#cleaning-rule');
    const deliveryForm = root.querySelector('#cleaning-delivery');
    const esc = dewuEscape;
    let settings, rows = [], tasks = [], page = 1, historyPage = 1, category = 'all', busy = false;
    let taskScope;
    const labels = { pending: '待复核', approved: '通过', rejected: '不通过', unconfigured: '待设置门槛', generating: '生成中', generated: '已生成', sending: '发送中', sent: '已发送', partial: '部分成功', failed: '失败', unknown: '结果未知，需核查', success: '成功' };
    const message = value => { if (root.isConnected) status.textContent = value; };
    const perform = async action => {
        if (busy) return;
        busy = true;
        root.setAttribute('aria-busy', 'true');
        try { await action(); }
        catch (error) { message(error.message); }
        finally { busy = false; root.removeAttribute('aria-busy'); }
    };
    const link = (url, label) => url ? `<a target="_blank" rel="noopener noreferrer" href="${dewuSafeLink(url)}">${label}</a>` : '';
    const selected = () => [...root.querySelectorAll('.cleaning-select:checked')].map(input => rows[Number(input.value)]);

    async function loadItems() {
        const report = await cleaningRequest(`/items?category=${category}&page=${page}`);
        if (!root.isConnected) return;
        rows = report.items;
        tasks = [...new Set([...report.tasks, ...settings.rule.tasks])];
        const selectedTasks = settings.rule.tasks;
        // 不在复核刷新时覆盖尚未保存的规则输入。
        if (!ruleForm.dataset.dirty) taskScope.set(tasks, selectedTasks);
        const unconfigured = report.counts.unconfigured || 0;
        const total = report.counts.pending + report.counts.approved + report.counts.rejected + unconfigured;
        const canAct = settings.can_review && report.ready;
        root.querySelector('#cleaning-counts').textContent = `可清洗 ${total} · 待复核 ${report.counts.pending} · 通过 ${report.counts.approved} · 不通过 ${report.counts.rejected}${unconfigured ? ` · 待设置门槛 ${unconfigured}` : ''} · 已排除人工处理 ${report.counts.excluded_manual}${report.ready ? '' : ' · 可先浏览商品，保存完整门槛后才能复核和导出'}`;
        root.querySelector('#cleaning-review-tools').hidden = !canAct;
        root.querySelectorAll('[data-category]').forEach(button => button.classList.toggle('is-active', button.dataset.category === category));
        root.querySelector('#cleaning-page').textContent = `第 ${page} 页 · 共 ${report.total_items} 件`;
        root.querySelector('#cleaning-prev').disabled = page <= 1;
        root.querySelector('#cleaning-next').disabled = page * 20 >= report.total_items;
        root.querySelector('#cleaning-select-all').checked = false;
        root.querySelector('#cleaning-select-all').disabled = !canAct;
        root.querySelector('#cleaning-export').disabled = !report.ready;
        root.querySelector('#cleaning-send').disabled = !report.ready || settings.delivery?.mode === 'off';
        root.querySelector('#cleaning-items').innerHTML = rows.length ? rows.map((row, index) => `<tr>
            <td><input class="cleaning-select" type="checkbox" value="${index}" aria-label="选择 ${esc(row.title)}" ${canAct ? '' : 'disabled'}></td>
            <td><strong>${esc(row.title)}</strong><p>${esc(row.task)} · ${esc(row.article_no)} · ${esc(row.size)}</p><p>${link(row.link, '查看商品')} ${link(row.image_link, '查看图片')}</p>
                <details><summary>商品描述</summary><p class="cleaning-description">${esc(row.description || '暂无描述')}</p></details></td>
            <td><p>闲鱼 ${dewuMoney(row.price_cents)}</p><p>得物 ${dewuMoney(row.net_price_cents)}</p><p>利润 ${dewuMoney(row.profit_cents)}</p><p>${row.sales_days} 天销量：${row.sales ?? '—'}</p><small>${esc(row.queried_at)}</small></td>
            <td><strong>${esc(labels[row.category])}</strong><p>门槛：${row.threshold === 'passed' ? '达标' : row.threshold === 'failed' ? '不达标' : '未配置'}</p><p>人工：${esc(labels[row.review_status])}</p>
                <p>${esc(row.reason)}</p>${row.review_stale ? '<p>商品内容已变化，请重新复核。</p>' : ''}<small>${esc(row.reviewed_at)} ${esc(row.reviewed_by)}</small></td>
            <td>${canAct ? `<div class="cleaning-row-actions"><button class="control-button" data-review="approved" data-index="${index}" ${row.threshold === 'passed' ? '' : 'disabled'}>通过</button>
                <button class="control-button" data-review="rejected" data-index="${index}">不通过</button><button class="control-button" data-review="pending" data-index="${index}">恢复待复核</button></div>` : settings.can_review ? '请先保存完整门槛' : '只读'}</td></tr>`).join('') : `<tr><td colspan="5">${total ? '当前分类没有商品，可切换“全部商品”查看。' : report.counts.excluded_manual ? '当前范围的商品均处于人工处理状态，已按规则排除。' : '当前任务范围没有可清洗商品，请检查任务选择或到结果查看确认数据。'}</td></tr>`;
    }

    async function loadHistory() {
        const report = await cleaningRequest(`/batches?page=${historyPage}`);
        if (!root.isConnected) return;
        root.querySelector('#cleaning-history-page').textContent = `第 ${historyPage} 页 · 共 ${report.total_items} 批`;
        root.querySelector('#cleaning-history-prev').disabled = historyPage <= 1;
        root.querySelector('#cleaning-history-next').disabled = historyPage * 10 >= report.total_items;
        root.querySelector('#cleaning-history').innerHTML = report.items.length ? report.items.map(batch => `<article class="cleaning-history-item"><strong>${esc(batch.created_at)} · ${esc(labels[batch.status] || batch.status)}</strong>
            <div class="cleaning-toolbar">${batch.files.map(file => `<a class="control-button" href="/api/result-cleaning/batches/${encodeURIComponent(batch.id)}/${file.category}/download">下载${file.category === 'approved' ? '通过表' : '不通过表'}（${file.rows} 件）</a>`).join('')}</div>
            ${Object.entries(batch.channels || {}).map(([channel, files]) => `<p>${channel === 'wecom' ? '企业微信' : '飞书'}：${Object.entries(files).map(([kind, result]) => `${kind === 'approved' ? '通过表' : '不通过表'} ${esc(labels[result.status] || result.status)}${result.error ? `（${esc(result.error)}）` : ''}`).join('；')}</p>`).join('')}
            ${batch.error ? `<p>${esc(batch.error)}</p>` : ''}</article>`).join('') : '<p>暂无报表记录。</p>';
    }

    async function mark(items, reviewStatus) {
        if (!items.length) { message('请先选择商品。'); return; }
        const kind = root.querySelector('#cleaning-reason-kind').value;
        const extra = root.querySelector('#cleaning-reason').value.trim();
        const reason = reviewStatus === 'rejected' ? [kind && kind !== 'other' ? kind : '', extra].filter(Boolean).join('；') : '';
        const result = await cleaningRequest('/review', { items: items.map(({ source, item_id, fingerprint }) => ({ source, item_id, fingerprint })), status: reviewStatus, reason });
        const failed = result.items.filter(item => !item.success);
        message(`已保存 ${result.saved} 件${failed.length ? `；${failed.length} 件未保存：${failed.map(item => item.error).join('；')}` : ''}。`);
        await loadItems();
    }

    ruleForm.addEventListener('input', () => { ruleForm.dataset.dirty = 'true'; root.querySelector('#cleaning-rule-hint').textContent = ' 规则有未保存更改；导出与发送仍使用已保存规则。'; });
    ruleForm.addEventListener('submit', event => {
        event.preventDefault();
        perform(async () => {
            const count = Number(ruleForm.elements.min_sales.value);
            if (!Number.isSafeInteger(count) || count < 0) throw new Error('最低销量须为非负整数。');
            settings.rule = await cleaningRequest('/rule', { tasks: taskScope.value(), min_profit: ruleForm.elements.min_profit.value,
                sales_days: Number(ruleForm.elements.sales_days.value), min_sales: count });
            delete ruleForm.dataset.dirty;
            root.querySelector('#cleaning-rule-hint').textContent = ' 已保存；导出和发送使用这份规则。';
            page = 1; await loadItems(); message('规则已保存并重新计算。');
        });
    });
    root.querySelector('#cleaning-select-all').addEventListener('change', event => root.querySelectorAll('.cleaning-select:not(:disabled)').forEach(input => { input.checked = event.target.checked; }));
    root.addEventListener('click', event => {
        const button = event.target.closest('button');
        if (!button || busy) return;
        if (button.dataset.category) perform(async () => { category = button.dataset.category; page = 1; await loadItems(); });
        if (button.dataset.review) perform(() => mark([rows[Number(button.dataset.index)]], button.dataset.review));
        if (button.dataset.batchReview) perform(() => mark(selected(), button.dataset.batchReview));
    });
    root.querySelector('#cleaning-reload').onclick = () => perform(loadItems);
    root.querySelector('#cleaning-prev').onclick = () => perform(async () => { page = Math.max(1, page - 1); await loadItems(); });
    root.querySelector('#cleaning-next').onclick = () => perform(async () => { page += 1; await loadItems(); });
    root.querySelector('#cleaning-history-reload').onclick = () => perform(loadHistory);
    root.querySelector('#cleaning-history-prev').onclick = () => perform(async () => { historyPage = Math.max(1, historyPage - 1); await loadHistory(); });
    root.querySelector('#cleaning-history-next').onclick = () => perform(async () => { historyPage += 1; await loadHistory(); });

    function scheduleFields() {
        const scheduled = deliveryForm.elements.mode.value === 'scheduled';
        const kind = deliveryForm.elements.kind.value;
        deliveryForm.elements.kind.disabled = !scheduled;
        deliveryForm.elements.times.disabled = !scheduled || kind === 'once';
        deliveryForm.elements.once_at.disabled = !scheduled || kind !== 'once';
        deliveryForm.querySelectorAll('[name="weekdays"]').forEach(input => { input.disabled = !scheduled || kind !== 'weekly'; });
    }
    deliveryForm.elements.mode.onchange = scheduleFields;
    deliveryForm.elements.kind.onchange = scheduleFields;
    deliveryForm.addEventListener('submit', event => {
        event.preventDefault();
        perform(async () => {
            const fields = deliveryForm.elements;
            settings.delivery = await cleaningRequest('/delivery', { mode: fields.mode.value,
                schedule: { kind: fields.kind.value, times: fields.times.value.split(/[,，]/).map(value => value.trim()).filter(Boolean),
                    weekdays: [...deliveryForm.querySelectorAll('[name="weekdays"]:checked')].map(input => Number(input.value)), once_at: fields.once_at.value ? `${fields.once_at.value}:00+08:00` : null },
                wecom: { enabled: fields.wecom_enabled.checked, config_id: fields.wecom_config.value, webhook_url: fields.wecom_url.value.trim() },
                feishu: { enabled: fields.feishu_enabled.checked, app_id: fields.app_id.value.trim(), app_secret: fields.app_secret.value.trim(), receive_id_type: fields.receive_id_type.value, receive_id: fields.receive_id.value.trim() } });
            fields.wecom_url.value = ''; fields.app_secret.value = '';
            root.querySelector('#cleaning-send').disabled = settings.delivery.mode === 'off';
            message('发送设置已保存。');
        });
    });
    async function generate(send) {
        message(send ? '正在生成并发送两份报表，请保持页面打开……' : '正在生成两份报表……');
        const result = await cleaningRequest('/batches', { request_id: crypto.randomUUID(), send });
        if (result.status === 'failed' || result.status === 'unknown' || result.status === 'partial') message('本次报表未全部成功，请查看下方记录；发送结果未知时请先核查目标平台。');
        else message(send ? '两份报表已发送。' : '两份报表已生成，可在下方分别下载。');
        historyPage = 1; await loadHistory();
    }
    root.querySelector('#cleaning-export').onclick = () => perform(() => generate(false));
    root.querySelector('#cleaning-send').onclick = () => perform(() => generate(true));

    await perform(async () => {
        settings = await cleaningRequest('/settings');
        if (!root.isConnected) return;
        ruleForm.elements.min_profit.value = settings.rule.min_profit ?? '';
        ruleForm.elements.sales_days.value = settings.rule.sales_days;
        ruleForm.elements.min_sales.value = settings.rule.min_sales ?? '';
        taskScope = initializeCleaningTaskScope(root.querySelector('#cleaning-task-scope'), {disabled: !settings.can_review,
            onChange: () => ruleForm.dispatchEvent(new Event('input', {bubbles: true}))});
        if (!settings.can_review) ruleForm.querySelectorAll('input,select,button').forEach(input => { input.disabled = true; });
        root.querySelector('#cleaning-review-tools').hidden = !settings.can_review;
        root.querySelector('#cleaning-delivery-panel').hidden = !settings.can_notify;
        root.querySelector('#cleaning-send').hidden = !settings.can_notify;
        if (settings.can_notify) {
            const saved = settings.delivery, fields = deliveryForm.elements;
            fields.mode.value = saved.mode; fields.kind.value = saved.schedule.kind; fields.times.value = saved.schedule.times.join(',');
            fields.once_at.value = saved.schedule.once_at?.slice(0, 16) || '';
            deliveryForm.querySelectorAll('[name="weekdays"]').forEach(input => { input.checked = saved.schedule.weekdays.includes(Number(input.value)); });
            fields.wecom_enabled.checked = saved.wecom.enabled;
            fields.wecom_config.innerHTML = '<option value="">自动复用现有群机器人／使用填写地址</option>' + settings.wecom_configs.map(config => `<option value="${esc(config.id)}">${esc(config.name)}</option>`).join('');
            fields.wecom_config.value = saved.wecom.config_id;
            fields.feishu_enabled.checked = saved.feishu.enabled; fields.app_id.value = saved.feishu.app_id;
            fields.receive_id_type.value = saved.feishu.receive_id_type; fields.receive_id.value = saved.feishu.receive_id;
            fields.wecom_url.placeholder = saved.wecom.has_webhook_url ? '地址已保存；留空保留' : '留空复用现有配置';
            fields.app_secret.placeholder = saved.feishu.has_app_secret ? '密钥已保存；留空保留' : '填写应用密钥';
            scheduleFields();
        }
        await loadItems(); await loadHistory();
    });
}
