// 新完整结果的货号与 UPC 识别视图。
var articleRecognitionPage = 1;
var articleRecognitionTotal = 0;
var articleRecognitionRefreshInterval = null;
var articleRecognitionRequestSeq = 0;
var articleRecognitionCanManage = false;

function articleEscape(value) {
    const node = document.createElement('span');
    node.textContent = String(value ?? '');
    return node.innerHTML.replaceAll('"', '&quot;').replaceAll("'", '&#39;');
}

function articleSafeUrl(value) {
    try {
        const raw = String(value || '').trim();
        if (!raw) return '';
        const url = new URL(raw, window.location.origin);
        return ['https:', 'http:'].includes(url.protocol) ? url.href : '';
    } catch (error) {
        console.error('商品链接无效', error);
        return '';
    }
}

async function articleRequest(path, options = {}) {
    const response = await fetch(`/api/article-recognition${path}`, {
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        ...options,
    });
    let data = {};
    try {
        data = await response.json();
    } catch (error) {
        console.error('识别货号接口响应无法解析', error);
    }
    if (!response.ok) throw new Error(data.detail || '请求失败');
    return data;
}

function articleMessage(message, error = false) {
    const node = document.getElementById('article-message');
    if (!node) return;
    node.textContent = message;
    node.classList.toggle('article-error', error);
}

async function loadArticleSettings() {
    try {
        const data = await articleRequest('/settings');
        articleRecognitionCanManage = data.can_manage === true;
        const select = document.getElementById('article-model-select');
        if (!select) return;
        select.innerHTML = '<option value="">跟随监控默认模型</option>' +
            (data.configs || []).map(config =>
                `<option value="${articleEscape(config.id)}" ${config.available ? '' : 'disabled'}>${articleEscape(config.name || '未命名')} · ${articleEscape(config.model || '未设置模型')}${config.available ? '' : '（配置不完整）'}</option>`
            ).join('');
        select.value = data.selected_config_id || '';
        select.disabled = !articleRecognitionCanManage;
        document.getElementById('article-model-add').hidden = !articleRecognitionCanManage;
    } catch (error) {
        console.error('读取识别模型配置失败', error);
        articleMessage(`读取模型配置失败：${error.message}`, true);
    }
}

