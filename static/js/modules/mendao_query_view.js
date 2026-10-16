templates['mendao-query'] = () => `
    <section id="mendao-query-section" class="content-section">
        <div class="section-header"><h2>查询得物销量和到手价</h2></div>
        <p class="mendao-query-note">尺码留空查询全部尺码；销量天数可多选，均不勾选时查询 7、30、60 天。价格始终显示得物现货、得物闪电和 4.0 到手价。需在保存查询凭证的 Windows 用户下运行。</p>
        <form id="mendao-query-form" class="mendao-query-form">
            <label for="mendao-article-no">货号</label>
            <input id="mendao-article-no" name="articleNo" type="text" placeholder="例如 JR6344" maxlength="100" required autocomplete="off">
            <label for="mendao-size">尺码（可选）</label>
            <input id="mendao-size" name="size" type="text" placeholder="例如 42、43⅓、S" maxlength="100" autocomplete="off">
            <fieldset class="mendao-query-periods">
                <legend>销量天数（可多选）</legend>
                <label><input type="checkbox" name="days" value="7">7 天</label>
                <label><input type="checkbox" name="days" value="30">30 天</label>
                <label><input type="checkbox" name="days" value="60">60 天</label>
            </fieldset>
            <button class="control-button primary-btn" type="submit">查询</button>
        </form>
        <p id="mendao-query-status" class="mendao-query-status" role="status" aria-live="polite"></p>
        <div id="mendao-query-result" hidden>
            <h3 id="mendao-query-title"></h3>
            <div class="mendao-query-table-wrap">
                <table class="mendao-query-table">
                    <thead><tr id="mendao-query-head"><th>尺码</th><th>颜色／版本</th><th>7 天销量</th><th>30 天销量</th><th>60 天销量</th><th>得物现货</th><th>得物闪电</th><th>4.0 到手价</th><th>状态</th></tr></thead>
                    <tbody id="mendao-query-rows"></tbody>
                </table>
            </div>
        </div>
    </section>`;

let mendaoQueryListenerBound = false;

function initializeMendaoQueryView() {
    if (mendaoQueryListenerBound) return;
    mendaoQueryListenerBound = true;
    const price = value => Number.isFinite(value) ? `¥${value.toFixed(2)}` : '—';
    const count = value => Number.isInteger(value) ? String(value) : '—';

    document.addEventListener('submit', async event => {
        if (event.target.id !== 'mendao-query-form') return;
        event.preventDefault();
        const form = event.target;
        const input = form.querySelector('#mendao-article-no');
        const sizeInput = form.querySelector('#mendao-size');
        const status = document.getElementById('mendao-query-status');
        const result = document.getElementById('mendao-query-result');
        const title = document.getElementById('mendao-query-title');
        const head = document.getElementById('mendao-query-head');
        const rows = document.getElementById('mendao-query-rows');
        const button = form.querySelector('button[type="submit"]');
        const articleNo = input.value.trim();
        const size = sizeInput.value.trim();
        const selectedDays = Array.from(form.querySelectorAll('input[name="days"]:checked'), checkbox => Number(checkbox.value));
        const activeDays = selectedDays.length ? selectedDays : [7, 30, 60];
        if (!articleNo) {
            status.textContent = '请输入货号。';
            return;
        }
        const payload = { articleNo };
        if (size) payload.size = size;
        if (selectedDays.length) payload.days = selectedDays;
        head.replaceChildren();
        for (const heading of ['尺码', '颜色／版本', ...activeDays.map(day => `${day} 天销量`), '得物现货', '得物闪电', '4.0 到手价', '状态']) {
            const cell = document.createElement('th');
            cell.textContent = heading;
            head.appendChild(cell);
        }
        button.disabled = true;
        status.textContent = '正在查询指定数据，请稍候…';
        result.hidden = true;
        rows.replaceChildren();
        try {
            const response = await fetch('/api/mendao/query', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(payload)
            });
            const data = await response.json();
            if (!response.ok) {
                throw new Error(data.detail?.message || data.detail || `查询失败（HTTP ${response.status}）`);
            }
            title.textContent = `${data.articleNo} · ${data.title}`;
            for (const variant of data.variants || []) {
                const sales = variant.sales || {};
                const prices = variant.prices || {};
                const cells = [variant.size || '—', variant.color || '—', ...activeDays.map(day => count(sales[String(day)])),
                    price(prices.dewuSpotPrice), price(prices.dewuLightningPrice), price(prices.netPrice40),
                    variant.errors?.length ? variant.errors.map(error => error.message).filter(Boolean).join('；') : '成功'];
                const row = document.createElement('tr');
                for (const value of cells) {
                    const cell = document.createElement('td');
                    cell.textContent = value;
                    row.appendChild(cell);
                }
                rows.appendChild(row);
            }
            result.hidden = false;
            status.textContent = data.status === 'partial'
                ? `已返回 ${data.variants.length} 个规格，部分数据查询失败。`
                : `查询完成，共 ${data.variants.length} 个规格。`;
        } catch (error) {
            console.error('得物货号查询失败', error);
            status.textContent = error.message || '查询失败，请稍后重试。';
        } finally {
            button.disabled = false;
        }
    });
}

initializeMendaoQueryView();
