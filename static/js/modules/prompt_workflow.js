// 提示词工作流：原生 SVG 编排、真实运行状态与按节点折叠查看。
(function () {
    'use strict';
    const API = '/api/prompt-workflows';
    const STATUS = { pending: '等待', queued: '排队中', running: '运行中', awaiting_input: '等待回答', completed: '已完成', failed: '失败', cancelled: '已取消', interrupted: '已中断' };
    const WIDTH = 224, HEIGHT = 108;
    const state = { definition: null, definitionId: null, presets: [], agentPromptTemplates: [], workflowTemplates: [], definitions: [], run: null, runId: null, selected: null, selectedEdge: null, timer: null, pollGeneration: 0, pollDelay: 1000, viewVersion: 0, scale: 1, pan: { x: 30, y: 30 }, drag: null, nodeClick: null, connection: null, problems: [], targets: [], description: '', reference: '', attachments: [], imageHint: '', requirementDrafts: [], requirementDraftRunId: null, dirty: false, initialized: false, promptEditor: { nodeId: null, stage: null, sourceId: null, draft: '' }, openNodes: new Set(), openAttempts: new Set(), answerDrafts: {}, answerBatchId: '', answerStep: 0, submittingAnswers: false, historyItems: [], rerunSource: null, cacheKey: null, scrollTop: 0, previewGeneration: 0 };
    let previewTimer = null, viewTimer = null;
    state.openTrace = new Set();
    const clone = value => JSON.parse(JSON.stringify(value));
    const esc = value => String(value ?? '').replace(/[&<>"']/g, char => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[char]));
    const el = id => document.getElementById(id);
    const active = () => Boolean(el('prompt-workflow-section'));
    const running = () => state.run && ['queued', 'running', 'awaiting_input'].includes(state.run.status);

    async function request(path, options = {}) {
        try {
            const headers = { ...(options.headers || {}) };
            if (!(options.body instanceof FormData) && options.body !== undefined) headers['Content-Type'] = 'application/json';
            const response = await fetch(API + path, { ...options, headers });
            const payload = response.headers.get('content-type')?.includes('application/json') ? await response.json() : null;
            if (!response.ok) {
                const detail = payload?.detail || '工作流请求失败';
                const error = new Error(typeof detail === 'string' ? detail : detail?.message || '工作流请求失败');
                error.problems = detail?.problems || [];
                throw error;
            }
            return payload;
        } catch (error) {
            console.error('提示词工作流请求失败:', error);
            throw error;
        }
    }

    function notice(message, kind = 'info') {
        if (!active()) return;
        const box = el('pw-notice');
        box.textContent = message;
        box.className = `pw-notice pw-notice-${kind}`;
        box.hidden = !message;
    }

    templates['prompt-workflow'] = () => `
        <section id="prompt-workflow-section" class="content-section pw-page">
            <div class="pw-title-row"><div><h2>提示词生成工作流</h2><p class="pw-subtitle">把购买需求逐步变成可执行的分析标准</p></div><span id="pw-model-label" class="pw-model">使用当前默认模型</span></div>
            <div id="pw-notice" class="pw-notice" role="status" hidden></div>
            <section class="pw-template-set" aria-label="工作流模板">
                <div class="pw-template-row"><label for="pw-workflow-template">工作流模板</label><select id="pw-workflow-template"></select><button id="pw-load-template" type="button" class="control-button">载入整套模板</button><span id="pw-template-status" class="pw-muted" aria-live="polite"></span></div>
                <details id="pw-shared-panel"><summary>共享业务规则与整套模板管理</summary><label for="pw-shared-rules">所有 Agent 共用的业务规则</label><textarea id="pw-shared-rules" rows="5" maxlength="30000"></textarea><p class="pw-muted">阶段指令在各 Agent 中编辑。返回格式和澄清上限属于运行规则，可在展开预览中完整查看。</p><div class="pw-template-save"><label for="pw-workflow-template-name">模板名称<input id="pw-workflow-template-name" maxlength="120" placeholder="例如：Mardi 卫衣分析流程"></label><button id="pw-save-template-set" type="button" class="control-button">另存整套模板</button><button id="pw-update-template-set" type="button" class="control-button">更新此模板</button><button id="pw-delete-template-set" type="button" class="control-button">删除此模板</button></div></details>
            </section>
            <div class="pw-input-area">
                <div class="pw-demand"><label for="pw-description">购买需求</label><textarea id="pw-description" maxlength="30000" rows="3" placeholder="例如：寻找全新带红色吊牌的 Mardi 卫衣；也可以只上传图片并补充说明。"></textarea><label class="pw-image-label" for="pw-image-files">参考图片 <span>最多3张，JPEG / PNG / WebP，每张不超过10 MiB</span></label><input id="pw-image-files" type="file" accept="image/jpeg,image/png,image/webp,.jpg,.jpeg,.png,.webp" multiple><div id="pw-image-drop" class="pw-image-drop" tabindex="0" role="button" aria-label="拖放或粘贴参考图片">拖放图片或粘贴截图，也可点击选择</div><div id="pw-attachments" class="pw-attachments" aria-live="polite"></div><label for="pw-image-hint">图片参考说明 <span>可写“只参考吊牌、图案或版型”</span></label><input id="pw-image-hint" maxlength="4000" placeholder="可选：告诉工作流重点看图片中的什么"></div>
                <div class="pw-source"><details class="pw-reference-settings"><summary>高级设置：商品输出参考</summary><label for="pw-reference">商品输出参考（可选）</label><select id="pw-reference" aria-label="商品输出参考"><option value="">不使用外部参考</option></select><p id="pw-reference-mode">默认工作流独立生成完整提示词；选择参考只作为编写阶段的结构示例。</p></details><div class="pw-run-actions"><button id="pw-start" type="button" class="control-button primary-btn">运行工作流</button><button id="pw-cancel" type="button" class="control-button" hidden>取消运行</button></div></div>
            </div>
            <div id="pw-rerun-context" class="pw-rerun-context" hidden><p id="pw-rerun-description"></p><ul id="pw-inherited-answers"></ul><button id="pw-exit-rerun" type="button" class="control-button">退出重跑编辑</button></div>
            <div class="pw-rerun-actions"><button id="pw-prepare-rerun" type="button" class="control-button" hidden>基于此运行修改并重跑</button></div>
            <details id="pw-inherited-run" class="pw-rerun-context" hidden><summary>本次继承的已确认回答</summary><ul id="pw-inherited-run-answers"></ul></details>
            <section id="pw-requirements" class="pw-requirements" hidden><div class="pw-requirements-heading"><div><span class="pw-eyebrow">需求清单</span><h3>检查与微调商品条件</h3><p>图片观察和模型建议默认只是候选。编辑后会创建新运行，当前记录不会被覆盖。</p></div><div><button id="pw-add-requirement" class="control-button" type="button">添加条件</button><button id="pw-rerun-requirements" class="control-button primary-btn" type="button" disabled>按修改重新生成</button></div></div><div id="pw-requirement-list"></div></section>
            <dialog id="pw-clarification-dialog" class="pw-clarification-dialog" aria-labelledby="pw-clarification-title" closedby="none"><section id="pw-clarifications" class="pw-clarifications" aria-live="polite" hidden></section></dialog>
            <div class="pw-toolbar"><label class="pw-name-label">流程名称<input id="pw-name" maxlength="120" aria-label="流程名称"></label><select id="pw-definitions" aria-label="打开已保存的流程"><option value="">已保存的流程</option></select><button id="pw-save" class="control-button" type="button">保存流程</button><button id="pw-copy-definition" class="control-button" type="button">另存为新流程</button><button id="pw-default" class="control-button" type="button">恢复默认流程</button><span id="pw-save-status" class="pw-muted"></span></div>
            <div class="pw-editor">
                <div class="pw-library"><h3>Agent 模块</h3><div id="pw-presets"></div><p>拖入画布或点击添加。节点右端连接下游左端，可分支或汇合。</p></div>
                <div class="pw-canvas-column"><div class="pw-canvas-toolbar"><span>流程画布</span><div><button id="pw-validate" type="button">检查连接</button><button id="pw-delete-edge" type="button" disabled>删除连线</button><button id="pw-zoom-out" type="button" aria-label="缩小">−</button><span id="pw-zoom-label">100%</span><button id="pw-zoom-in" type="button" aria-label="放大">＋</button><button id="pw-fit" type="button">适应画布</button></div></div><div id="pw-canvas" tabindex="0" role="region" aria-label="工作流画布，拖动节点，空白处平移，使用方向键移动选中节点"><svg id="pw-svg" role="img" aria-label="工作流节点与连线"><defs><marker id="pw-arrow" markerWidth="8" markerHeight="8" refX="7" refY="4" orient="auto"><path d="M0,0 L8,4 L0,8" fill="currentColor"></path></marker></defs><g id="pw-world"><g id="pw-edges"></g><g id="pw-nodes"></g><path id="pw-connecting" hidden></path></g></svg></div><div id="pw-problems" class="pw-problems" aria-live="polite"></div></div>
                <div class="pw-config"><h3>节点配置</h3><p id="pw-config-empty" class="pw-muted">选择一个节点查看或修改。</p><div id="pw-config-fields" hidden><label for="pw-node-name">名称</label><input id="pw-node-name" maxlength="120"><p id="pw-node-info" class="pw-muted"></p><div class="pw-config-actions"><button id="pw-edit-agent-prompt" type="button" class="control-button">配置实际提示词</button><button id="pw-connect-selected" type="button" class="control-button">连接到下游</button><button id="pw-delete-node" type="button" class="control-button">删除 Agent</button><button id="pw-view-node" type="button" class="control-button">查看运行详情</button></div></div></div>
            </div>
            <div class="pw-runtime-heading"><h3>运行过程 <span id="pw-run-status" class="pw-state">尚未运行</span></h3><div><button id="pw-expand-all" type="button" class="control-button">全部展开</button><button id="pw-collapse-all" type="button" class="control-button">全部收起</button></div></div>
            <p id="pw-run-meta" class="pw-muted">运行后，各节点将显示实际状态、耗时与阶段产物。</p>
            <div id="pw-attempt-history" class="pw-attempt-history"></div>
            <div id="pw-run-details" class="pw-run-details"><p class="pw-empty">填写购买需求，连接好各 Agent，然后运行工作流。</p></div>
            <details class="pw-event-log"><summary>工作流事件记录</summary><ol id="pw-run-events"></ol></details>
            <div class="pw-bottom"><section class="pw-result"><div class="pw-result-heading"><h3>最终提示词</h3><button id="pw-copy-result" type="button" class="control-button" disabled>复制提示词</button></div><textarea id="pw-result" readonly rows="10" placeholder="通过检查的提示词或待确认草稿会显示在这里"></textarea><p id="pw-result-warning" class="pw-result-warning" hidden></p><div class="pw-apply"><select id="pw-target" aria-label="选择应用的任务"><option value="">选择应用到哪个任务</option></select><button id="pw-refresh-targets" class="control-button" type="button">刷新任务</button><button id="pw-apply" class="control-button primary-btn" type="button" disabled>应用到任务</button></div><p class="pw-muted">应用会更新所选任务的购买需求和分析标准。</p></section><section class="pw-history"><h3>运行历史</h3><div id="pw-history-items"></div><button id="pw-more-history" type="button" class="control-button" hidden>加载更多</button></section></div>
            <dialog id="pw-agent-prompt-dialog" class="pw-agent-prompt-dialog" aria-labelledby="pw-agent-prompt-title">
                <div class="pw-prompt-dialog-header"><div><h3 id="pw-agent-prompt-title">配置 Agent 实际提示词</h3><p id="pw-agent-prompt-stage" class="pw-muted"></p></div><button id="pw-agent-prompt-close" type="button" class="control-button" aria-label="关闭">关闭</button></div>
                <label for="pw-agent-prompt-template">阶段提示词模板</label><select id="pw-agent-prompt-template"></select>
                <label for="pw-agent-instructions">阶段目标与判定规则</label><textarea id="pw-agent-instructions" rows="4" maxlength="30000"></textarea>
                <label for="pw-agent-prompt-content">Agent 提示词模板</label><textarea id="pw-agent-prompt-content" rows="12" maxlength="30000" spellcheck="false"></textarea>
                <p class="pw-prompt-hint">支持变量：<code>{{agent_name}}</code> Agent名称、<code>{{instructions}}</code> 阶段目标、<code>{{context_json}}</code> 需求/参考模板/规则/上游产物、<code>{{return_format}}</code> 模型返回格式。运行详情中的“实际输入”会保留本次完整展开结果。</p>
                <details id="pw-preview-panel" class="pw-prompt-preview"><summary>展开预览（运行前）</summary><p id="pw-preview-status" class="pw-muted" role="status"></p><pre id="pw-agent-prompt-preview"></pre></details>
                <details class="pw-prompt-preview"><summary>系统运行规则（自动加入，完整可见）</summary><pre id="pw-system-rules"></pre></details>
                <div class="pw-prompt-save-template"><label for="pw-agent-prompt-template-name">另存为个人模板</label><div><input id="pw-agent-prompt-template-name" maxlength="120" placeholder="输入模板名称"><button id="pw-agent-prompt-save-template" type="button" class="control-button">保存模板</button></div></div>
                <p id="pw-agent-prompt-status" class="pw-muted" aria-live="polite"></p>
                <div class="pw-prompt-dialog-actions"><span>修改会写入当前流程草稿；点击“保存流程”后供后续运行使用。</span><button id="pw-agent-prompt-done" type="button" class="control-button primary-btn">完成</button></div>
            </dialog>
        </section>`;

    function definitionsOptions() {
        const select = el('pw-definitions');
        select.innerHTML = '<option value="">已保存的流程</option>' + state.definitions.map(item => `<option value="${esc(item.id)}">${esc(item.name)}</option>`).join('');
        select.value = state.definitionId || '';
    }

    function markDirty() {
        state.dirty = true;
        state.problems = [];
        el('pw-save-status').textContent = '有未保存修改';
        renderProblems();
        renderTemplateStatus();
        persistSoon();
    }

    function displayDefinition() {
        el('pw-name').value = state.definition.name;
        state.selected = state.definition.nodes.some(node => node.id === state.selected) ? state.selected : null;
        state.selectedEdge = null;
        renderCanvas();
        renderConfig();
        definitionsOptions();
        renderTemplateControls();
    }

    function persistView() {
        if (!state.cacheKey || !state.definition) return;
        if (active() && el('prompt-workflow-section').dataset.initialized !== '1') return;
        try {
            if (active()) state.scrollTop = el('main-content').scrollTop;
            const view = { definition: state.definition, definitionId: state.definitionId, dirty: state.dirty, description: state.description,
                reference: state.reference, attachments: state.attachments, imageHint: state.imageHint, requirementDrafts: state.requirementDrafts, requirementDraftRunId: state.requirementDraftRunId, runId: state.runId, rerunSource: state.rerunSource, selected: state.selected,
                openNodes: [...state.openNodes], openAttempts: [...state.openAttempts], openTrace: [...state.openTrace], answerDrafts: state.answerDrafts, answerBatchId: state.answerBatchId, answerStep: state.answerStep,
                promptEditor: state.promptEditor, scrollTop: state.scrollTop, scale: state.scale, pan: state.pan,
                sharedOpen: el('pw-shared-panel')?.open || false, dialogOpen: el('pw-agent-prompt-dialog')?.open || false };
            sessionStorage.setItem(state.cacheKey, JSON.stringify(view));
        } catch (error) { console.error('保存工作流查看状态失败:', error); }
    }

    function persistSoon() {
        clearTimeout(viewTimer);
        viewTimer = setTimeout(persistView, 200);
    }

    function restoreView(key) {
        try {
            const cached = JSON.parse(sessionStorage.getItem(key) || 'null');
            if (!cached?.definition?.nodes?.every(node => /^[A-Za-z][A-Za-z0-9_-]{0,63}$/.test(node.id))) return null;
            ['definition', 'definitionId', 'dirty', 'description', 'reference', 'attachments', 'imageHint', 'requirementDrafts', 'requirementDraftRunId', 'runId', 'rerunSource', 'selected', 'promptEditor', 'scrollTop', 'scale', 'pan', 'answerDrafts', 'answerBatchId', 'answerStep'].forEach(field => {
                if (cached[field] !== undefined) state[field] = cached[field];
            });
            state.openNodes = new Set(cached.openNodes || []); state.openAttempts = new Set(cached.openAttempts || []);
            state.openTrace = new Set(cached.openTrace || []);
            return cached;
        } catch (error) { console.error('恢复工作流查看状态失败:', error); return null; }
    }

    function bundleCustomized() {
        const template = state.definition?.template_snapshot;
        if (!template || state.definition.reference_mode !== 'writer_only' || (state.reference || null) !== template.reference_name || state.definition.shared_rules !== template.shared_rules) return true;
        const found = new Set();
        for (const node of state.definition.nodes) {
            const stage = promptStage(node), entry = template.stages[stage];
            if (node.type !== 'agent' || !entry) continue;
            found.add(stage);
            if (node.instructions !== entry.instructions || node.prompt_template !== entry.prompt_template) return true;
        }
        return found.size !== Object.keys(template.stages || {}).length;
    }

    function renderTemplateStatus() {
        if (!active() || !state.definition) return;
        const snapshot = state.definition.template_snapshot;
        state.definition.template_customized = bundleCustomized();
        const available = snapshot && state.workflowTemplates.some(item => item.id === snapshot.id);
        el('pw-template-status').textContent = snapshot ? `${snapshot.name} · v${snapshot.version}${state.definition.template_customized ? ' · 已自定义' : ''}${available ? '' : ' · 使用保留快照'}` : '旧流程／独立阶段配置';
        el('pw-reference-mode').textContent = state.definition.reference_mode === 'writer_only' ? (state.reference ? '参考全文仅提供给提示词编写 Agent；模板示例不会成为购买条件。' : '未选择外部参考；默认工作流独立生成完整提示词。') : '旧流程：参考全文提供给全部 Agent。载入整套模板可切换新方式。';
        const selected = state.workflowTemplates.find(item => item.id === el('pw-workflow-template').value);
        el('pw-update-template-set').disabled = running() || !selected || selected.is_builtin || selected.id !== snapshot?.id;
        el('pw-delete-template-set').disabled = running() || !selected || selected.is_builtin;
    }

    function renderTemplateControls() {
        const snapshot = state.definition?.template_snapshot;
        el('pw-workflow-template').innerHTML = '<option value="">选择一套工作流模板</option>' + state.workflowTemplates.map(item => `<option value="${esc(item.id)}">${esc(item.name)} · v${item.version}</option>`).join('');
        el('pw-workflow-template').value = state.workflowTemplates.some(item => item.id === snapshot?.id) ? snapshot.id : '';
        el('pw-shared-rules').value = state.definition.shared_rules || state.workflowTemplates[0]?.shared_rules || '';
        renderTemplateStatus();
        renderRerunContext();
    }

    function renderRerunContext() {
        const source = state.rerunSource;
        el('pw-rerun-context').hidden = !source;
        el('pw-rerun-description').textContent = source ? `基于 ${formatTime(source.created_at)} 的运行编辑。原始需求、参考图片和已确认回答将复用，仍使用 ${source.model.name}；全部 Agent 重新执行。` : '';
        el('pw-inherited-answers').innerHTML = (source?.answers || []).map(answer => `<li>${esc(answer.question || answer.field_key)}：${esc(answer.answer)} <small>（继承自来源运行）</small></li>`).join('');
        el('pw-description').readOnly = Boolean(source);
        el('pw-start').textContent = source ? '重跑整条工作流' : '运行工作流';
        el('pw-prepare-rerun').hidden = !state.run || running() || Boolean(source);
    }

    function point(event) {
        const rect = el('pw-canvas').getBoundingClientRect();
        return { x: (event.clientX - rect.left - state.pan.x) / state.scale, y: (event.clientY - rect.top - state.pan.y) / state.scale };
    }

    function edgePath(a, b) {
        if (b.x <= a.x) {
            const routeY = Math.abs(a.y - b.y) < HEIGHT ? Math.max(a.y, b.y) + HEIGHT / 2 + 30 : (a.y + b.y) / 2;
            return `M${a.x},${a.y} C${a.x + 36},${a.y} ${a.x + 36},${routeY} ${a.x},${routeY} L${b.x},${routeY} C${b.x - 36},${routeY} ${b.x - 36},${b.y} ${b.x},${b.y}`;
        }
        const bend = Math.max(70, Math.abs(b.x - a.x) * 0.45);
        return `M${a.x},${a.y} C${a.x + bend},${a.y} ${b.x - bend},${b.y} ${b.x},${b.y}`;
    }

    function transformCanvas() {
        el('pw-world').setAttribute('transform', `translate(${state.pan.x},${state.pan.y}) scale(${state.scale})`);
        el('pw-zoom-label').textContent = `${Math.round(state.scale * 100)}%`;
    }

    function renderEdges() {
        const byId = Object.fromEntries(state.definition.nodes.map(node => [node.id, node]));
        el('pw-edges').innerHTML = state.definition.edges.map((edge, index) => {
            const a = byId[edge.source], b = byId[edge.target];
            if (!a || !b) return '';
            const path = edgePath({ x: a.position.x + WIDTH, y: a.position.y + HEIGHT / 2 }, { x: b.position.x, y: b.position.y + HEIGHT / 2 });
            return `<g class="pw-edge ${state.selectedEdge === index ? 'selected' : ''}" data-edge="${index}" tabindex="0" role="button" aria-label="从${esc(a.name)}到${esc(b.name)}，选中后可删除"><path class="pw-edge-hit" d="${path}"></path><path class="pw-edge-line" d="${path}" marker-end="url(#pw-arrow)"></path></g>`;
        }).join('');
        el('pw-delete-edge').disabled = state.selectedEdge === null || running();
    }

    function renderCanvas() {
        const invalid = new Set(state.problems.flatMap(problem => problem.node_ids || []));
        el('pw-nodes').innerHTML = state.definition.nodes.map((node, index) => {
            const record = state.run?.node_runs[node.id];
            const status = record?.status || 'pending';
            return `<g class="pw-node pw-node-${esc(node.type)} ${state.selected === node.id ? 'selected' : ''} ${invalid.has(node.id) ? 'invalid' : ''}" data-node="${esc(node.id)}" transform="translate(${node.position.x},${node.position.y})" tabindex="0" role="button" aria-label="${esc(node.name)}，${STATUS[status] || status}"><rect width="${WIDTH}" height="${HEIGHT}" rx="9"></rect><text class="pw-node-kind" x="18" y="25">${node.type === 'agent' ? `AGENT ${String(index).padStart(2, '0')}` : node.type === 'input' ? '输入' : '输出 · 程序检查'}</text><text class="pw-node-title" x="18" y="51">${esc(node.name.length > 12 ? node.name.slice(0, 11) + '…' : node.name)}</text><circle class="pw-node-dot pw-status-${status}" cx="22" cy="81" r="4"></circle><text class="pw-node-status" x="34" y="85">${STATUS[status] || status}</text>${node.type !== 'input' ? '<circle class="pw-port pw-in" cx="0" cy="54" r="8" data-port="in" tabindex="0" role="button" aria-label="接收上游连接"></circle>' : ''}${node.type !== 'output' ? '<circle class="pw-port pw-out" cx="224" cy="54" r="8" data-port="out" tabindex="0" role="button" aria-label="连接下游节点"></circle>' : ''}</g>`;
        }).join('');
        renderEdges();
        transformCanvas();
    }

    function refreshCanvasStatuses() {
        el('pw-nodes').querySelectorAll('[data-node]').forEach(element => {
            const node = state.run?.node_runs[element.dataset.node];
            const status = node?.status || 'pending';
            element.querySelector('.pw-node-dot').setAttribute('class', `pw-node-dot pw-status-${status}`);
            element.querySelector('.pw-node-status').textContent = STATUS[status] || status;
        });
    }

    function renderConfig() {
        const node = state.definition.nodes.find(item => item.id === state.selected);
        el('pw-config-empty').hidden = Boolean(node);
        el('pw-config-fields').hidden = !node;
        if (!node) return;
        el('pw-node-name').value = node.name;
        el('pw-node-name').disabled = running();
        el('pw-edit-agent-prompt').hidden = node.type !== 'agent';
        el('pw-edit-agent-prompt').disabled = running();
        el('pw-delete-node').hidden = node.type !== 'agent';
        el('pw-delete-node').disabled = running();
        el('pw-connect-selected').hidden = node.type === 'output';
        el('pw-connect-selected').disabled = running();
        el('pw-view-node').disabled = !state.run?.node_runs[node.id];
        const parents = state.definition.edges.filter(edge => edge.target === node.id).map(edge => state.definition.nodes.find(item => item.id === edge.source)?.name || '未知节点');
        el('pw-node-info').textContent = node.type === 'agent' ? `等待所有上游完成：${parents.join('、') || '尚未连接'}。点击“配置实际提示词”编辑阶段业务模板，展开预览可查看完整模型输入。` : node.type === 'input' ? '输入与模板在运行时冻结。' : '提取唯一上游产物，检查权重和输出字段。';
    }

    function promptStage(node) {
        if (state.presets.some(preset => preset.key === node.prompt_stage)) return node.prompt_stage;
        const matched = state.presets.find(preset => preset.key === node.id || preset.name === node.name);
        return matched?.key || 'custom';
    }

    function defaultPromptPreset(stage) {
        return state.presets.find(preset => preset.key === stage) || state.presets.find(preset => preset.key === 'custom');
    }

    function promptTemplateById(identity) {
        return state.agentPromptTemplates.find(item => item.id === identity);
    }

    function renderAgentPromptPreview() {
        clearTimeout(previewTimer);
        const generation = ++state.previewGeneration;
        el('pw-preview-status').textContent = '正在按实际运行规则展开…';
        previewTimer = setTimeout(async () => {
            const node = state.definition?.nodes.find(item => item.id === state.promptEditor.nodeId);
            if (!node) return;
            try {
                const preview = await request('/preview', { method: 'POST', body: JSON.stringify({ definition: state.definition,
                    node_id: node.id, description: state.description, reference_name: state.reference || null, source_run_id: state.rerunSource?.id,
                    attachment_ids: state.attachments.map(item => item.id), image_hint: state.imageHint }) });
                if (generation !== state.previewGeneration || !active()) return;
                el('pw-agent-prompt-preview').textContent = preview.expanded;
                el('pw-system-rules').textContent = preview.system_rules;
                el('pw-preview-status').textContent = preview.complete ? '当前已知输入已完整展开；运行时会保存实际发送内容。' : `预览尚不完整：${preview.missing_description ? '请填写购买需求；' : ''}${preview.missing_upstream.length ? '上游产物待生成。' : ''}其余内容已按真实数据展开。`;
                if (preview.warnings?.length) el('pw-preview-status').textContent += ' ' + preview.warnings.join(' ');
            } catch (error) {
                if (generation === state.previewGeneration && active()) {
                    el('pw-preview-status').textContent = `无法展开：${error.message}`;
                    el('pw-agent-prompt-preview').textContent = '';
                    el('pw-system-rules').textContent = '';
                }
            }
        }, 250);
    }

    function renderAgentPromptTemplateOptions() {
        const node = state.definition?.nodes.find(item => item.id === state.promptEditor.nodeId);
        if (!node) return;
        const stage = state.promptEditor.stage;
        const preset = defaultPromptPreset(stage);
        const builtinId = `builtin:${stage}`;
        const options = [`<option value="${esc(builtinId)}">系统默认：${esc(preset?.name || node.name)}</option>`];
        state.agentPromptTemplates.filter(item => item.stage === stage).forEach(item => {
            options.push(`<option value="${esc(item.id)}">我的模板：${esc(item.name)}</option>`);
        });
        options.push('<option value="custom">当前自定义内容</option>');
        el('pw-agent-prompt-template').innerHTML = options.join('');
        const selectedTemplate = promptTemplateById(state.promptEditor.sourceId);
        const sourceExists = state.promptEditor.sourceId === builtinId || state.promptEditor.sourceId === 'custom' || selectedTemplate?.stage === stage;
        el('pw-agent-prompt-template').value = sourceExists ? state.promptEditor.sourceId : 'custom';
        if (!sourceExists) state.promptEditor.sourceId = 'custom';
    }

    function openAgentPromptEditor(identity) {
        const node = state.definition?.nodes.find(item => item.id === identity);
        if (!node || node.type !== 'agent') return;
        if (running()) return notice('工作流运行时提示词已冻结，完成后可编辑下次运行使用的版本。', 'error');
        const stage = promptStage(node), preset = defaultPromptPreset(stage);
        const builtinId = `builtin:${stage}`;
        const defaultTemplate = preset?.prompt_template || '';
        const draft = node.prompt_template || defaultTemplate;
        const sourceId = node.prompt_template_id || (node.prompt_template ? 'custom' : builtinId);
        state.promptEditor = { nodeId: identity, stage, sourceId, draft };
        el('pw-agent-prompt-stage').textContent = `${node.name} · 编辑本阶段的业务指令；实际输入还包含下面完整展示的系统运行规则。`;
        el('pw-agent-instructions').value = node.instructions;
        el('pw-agent-prompt-content').value = draft;
        el('pw-agent-prompt-template-name').value = '';
        el('pw-agent-prompt-status').textContent = '';
        renderAgentPromptTemplateOptions();
        renderAgentPromptPreview();
        const dialog = el('pw-agent-prompt-dialog');
        if (!dialog.open) dialog.showModal();
        el('pw-agent-prompt-content').focus();
    }

    function applyAgentPromptDraft() {
        const node = state.definition?.nodes.find(item => item.id === state.promptEditor.nodeId);
        if (!node || node.type !== 'agent') return;
        node.prompt_stage = state.promptEditor.stage;
        node.prompt_template = state.promptEditor.draft;
        node.prompt_template_id = state.promptEditor.sourceId === 'custom' ? '' : state.promptEditor.sourceId;
        markDirty();
        renderCanvas();
        renderConfig();
        persistSoon();
    }

    function selectNode(identity, showDetail = false) {
        state.selected = identity;
        state.selectedEdge = null;
        renderCanvas();
        renderConfig();
        if (showDetail && state.run?.node_runs[identity]) {
            const detail = el('pw-run-details').querySelector(`[data-detail="${identity}"]`);
            if (detail) {
                detail.open = true;
                state.openNodes.add(identity);
                detail.scrollIntoView({ behavior: window.matchMedia('(prefers-reduced-motion: reduce)').matches ? 'instant' : 'smooth', block: 'nearest' });
            }
        }
    }

    function addPreset(key, position) {
        if (running()) return;
        const count = state.definition.nodes.filter(node => node.type === 'agent').length;
        if (count >= 20) return notice('最多添加20个 Agent。', 'error');
        const preset = state.presets.find(item => item.key === key);
        if (!preset) return;
        const identity = 'agent_' + (crypto.randomUUID ? crypto.randomUUID() : `${Date.now()}_${count}`).replace(/-/g, '_');
        const pos = position || { x: 340 + (count % 4) * 260, y: 330 + Math.floor(count / 4) * 145 };
        state.definition.nodes.push({ id: identity, type: 'agent', name: preset.name, instructions: preset.instructions, prompt_stage: key, prompt_template: preset.prompt_template, prompt_template_id: `builtin:${key}`, position: pos });
        state.selected = identity;
        markDirty();
        renderCanvas();
        renderConfig();
        return identity;
    }

    function connect(source, target) {
        if (running() || source === target) return;
        const a = state.definition.nodes.find(item => item.id === source), b = state.definition.nodes.find(item => item.id === target);
        if (!a || !b || a.type === 'output' || b.type === 'input') return notice('请从上游右端连接到下游左端。', 'error');
        if (state.definition.edges.some(edge => edge.source === source && edge.target === target)) return;
        state.definition.edges.push({ source, target });
        markDirty();
        renderEdges();
        renderConfig();
        notice('连线已添加，运行前会检查循环和断开的节点。');
    }

    function clearConnection() {
        state.connection = null;
        el('pw-connecting').setAttribute('hidden', '');
    }

    function zoom(scale, anchor) {
        const rect = el('pw-canvas').getBoundingClientRect();
        const center = anchor || { x: rect.width / 2, y: rect.height / 2 };
        const next = Math.max(0.2, Math.min(1.8, scale));
        state.pan = { x: center.x - (center.x - state.pan.x) * next / state.scale, y: center.y - (center.y - state.pan.y) * next / state.scale };
        state.scale = next;
        transformCanvas();
    }

    function fit() {
        const nodes = state.definition.nodes;
        const x = Math.min(...nodes.map(node => node.position.x)), y = Math.min(...nodes.map(node => node.position.y));
        const width = Math.max(...nodes.map(node => node.position.x + WIDTH)) - x;
        const height = Math.max(...nodes.map(node => node.position.y + HEIGHT)) - y;
        const rect = el('pw-canvas').getBoundingClientRect();
        state.scale = Math.max(0.2, Math.min(1, (rect.width - 70) / width, (rect.height - 70) / height));
        state.pan = { x: (rect.width - width * state.scale) / 2 - x * state.scale, y: (rect.height - height * state.scale) / 2 - y * state.scale };
        transformCanvas();
    }

    function bindCanvas() {
        const canvas = el('pw-canvas');
        canvas.addEventListener('pointerdown', event => {
            if (event.button !== 0) return;
            const port = event.target.closest('[data-port]');
            const nodeElement = event.target.closest('[data-node]');
            if (port && !running()) {
                if (port.dataset.port === 'out') {
                    state.connection = { source: nodeElement.dataset.node, start: { x: event.clientX, y: event.clientY }, moved: false };
                    canvas.setPointerCapture(event.pointerId);
                } else if (state.connection) {
                    connect(state.connection.source, nodeElement.dataset.node);
                    clearConnection();
                }
                return event.preventDefault();
            }
            if (nodeElement) {
                if (state.connection && state.connection.moved === false) {
                    connect(state.connection.source, nodeElement.dataset.node);
                    clearConnection();
                    return;
                }
                state.nodeClick = { id: nodeElement.dataset.node, x: event.clientX, y: event.clientY, moved: false };
                selectNode(nodeElement.dataset.node);
                canvas.setPointerCapture(event.pointerId);
                if (!running()) {
                    const node = state.definition.nodes.find(item => item.id === state.selected);
                    state.drag = { kind: 'node', id: node.id, from: point(event), position: { ...node.position } };
                    canvas.setPointerCapture(event.pointerId);
                }
            } else if (event.target.closest('[data-edge]')) {
                state.selectedEdge = Number(event.target.closest('[data-edge]').dataset.edge);
                renderEdges();
            } else {
                clearConnection();
                state.drag = { kind: 'pan', from: { x: event.clientX, y: event.clientY }, pan: { ...state.pan } };
                canvas.setPointerCapture(event.pointerId);
            }
            event.preventDefault();
        });
        canvas.addEventListener('pointermove', event => {
            if (state.nodeClick && Math.hypot(event.clientX - state.nodeClick.x, event.clientY - state.nodeClick.y) > 5) state.nodeClick.moved = true;
            if (state.connection) {
                if (Math.hypot(event.clientX - state.connection.start.x, event.clientY - state.connection.start.y) > 5) state.connection.moved = true;
                const node = state.definition.nodes.find(item => item.id === state.connection.source);
                const path = el('pw-connecting');
                path.removeAttribute('hidden');
                path.setAttribute('d', edgePath({ x: node.position.x + WIDTH, y: node.position.y + HEIGHT / 2 }, point(event)));
            }
            if (!state.drag) return;
            if (state.drag.kind === 'pan') {
                state.pan = { x: state.drag.pan.x + event.clientX - state.drag.from.x, y: state.drag.pan.y + event.clientY - state.drag.from.y };
                transformCanvas();
            } else {
                const node = state.definition.nodes.find(item => item.id === state.drag.id);
                const current = point(event);
                node.position = { x: Math.max(-100000, Math.min(100000, state.drag.position.x + current.x - state.drag.from.x)), y: Math.max(-100000, Math.min(100000, state.drag.position.y + current.y - state.drag.from.y)) };
                const element = el('pw-nodes').querySelector(`[data-node="${node.id}"]`);
                element.setAttribute('transform', `translate(${node.position.x},${node.position.y})`);
                markDirty();
                renderEdges();
            }
        });
        canvas.addEventListener('pointerup', event => {
            if (state.connection?.moved) {
                const target = document.elementFromPoint(event.clientX, event.clientY)?.closest('[data-node]');
                if (target) connect(state.connection.source, target.dataset.node);
                clearConnection();
            }
            state.drag = null;
            if (canvas.hasPointerCapture(event.pointerId)) canvas.releasePointerCapture(event.pointerId);
            if (state.nodeClick && !state.nodeClick.moved) selectNode(state.nodeClick.id, true);
            state.nodeClick = null;
        });
        canvas.addEventListener('pointercancel', () => { state.drag = null; state.nodeClick = null; clearConnection(); });
        canvas.addEventListener('wheel', event => {
            event.preventDefault();
            const rect = canvas.getBoundingClientRect();
            zoom(state.scale * (event.deltaY > 0 ? 0.9 : 1.1), { x: event.clientX - rect.left, y: event.clientY - rect.top });
        }, { passive: false });
        canvas.addEventListener('dragover', event => event.preventDefault());
        canvas.addEventListener('drop', event => { event.preventDefault(); addPreset(event.dataTransfer.getData('text/plain'), point(event)); });
        canvas.addEventListener('keydown', event => {
            if (event.key === 'Escape') { clearConnection(); state.selectedEdge = null; renderEdges(); }
            const target = event.target.closest('[data-node]');
            if ((event.key === 'Enter' || event.key === ' ') && target) {
                event.preventDefault();
                if (event.target.dataset.port === 'out' && !running()) {
                    state.connection = { source: target.dataset.node, start: { x: 0, y: 0 }, moved: false };
                    notice('选择下游节点的左端，或点击下游节点完成连接。');
                } else if (state.connection && target.dataset.node !== state.connection.source) {
                    connect(state.connection.source, target.dataset.node); clearConnection();
                } else selectNode(target.dataset.node, true);
            }
            const edge = event.target.closest('[data-edge]');
            if ((event.key === 'Enter' || event.key === ' ') && edge) { event.preventDefault(); state.selectedEdge = Number(edge.dataset.edge); renderEdges(); }
            if (event.key === 'Delete' && !running()) { event.preventDefault(); if (state.selectedEdge !== null) deleteEdge(); else deleteNode(); }
            if (['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown'].includes(event.key) && state.selected && !running()) {
                event.preventDefault();
                const node = state.definition.nodes.find(item => item.id === state.selected), step = event.shiftKey ? 30 : 10;
                node.position.x = Math.max(-100000, Math.min(100000, node.position.x + (event.key === 'ArrowRight' ? step : event.key === 'ArrowLeft' ? -step : 0)));
                node.position.y = Math.max(-100000, Math.min(100000, node.position.y + (event.key === 'ArrowDown' ? step : event.key === 'ArrowUp' ? -step : 0)));
                markDirty(); renderCanvas();
                el('pw-nodes').querySelector(`[data-node="${node.id}"]`).focus();
            }
        });
    }

    function deleteNode() {
        const node = state.definition.nodes.find(item => item.id === state.selected);
        if (!node || node.type !== 'agent' || running()) return;
        state.definition.nodes = state.definition.nodes.filter(item => item.id !== node.id);
        state.definition.edges = state.definition.edges.filter(edge => edge.source !== node.id && edge.target !== node.id);
        state.selected = null;
        markDirty(); renderCanvas(); renderConfig();
    }

    function deleteEdge() {
        if (state.selectedEdge === null || running()) return;
        state.definition.edges.splice(state.selectedEdge, 1);
        state.selectedEdge = null;
        markDirty(); renderEdges(); renderConfig();
    }

    function renderProblems() {
        el('pw-problems').innerHTML = state.problems.map((problem, index) => `<div class="pw-problem-item"><button type="button" data-problem="${index}">${esc(problem.message)}</button>${problem.message.includes('参考图片') && !state.definition.nodes.some(node => node.type === 'agent' && promptStage(node) === 'vision') ? '<button type="button" class="control-button" data-add-vision>添加参考图解析 Agent</button>' : ''}</div>`).join('');
    }

    async function validate() {
        const result = await request('/validate', { method: 'POST', body: JSON.stringify({ definition: state.definition, attachment_ids: state.attachments.map(item => item.id) }) });
        state.problems = result.problems;
        renderProblems(); renderCanvas();
        notice(result.valid ? '流程连接检查通过。' : '请先修正画布中标出的连接问题。', result.valid ? 'info' : 'error');
        return result.valid;
    }

    function formatTime(value) { return value ? new Date(value).toLocaleString('zh-CN') : '—'; }
    function duration(record) {
        let milliseconds = record.elapsed_ms;
        if (record.status === 'running' && record.started_at) milliseconds = Date.now() - new Date(record.started_at).getTime();
        return milliseconds ? `${Math.max(0, milliseconds / 1000).toFixed(1)} 秒` : '—';
    }

    function updateWorkflowBadge(run = state.run) {
        const badge = el('nav-count-prompt-workflow');
        if (!badge) return;
        const waiting = Boolean(run?.status === 'awaiting_input');
        const isRunning = Boolean(run && ['queued', 'running'].includes(run.status));
        badge.textContent = waiting ? '答' : isRunning ? '1' : '0';
        badge.classList.toggle('nav-count-muted', !isRunning && !waiting);
        badge.classList.toggle('nav-count-attention', waiting);
        badge.setAttribute('aria-label', waiting ? '提示词生成工作流等待你的回答' : isRunning ? '提示词生成工作流正在运行' : '当前没有运行中的提示词工作流');
    }

    function answerDraftFor(question) {
        return state.answerDrafts[question.id] || { answer_type: '', value: '', selection: '' };
    }

    function attachmentUrl(item, variant = 'model') {
        return `${API}/attachments/${encodeURIComponent(item.id)}/${variant}`;
    }

    function renderAttachments() {
        const container = el('pw-attachments');
        if (!container) return;
        container.innerHTML = state.attachments.map((item, index) => `<article class="pw-attachment-card"><img src="${esc(attachmentUrl(item))}" alt="参考图片 ${index + 1}" loading="lazy"><div><strong>图片 ${index + 1} · ${esc(item.filename || '参考图片')}</strong><small>${esc((item.original_size || []).join(' × '))} · ${esc(item.transformation || '模型输入图片')}</small><button type="button" class="control-button" data-remove-attachment="${esc(item.id)}">移出本次输入</button></div></article>`).join('');
        el('pw-image-files').disabled = running() || state.attachments.length >= 3;
    }

    async function uploadImages(fileList) {
        if (running()) return notice('当前运行的图片已经冻结，请结束后再修改附件。', 'error');
        const files = Array.from(fileList || []).filter(file => /^image\/(jpeg|png|webp)$/.test(file.type) || /\.(jpe?g|png|webp)$/i.test(file.name));
        if (!files.length) return notice('请选择JPEG、PNG或WebP图片。', 'error');
        if (state.attachments.length + files.length > 3) return notice('每次工作流最多使用3张参考图片。', 'error');
        if (files.some(file => file.size > 10 * 1024 * 1024)) return notice('每张图片不能超过10 MiB。', 'error');
        const body = new FormData();
        files.forEach(file => body.append('files', file, file.name));
        el('pw-image-drop').textContent = '正在上传并检查图片…';
        try {
            const result = await request('/attachments', { method: 'POST', body });
            state.attachments = [...state.attachments, ...result.items];
            renderAttachments(); persistSoon();
            notice(`已添加 ${result.items.length} 张参考图片。图片观察只会作为候选，最终购买条件仍以你确认的内容为准。`);
        } finally {
            el('pw-image-drop').textContent = '拖放图片或粘贴截图，也可点击选择';
            el('pw-image-files').value = '';
        }
    }

    function requirementSourceText(item) {
        return ({ user_text: '用户原话', clarification: '澄清回答', image_observation: '图片观察', model_suggestion: '模型建议', manual: '人工修订' })[item.source] || '来源待确认';
    }

    function renderRequirements(run) {
        const panel = el('pw-requirements');
        const base = run.requirements?.length ? run.requirements : run.node_runs?.requirements?.stage_data?.requirements || [];
        if (!state.requirementDraftRunId || state.requirementDraftRunId !== run.id) {
            if (!base.length) { panel.hidden = true; return; }
            state.requirementDraftRunId = run.id;
            state.requirementDrafts = clone(base);
        } else if (!state.requirementDrafts.length && base.length) {
            state.requirementDrafts = clone(base);
        }
        const rows = state.requirementDrafts || [];
        panel.hidden = !rows.length && !base.length;
        const list = el('pw-requirement-list');
        const signature = rows.map(item => item.id).join('|');
        if (list.dataset.signature !== signature) {
            list.dataset.signature = signature;
            list.innerHTML = rows.map((item, index) => `<article class="pw-requirement-row" data-requirement="${esc(item.id)}"><span class="pw-requirement-index">${index + 1}</span><div class="pw-requirement-fields"><label>特征<input data-req-name="${esc(item.id)}" maxlength="160" value="${esc(item.name)}"></label><label>取值<input data-req-value="${esc(item.id)}" maxlength="4000" value="${esc(item.value)}"></label><label>要求程度<select data-req-importance="${esc(item.id)}"><option value="required">必须</option><option value="preference">偏好</option><option value="unlimited">不限</option><option value="unknown">未定</option></select></label></div><div class="pw-requirement-provenance"><span>${esc(requirementSourceText(item))}</span><small>${esc(item.confirmation === 'confirmed' ? '已确认' : item.confirmation === 'unknown' ? '未定' : '候选 · 待确认')}${item.source_refs?.length ? ` · 图片 ${esc(item.source_refs.map(id => (run.attachments || []).findIndex(image => image.id === id) + 1).filter(index => index > 0).join('、'))}` : ''}</small></div><button type="button" class="control-button" data-remove-requirement="${esc(item.id)}" aria-label="移除${esc(item.name)}">移除</button></article>`).join('');
            list.querySelectorAll('[data-req-importance]').forEach(select => { select.value = rows.find(item => item.id === select.dataset.reqImportance)?.importance || 'preference'; });
        }
        el('pw-rerun-requirements').disabled = running() || !state.run || rows.some(item => !String(item.name || '').trim() || !String(item.value || '').trim()) || ['interrupted'].includes(run.status) && !run.result;
        const changed = JSON.stringify(rows) !== JSON.stringify(base);
        el('pw-rerun-requirements').disabled = el('pw-rerun-requirements').disabled || !changed || ['queued', 'running', 'awaiting_input'].includes(run.status);
    }

    function markRequirementEdited(item) {
        item.source = 'manual'; item.source_refs = []; item.confirmation = 'confirmed';
        persistSoon();
        const baseline = state.run?.requirements || state.run?.node_runs?.requirements?.stage_data?.requirements || [];
        const changed = JSON.stringify(state.requirementDrafts) !== JSON.stringify(baseline);
        el('pw-rerun-requirements').disabled = running() || !changed || state.requirementDrafts.some(entry => !String(entry.name || '').trim() || !String(entry.value || '').trim());
    }

    async function rerunRequirements() {
        if (!state.run || running()) return;
        const run = state.run;
        state.rerunSource = { id: run.id, revision: run.revision, created_at: run.created_at, model: run.model };
        state.definition = clone(run.definition); state.description = run.description; state.reference = run.reference_name || '';
        el('pw-description').value = state.description; el('pw-reference').value = state.reference;
        markDirty();
        await startWorkflow();
    }

    function insertVisionAgent() {
        if (running()) return;
        const identity = addPreset('vision', { x: 340, y: 50 });
        if (!identity) return;
        connect('input', identity);
        const requirements = state.definition.nodes.find(node => node.type === 'agent' && promptStage(node) === 'requirements');
        if (requirements) connect(identity, requirements.id);
        renderProblems();
        notice('已添加参考图解析 Agent。旧流程连线仍保留；请检查它位于各分析阶段之前并保存流程。');
    }

    function answerComplete(question) {
        const draft = answerDraftFor(question);
        return draft.answer_type === 'text' ? Boolean(String(draft.value || '').trim()) : ['unlimited', 'unknown'].includes(draft.answer_type);
    }

    function updateAnswerButton() {
        const questions = state.run?.pending_questions || [];
        const question = questions[state.answerStep];
        const complete = Boolean(question && answerComplete(question));
        const advance = el('pw-answer-next');
        const submit = el('pw-submit-answers');
        const back = el('pw-answer-back');
        const cancel = el('pw-cancel-workflow');
        if (advance) advance.disabled = !complete || state.submittingAnswers;
        if (submit) submit.disabled = !complete || state.submittingAnswers;
        if (back) back.disabled = state.answerStep <= 0 || state.submittingAnswers;
        if (cancel) cancel.disabled = state.submittingAnswers;
    }

    function focusClarificationAnswer() {
        const question = state.run?.pending_questions?.[state.answerStep];
        if (!question) return;
        const draft = answerDraftFor(question);
        const target = draft.selection === 'custom' || (draft.answer_type === 'text' && !(question.options || []).includes(draft.value))
            ? el(`pw-answer-text-${question.id}`) : el(`pw-answer-choice-${question.id}`);
        requestAnimationFrame(() => target?.focus());
    }

    function renderClarifications(run) {
        const panel = el('pw-clarifications');
        const dialog = el('pw-clarification-dialog');
        const questions = run.status === 'awaiting_input' ? (run.pending_questions || []) : [];
        if (!questions.length) {
            if (dialog.open) dialog.close();
            panel.hidden = true;
            panel.dataset.batchId = '';
            panel.dataset.viewSignature = '';
            panel.innerHTML = '';
            state.answerBatchId = '';
            state.answerStep = 0;
            state.submittingAnswers = false;
            return;
        }

        const batchId = String(questions[0].batch_id || '');
        if (state.answerBatchId !== batchId) {
            state.answerBatchId = batchId;
            state.answerStep = 0;
            state.submittingAnswers = false;
        }
        state.answerStep = Math.max(0, Math.min(state.answerStep, questions.length - 1));
        const step = state.answerStep;
        const question = questions[step];
        const signature = `${run.id}:${batchId}:${questions.map(item => item.id).join(',')}:${step}`;
        if (panel.dataset.viewSignature !== signature) {
            const draft = answerDraftFor(question);
            const optionIndex = (question.options || []).findIndex(option => option === draft.value);
            const selected = draft.selection || (draft.answer_type === 'text' ? optionIndex >= 0 ? `option:${optionIndex}` : 'custom' : draft.answer_type);
            const choices = (question.options || []).map((option, index) => `<option value="option:${index}">${esc(option)}</option>`).join('');
            const isLast = step === questions.length - 1;
            const round = Number(question.round) || 1;
            panel.dataset.viewSignature = signature;
            panel.dataset.batchId = batchId;
            panel.hidden = false;
            panel.innerHTML = `<div class="pw-clarifications-heading"><div><span class="pw-eyebrow">需要你确认 · ${esc(question.agent_name || '工作流 Agent')}</span><h3 id="pw-clarification-title">补充几个关键条件</h3><p>请逐题回答；完成当前问题后才能进入下一题。</p></div><span class="pw-round">第 ${round} / 2 轮 · 问题 ${step + 1} / ${questions.length}</span></div><div class="pw-answer-progress" role="progressbar" aria-label="回答进度" aria-valuemin="0" aria-valuemax="${questions.length}" aria-valuenow="${step + 1}"><span style="width:${Math.round(((step + 1) / questions.length) * 100)}%"></span></div><article class="pw-question-card"><div class="pw-question-copy"><span class="pw-question-index">${step + 1}</span><div><p class="pw-question-agent">${esc(question.agent_name || '工作流 Agent')}</p><h4>${esc(question.question)}</h4><p class="pw-question-reason">${esc(question.reason)}</p></div></div><label for="pw-answer-choice-${esc(question.id)}">你的回答</label><select id="pw-answer-choice-${esc(question.id)}" data-answer-choice="${esc(question.id)}"><option value="">选择答案或自定义填写</option>${choices}${question.allow_unlimited ? '<option value="unlimited">不限</option>' : ''}${question.allow_unknown ? '<option value="unknown">暂不确定</option>' : ''}<option value="custom">自定义填写</option></select><input id="pw-answer-text-${esc(question.id)}" class="pw-answer-text" data-answer-text="${esc(question.id)}" maxlength="3000" placeholder="填写你的具体回答" value="${esc(draft.value)}" ${selected !== 'custom' ? 'hidden' : ''}></article><p id="pw-clarification-message" class="pw-clarification-message" role="status" aria-live="polite"></p><div class="pw-answer-actions"><button id="pw-answer-back" class="control-button" type="button" data-answer-back ${step === 0 ? 'disabled' : ''}>上一步</button><p>回答将随本次运行保留，并提供给后续 Agent。</p>${isLast ? '<button id="pw-submit-answers" class="control-button primary-btn" type="button" disabled>提交回答并继续</button>' : '<button id="pw-answer-next" class="control-button primary-btn" type="button" data-answer-next disabled>下一题</button>'}</div><div class="pw-clarification-cancel"><button id="pw-cancel-workflow" class="control-button" type="button">取消本次工作流</button></div>`;
            const select = panel.querySelector('[data-answer-choice]');
            if (selected) select.value = selected;
            updateAnswerButton();
            if (dialog.open) focusClarificationAnswer();
        }
        if (!dialog.open) {
            try {
                dialog.showModal();
                focusClarificationAnswer();
            } catch (error) {
                console.error('打开需求澄清弹窗失败:', error);
                notice('无法打开需求澄清窗口，请刷新页面后继续。', 'error');
            }
        }
    }

    function renderAttemptHistory(run) {
        const container = el('pw-attempt-history');
        const attempts = run.attempts || [];
        const signature = `${run.id}:${attempts.map(item => item.number).join(',')}`;
        if (container.dataset.signature === signature) return;
        container.dataset.signature = signature;
        container.innerHTML = attempts.map(attempt => {
            const attemptKey = `${run.id}:${attempt.number}`;
            const open = state.openAttempts.has(attemptKey) ? 'open' : '';
            const questions = (attempt.pending_questions || []).map(question => {
                const answer = (run.answers || []).find(item => item.question_id === question.id);
                return `<li>${esc(question.question)}${answer ? ` → ${esc(answer.answer)}` : ' → 尚未回答'}</li>`;
            }).join('');
            const nodes = Object.entries(attempt.node_runs || {}).map(([key, node]) => {
                const images = (node.attachment_ids || []).map(id => (run.attachments || []).find(item => item.id === id)).filter(Boolean);
                const structured = node.stage_data && Object.keys(node.stage_data).length ? `\n\n【结构化阶段产物】\n${JSON.stringify(node.stage_data, null, 2)}` : '';
                return `<details class="pw-attempt-node"><summary>${esc(node.name)} · ${esc(STATUS[node.status] || node.status)}</summary><p>${esc(node.summary || '')}</p>${node.type === 'agent' ? `<details><summary>模板快照</summary><pre>${esc(templateSnapshotText(run.definition.nodes.find(item => item.id === key), node, run))}</pre></details>` : ''}${images.length ? `<div class="pw-detail-images">${images.map((item, index) => `<figure><img src="${esc(attachmentUrl(item))}" alt="此轮实际发送的参考图片"><figcaption>图片 ${index + 1} · ${esc(item.filename)}</figcaption></figure>`).join('')}</div>` : ''}<details><summary>实际发送内容</summary><pre>${esc(node.input || '')}</pre></details><details><summary>阶段产物</summary><pre>${esc((node.artifact || node.error || '') + structured)}</pre></details></details>`;
            }).join('');
            const events = (attempt.events || []).map(event => `<li><time>${esc(new Date(event.time).toLocaleTimeString('zh-CN'))}</time> ${esc(event.message)}</li>`).join('');
            return `<details class="pw-attempt" data-attempt="${esc(attemptKey)}" ${open}><summary>第 ${esc(attempt.number)} 次执行 · ${esc(formatTime(attempt.ended_at))}</summary>${questions ? `<div class="pw-attempt-answers"><strong>本轮澄清</strong><ul>${questions}</ul></div>` : ''}<div class="pw-attempt-nodes">${nodes}</div><details class="pw-event-log"><summary>本次执行事件</summary><ol>${events}</ol></details></details>`;
        }).join('');
        container.querySelectorAll('[data-attempt]').forEach(detail => detail.addEventListener('toggle', () => {
            if (detail.open) state.openAttempts.add(detail.dataset.attempt); else state.openAttempts.delete(detail.dataset.attempt);
            persistSoon();
        }));
    }

    function templateSnapshotText(node, record, run) {
        const snapshot = record.template_snapshot || node || {};
        const suite = run.template_snapshot || run.definition.template_snapshot;
        return `${suite ? `工作流模板：${suite.name} · v${suite.version}${run.definition.template_customized ? ' · 已自定义' : ''}\n` : '独立阶段配置／旧流程\n'}阶段目标：\n${snapshot.instructions || ''}\n\n提示词模板：\n${snapshot.prompt_template || '使用当时的默认组装方式，完整内容见实际发送记录。'}\n\n共享业务规则：\n${run.definition.shared_rules || run.weight_rules || ''}`;
    }

    function renderRun() {
        const run = state.run;
        if (!run) return;
        updateWorkflowBadge(run);
        const container = el('pw-run-details');
        const scrollParent = document.getElementById('main-content');
        const scrollTop = scrollParent.scrollTop;
        const sameRun = container.dataset.runId === run.id;
        if (!sameRun) {
            container.dataset.runId = run.id;
            container.innerHTML = run.definition.nodes.map(node => `<details class="pw-detail" data-detail="${esc(node.id)}" ${state.openNodes.has(node.id) ? 'open' : ''}><summary><span class="pw-detail-name">${esc(node.name)}</span><span class="pw-detail-state"></span><span class="pw-detail-time"></span></summary>${node.type === 'agent' ? `<button type="button" class="pw-detail-prompt-action" data-prompt-node="${esc(node.id)}" ${running() ? 'disabled' : ''}>配置提示词</button>` : ''}<div class="pw-detail-content"><p class="pw-detail-summary"></p><p class="pw-detail-error"></p><div class="pw-detail-images" hidden></div><div class="pw-trace">${node.type === 'agent' ? '<details><summary>模板快照</summary><pre class="pw-detail-template"></pre></details>' : ''}<details><summary>实际发送内容</summary><pre class="pw-detail-input"></pre></details><details><summary>阶段产物</summary><pre class="pw-detail-artifact"></pre></details></div><ol class="pw-detail-events"></ol></div></details>`).join('');
            container.querySelectorAll('[data-detail]').forEach(detail => detail.addEventListener('toggle', () => {
                if (detail.open) state.openNodes.add(detail.dataset.detail); else state.openNodes.delete(detail.dataset.detail);
                persistSoon();
            }));
            container.querySelectorAll('[data-detail]').forEach(detail => detail.querySelectorAll('.pw-trace > details').forEach((section, index) => {
                const key = `${run.id}:${detail.dataset.detail}:${index}`;
                section.open = state.openTrace.has(key);
                section.addEventListener('toggle', () => { if (section.open) state.openTrace.add(key); else state.openTrace.delete(key); persistSoon(); });
            }));
        }
        run.definition.nodes.forEach(node => {
            const record = run.node_runs[node.id], detail = container.querySelector(`[data-detail="${node.id}"]`);
            const status = detail.querySelector('.pw-detail-state');
            status.textContent = STATUS[record.status] || record.status;
            status.className = `pw-detail-state pw-state-${record.status}`;
            detail.querySelector('.pw-detail-time').textContent = duration(record);
            detail.querySelector('.pw-detail-summary').textContent = record.summary || '等待阶段产物';
            detail.querySelector('.pw-detail-error').textContent = record.error || '';
            const imagePanel = detail.querySelector('.pw-detail-images');
            const sentImages = (record.attachment_ids || []).map(identity => (run.attachments || []).find(item => item.id === identity)).filter(Boolean);
            imagePanel.hidden = !sentImages.length;
            const imageSignature = sentImages.map(item => item.id).join('|');
            if (imagePanel.dataset.signature !== imageSignature) {
                imagePanel.dataset.signature = imageSignature;
                imagePanel.innerHTML = sentImages.map(item => `<figure><img src="${esc(attachmentUrl(item))}" alt="模型实际接收的参考图片"><figcaption>图片 ${(run.attachments || []).findIndex(entry => entry.id === item.id) + 1} · ${esc(item.filename)} · 模型输入副本</figcaption></figure>`).join('');
            }
            if (node.type === 'agent') detail.querySelector('.pw-detail-template').textContent = templateSnapshotText(node, record, run);
            detail.querySelector('.pw-detail-input').textContent = record.input || (node.type === 'input' ? run.description : '尚未执行');
            const stageData = record.stage_data && Object.keys(record.stage_data).length ? `\n\n【结构化阶段产物】\n${JSON.stringify(record.stage_data, null, 2)}` : '';
            detail.querySelector('.pw-detail-artifact').textContent = (record.artifact || record.raw_output || '尚未产生输出') + stageData;
            detail.querySelector('.pw-detail-events').innerHTML = run.events.filter(event => event.node_id === node.id).map(event => `<li><time>${esc(new Date(event.time).toLocaleTimeString('zh-CN'))}</time> ${esc(event.message)}</li>`).join('');
        });
        el('pw-run-status').textContent = STATUS[run.status] || run.status;
        el('pw-run-status').className = `pw-state pw-state-${run.status}`;
        el('pw-run-meta').textContent = `${run.definition.name} · 第 ${run.attempt_number || 1} 次执行 · ${formatTime(run.created_at)} · ${run.model.name} · ${run.model.provider}${run.source_run_id ? ` · 来源运行：${run.source_run_id}` : ''}${run.template_snapshot ? ` · 模板 v${run.template_snapshot.version}` : ''}`;
        el('pw-model-label').textContent = `本次模型：${run.model.name}`;
        el('pw-run-events').innerHTML = run.events.map(event => `<li><time>${esc(new Date(event.time).toLocaleTimeString('zh-CN'))}</time> ${esc(event.message)}</li>`).join('');
        const result = run.result || run.node_runs[run.definition.nodes.find(node => node.type === 'output').id]?.artifact || '';
        if (el('pw-result').value !== result) el('pw-result').value = result;
        const inherited = run.inherited_answers || [];
        el('pw-inherited-run').hidden = !inherited.length;
        el('pw-inherited-run-answers').innerHTML = inherited.map(answer => `<li>${esc(answer.question || answer.field_key)}：${esc(answer.answer)} <small>（来源运行：${esc(answer.source_run_id)}）</small></li>`).join('');
        const issues = run.unresolved_issues || [];
        const warning = el('pw-result-warning');
        warning.hidden = !issues.length;
        warning.className = `pw-result-warning ${run.can_apply === false ? 'pw-result-warning-blocked' : ''}`;
        warning.textContent = issues.length ? `${run.can_apply === false ? '存在未解决冲突，不能应用。' : '存在未定条件，应用前请核对。'} ${issues.map(issue => issue.message).join('；')}` : '';
        el('pw-copy-result').disabled = !result;
        el('pw-apply').disabled = run.status !== 'completed' || run.can_apply === false || !el('pw-target').value;
        el('pw-cancel').hidden = !running();
        el('pw-start').disabled = running();
        ['pw-default', 'pw-definitions', 'pw-name', 'pw-description', 'pw-reference', 'pw-save', 'pw-copy-definition', 'pw-workflow-template', 'pw-load-template', 'pw-shared-rules', 'pw-workflow-template-name', 'pw-save-template-set', 'pw-exit-rerun'].forEach(id => { el(id).disabled = running(); });
        el('pw-presets').querySelectorAll('button').forEach(button => { button.disabled = running(); button.draggable = !running(); });
        container.querySelectorAll('[data-prompt-node]').forEach(button => { button.disabled = running(); });
        renderConfig(); refreshCanvasStatuses();
        renderClarifications(run);
        renderRequirements(run);
        renderAttemptHistory(run);
        renderTemplateStatus(); renderRerunContext();
        if (sameRun) scrollParent.scrollTop = scrollTop;
        persistSoon();
    }

    async function history(reset = true) {
        const offset = reset ? 0 : state.historyItems.length;
        const result = await request(`/runs?limit=20&offset=${offset}`);
        state.historyItems = reset ? result.items : [...state.historyItems, ...result.items];
        el('pw-history-items').innerHTML = state.historyItems.length ? state.historyItems.map(item => `<button type="button" class="pw-history-item ${item.id === state.runId ? 'selected' : ''}" data-run="${esc(item.id)}"><strong>${esc(item.name)}</strong><span>${esc(item.description)}</span><small>${esc(formatTime(item.created_at))} · ${esc(STATUS[item.status] || item.status)}${item.source_run_id ? ' · 重跑记录' : ''}</small></button>`).join('') : '<p class="pw-empty">每次运行都会保留完整记录。</p>';
        el('pw-more-history').hidden = state.historyItems.length >= result.total;
        return result.items;
    }

    async function refreshTargets() {
        const result = await request('/targets');
        state.targets = result.items;
        const previous = el('pw-target').value;
        el('pw-target').innerHTML = '<option value="">选择应用到哪个任务</option>' + result.items.map((item, index) => `<option value="${index}" ${item.is_running || item.generating_ai_criteria ? 'disabled' : ''}>${esc(item.task_name)}${item.is_running ? '（运行中）' : item.generating_ai_criteria ? '（生成中）' : ''}</option>`).join('');
        el('pw-target').value = previous;
        el('pw-apply').disabled = state.run?.status !== 'completed' || state.run?.can_apply === false || !el('pw-target').value;
    }

    async function loadRun(identity) {
        const run = await request('/runs/' + identity);
        if (state.runId !== run.id) state.answerDrafts = {};
        state.run = run; state.runId = run.id; state.openNodes.clear(); state.answerDrafts = {};
        state.rerunSource = null;
        state.definition = clone(run.definition); state.definitionId = null; state.selected = null; state.problems = [];
        state.description = run.description; state.reference = run.reference_name || ''; state.attachments = clone(run.attachments || []); state.imageHint = run.image_hint || ''; state.requirementDrafts = clone(run.requirements || []); state.requirementDraftRunId = run.id;
        el('pw-description').value = run.description;
        el('pw-reference').value = run.reference_name || '';
        if (run.reference_name && !el('pw-reference').value) {
            const option = new Option(run.reference_name, run.reference_name);
            el('pw-reference').add(option); el('pw-reference').value = run.reference_name;
        }
        el('pw-image-hint').value = state.imageHint; renderAttachments();
        state.dirty = false; el('pw-save-status').textContent = '查看运行时的流程快照';
        displayDefinition(); renderProblems(); renderRun(); fit();
        startPolling();
    }

    function stopPolling() {
        state.pollGeneration++;
        if (state.timer) clearTimeout(state.timer);
        state.timer = null;
    }

    function deactivatePromptWorkflowView() {
        persistView();
        state.previewGeneration++;
        clearTimeout(previewTimer);
        state.viewVersion++;
        state.drag = null;
        state.nodeClick = null;
        state.connection = null;
        const dialog = el('pw-agent-prompt-dialog');
        if (dialog?.open) dialog.close();
    }

    function startPolling() {
        stopPolling();
        state.pollDelay = 1000;
        const generation = state.pollGeneration;
        async function poll() {
            if (generation !== state.pollGeneration || !running()) return;
            try {
                const result = await request(`/runs/${state.runId}?after_revision=${state.run.revision}`);
                if (generation !== state.pollGeneration) return;
                state.pollDelay = 1000;
                if (!result.unchanged) state.run = result;
                updateWorkflowBadge(state.run);
                if (active()) renderRun();
                if (!running()) {
                    if (active()) {
                        const completedNotice = state.run.can_apply === false ? '提示词草稿已生成，但存在未解冲突，不能应用。' : state.run.result_kind === 'draft' ? '提示词草稿已生成，含未定条件，请核对后再应用。' : '工作流完成，最终提示词已通过检查。';
                        notice(state.run.status === 'completed' ? completedNotice : state.run.error, state.run.status === 'completed' ? (state.run.can_apply === false ? 'error' : 'info') : 'error');
                        await history();
                    }
                    return;
                }
            } catch (error) {
                console.error('后台刷新提示词工作流状态失败:', error);
                state.pollDelay = Math.min(Math.max(state.pollDelay * 2, 1000), 30000);
                if (active()) notice(error.message + '，正在尝试恢复连接。', 'error');
            }
            if (generation === state.pollGeneration && running()) {
                if (state.run?.status === 'awaiting_input') state.pollDelay = Math.max(state.pollDelay, 5000);
                state.timer = setTimeout(poll, state.pollDelay);
            }
        }
        state.timer = setTimeout(poll, 1000);
    }

    async function save(asNew = false) {
        state.definition.reference_name = state.reference || null;
        const path = state.definitionId && !asNew ? '/definitions/' + state.definitionId : '/definitions';
        const saved = await request(path, { method: state.definitionId && !asNew ? 'PUT' : 'POST', body: JSON.stringify(state.definition) });
        state.definitionId = saved.id; state.dirty = false;
        state.definitions = (await request('/definitions')).items;
        definitionsOptions(); el('pw-save-status').textContent = '已保存'; notice('流程已保存。');
        persistSoon();
    }

    function collectTemplateSet() {
        const stages = {};
        state.definition.nodes.filter(node => node.type === 'agent').forEach(node => {
            const stage = promptStage(node);
            if (!['vision', 'requirements', 'rules', 'writer', 'reviewer'].includes(stage)) return;
            const entry = { instructions: node.instructions, prompt_template: node.prompt_template || defaultPromptPreset(stage).prompt_template };
            if (stages[stage] && JSON.stringify(stages[stage]) !== JSON.stringify(entry)) throw new Error('同一阶段存在不同指令，请统一后再保存整套模板。流程本身仍可独立保存。');
            stages[stage] = entry;
        });
        if (Object.keys(stages).length < 4) throw new Error('保存整套模板需要包含四个标准阶段；当前画布可继续作为独立流程保存。');
        const name = el('pw-workflow-template-name').value.trim() || state.definition.template_snapshot?.name;
        if (!name) throw new Error('请填写整套模板名称。');
        return { name, stages, shared_rules: state.definition.shared_rules, reference_name: state.reference || null };
    }

    async function saveTemplateSet(update = false) {
        const payload = collectTemplateSet(), previous = state.definition.template_snapshot;
        if (update) payload.version = previous.version;
        const saved = await request(update ? '/workflow-templates/' + previous.id : '/workflow-templates', { method: update ? 'PUT' : 'POST', body: JSON.stringify(payload) });
        state.definition.template_snapshot = clone(saved); state.definition.reference_mode = 'writer_only';
        state.workflowTemplates = (await request('/workflow-templates')).items;
        markDirty(); renderTemplateControls();
        notice(`整套模板“${saved.name}”已保存为 v${saved.version}。当前流程草稿已更新，请保存流程以便复用。`);
    }

    async function prepareRerun() {
        let run = state.run;
        if (!run || running()) return;
        if (state.dirty && !window.confirm('载入来源运行会替换当前未保存草稿，是否继续？')) return;
        run = await request('/runs/' + run.id);
        state.run = run;
        state.definition = clone(run.definition); state.definitionId = null; state.description = run.description; state.reference = run.reference_name;
        state.rerunSource = { id: run.id, revision: run.revision, created_at: run.created_at, model: run.model,
            answers: [...(run.inherited_answers || []), ...(run.answers || [])] };
        state.reference = run.reference_name || ''; state.attachments = clone(run.attachments || []); state.imageHint = run.image_hint || '';
        state.requirementDrafts = clone(run.requirements || []); state.requirementDraftRunId = run.id;
        el('pw-description').value = state.description; el('pw-reference').value = state.reference; el('pw-image-hint').value = state.imageHint; renderAttachments();
        markDirty(); displayDefinition();
        notice('已载入来源配置、图片和回答。可修改需求清单、参考图片或 Agent 指令，再重跑并保留来源记录。');
    }

    function safeAction(action) {
        return async event => {
            const button = event.currentTarget;
            if (button.dataset.busy) return;
            button.dataset.busy = '1';
            try { await action(event); } catch (error) {
                if (active()) {
                    notice(error.message, 'error');
                    if (error.problems?.length) { state.problems = error.problems; renderProblems(); renderCanvas(); }
                }
            } finally { delete button.dataset.busy; }
        };
    }

    async function startWorkflow() {
        const descriptionInput = el('pw-description');
        const referenceInput = el('pw-reference');
        if (descriptionInput) state.description = descriptionInput.value;
        if (referenceInput?.value) state.reference = referenceInput.value;

        if (!state.initialized) {
            notice('工作流尚未加载，正在重新连接…');
            await window.initializePromptWorkflowView();
            if (!state.initialized) return;
        }
        if (!state.description.trim() && !state.attachments.length) return notice('请填写购买需求或上传至少一张参考图片。', 'error');
        if (!await validate()) return;
        state.definition.reference_name = state.reference || null;
        const source = state.rerunSource;
        const run = await request(source ? `/runs/${source.id}/rerun` : '/runs', { method: 'POST', body: JSON.stringify(source ? {
            definition: state.definition, revision: source.revision, request_id: source.requestId || (source.requestId = crypto.randomUUID()),
            attachment_ids: state.attachments.map(item => item.id), image_hint: state.imageHint, requirement_overrides: state.requirementDrafts
        } : { definition: state.definition, description: state.description, reference_name: state.reference || null, attachment_ids: state.attachments.map(item => item.id), image_hint: state.imageHint }) });
        state.rerunSource = null;
        state.run = run; state.runId = run.id; state.openNodes.clear();
        renderRun(); startPolling(); await history(); notice('工作流已开始，各阶段会显示真实状态。');
    }

    async function submitAnswers() {
        const questions = state.run?.pending_questions || [];
        if (!questions.length || state.run.status !== 'awaiting_input' || state.submittingAnswers) return;
        const answers = questions.map(question => {
            const draft = answerDraftFor(question);
            return { question_id: question.id, answer_type: draft.answer_type, value: draft.answer_type === 'text' ? draft.value : '' };
        });
        if (answers.some(answer => answer.answer_type === 'text' ? !String(answer.value || '').trim() : !['unlimited', 'unknown'].includes(answer.answer_type))) {
            return notice('请先回答每一个问题，再继续工作流。', 'error');
        }
        const batchId = questions[0].batch_id;
        state.submittingAnswers = true;
        updateAnswerButton();
        try {
            const run = await request(`/runs/${state.runId}/answers`, { method: 'POST', body: JSON.stringify({ batch_id: batchId, revision: state.run.revision, answers }) });
            state.run = run;
            state.answerDrafts = {};
            state.answerBatchId = '';
            state.answerStep = 0;
            state.submittingAnswers = false;
            state.requirementDrafts = []; state.requirementDraftRunId = null;
            renderRun(); startPolling(); await history();
            notice(`第 ${run.clarification_rounds} 轮回答已记录，工作流将从需求解析阶段重新执行。`);
        } catch (error) {
            state.submittingAnswers = false;
            updateAnswerButton();
            const message = el('pw-clarification-message');
            if (message) message.textContent = error.message;
            throw error;
        }
    }

    async function cancelRun() {
        if (!state.runId || !running() || state.submittingAnswers) return;
        state.submittingAnswers = true;
        updateAnswerButton();
        try {
            state.run = await request(`/runs/${state.runId}/cancel`, { method: 'POST' });
            state.submittingAnswers = false;
            state.answerDrafts = {};
            state.answerBatchId = '';
            state.answerStep = 0;
            renderRun();
            await history();
            notice('工作流已取消；此前已完成的阶段记录仍可查看。');
        } catch (error) {
            state.submittingAnswers = false;
            updateAnswerButton();
            throw error;
        }
    }

    document.addEventListener('click', event => {
        const button = event.target?.closest?.('#pw-start');
        if (!button || button.dataset.busy) return;
        button.dataset.busy = '1';
        startWorkflow().catch(error => {
            console.error('启动提示词工作流失败:', error);
            if (active()) notice(error.message, 'error');
        }).finally(() => { delete button.dataset.busy; });
    });

    function bindActions(defaultDefinition) {
        el('pw-description').addEventListener('input', event => { state.description = event.target.value; persistSoon(); });
        el('pw-image-hint').addEventListener('input', event => { state.imageHint = event.target.value; persistSoon(); });
        el('pw-reference').addEventListener('change', event => { state.reference = event.target.value; state.definition.reference_name = state.reference || null; markDirty(); });
        el('pw-image-files').addEventListener('change', safeAction(event => uploadImages(event.target.files)));
        el('pw-image-drop').addEventListener('click', () => el('pw-image-files').click());
        el('pw-image-drop').addEventListener('keydown', event => { if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); el('pw-image-files').click(); } });
        el('pw-image-drop').addEventListener('dragover', event => event.preventDefault());
        el('pw-image-drop').addEventListener('drop', safeAction(event => { event.preventDefault(); return uploadImages(event.dataTransfer.files); }));
        el('pw-attachments').addEventListener('click', event => {
            const button = event.target.closest('[data-remove-attachment]');
            if (!button) return;
            if (running()) return notice('当前运行的图片已经冻结，请结束后再移出附件。', 'error');
            state.attachments = state.attachments.filter(item => item.id !== button.dataset.removeAttachment);
            renderAttachments(); persistSoon();
            notice('图片已从本次输入中移除；已引用它的运行历史仍保留附件证据。');
        });
        document.addEventListener('paste', event => {
            if (!active() || !event.clipboardData?.items) return;
            const images = Array.from(event.clipboardData.items).filter(item => item.type.startsWith('image/')).map((item, index) => {
                const blob = item.getAsFile();
                if (!blob) return null;
                return new File([blob], `clipboard-${Date.now()}-${index}.png`, { type: blob.type || 'image/png' });
            }).filter(Boolean);
            if (images.length) { event.preventDefault(); uploadImages(images).catch(error => notice(error.message, 'error')); }
        });
        el('pw-name').addEventListener('input', event => { state.definition.name = event.target.value; markDirty(); });
        el('pw-node-name').addEventListener('input', event => { const node = state.definition.nodes.find(item => item.id === state.selected); node.name = event.target.value; markDirty(); renderCanvas(); });
        el('pw-workflow-template').addEventListener('change', renderTemplateStatus);
        el('pw-load-template').addEventListener('click', safeAction(async () => {
            const identity = el('pw-workflow-template').value;
            if (!identity) return notice('请先选择一套工作流模板。', 'error');
            if (state.dirty && !window.confirm('载入套装会替换标准阶段提示词、共享规则和输出参考，保留画布编排。是否继续？')) return;
            const result = await request(`/workflow-templates/${identity}/load`, { method: 'POST', body: JSON.stringify({ definition: state.definition }) });
            state.definition = result.definition; state.reference = result.definition.reference_name || '';
            if (state.reference && !Array.from(el('pw-reference').options).some(option => option.value === state.reference)) el('pw-reference').add(new Option(state.reference, state.reference));
            el('pw-reference').value = state.reference;
            markDirty(); displayDefinition();
            notice(result.missing_stages.length ? `套装已载入；画布缺少 ${result.missing_stages.map(stage => defaultPromptPreset(stage).name).join('、')}，编排已保留。` : '整套模板已载入，可逐个编辑。');
        }));
        el('pw-shared-rules').addEventListener('input', event => { state.definition.shared_rules = event.target.value; markDirty(); });
        el('pw-save-template-set').addEventListener('click', safeAction(() => saveTemplateSet()));
        el('pw-update-template-set').addEventListener('click', safeAction(() => saveTemplateSet(true)));
        el('pw-delete-template-set').addEventListener('click', safeAction(async () => {
            const selected = state.workflowTemplates.find(item => item.id === el('pw-workflow-template').value);
            if (!selected || selected.is_builtin || !window.confirm(`删除个人模板“${selected.name}”？已有流程和运行快照仍保留。`)) return;
            await request(`/workflow-templates/${selected.id}?version=${selected.version}`, { method: 'DELETE' });
            state.workflowTemplates = (await request('/workflow-templates')).items;
            renderTemplateControls(); notice('模板已删除，当前流程和已有运行快照仍可查看。');
        }));
        el('pw-prepare-rerun').addEventListener('click', safeAction(prepareRerun));
        el('pw-exit-rerun').addEventListener('click', () => { state.rerunSource = null; renderRerunContext(); persistSoon(); notice('已退出重跑编辑，当前草稿可作为新需求流程运行。'); });
        el('pw-shared-panel').addEventListener('toggle', persistSoon);
        el('main-content').addEventListener('scroll', persistSoon, { passive: true });
        el('pw-edit-agent-prompt').addEventListener('click', () => openAgentPromptEditor(state.selected));
        el('pw-run-details').addEventListener('click', event => {
            const button = event.target.closest('[data-prompt-node]');
            if (!button || button.disabled) return;
            openAgentPromptEditor(button.dataset.promptNode);
        });
        el('pw-clarifications').addEventListener('change', event => {
            const select = event.target.closest('[data-answer-choice]');
            if (!select) return;
            const question = state.run?.pending_questions?.find(item => item.id === select.dataset.answerChoice);
            if (!question) return;
            const answer = state.answerDrafts[question.id] || { answer_type: '', value: '', selection: '' };
            const choice = select.value;
            const previousSelection = answer.selection;
            answer.selection = choice;
            if (choice.startsWith('option:')) {
                answer.answer_type = 'text'; answer.value = question.options[Number(choice.slice(7))] || '';
            } else if (choice === 'unlimited' || choice === 'unknown') {
                answer.answer_type = choice; answer.value = '';
            } else if (choice === 'custom') {
                answer.answer_type = 'text';
                if (previousSelection !== 'custom') answer.value = '';
            } else {
                answer.answer_type = ''; answer.value = '';
            }
            state.answerDrafts[question.id] = answer; persistSoon();
            const message = el('pw-clarification-message');
            if (message) message.textContent = '';
            const input = el(`pw-answer-text-${question.id}`);
            if (input) { input.hidden = choice !== 'custom'; input.value = answer.value || ''; if (choice === 'custom') input.focus(); }
            updateAnswerButton();
        });
        el('pw-clarifications').addEventListener('input', event => {
            const input = event.target.closest('[data-answer-text]');
            if (!input) return;
            const answer = state.answerDrafts[input.dataset.answerText] || { answer_type: 'text', value: '', selection: 'custom' };
            answer.answer_type = 'text'; answer.value = input.value; answer.selection = 'custom';
            state.answerDrafts[input.dataset.answerText] = answer;
            persistSoon();
            const message = el('pw-clarification-message');
            if (message) message.textContent = '';
            updateAnswerButton();
        });
        el('pw-clarifications').addEventListener('click', safeAction(event => {
            if (event.target.closest('[data-answer-back]')) {
                if (state.answerStep > 0 && !state.submittingAnswers) {
                    state.answerStep--;
                    persistSoon();
                    renderClarifications(state.run);
                    focusClarificationAnswer();
                }
                return;
            }
            if (event.target.closest('[data-answer-next]')) {
                const question = state.run?.pending_questions?.[state.answerStep];
                if (!question || !answerComplete(question) || state.submittingAnswers) return;
                state.answerStep++;
                persistSoon();
                renderClarifications(state.run);
                focusClarificationAnswer();
                return;
            }
            if (event.target.closest('#pw-submit-answers')) return submitAnswers();
            if (event.target.closest('#pw-cancel-workflow')) return cancelRun();
        }));
        const clarificationDialog = el('pw-clarification-dialog');
        if (!clarificationDialog.dataset.dismissalGuard) {
            clarificationDialog.dataset.dismissalGuard = '1';
            clarificationDialog.addEventListener('cancel', event => {
                event.preventDefault();
                const message = el('pw-clarification-message');
                if (message) message.textContent = '请按顺序回答问题后提交；如需退出，请选择“取消本次工作流”。';
            });
            clarificationDialog.addEventListener('click', event => {
                if (event.target !== clarificationDialog) return;
                const message = el('pw-clarification-message');
                if (message) message.textContent = '请按顺序回答问题后提交；如需退出，请选择“取消本次工作流”。';
            });
        }
        el('pw-requirement-list').addEventListener('input', event => {
            const id = event.target.dataset.reqName || event.target.dataset.reqValue;
            if (!id) return;
            const item = state.requirementDrafts.find(entry => entry.id === id);
            if (!item) return;
            if (event.target.dataset.reqName) item.name = event.target.value;
            else item.value = event.target.value;
            markRequirementEdited(item);
        });
        el('pw-requirement-list').addEventListener('change', event => {
            const id = event.target.dataset.reqImportance;
            if (!id) return;
            const item = state.requirementDrafts.find(entry => entry.id === id);
            if (item) { item.importance = event.target.value; markRequirementEdited(item); }
        });
        el('pw-requirement-list').addEventListener('click', event => {
            const button = event.target.closest('[data-remove-requirement]');
            if (!button) return;
            state.requirementDrafts = state.requirementDrafts.filter(item => item.id !== button.dataset.removeRequirement);
            const list = el('pw-requirement-list'); list.dataset.signature = '';
            renderRequirements(state.run); persistSoon();
        });
        el('pw-add-requirement').addEventListener('click', () => {
            const item = { id: 'manual-' + (crypto.randomUUID ? crypto.randomUUID() : Date.now()), name: '新条件', value: '', importance: 'preference', source: 'manual', source_refs: [], confirmation: 'confirmed' };
            state.requirementDrafts.push(item);
            const list = el('pw-requirement-list'); list.dataset.signature = '';
            renderRequirements(state.run); list.querySelector(`[data-req-name="${item.id}"]`)?.focus();
        });
        el('pw-rerun-requirements').addEventListener('click', safeAction(rerunRequirements));
        el('pw-agent-prompt-template').addEventListener('change', event => {
            const selected = event.target.value;
            let content = '';
            if (selected.startsWith('builtin:')) {
                const preset = defaultPromptPreset(state.promptEditor.stage);
                content = preset?.prompt_template || '';
                const node = state.definition.nodes.find(item => item.id === state.promptEditor.nodeId);
                if (node && preset) node.instructions = preset.instructions;
            } else if (selected === 'custom') {
                return;
            } else {
                content = promptTemplateById(selected)?.content || '';
                const instructions = promptTemplateById(selected)?.instructions;
                const node = state.definition.nodes.find(item => item.id === state.promptEditor.nodeId);
                if (node && instructions) node.instructions = instructions;
            }
            if (!content) return notice('无法读取所选 Agent 提示词模板。', 'error');
            state.promptEditor.sourceId = selected;
            state.promptEditor.draft = content;
            el('pw-agent-prompt-content').value = content;
            el('pw-agent-instructions').value = state.definition.nodes.find(item => item.id === state.promptEditor.nodeId).instructions;
            applyAgentPromptDraft();
            renderAgentPromptPreview();
            el('pw-agent-prompt-status').textContent = '模板已应用到当前流程草稿。';
        });
        el('pw-agent-prompt-content').addEventListener('input', event => {
            state.promptEditor.draft = event.target.value;
            state.promptEditor.sourceId = 'custom';
            el('pw-agent-prompt-template').value = 'custom';
            applyAgentPromptDraft();
            renderAgentPromptPreview();
            el('pw-agent-prompt-status').textContent = '修改已写入当前流程草稿，请保存流程以供后续运行。';
        });
        el('pw-agent-instructions').addEventListener('input', event => {
            const node = state.definition.nodes.find(item => item.id === state.promptEditor.nodeId);
            if (!node) return;
            node.instructions = event.target.value; markDirty(); renderAgentPromptPreview();
        });
        el('pw-agent-prompt-save-template').addEventListener('click', safeAction(async () => {
            const name = el('pw-agent-prompt-template-name').value.trim();
            if (!name) { el('pw-agent-prompt-status').textContent = '请先填写个人模板名称。'; return; }
            let saved;
            try {
                saved = await request('/agent-prompt-templates', {
                    method: 'POST',
                    body: JSON.stringify({ name, stage: state.promptEditor.stage, content: state.promptEditor.draft, instructions: state.definition.nodes.find(item => item.id === state.promptEditor.nodeId).instructions })
                });
            } catch (error) {
                el('pw-agent-prompt-status').textContent = error.message;
                throw error;
            }
            state.agentPromptTemplates.unshift(saved);
            state.promptEditor.sourceId = saved.id;
            applyAgentPromptDraft();
            renderAgentPromptTemplateOptions();
            el('pw-agent-prompt-template-name').value = '';
            el('pw-agent-prompt-status').textContent = `已保存个人模板“${saved.name}”，并选用于当前流程草稿。`;
        }));
        const closePromptDialog = () => { if (el('pw-agent-prompt-dialog').open) el('pw-agent-prompt-dialog').close(); persistSoon(); };
        el('pw-agent-prompt-close').addEventListener('click', closePromptDialog);
        el('pw-agent-prompt-done').addEventListener('click', closePromptDialog);
        el('pw-agent-prompt-dialog').addEventListener('click', event => { if (event.target === el('pw-agent-prompt-dialog')) closePromptDialog(); });
        el('pw-presets').addEventListener('click', event => { const preset = event.target.closest('[data-preset]'); if (preset) addPreset(preset.dataset.preset); });
        el('pw-presets').addEventListener('dragstart', event => { const preset = event.target.closest('[data-preset]'); if (preset) event.dataTransfer.setData('text/plain', preset.dataset.preset); });
        el('pw-save').addEventListener('click', safeAction(() => save()));
        el('pw-copy-definition').addEventListener('click', safeAction(() => save(true)));
        el('pw-default').addEventListener('click', () => {
            if (state.dirty && !window.confirm('恢复默认流程会替换尚未保存的编排，是否继续？')) return;
            state.definition = clone(defaultDefinition); state.reference = defaultDefinition.reference_name; state.rerunSource = null; el('pw-reference').value = state.reference;
            state.definitionId = null; state.selected = null; state.problems = []; markDirty(); displayDefinition(); fit();
        });
        el('pw-definitions').addEventListener('change', safeAction(async event => {
            if (!event.target.value) return;
            if (state.dirty && !window.confirm('打开保存的流程会替换尚未保存的编排，是否继续？')) { event.target.value = state.definitionId || ''; return; }
            const definition = state.definitions.find(item => item.id === event.target.value);
            state.definition = clone(definition); state.definitionId = definition.id; state.problems = []; state.dirty = false;
            state.reference = definition.reference_name || state.reference; state.rerunSource = null; el('pw-reference').value = state.reference;
            el('pw-save-status').textContent = '已保存'; displayDefinition(); renderProblems(); fit();
        }));
        el('pw-validate').addEventListener('click', safeAction(validate));
        el('pw-problems').addEventListener('click', event => { if (event.target.closest('[data-add-vision]')) return insertVisionAgent(); const button = event.target.closest('[data-problem]'); if (button) { const id = state.problems[Number(button.dataset.problem)].node_ids[0]; if (id) { selectNode(id); const node = state.definition.nodes.find(item => item.id === id); if (node) { const rect = el('pw-canvas').getBoundingClientRect(); state.pan = { x: rect.width / 2 - (node.position.x + WIDTH / 2) * state.scale, y: rect.height / 2 - (node.position.y + HEIGHT / 2) * state.scale }; transformCanvas(); } } } });
        el('pw-delete-node').addEventListener('click', deleteNode);
        el('pw-delete-edge').addEventListener('click', deleteEdge);
        el('pw-view-node').addEventListener('click', () => selectNode(state.selected, true));
        el('pw-connect-selected').addEventListener('click', () => { state.connection = { source: state.selected, start: { x: 0, y: 0 }, moved: false }; notice('点击下游节点，或选择其左端完成连接。'); });
        el('pw-fit').addEventListener('click', fit);
        el('pw-zoom-in').addEventListener('click', () => zoom(state.scale * 1.2));
        el('pw-zoom-out').addEventListener('click', () => zoom(state.scale / 1.2));
        el('pw-expand-all').addEventListener('click', () => el('pw-run-details').querySelectorAll('[data-detail]').forEach(detail => { detail.open = true; state.openNodes.add(detail.dataset.detail); }));
        el('pw-collapse-all').addEventListener('click', () => el('pw-run-details').querySelectorAll('[data-detail]').forEach(detail => { detail.open = false; state.openNodes.delete(detail.dataset.detail); }));
        el('pw-cancel').addEventListener('click', safeAction(cancelRun));
        el('pw-copy-result').addEventListener('click', safeAction(async () => {
            try { await navigator.clipboard.writeText(el('pw-result').value); notice('提示词已复制。'); } catch (error) { console.error('复制提示词失败:', error); el('pw-result').select(); notice('浏览器无法自动复制，已选中提示词，请使用复制快捷键。', 'error'); }
        }));
        el('pw-target').addEventListener('change', () => { el('pw-apply').disabled = state.run?.status !== 'completed' || state.run?.can_apply === false || !el('pw-target').value; });
        el('pw-refresh-targets').addEventListener('click', safeAction(refreshTargets));
        el('pw-apply').addEventListener('click', safeAction(async () => {
            const target = state.targets[Number(el('pw-target').value)];
            if (!target || state.run?.status !== 'completed' || state.run?.can_apply === false) return;
            const result = await request(`/runs/${state.runId}/apply`, { method: 'POST', body: JSON.stringify(target) });
            notice(result.history_saved && result.scheduler_refreshed ? `提示词已应用到“${target.task_name}”。` : `提示词已应用到“${target.task_name}”，但${!result.history_saved ? '应用历史保存失败' : '调度刷新失败'}，请检查运行日志。`, result.history_saved && result.scheduler_refreshed ? 'info' : 'error');
            await refreshTargets();
        }));
        el('pw-history-items').addEventListener('click', safeAction(async event => {
            const item = event.target.closest('[data-run]'); if (!item) return;
            if (running() && item.dataset.run !== state.runId) return notice('当前工作流仍在运行，结束或取消后再切换历史。', 'error');
            if (state.dirty && !window.confirm('查看历史会载入当时的流程快照，是否继续？')) return;
            await loadRun(item.dataset.run); await history();
        }));
        el('pw-more-history').addEventListener('click', safeAction(() => history(false)));
        bindCanvas();
    }

    window.deactivatePromptWorkflowView = deactivatePromptWorkflowView;
    window.initializePromptWorkflowView = async function () {
        deactivatePromptWorkflowView();
        stopPolling();
        state.initialized = false;
        const version = state.viewVersion;
        try {
            const [data, definitions] = await Promise.all([request('/presets'), request('/definitions')]);
            if (!active() || version !== state.viewVersion) return;
            state.presets = data.presets; state.agentPromptTemplates = data.agent_prompt_templates || []; state.definitions = definitions.items;
            state.workflowTemplates = data.workflow_templates || [];
            const key = 'prompt-workflow-view:' + data.view_scope;
            let cached = null;
            if (!state.cacheKey) cached = restoreView(key);
            else if (state.cacheKey !== key) {
                state.definition = null; state.definitionId = null; state.run = null; state.runId = null; state.rerunSource = null;
                state.description = ''; state.reference = ''; state.attachments = []; state.imageHint = ''; state.requirementDrafts = []; state.requirementDraftRunId = null; state.dirty = false; state.answerDrafts = {};
                state.openNodes.clear(); state.openAttempts.clear(); state.openTrace.clear(); cached = restoreView(key);
            }
            state.cacheKey = key;
            const hadDefinition = Boolean(state.definition);
            if (!state.definition) state.definition = clone(state.definitions[0] || data.default_definition);
            if (!state.description && !state.runId) state.reference = state.definition.reference_name || '';
            if (!state.definitionId && !state.dirty && !state.run) state.definitionId = state.definition.id || null;
            el('pw-presets').innerHTML = data.presets.map(preset => `<button type="button" data-preset="${esc(preset.key)}" draggable="true"><span>${esc(preset.name)}</span><small>＋ 添加</small></button>`).join('');
            el('pw-reference').innerHTML = '<option value="">不使用外部参考</option>' + data.templates.map(template => `<option value="${esc(template.name)}">${esc(template.name)}${template.is_default ? '（默认）' : ''}</option>`).join('');
            el('pw-reference').value = state.reference;
            if (!el('pw-reference').value && state.runId && state.reference) { el('pw-reference').add(new Option(state.reference, state.reference)); el('pw-reference').value = state.reference; }
            else if (!el('pw-reference').value) state.reference = el('pw-reference').value = '';
            el('pw-description').value = state.description;
            el('pw-image-hint').value = state.imageHint || ''; renderAttachments();
            displayDefinition(); bindActions(data.default_definition);
            el('prompt-workflow-section').dataset.initialized = '1';
            if (cached || hadDefinition) transformCanvas(); else fit();
            state.initialized = true;
            el('pw-save-status').textContent = state.dirty ? '有未保存修改' : state.definitionId ? '已保存' : '默认流程';
            const items = await history(); await refreshTargets();
            if (!active() || version !== state.viewVersion) return;
            if (state.runId) { state.run = await request('/runs/' + state.runId); if (state.rerunSource?.id === state.run.id) state.rerunSource.revision = state.run.revision; renderRun(); startPolling(); }
            else if (items[0] && ['queued', 'running', 'awaiting_input'].includes(items[0].status)) await loadRun(items[0].id);
            el('main-content').scrollTop = state.scrollTop;
            if (cached?.sharedOpen) el('pw-shared-panel').open = true;
            if (cached?.dialogOpen && state.promptEditor.nodeId && !running()) openAgentPromptEditor(state.promptEditor.nodeId);
        } catch (error) {
            if (active() && version === state.viewVersion) {
                if (!state.initialized) notice(`工作流初始化失败：${error.message}。点击“运行工作流”可重试。`, 'error');
                else notice(error.message, 'error');
            }
        }
    };
    window.addEventListener('pagehide', persistView);
    // 供原生 Node 验收使用，浏览器只暴露必要的页面生命周期入口。
    if (typeof module !== 'undefined' && module.exports) module.exports = { esc, edgePath, state, STATUS };
})();
