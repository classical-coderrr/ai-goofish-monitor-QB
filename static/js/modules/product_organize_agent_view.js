// Agent 负责调度固定流程，商品文案与模型输出均按文本展示。
function organizeAgentTemplate() {
    return `<details class="cleaning-panel organize-agent" id="organize-agent-panel"><summary>Agent 自动处理 · 分组提词与单条相关性判断</summary>
        <p>重复组按现有规则提词；AI 只看标题和描述判断单条商品。表格保存成功后，自动删除已提词组及明确无关的原始记录，包括“结果查看”。无词组、相关或无法判断的商品保留。</p>
        <p data-agent-status role="status" aria-live="polite"></p>
        <form data-agent-form><fieldset data-agent-fields disabled><legend>任务与工作范围</legend>${cleaningTaskScopeTemplate('organize-agent-task-scope')}
            <div data-agent-goals class="organize-agent-goals"></div><div class="cleaning-fields">
            <label>文案相似度（50%～100%）<input name="threshold" type="number" min="50" max="100" step="1" value="80" required></label>
            <label>每日时间（北京时间）<input name="daily_time" type="time"></label><label class="organize-agent-enable"><input name="enabled" type="checkbox"> 启用每日自动处理</label></div>
            <label class="organize-agent-instructions">工作说明<textarea name="instructions" rows="3" maxlength="8000" required></textarea></label>
            <p data-agent-runtime-note>模型沿用当前用户的 AI 设置（API 或 Codex CLI）。处理固定快照中的全部待判断数据；未变化的数据复用判断。表格只保存到数据表中心，不自动推送。</p>
            <div class="cleaning-toolbar"><button class="control-button" type="submit">保存 Agent 设置</button><button class="control-button" type="button" data-agent-start>保存并立即运行</button></div>
        </fieldset></form>
        <div class="cleaning-toolbar"><button class="control-button" data-agent-refresh>刷新运行记录</button><button class="control-button" data-agent-disable hidden>关闭每日处理</button><button class="control-button" data-agent-cancel hidden>取消本轮</button></div>
        <div data-agent-current></div>
        <details><summary>查看本轮单条判断</summary><div class="cleaning-table-scroll"><table class="cleaning-table"><thead><tr><th>商品</th><th>任务</th><th>结论</th><th>依据</th></tr></thead><tbody data-agent-decisions></tbody></table></div><div class="cleaning-toolbar"><button class="control-button" data-agent-decisions-prev>上一页判断</button><span data-agent-decisions-page></span><button class="control-button" data-agent-decisions-next>下一页判断</button></div></details>
        <details><summary>Agent 运行历史</summary><div data-agent-history></div><div class="cleaning-toolbar"><button class="control-button" data-agent-history-prev>上一页运行</button><span data-agent-history-page></span><button class="control-button" data-agent-history-next>下一页运行</button></div></details>
    </details>`;
}