function renderArticleCards(items) {
    const grid = document.getElementById('article-grid');
    if (!grid) return;
    if (!items.length) {
        grid.innerHTML = '<p>暂无符合条件的新商品识别记录。</p>';
        return;
    }
    const labels = {
        queued: '等待识别', running: '识别中', found: '已识别', candidate: '候选待核对',
        not_found: '搜索不到结果', timeout: '识别超时', image_error: '图片不可用',
        config_error: '模型配置错误', error: '识别失败',
    };
    const terminal = new Set(['found', 'candidate', 'not_found', 'timeout', 'image_error', 'config_error', 'error']);
    const evidenceLabels = { title_text: '标题货号', image_text: '图片编号', visual_match: '主图外观', web_match: '资料匹配' };
    const variantLabels = { adult_standard: '成人普通版', adult_ep: '成人 EP 版', kids: '童版' };
    grid.innerHTML = items.map(item => {
        const image = articleSafeUrl(item.image_url);
        const link = articleSafeUrl(item.link);
        const source = articleSafeUrl(item.source_url);
        const candidateSource = articleSafeUrl(item.candidate_source_url);
        const status = labels[item.status] || '状态未知';
        const action = articleRecognitionCanManage && terminal.has(item.status)
            ? `<button class="control-button article-retry" data-source="${articleEscape(item.source)}" data-item-id="${articleEscape(item.item_id)}">重新识别</button>` : '';
        return `<article class="result-card article-card">
            <div class="card-image article-card-image">${image ? (link
                ? `<a href="${articleEscape(link)}" target="_blank" rel="noopener noreferrer"><img src="${articleEscape(image)}" alt="${articleEscape(item.title || '闲鱼商品图片')}" loading="lazy"></a>`
                : `<img src="${articleEscape(image)}" alt="${articleEscape(item.title || '闲鱼商品图片')}" loading="lazy">`)
                : '<span>暂无图片</span>'}</div>
            <div class="card-content article-card-body">
                <div class="article-card-top"><span class="article-status article-status-${articleEscape(item.status)}">${status}</span><span>${articleEscape(item.task_name)}</span></div>
                <h3 class="card-title" title="${articleEscape(item.title || '无标题商品')}">${link ? `<a href="${articleEscape(link)}" target="_blank" rel="noopener noreferrer">${articleEscape(item.title || '无标题商品')}</a>` : articleEscape(item.title || '无标题商品')}</h3>
                <div class="article-card-identifiers">
                    <p><strong>货号：</strong><span>${articleEscape(item.sku || '未识别')}${item.sku && variantLabels[item.sku_variant] ? `（${variantLabels[item.sku_variant]}）` : ''}</span></p>
                    <p><strong>UPC：</strong><span>${articleEscape(item.upc || '未识别')}</span></p>
                    <p><strong>鞋码：</strong><span>${articleEscape(shoeSizeFromProduct(item) || '未标注')}</span></p>
                    ${item.candidate_sku ? `<p><strong>候选货号：</strong><span>${articleEscape(item.candidate_sku)}（${item.candidate_evidence ? '童版候选' : '版本待核对'}）</span></p>` : ''}
                </div>
                ${item.evidence ? `<p class="article-card-evidence" title="${articleEscape(item.evidence)}">${articleEscape(evidenceLabels[item.evidence_type] || '识别依据')}：${articleEscape(item.evidence)}</p>` : ''}
                ${item.variant_evidence ? `<p class="article-card-evidence">版本依据：${articleEscape(item.variant_evidence)}</p>` : ''}
                ${item.candidate_evidence ? `<p class="article-card-evidence">童版候选依据：${articleEscape(item.candidate_evidence)}</p>` : ''}
                ${item.search_note && ['candidate', 'not_found'].includes(item.status) ? `<p class="article-card-evidence">${item.status === 'candidate' ? '待核对' : '未识别原因'}：${articleEscape(item.search_note)}</p>` : ''}
                ${source.startsWith('https:') ? `<p><a href="${articleEscape(source)}" target="_blank" rel="noopener noreferrer">${articleEscape(item.source_title || '查看商品资料来源')}</a></p>` : ''}
                ${candidateSource.startsWith('https:') ? `<p><a href="${articleEscape(candidateSource)}" target="_blank" rel="noopener noreferrer">查看童版候选来源</a></p>` : ''}
                <p class="article-card-time">更新时间：${articleEscape(item.updated_at ? new Date(item.updated_at).toLocaleString('zh-CN') : '未知')} · 尝试 ${Number(item.attempts) || 0} 次</p>
                <div class="article-card-actions">
                    ${link ? `<a href="${articleEscape(link)}" target="_blank" rel="noopener noreferrer">查看闲鱼商品</a>` : ''}
                    ${action}
                </div>
            </div>
        </article>`;
    }).join('');
    grid.querySelectorAll('.article-retry').forEach(button => button.addEventListener('click', async () => {
        button.disabled = true;
        try {
            await articleRequest('/retry', {
                method: 'POST', body: JSON.stringify({ source: button.dataset.source, item_id: button.dataset.itemId }),
            });
            articleMessage('已加入重新识别队列。');
            await loadArticleResults();
        } catch (error) {
            console.error('重新识别商品失败', error);
            articleMessage(`重新识别失败：${error.message}`, true);
            button.disabled = false;
        }
    }));
}

