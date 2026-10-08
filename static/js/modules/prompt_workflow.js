// 提示词工作流：原生 SVG 编排、真实运行状态与按节点折叠查看。
(function () {
    'use strict';
    const API = '/api/prompt-workflows';
    const STATUS = { pending: '等待', queued: '排队中', running: '运行中', completed: '已完成', failed: '失败', cancelled: '已取消', interrupted: '已中断' };
    const WIDTH = 224, HEIGHT = 108;
    const state = { definition: null, definitionId: null, presets: [], definitions: [], run: null, runId: null, selected: null, selectedEdge: null, timer: null, pollGeneration: 0, pollDelay: 1000, viewVersion: 0, scale: 1, pan: { x: 30, y: 30 }, drag: null, nodeClick: null, connection: null, problems: [], targets: [], description: '', reference: 'base_prompt.txt', dirty: false, initialized: false, openNodes: new Set(), historyItems: [] };
    const clone = value => JSON.parse(JSON.stringify(value));
    const esc = value => String(value ?? '').replace(/[&<>"']/g, char => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[char]));
    const el = id => document.getElementById(id);
    const active = () => Boolean(el('prompt-workflow-section'));
    const running = () => state.run && ['queued', 'running'].includes(state.run.status);

    async function request(path, options = {}) {
        try {
            const response = await fetch(API + path, { ...options, headers: { 'Content-Type': 'application/json', ...(options.headers || {}) } });
            const payload = await response.json();
            if (!response.ok) {
                const detail = payload.detail;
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
            <div class="pw-input-area">
                <div class="pw-demand"><label for="pw-description">购买需求</label><textarea id="pw-description" maxlength="30000" rows="3" placeholder="例如：寻找全新带红色吊牌和红色绳子的 Mardi 卫衣，图片必须能核实两个细节。"></textarea></div>
                <div class="pw-source"><label for="pw-reference">参考模板</label><select id="pw-reference" aria-label="参考模板"></select><p>每个 Agent 使用相同的需求与参考模板</p><div class="pw-run-actions"><button id="pw-start" type="button" class="control-button primary-btn">运行工作流</button><button id="pw-cancel" type="button" class="control-button" hidden>取消运行</button></div></div>
            </div>
            <div class="pw-toolbar"><label class="pw-name-label">流程名称<input id="pw-name" maxlength="120" aria-label="流程名称"></label><select id="pw-definitions" aria-label="打开已保存的流程"><option value="">已保存的流程</option></select><button id="pw-save" class="control-button" type="button">保存流程</button><button id="pw-copy-definition" class="control-button" type="button">另存为新流程</button><button id="pw-default" class="control-button" type="button">恢复默认流程</button><span id="pw-save-status" class="pw-muted"></span></div>
            <div class="pw-editor">
                <div class="pw-library"><h3>Agent 模块</h3><div id="pw-presets"></div><p>拖入画布或点击添加。节点右端连接下游左端，可分支或汇合。</p></div>
                <div class="pw-canvas-column"><div class="pw-canvas-toolbar"><span>流程画布</span><div><button id="pw-validate" type="button">检查连接</button><button id="pw-delete-edge" type="button" disabled>删除连线</button><button id="pw-zoom-out" type="button" aria-label="缩小">−</button><span id="pw-zoom-label">100%</span><button id="pw-zoom-in" type="button" aria-label="放大">＋</button><button id="pw-fit" type="button">适应画布</button></div></div><div id="pw-canvas" tabindex="0" role="region" aria-label="工作流画布，拖动节点，空白处平移，使用方向键移动选中节点"><svg id="pw-svg" role="img" aria-label="工作流节点与连线"><defs><marker id="pw-arrow" markerWidth="8" markerHeight="8" refX="7" refY="4" orient="auto"><path d="M0,0 L8,4 L0,8" fill="currentColor"></path></marker></defs><g id="pw-world"><g id="pw-edges"></g><g id="pw-nodes"></g><path id="pw-connecting" hidden></path></g></svg></div><div id="pw-problems" class="pw-problems" aria-live="polite"></div></div>
                <div class="pw-config"><h3>节点配置</h3><p id="pw-config-empty" class="pw-muted">选择一个节点查看或修改。</p><div id="pw-config-fields" hidden><label for="pw-node-name">名称</label><input id="pw-node-name" maxlength="120"><label for="pw-node-instructions">Agent 指令</label><textarea id="pw-node-instructions" rows="10" maxlength="30000"></textarea><p id="pw-node-info" class="pw-muted"></p><div class="pw-config-actions"><button id="pw-connect-selected" type="button" class="control-button">连接到下游</button><button id="pw-delete-node" type="button" class="control-button">删除 Agent</button><button id="pw-view-node" type="button" class="control-button">查看运行详情</button></div></div></div>
            </div>
            <div class="pw-runtime-heading"><h3>运行过程 <span id="pw-run-status" class="pw-state">尚未运行</span></h3><div><button id="pw-expand-all" type="button" class="control-button">全部展开</button><button id="pw-collapse-all" type="button" class="control-button">全部收起</button></div></div>
            <p id="pw-run-meta" class="pw-muted">运行后，各节点将显示实际状态、耗时与阶段产物。</p>
            <div id="pw-run-details" class="pw-run-details"><p class="pw-empty">填写购买需求，连接好各 Agent，然后运行工作流。</p></div>
            <details class="pw-event-log"><summary>工作流事件记录</summary><ol id="pw-run-events"></ol></details>
            <div class="pw-bottom"><section class="pw-result"><div class="pw-result-heading"><h3>最终提示词</h3><button id="pw-copy-result" type="button" class="control-button" disabled>复制提示词</button></div><textarea id="pw-result" readonly rows="10" placeholder="通过检查的提示词会显示在这里"></textarea><div class="pw-apply"><select id="pw-target" aria-label="选择应用的任务"><option value="">选择应用到哪个任务</option></select><button id="pw-refresh-targets" class="control-button" type="button">刷新任务</button><button id="pw-apply" class="control-button primary-btn" type="button" disabled>应用到任务</button></div><p class="pw-muted">应用会更新所选任务的购买需求和分析标准。</p></section><section class="pw-history"><h3>运行历史</h3><div id="pw-history-items"></div><button id="pw-more-history" type="button" class="control-button" hidden>加载更多</button></section></div>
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
    }

    function displayDefinition() {
        el('pw-name').value = state.definition.name;
        state.selected = state.definition.nodes.some(node => node.id === state.selected) ? state.selected : null;
        state.selectedEdge = null;
        renderCanvas();
        renderConfig();
        definitionsOptions();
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
        el('pw-node-instructions').value = node.instructions;
        el('pw-node-name').disabled = running();
        el('pw-node-instructions').disabled = running() || node.type !== 'agent';
        el('pw-node-instructions').hidden = node.type !== 'agent';
        el('pw-node-instructions').previousElementSibling.hidden = node.type !== 'agent';
        el('pw-delete-node').hidden = node.type !== 'agent';
        el('pw-delete-node').disabled = running();
        el('pw-connect-selected').hidden = node.type === 'output';
        el('pw-connect-selected').disabled = running();
        el('pw-view-node').disabled = !state.run?.node_runs[node.id];
        const parents = state.definition.edges.filter(edge => edge.target === node.id).map(edge => state.definition.nodes.find(item => item.id === edge.source)?.name || '未知节点');
        el('pw-node-info').textContent = node.type === 'agent' ? `等待所有上游完成：${parents.join('、') || '尚未连接'}。使用当前默认模型。` : node.type === 'input' ? '输入与模板在运行时冻结。' : '提取唯一上游产物，检查权重和输出字段。';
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
        state.definition.nodes.push({ id: identity, type: 'agent', name: preset.name, instructions: preset.instructions, position: pos });
        state.selected = identity;
        markDirty();
        renderCanvas();
        renderConfig();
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
        el('pw-problems').innerHTML = state.problems.map((problem, index) => `<button type="button" data-problem="${index}">${esc(problem.message)}</button>`).join('');
    }

    async function validate() {
        const result = await request('/validate', { method: 'POST', body: JSON.stringify(state.definition) });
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
        const isRunning = Boolean(run && ['queued', 'running'].includes(run.status));
        badge.textContent = isRunning ? '1' : '0';
        badge.classList.toggle('nav-count-muted', !isRunning);
        badge.setAttribute('aria-label', isRunning ? '提示词生成工作流正在运行' : '当前没有运行中的提示词工作流');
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
            container.innerHTML = run.definition.nodes.map(node => `<details class="pw-detail" data-detail="${esc(node.id)}" ${state.openNodes.has(node.id) ? 'open' : ''}><summary><span class="pw-detail-name">${esc(node.name)}</span><span class="pw-detail-state"></span><span class="pw-detail-time"></span></summary><div class="pw-detail-content"><p class="pw-detail-summary"></p><p class="pw-detail-error"></p><details><summary>实际输入</summary><pre class="pw-detail-input"></pre></details><details><summary>阶段产物</summary><pre class="pw-detail-artifact"></pre></details><ol class="pw-detail-events"></ol></div></details>`).join('');
            container.querySelectorAll('[data-detail]').forEach(detail => detail.addEventListener('toggle', () => {
                if (detail.open) state.openNodes.add(detail.dataset.detail); else state.openNodes.delete(detail.dataset.detail);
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
            detail.querySelector('.pw-detail-input').textContent = record.input || (node.type === 'input' ? run.description : '尚未执行');
            detail.querySelector('.pw-detail-artifact').textContent = record.artifact || record.raw_output || '尚未产生输出';
            detail.querySelector('.pw-detail-events').innerHTML = run.events.filter(event => event.node_id === node.id).map(event => `<li><time>${esc(new Date(event.time).toLocaleTimeString('zh-CN'))}</time> ${esc(event.message)}</li>`).join('');
        });
        el('pw-run-status').textContent = STATUS[run.status] || run.status;
        el('pw-run-status').className = `pw-state pw-state-${run.status}`;
        el('pw-run-meta').textContent = `${run.definition.name} · ${formatTime(run.created_at)} · ${run.model.name} · ${run.model.provider}`;
        el('pw-model-label').textContent = `本次模型：${run.model.name}`;
        el('pw-run-events').innerHTML = run.events.map(event => `<li><time>${esc(new Date(event.time).toLocaleTimeString('zh-CN'))}</time> ${esc(event.message)}</li>`).join('');
        const result = run.result || run.node_runs[run.definition.nodes.find(node => node.type === 'output').id]?.artifact || '';
        if (el('pw-result').value !== result) el('pw-result').value = result;
        el('pw-copy-result').disabled = !result;
        el('pw-apply').disabled = run.status !== 'completed' || !el('pw-target').value;
        el('pw-cancel').hidden = !running();
        el('pw-start').disabled = running();
        ['pw-default', 'pw-definitions', 'pw-name', 'pw-description', 'pw-reference', 'pw-save', 'pw-copy-definition'].forEach(id => { el(id).disabled = running(); });
        el('pw-presets').querySelectorAll('button').forEach(button => { button.disabled = running(); button.draggable = !running(); });
        renderConfig(); refreshCanvasStatuses();
        if (sameRun) scrollParent.scrollTop = scrollTop;
    }

    async function history(reset = true) {
        const offset = reset ? 0 : state.historyItems.length;
        const result = await request(`/runs?limit=20&offset=${offset}`);
        state.historyItems = reset ? result.items : [...state.historyItems, ...result.items];
        el('pw-history-items').innerHTML = state.historyItems.length ? state.historyItems.map(item => `<button type="button" class="pw-history-item ${item.id === state.runId ? 'selected' : ''}" data-run="${esc(item.id)}"><strong>${esc(item.name)}</strong><span>${esc(item.description)}</span><small>${esc(formatTime(item.created_at))} · ${esc(STATUS[item.status] || item.status)}</small></button>`).join('') : '<p class="pw-empty">每次运行都会保留完整记录。</p>';
        el('pw-more-history').hidden = state.historyItems.length >= result.total;
        return result.items;
    }

    async function refreshTargets() {
        const result = await request('/targets');
        state.targets = result.items;
        const previous = el('pw-target').value;
        el('pw-target').innerHTML = '<option value="">选择应用到哪个任务</option>' + result.items.map((item, index) => `<option value="${index}" ${item.is_running || item.generating_ai_criteria ? 'disabled' : ''}>${esc(item.task_name)}${item.is_running ? '（运行中）' : item.generating_ai_criteria ? '（生成中）' : ''}</option>`).join('');
        el('pw-target').value = previous;
        el('pw-apply').disabled = state.run?.status !== 'completed' || !el('pw-target').value;
    }

    async function loadRun(identity) {
        const run = await request('/runs/' + identity);
        state.run = run; state.runId = run.id; state.openNodes.clear();
        state.definition = clone(run.definition); state.definitionId = null; state.selected = null; state.problems = [];
        state.description = run.description; state.reference = run.reference_name;
        el('pw-description').value = run.description;
        el('pw-reference').value = run.reference_name;
        if (!el('pw-reference').value) {
            const option = new Option(run.reference_name, run.reference_name);
            el('pw-reference').add(option); el('pw-reference').value = run.reference_name;
        }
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
        state.viewVersion++;
        state.drag = null;
        state.nodeClick = null;
        state.connection = null;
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
                        notice(state.run.status === 'completed' ? '工作流完成，最终提示词已通过检查。' : state.run.error, state.run.status === 'completed' ? 'info' : 'error');
                        await history();
                    }
                    return;
                }
            } catch (error) {
                console.error('后台刷新提示词工作流状态失败:', error);
                state.pollDelay = Math.min(Math.max(state.pollDelay * 2, 1000), 30000);
                if (active()) notice(error.message + '，正在尝试恢复连接。', 'error');
            }
            if (generation === state.pollGeneration && running()) state.timer = setTimeout(poll, state.pollDelay);
        }
        state.timer = setTimeout(poll, 1000);
    }

    async function save(asNew = false) {
        const path = state.definitionId && !asNew ? '/definitions/' + state.definitionId : '/definitions';
        const saved = await request(path, { method: state.definitionId && !asNew ? 'PUT' : 'POST', body: JSON.stringify(state.definition) });
        state.definitionId = saved.id; state.dirty = false;
        state.definitions = (await request('/definitions')).items;
        definitionsOptions(); el('pw-save-status').textContent = '已保存'; notice('流程已保存。');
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
        if (!state.description.trim()) return notice('请先填写购买需求。', 'error');
        if (!await validate()) return;
        const run = await request('/runs', { method: 'POST', body: JSON.stringify({ definition: state.definition, description: state.description, reference_name: state.reference }) });
        state.run = run; state.runId = run.id; state.openNodes.clear();
        renderRun(); startPolling(); await history(); notice('工作流已开始，各阶段会显示真实状态。');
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
        el('pw-description').addEventListener('input', event => { state.description = event.target.value; });
        el('pw-reference').addEventListener('change', event => { state.reference = event.target.value; });
        el('pw-name').addEventListener('input', event => { state.definition.name = event.target.value; markDirty(); });
        el('pw-node-name').addEventListener('input', event => { const node = state.definition.nodes.find(item => item.id === state.selected); node.name = event.target.value; markDirty(); renderCanvas(); });
        el('pw-node-instructions').addEventListener('input', event => { state.definition.nodes.find(item => item.id === state.selected).instructions = event.target.value; markDirty(); });
        el('pw-presets').addEventListener('click', event => { const preset = event.target.closest('[data-preset]'); if (preset) addPreset(preset.dataset.preset); });
        el('pw-presets').addEventListener('dragstart', event => { const preset = event.target.closest('[data-preset]'); if (preset) event.dataTransfer.setData('text/plain', preset.dataset.preset); });
        el('pw-save').addEventListener('click', safeAction(() => save()));
        el('pw-copy-definition').addEventListener('click', safeAction(() => save(true)));
        el('pw-default').addEventListener('click', () => {
            if (state.dirty && !window.confirm('恢复默认流程会替换尚未保存的编排，是否继续？')) return;
            state.definition = clone(defaultDefinition); state.definitionId = null; state.selected = null; state.problems = []; markDirty(); displayDefinition(); fit();
        });
        el('pw-definitions').addEventListener('change', safeAction(async event => {
            if (!event.target.value) return;
            if (state.dirty && !window.confirm('打开保存的流程会替换尚未保存的编排，是否继续？')) { event.target.value = state.definitionId || ''; return; }
            const definition = state.definitions.find(item => item.id === event.target.value);
            state.definition = clone(definition); state.definitionId = definition.id; state.problems = []; state.dirty = false;
            el('pw-save-status').textContent = '已保存'; displayDefinition(); renderProblems(); fit();
        }));
        el('pw-validate').addEventListener('click', safeAction(validate));
        el('pw-problems').addEventListener('click', event => { const button = event.target.closest('[data-problem]'); if (button) { const id = state.problems[Number(button.dataset.problem)].node_ids[0]; if (id) { selectNode(id); const node = state.definition.nodes.find(item => item.id === id); const rect = el('pw-canvas').getBoundingClientRect(); state.pan = { x: rect.width / 2 - (node.position.x + WIDTH / 2) * state.scale, y: rect.height / 2 - (node.position.y + HEIGHT / 2) * state.scale }; transformCanvas(); } } });
        el('pw-delete-node').addEventListener('click', deleteNode);
        el('pw-delete-edge').addEventListener('click', deleteEdge);
        el('pw-view-node').addEventListener('click', () => selectNode(state.selected, true));
        el('pw-connect-selected').addEventListener('click', () => { state.connection = { source: state.selected, start: { x: 0, y: 0 }, moved: false }; notice('点击下游节点，或选择其左端完成连接。'); });
        el('pw-fit').addEventListener('click', fit);
        el('pw-zoom-in').addEventListener('click', () => zoom(state.scale * 1.2));
        el('pw-zoom-out').addEventListener('click', () => zoom(state.scale / 1.2));
        el('pw-expand-all').addEventListener('click', () => el('pw-run-details').querySelectorAll('[data-detail]').forEach(detail => { detail.open = true; state.openNodes.add(detail.dataset.detail); }));
        el('pw-collapse-all').addEventListener('click', () => el('pw-run-details').querySelectorAll('[data-detail]').forEach(detail => { detail.open = false; state.openNodes.delete(detail.dataset.detail); }));
        el('pw-cancel').addEventListener('click', safeAction(async () => { state.run = await request(`/runs/${state.runId}/cancel`, { method: 'POST' }); renderRun(); await history(); notice('运行已取消，已完成的阶段产物保留。'); }));
        el('pw-copy-result').addEventListener('click', safeAction(async () => {
            try { await navigator.clipboard.writeText(el('pw-result').value); notice('提示词已复制。'); } catch (error) { console.error('复制提示词失败:', error); el('pw-result').select(); notice('浏览器无法自动复制，已选中提示词，请使用复制快捷键。', 'error'); }
        }));
        el('pw-target').addEventListener('change', () => { el('pw-apply').disabled = state.run?.status !== 'completed' || !el('pw-target').value; });
        el('pw-refresh-targets').addEventListener('click', safeAction(refreshTargets));
        el('pw-apply').addEventListener('click', safeAction(async () => {
            const target = state.targets[Number(el('pw-target').value)];
            if (!target || state.run?.status !== 'completed') return;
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
            state.presets = data.presets; state.definitions = definitions.items;
            if (!state.definition) state.definition = clone(state.definitions[0] || data.default_definition);
            if (!state.definitionId && !state.dirty && !state.run) state.definitionId = state.definition.id || null;
            el('pw-presets').innerHTML = data.presets.map(preset => `<button type="button" data-preset="${esc(preset.key)}" draggable="true"><span>${esc(preset.name)}</span><small>＋ 添加</small></button>`).join('');
            el('pw-reference').innerHTML = data.templates.map(template => `<option value="${esc(template.name)}">${esc(template.name)}${template.is_default ? '（默认）' : ''}</option>`).join('');
            el('pw-reference').value = state.reference;
            if (!el('pw-reference').value) state.reference = el('pw-reference').value = data.templates[0]?.name || '';
            el('pw-description').value = state.description;
            displayDefinition(); bindActions(data.default_definition); fit();
            state.initialized = true;
            el('pw-save-status').textContent = state.dirty ? '有未保存修改' : state.definitionId ? '已保存' : '默认流程';
            const items = await history(); await refreshTargets();
            if (!active() || version !== state.viewVersion) return;
            if (state.runId) { state.run = await request('/runs/' + state.runId); renderRun(); startPolling(); }
            else if (items[0] && ['queued', 'running'].includes(items[0].status)) await loadRun(items[0].id);
        } catch (error) {
            if (active() && version === state.viewVersion) {
                if (!state.initialized) notice(`工作流初始化失败：${error.message}。点击“运行工作流”可重试。`, 'error');
                else notice(error.message, 'error');
            }
        }
    };
    // 供原生 Node 验收使用，浏览器只暴露必要的页面生命周期入口。
    if (typeof module !== 'undefined' && module.exports) module.exports = { esc, edgePath, state, STATUS };
})();