async function initializeOrganizeAgentView(root, onShowRemaining) {
    const panel = root.querySelector('#organize-agent-panel'); if (!panel) return;
    const $ = selector => panel.querySelector(selector), esc = dewuEscape, form = $('[data-agent-form]');
    const request = (path, body) => cleaningRequest(`/duplicates/organize/agent${path}`, body);
    const labels = {queued: '等待处理', running: '处理中', cancelling: '正在取消', complete: '已完成', failed: '失败', cancelled: '已取消', interrupted: '已中断'};
    const conclusions = {related: '相关', irrelevant: '无关', uncertain: '无法判断', error: '调用或格式错误', manual: '已有人工处理'};
    let config, current, busy = false, historyPage = 1, decisionPage = 1, goals = {}, timer;
    const active = value => value && ['queued', 'running', 'cancelling'].includes(value.status);
    const message = value => { if (root.isConnected) $('[data-agent-status]').textContent = value; };
    const scope = initializeCleaningTaskScope($('#organize-agent-task-scope'), {onChange: () => { if (config) renderGoals(); }});
    const captureGoals = () => { panel.querySelectorAll('[data-agent-goal]').forEach(input => { goals[input.dataset.agentGoal] = input.value; }); };
    function renderGoals() {
        captureGoals();
        let names;
        try { names = scope.value(); } catch (_) { names = null; }
        const tasks = names === null ? [] : config.tasks.filter(task => !names.length || names.includes(task.name));
        $('[data-agent-goals]').innerHTML = tasks.length ? tasks.map(task => `<label>${esc(task.name)} · 商品目标<textarea rows="2" maxlength="4000" data-agent-goal="${esc(task.key)}" ${config.can_review ? '' : 'disabled'} placeholder="例如：只要运动鞋，不要衣服、包、鞋盒和配件">${esc(goals[task.key] ?? task.suggested_goal)}</textarea></label>`).join('') : '<p>请先选择需要自动处理的任务。</p>';
    }
    async function action(callback) {
        if (busy || !root.isConnected) return;
        busy = true; panel.setAttribute('aria-busy', 'true');
        $('[data-agent-start]').disabled = true;
        try { await callback(); }
        catch (error) { console.error('商品整理 Agent 操作失败', error); message(error.message === 'Not Found' ? '当前服务尚未加载 Agent 功能，请在采集结束后重启服务。' : error.message); }
        finally { busy = false; panel.removeAttribute('aria-busy'); $('[data-agent-start]').disabled = !config?.can_review || active(current); }
    }
    async function loadSettings() {
        config = await request('/settings'); goals = {...config.settings.goals};
        const names = config.settings.all_tasks ? [] : config.tasks.filter(task => config.settings.task_keys.includes(task.key)).map(task => task.name);
        scope.set(config.tasks.map(task => task.name), names);
        form.elements.threshold.value = config.settings.threshold; form.elements.daily_time.value = config.settings.daily_time;
        form.elements.enabled.checked = config.settings.enabled; form.elements.instructions.value = config.settings.instructions;
        $('[data-agent-fields]').disabled = !config.can_review; renderGoals();
        $('[data-agent-disable]').hidden = !config.can_review || !config.settings.enabled;
        if (config.scheduling_retired) {
            form.elements.enabled.checked = false;
            form.elements.enabled.closest('label').hidden = true;
            form.elements.daily_time.closest('label').hidden = true;
            $('[data-agent-disable]').hidden = true;
            $('[data-agent-runtime-note]').textContent = '旧版每日处理已停用。新的整批清理请从“商品清理”入口手动启动；这里保留原设置和历史记录。';
        }
        if (!config.can_review) message('当前权限可查看运行及表格；配置和运行需要任务或 AI 管理权限。');
    }
    async function save() {
        if (!config.can_review) throw new Error('没有配置 Agent 的权限。');
        captureGoals();
        const names = scope.value(), allTasks = names.length === 0;
        const tasks = config.tasks.filter(task => allTasks || names.includes(task.name));
        if (!tasks.length || tasks.some(task => !(goals[task.key] || '').trim())) throw new Error('请填写所选任务的商品目标。');
        if (form.elements.enabled.checked && !form.elements.daily_time.value) throw new Error('启用每日自动处理前，请设置北京时间。');
        config = {...await request('/settings', {settings: {enabled: form.elements.enabled.checked, all_tasks: allTasks,
            task_keys: allTasks ? [] : tasks.map(task => task.key), goals, threshold: Number(form.elements.threshold.value),
            daily_time: form.elements.daily_time.value, instructions: form.elements.instructions.value}, expected_revision: config.revision})};
        $('[data-agent-disable]').hidden = !config.can_review || !config.settings.enabled;
    }
    async function loadHistory() {
        const value = await request(`/runs?page=${historyPage}&limit=20`);
        $('[data-agent-history]').innerHTML = value.items.length ? value.items.map(row => `<button class="control-button organize-history-row" data-agent-run="${esc(row.id)}">${esc(row.created_at)} · ${esc(labels[row.status] || row.status)} · ${esc(row.id.slice(0, 8))}</button>`).join('') : '<p>还没有 Agent 运行记录。</p>';
        $('[data-agent-history-page]').textContent = `第 ${historyPage} 页 · 共 ${value.total_items} 轮`;
        $('[data-agent-history-prev]').disabled = historyPage <= 1; $('[data-agent-history-next]').disabled = historyPage * 20 >= value.total_items;
        return value.items;
    }
    async function loadDecisions() {
        if (!current || active(current)) return;
        try {
            const value = await request(`/runs/${current.id}/decisions?page=${decisionPage}&limit=100`);
            $('[data-agent-decisions]').innerHTML = value.items.map(row => `<tr><td>${esc(row.title || '无标题')}<br>${esc(row.item_id)}</td><td>${esc(row.task)}</td><td>${esc(conclusions[row.conclusion] || row.conclusion)}${row.cached ? '（复用）' : ''}</td><td>${esc(row.reason)}${row.evidence.map(entry => `<div class="organize-example">${esc(entry.quote)}</div>`).join('')}</td></tr>`).join('');
            $('[data-agent-decisions-page]').textContent = `第 ${decisionPage} 页 · 共 ${value.total_items} 条判断`;
            $('[data-agent-decisions-prev]').disabled = decisionPage <= 1; $('[data-agent-decisions-next]').disabled = decisionPage * 100 >= value.total_items;
        } catch (error) {
            console.error('读取 Agent 单条判断失败', error);
            $('[data-agent-decisions]').innerHTML = '<tr><td colspan="4">本轮尚未生成完整判断记录，请查看运行状态。</td></tr>';
            $('[data-agent-decisions-prev]').disabled = $('[data-agent-decisions-next]').disabled = true;
            $('[data-agent-decisions-page]').textContent = '';
        }
    }
    function renderRun(value) {
        if (current?.id !== value.id) decisionPage = 1;
        current = value;
        const stats = value.summary || {}, deletion = value.deletion || {};
        $('[data-agent-current]').innerHTML = `<div class="cleaning-panel"><h3>本轮 ${esc(value.id.slice(0, 8))} · ${esc(labels[value.status] || value.status)}</h3><p>${esc(value.stage)} · ${value.processed || 0} / ${value.total || 0}</p>
            <p>提词 ${stats.keyword_groups || 0} 组 / ${stats.keywords || 0} 条 · 相关 ${stats.related || 0} 件 · 无关 ${stats.irrelevant || 0} 件 · 无法判断 ${stats.uncertain || 0} 件 · 错误 ${stats.error || 0} 件 · 复用 ${stats.cached || 0} 条判断</p>
            <p>实际删除 ${deletion.deleted_records || 0} 条原始记录 · 已不存在 ${deletion.already_absent_records || 0} 条 · 保留或失败 ${deletion.errors?.length || 0} 项</p>
            ${['executing', 'unknown'].includes(value.delete_chunk?.status) && !active(value) ? `<p class="duplicate-caution">最后一批删除结果未确认，请核查原始记录，不会自动重复执行。${value.deletion_acknowledged ? '已登记人工核查，可重新分析当前数据。' : ''}</p>${config.can_review && !value.deletion_acknowledged ? '<button class="control-button" data-agent-acknowledge>已核查，允许重新分析当前数据</button>' : ''}` : ''}
            ${value.message ? `<p class="duplicate-caution">${esc(value.message)}</p>` : ''}${(value.warnings || []).map(text => `<p>${esc(text)}</p>`).join('')}
            ${(deletion.errors || []).map(row => `<p class="duplicate-caution">${esc(row.item_id)} · ${esc(row.task)}：${esc(row.error)}</p>`).join('')}
            <div class="cleaning-toolbar">${value.export_id ? `<a class="control-button" href="/api/result-cleaning/duplicates/exports/${encodeURIComponent(value.export_id)}/download">下载本轮 Excel</a><a class="control-button" href="#data-tables">在数据表中心查看</a>` : ''}
            ${value.status === 'complete' ? '<button class="control-button" data-agent-remaining>查看剩余商品</button>' : ''}${!active(value) ? '<button class="control-button" data-agent-export>重新获取本轮表格</button>' : ''}</div></div>`;
        $('[data-agent-start]').disabled = !config?.can_review || active(value);
        $('[data-agent-cancel]').hidden = !config?.can_review || !active(value);
    }
    async function showRun(id) {
        clearTimeout(timer);
        renderRun(await request(`/runs/${id}`));
        if (active(current)) {
            $('[data-agent-decisions]').innerHTML = '<tr><td colspan="4">处理完成后可查看完整判断。</td></tr>';
            const poll = () => { if (!root.isConnected) return; if (busy) timer = setTimeout(poll, 500); else action(() => showRun(id)); };
            timer = setTimeout(poll, 1500);
        } else await loadDecisions();
    }
    form.onsubmit = event => { event.preventDefault(); action(async () => { await save(); message('Agent 设置已保存。关闭每日处理后，正在执行的旧设置也会停止后续操作。'); }); };
    $('[data-agent-start]').onclick = () => action(async () => {
        await save();
        const value = await request('/runs', {request_id: crypto.randomUUID()});
        message('本轮已开始。表格校验和登记完成后才会删除符合条件的原始记录。');
        await loadHistory(); await showRun(value.id);
    });
    $('[data-agent-refresh]').onclick = () => action(async () => { const rows = await loadHistory(); if (current || rows.length) await showRun(current?.id || rows[0].id); });
    $('[data-agent-disable]').onclick = () => action(async () => {
        config = await request('/settings', {settings: {...config.settings, enabled: false}, expected_revision: config.revision});
        form.elements.enabled.checked = false; $('[data-agent-disable]').hidden = true;
        message('每日处理已关闭，正在执行的旧设置也会停止后续操作。');
    });
    $('[data-agent-cancel]').onclick = () => action(async () => { await request(`/runs/${current.id}/cancel`, {}); message('已请求取消，正在完成当前安全边界；已经完成的删除不会回滚。'); await showRun(current.id); });
    $('[data-agent-history-prev]').onclick = () => action(async () => { historyPage--; await loadHistory(); });
    $('[data-agent-history-next]').onclick = () => action(async () => { historyPage++; await loadHistory(); });
    $('[data-agent-decisions-prev]').onclick = () => action(async () => { decisionPage--; await loadDecisions(); });
    $('[data-agent-decisions-next]').onclick = () => action(async () => { decisionPage++; await loadDecisions(); });
    panel.addEventListener('click', event => {
        const button = event.target.closest('button'); if (!button) return;
        if (button.dataset.agentRun) action(() => showRun(button.dataset.agentRun));
        if (button.hasAttribute('data-agent-remaining')) action(() => onShowRemaining(current.id));
        if (button.hasAttribute('data-agent-export')) action(async () => { await request(`/runs/${current.id}/export`, {}); await showRun(current.id); message('表格已登记到数据表中心，复用本轮文件；不会再次执行删除。'); });
        if (button.hasAttribute('data-agent-acknowledge')) action(async () => {
            if (!window.confirm('请先核查“结果查看”中的实际数据。确认后仅允许新建分析，不会重试这次结果未知的删除。是否登记已核查？')) return;
            await request(`/runs/${current.id}/acknowledge-deletion`, {}); await showRun(current.id);
        });
    });
    await action(async () => { await loadSettings(); const rows = await loadHistory(); if (rows.length) await showRun(rows[0].id); });
}