async function loadArticleResults() {
    const requestSeq = ++articleRecognitionRequestSeq;
    try {
        const task = document.getElementById('article-task-filter')?.value || '';
        const status = document.getElementById('article-status-filter')?.value || '';
        const params = new URLSearchParams({ page: String(articleRecognitionPage), limit: '20' });
        if (task) params.set('task_name', task);
        if (status) params.set('status', status);
        const data = await articleRequest(`?${params}`);
        if (requestSeq !== articleRecognitionRequestSeq) return;
        articleRecognitionTotal = Number(data.total_items) || 0;
        const taskSelect = document.getElementById('article-task-filter');
        if (taskSelect) {
            taskSelect.innerHTML = '<option value="">所有任务</option>' +
                (data.tasks || []).map(name => `<option value="${articleEscape(name)}">${articleEscape(name)}</option>`).join('');
            taskSelect.value = task;
        }
        renderArticleCards(data.items || []);
        const pageLabel = document.getElementById('article-page-label');
        if (pageLabel) pageLabel.textContent = `第 ${articleRecognitionPage} 页 · 共 ${articleRecognitionTotal} 条`;
        document.getElementById('article-prev').disabled = articleRecognitionPage <= 1;
        document.getElementById('article-next').disabled = articleRecognitionPage * 20 >= articleRecognitionTotal;
    } catch (error) {
        if (requestSeq !== articleRecognitionRequestSeq) return;
        console.error('读取货号识别列表失败', error);
        articleMessage(`加载识别结果失败：${error.message}`, true);
    }
}

async function initializeArticleRecognitionView() {
    articleRecognitionPage = 1;
    const form = document.getElementById('article-model-form');
    const provider = form.elements.provider;
    const updateFields = () => {
        form.querySelectorAll('.article-api-field').forEach(element => {
            element.hidden = provider.value === 'codex';
        });
    };
    provider.addEventListener('change', updateFields);
    updateFields();
    document.getElementById('article-model-add').addEventListener('click', () => form.classList.remove('hidden'));
    document.getElementById('article-model-cancel').addEventListener('click', () => form.classList.add('hidden'));
    form.addEventListener('submit', async event => {
        event.preventDefault();
        const values = Object.fromEntries(new FormData(form).entries());
        try {
            const created = await articleRequest('/model-configs', { method: 'POST', body: JSON.stringify(values) });
            await articleRequest('/settings', { method: 'PUT', body: JSON.stringify({ config_id: created.config.id }) });
            form.reset();
            form.classList.add('hidden');
            await loadArticleSettings();
            articleMessage('模型配置已保存并选用。');
        } catch (error) {
            console.error('保存识别模型配置失败', error);
            articleMessage(`保存模型配置失败：${error.message}`, true);
        }
    });
    document.getElementById('article-model-select').addEventListener('change', async event => {
        try {
            await articleRequest('/settings', { method: 'PUT', body: JSON.stringify({ config_id: event.target.value }) });
            articleMessage('后续识别将使用所选模型。');
        } catch (error) {
            console.error('切换识别模型失败', error);
            articleMessage(`切换模型失败：${error.message}`, true);
            await loadArticleSettings();
        }
    });
    for (const id of ['article-task-filter', 'article-status-filter']) {
        document.getElementById(id).addEventListener('change', () => {
            articleRecognitionPage = 1;
            loadArticleResults();
        });
    }
    document.getElementById('article-refresh').addEventListener('click', loadArticleResults);
    document.getElementById('article-prev').addEventListener('click', () => {
        if (articleRecognitionPage > 1) articleRecognitionPage -= 1;
        loadArticleResults();
    });
    document.getElementById('article-next').addEventListener('click', () => {
        if (articleRecognitionPage * 20 < articleRecognitionTotal) articleRecognitionPage += 1;
        loadArticleResults();
    });
    await loadArticleSettings();
    await loadArticleResults();
    if (articleRecognitionRefreshInterval) clearInterval(articleRecognitionRefreshInterval);
    articleRecognitionRefreshInterval = setInterval(() => {
        if (document.getElementById('article-recognition-section')) loadArticleResults();
    }, 10000);
}
