// 后台负责筛选与生成文件；页面自动跟踪整轮进度并接收 Excel。
(function (root) {
    const terminal = new Set(['completed', 'start_failed']);
    const labels = {collecting: '采集中，自动筛选', draining: '采集已停止，正在处理剩余商品', exporting: '正在生成 Excel',
        completed: '本轮已完成', paused: '筛选已暂停', export_failed: 'Excel 生成失败', start_failed: '采集启动失败'};

    function advance(state, rows, now = Date.now()) {
        state.since = state.since || now;
        state.watching = state.watching || [];
        state.delivered = state.delivered || [];
        const watching = new Set(state.watching);
        const delivered = new Set(state.delivered);
        const ready = [];
        for (const row of rows) {
            if (!terminal.has(row.status)) watching.add(row.id);
            if (row.status === 'start_failed') watching.delete(row.id);
            if (row.status === 'completed' && row.download_url && !delivered.has(row.id) &&
                (watching.has(row.id) || Date.parse(row.created_at) >= state.since)) {
                ready.push(row);
                delivered.add(row.id);
                watching.delete(row.id);
            }
        }
        state.watching = [...watching];
        state.delivered = [...delivered];
        return ready;
    }

    if (typeof module !== 'undefined' && module.exports) module.exports = {advance};
    if (typeof document === 'undefined') return;

    let rows = [], enabled = false, error = '', busy = false, started = false, timer = null;
    let storageKey = '', state = {}, suspended = false, authorized = true;
    const escape = value => String(value == null ? '' : value).replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));

    function readState() {
        try { return JSON.parse(localStorage.getItem(storageKey) || 'null') || state; }
        catch (failure) { console.error('读取报表下载记录失败', failure); return state; }
    }

    function saveState() {
        try { localStorage.setItem(storageKey, JSON.stringify(state)); }
        catch (failure) { console.error('保存报表下载记录失败', failure); }
    }

    function mount() {
        const panel = document.getElementById('workflow-delivery-panel');
        if (!panel) return;
        panel.hidden = false;
        const cards = rows.map(row => {
            const counts = row.counts || {};
            const time = new Date(row.created_at).toLocaleString('zh-CN', {timeZone: 'Asia/Shanghai', hour12: false});
            const download = row.download_url && /^\/api\/dify-workflows\/sessions\/[a-f0-9-]+\/excel$/.test(row.download_url)
                ? `<a class="control-button primary-btn" href="${escape(row.download_url)}" target="_blank" rel="noopener">下载 Excel</a>` : '';
            return `<article class="dify-delivery-card"><div class="dify-delivery-title"><strong>${escape(row.task_name)}</strong><span>${escape(time)}</span></div>
                <div class="dify-delivery-progress">${escape(labels[row.status] || row.status)}${!terminal.has(row.status) ? ` · 已处理 ${Number(counts.processed) || 0} 件` : ''}</div>
                <div class="dify-delivery-counts"><span>通过 <b>${Number(counts.pass) || 0}</b></span><span>未通过 <b>${Number(counts.exclude) || 0}</b></span><span>待复核 <b>${Number(counts.review) || 0}</b></span></div>
                ${row.error ? `<p class="dify-delivery-error">${escape(row.error)}</p>` : ''}
                ${download ? `<div class="dify-delivery-download">${download}<span>含商品图片；未收到自动下载时可点击此处</span></div>` : ''}</article>`;
        }).join('');
        const empty = enabled
            ? '启动已绑定的监控任务后，这里会自动显示本轮进度。'
            : '暂无 Excel 任务。请先在任务管理中为监控任务启用 Dify 自动筛选。';
        const content = `<h3>自动筛选与整轮 Excel</h3><p class="form-hint">在任务管理中开始监控后自动筛选，停止后处理完剩余商品并自动下载 Excel。在这里查看每轮进度和报表。</p>
            ${error ? `<p class="dify-delivery-error" role="status">${escape(error)}</p>` : ''}
            <div class="dify-delivery-list">${cards || `<p class="form-hint">${empty}</p>`}</div>`;
        if (panel.innerHTML !== content) panel.innerHTML = content;
    }

    function download(row) {
        if (!/^\/api\/dify-workflows\/sessions\/[a-f0-9-]+\/excel$/.test(row.download_url)) return;
        // 独立 frame 接收附件响应，避免改变当前页面；服务器会验证当前登录用户。
        const frame = document.createElement('iframe');
        frame.hidden = true;
        frame.title = '下载本轮筛选 Excel';
        frame.src = row.download_url;
        document.body.appendChild(frame);
        setTimeout(() => frame.remove(), 60000);
        if (typeof Notification !== 'undefined' && typeof Notification.toast === 'function') {
            const c = row.counts || {};
            Notification.toast(`${row.task_name}：通过 ${c.pass || 0}、未通过 ${c.exclude || 0}、待复核 ${c.review || 0}，正在下载 Excel`, 'success');
        }
    }

    async function refresh() {
        if (busy) return;
        busy = true;
        try {
            const response = await fetch('/api/dify-workflows/reports', {cache: 'no-store'});
            if (response.status === 401 || response.status === 403) {
                authorized = false;
                enabled = false;
                rows = [];
                return;
            }
            authorized = true;
            const data = await response.json();
            if (!response.ok) throw new Error(data.detail || '报表进度暂不可用');
            enabled = Boolean(data.enabled);
            rows = data.items || [];
            error = '';
            storageKey = `dify-delivery:${data.owner_id}`;
            const deliver = () => {
                state = readState();
                const ready = advance(state, rows);
                saveState();
                ready.forEach(download);
            };
            if (root.navigator && root.navigator.locks) await root.navigator.locks.request(storageKey, deliver);
            else deliver();
        } catch (failure) {
            console.error('自动筛选报表更新失败', failure);
            error = failure.message;
        } finally {
            busy = false;
            mount();
            if (started && !suspended) {
                clearTimeout(timer);
                timer = setTimeout(refresh, !authorized ? 30000 : document.hidden ? 15000 : 5000);
            }
        }
    }

    function init() {
        if (started) return;
        started = true;
        const resume = () => {
            suspended = false;
            refresh();
        };
        resume();
        document.addEventListener('visibilitychange', () => { if (!document.hidden) resume(); });
        window.addEventListener('pageshow', resume);
        window.addEventListener('pagehide', () => { suspended = true; clearTimeout(timer); });
    }

    root.DifyDelivery = {init, refresh: () => { suspended = false; return refresh(); }, mount};
})(typeof window === 'undefined' ? globalThis : window);
