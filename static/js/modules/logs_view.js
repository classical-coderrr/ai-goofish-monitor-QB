// 日志视图 - 增强版
var logsViewCleanup = null;

function deactivateLogsView() {
    const cleanup = logsViewCleanup;
    logsViewCleanup = null;
    if (cleanup) cleanup();
}

async function initializeLogsView() {
    deactivateLogsView();
    const logContainer = document.getElementById('log-content-container');
    if (!logContainer) return;
    const refreshBtn = document.getElementById('refresh-logs-btn');
    const autoRefreshCheckbox = document.getElementById('auto-refresh-logs-checkbox');
    const clearBtn = document.getElementById('clear-logs-btn');
    const taskFilter = document.getElementById('log-task-filter');
    const limitFilter = document.getElementById('log-display-limit');
    const fileSelector = document.getElementById('log-file-selector');
    const levelFilter = document.getElementById('log-level-filter');
    const exportBtn = document.getElementById('export-logs-btn');
    let currentLogSize = 0;
    let currentCursor = null;
    let revision = 0;
    let reading = false;
    let refreshPending = false;
    let backlogTimer = null;
    let needsTail = true;
    let hasRenderedContent = false;
    let lastRenderedLevel = '';
    let disposed = false;
    let ownInterval = null;
    let requestController = null;
    let lastActivityAt = Date.now();
    let initialized = false;
    const resumeGapMs = 30000;
    const displayNotice = document.getElementById('log-display-notice');
    const displayLimit = () => Math.min(1000, Math.max(1, parseInt(limitFilter ? limitFilter.value : 100) || 100));

    const stopPolling = () => {
        if (backlogTimer !== null) clearTimeout(backlogTimer);
        backlogTimer = null;
        if (ownInterval !== null) clearInterval(ownInterval);
        if (logRefreshInterval === ownInterval) logRefreshInterval = null;
        ownInterval = null;
    };
    const invalidateRead = () => {
        revision += 1;
        refreshPending = false;
        needsTail = true;
        currentCursor = null;
        currentLogSize = 0;
        if (requestController) requestController.abort();
    };
    const suspend = () => {
        stopPolling();
        invalidateRead();
    };
    const visible = () => !disposed && logContainer.isConnected !== false && !document.hidden;
    const resume = () => {
        if (!initialized || !visible()) return;
        autoRefreshHandler();
        if (autoRefreshCheckbox.checked) void updateLogs(true);
    };
    const visibilityChanged = () => document.hidden ? suspend() : resume();
    document.addEventListener('visibilitychange', visibilityChanged);
    window.addEventListener('pagehide', suspend);
    window.addEventListener('pageshow', resume);
    logsViewCleanup = () => {
        disposed = true;
        suspend();
        document.removeEventListener('visibilitychange', visibilityChanged);
        window.removeEventListener('pagehide', suspend);
        window.removeEventListener('pageshow', resume);
        logContainer.replaceChildren();
    };

    const isSeparatorLine = (line) => {
        const trimmed = line ? line.trim() : '';
        if (!trimmed) return false;
        return /^[-=]{6,}$/.test(trimmed);
    };

    const detectLogLevel = (line) => {
        if (!line) return '';
        if (isSeparatorLine(line)) {
            return 'separator';
        }
        const bracketMatch = line.match(/\[(DEBUG|INFO|WARNING|ERROR|CRITICAL)\]/i);
        if (bracketMatch && bracketMatch[1]) {
            return bracketMatch[1].toLowerCase();
        }
        const jsonMatch = line.match(/"level"\s*:\s*"(DEBUG|INFO|WARNING|ERROR|CRITICAL)"/i);
        if (jsonMatch && jsonMatch[1]) {
            return jsonMatch[1].toLowerCase();
        }
        const prefixMatch = line.match(/^\s*(LOG|WARN|WARNING|ERR|ERROR)\s*[:：]/i);
        if (prefixMatch && prefixMatch[1]) {
            const normalized = prefixMatch[1].toLowerCase();
            if (normalized === 'log') {
                return 'info';
            }
            if (normalized === 'warn' || normalized === 'warning') {
                return 'warning';
            }
            if (normalized === 'err' || normalized === 'error') {
                return 'error';
            }
        }
        if (/^\s*(->|→)/.test(line)) {
            return 'info';
        }
        if (/(失败|异常|错误|超时|无法|不可用|未找到)/.test(line)) {
            return 'error';
        }
        if (/(警告|注意|告警|风险)/.test(line)) {
            return 'warning';
        }
        if (/(提示|请在|请先|开始|结束|完成|加载|加入执行队列|发送成功|通知)/.test(line)) {
            return 'info';
        }
        return '';
    };

    const appendLogLines = (rawText, replace = false) => {
        if (replace || !hasRenderedContent) {
            logContainer.replaceChildren();
            lastRenderedLevel = '';
        }
        if (!rawText) return;
        const rawLines = rawText.split('\n');
        let previousLevel = lastRenderedLevel;
        const oldHeight = logContainer.scrollHeight;
        const oldTop = logContainer.scrollTop;
        for (const line of rawLines) {
            const detectedLevel = detectLogLevel(line);
            let effectiveLevel = detectedLevel;
            if (!effectiveLevel && previousLevel && previousLevel !== 'separator') {
                effectiveLevel = previousLevel;
            }
            if (detectedLevel && detectedLevel !== 'separator') {
                previousLevel = detectedLevel;
            }
            const levelClass = effectiveLevel ? ` log-level-${effectiveLevel}` : '';
            const node = document.createElement('span');
            node.className = `log-line${levelClass}`;
            node.style.display = 'block';
            node.style.minHeight = '1em';
            node.textContent = line;
            logContainer.appendChild(node);
        }
        const limit = displayLimit();
        const appendedHeight = logContainer.scrollHeight;
        while (logContainer.childElementCount > limit) {
            logContainer.firstElementChild.remove();
        }
        // 淘汰上方节点时保持当前阅读位置；底部跟随仍由请求前的判断决定。
        const removedHeight = Math.max(0, appendedHeight - logContainer.scrollHeight);
        if (oldHeight && removedHeight) logContainer.scrollTop = Math.max(0, oldTop - removedHeight);
        lastRenderedLevel = previousLevel;
        hasRenderedContent = true;
        if (displayNotice) displayNotice.textContent = `仅显示最近 ${limit} 条，异常原文可导出查看。`;
    };

    const updateLogs = async (isFullRefresh = false) => {
        if (!visible()) return;
        // 标签页节流或电脑休眠可能没有触发隐藏事件，长时间未读取也重新取最近记录。
        if (Date.now() - lastActivityAt > resumeGapMs) {
            isFullRefresh = true;
            if (requestController) requestController.abort();
        }
        lastActivityAt = Date.now();
        if (displayNotice) displayNotice.textContent = `仅显示最近 ${displayLimit()} 条，异常原文可导出查看。`;
        if (isFullRefresh) {
            revision += 1;
            refreshPending = true;
            needsTail = true;
            currentCursor = null;
            currentLogSize = 0;
            if (backlogTimer) clearTimeout(backlogTimer);
        }
        if (reading) return;
        reading = true;
        isFullRefresh = refreshPending || needsTail;
        refreshPending = false;
        const requestRevision = revision;
        const controller = new AbortController();
        requestController = controller;
        try {
        // 对于增量更新，在添加新内容之前检查用户是否在底部。
        const shouldAutoScroll = isFullRefresh || (logContainer.scrollHeight - logContainer.clientHeight <= logContainer.scrollTop + 5);
        const selectedTaskName = taskFilter ? taskFilter.value : '';
        const selectedFile = fileSelector ? fileSelector.value : 'fetcher';
        const selectedLevel = levelFilter ? levelFilter.value : '';

        if (isFullRefresh) {
            currentLogSize = 0;
            logContainer.textContent = '正在加载...';
            hasRenderedContent = false;
            lastRenderedLevel = '';
        }

        const logData = await fetchLogs(
            currentLogSize,
            selectedTaskName,
            parseInt(limitFilter ? limitFilter.value : 100),
            selectedFile,
            selectedLevel,
            currentCursor,
            isFullRefresh,
            controller.signal
        );

        if (requestRevision !== revision || !visible() || controller.signal.aborted) return;
        if (Date.now() - lastActivityAt > resumeGapMs) {
            lastActivityAt = Date.now();
            invalidateRead();
            refreshPending = true;
            return;
        }
        if (logData.failed) {
            Notification.error(logData.new_content.trim());
            return;
        }
        if (logData.reset_reason) {
            const reasons = {
                cleared: '日志已被清空，正在读取新记录。',
                truncated: '日志文件已截断或改写，正在从头继续读取。',
                history_unavailable: '部分历史日志已不在轮转保留范围内，正在读取仍保留的记录。',
                auto_pruned: '正常过程日志已自动清理，正在重新加载最近记录。'
            };
            Notification.info(reasons[logData.reset_reason] || '日志读取范围已变化。');
            if (logData.reset_reason === 'auto_pruned') {
                revision += 1;
                refreshPending = true;
                needsTail = true;
                currentCursor = null;
                currentLogSize = 0;
                return;
            }
        }

        if (isFullRefresh) {
            // 如果日志为空，显示消息而不是空白屏幕。
            if (logData.new_content) {
                appendLogLines(logData.new_content, true);
            } else {
                logContainer.textContent = '日志为空，等待内容...';
                hasRenderedContent = false;
                lastRenderedLevel = '';
            }
        } else if (logData.new_content) {
            // 如果它正在显示空消息，替换它。
            appendLogLines(logData.new_content);
        }
        currentLogSize = logData.new_pos;
        currentCursor = logData.next_cursor;
        needsTail = false;
        lastActivityAt = Date.now();

        // 如果是完全刷新或用户已经在底部，则滚动到底部。
        if (shouldAutoScroll) {
            logContainer.scrollTop = logContainer.scrollHeight;
        }
        if (logData.has_more && autoRefreshCheckbox.checked) {
            backlogTimer = setTimeout(() => { backlogTimer = null; return updateLogs(false); }, 50);
        }
        } catch (error) {
            console.error('更新日志失败:', error);
        } finally {
            if (requestController === controller) requestController = null;
            reading = false;
            if (refreshPending && visible()) void updateLogs(false);
        }
    };

    // 条数筛选器change事件
    if (limitFilter) {
        limitFilter.addEventListener('change', () => updateLogs(true));
    }

    // 文件选择器change事件
    if (fileSelector) {
        fileSelector.addEventListener('change', () => updateLogs(true));
    }

    // 日志等级筛选器change事件
    if (levelFilter) {
        levelFilter.addEventListener('change', () => updateLogs(true));
    }

    // 导出日志包按钮
    if (exportBtn) {
        exportBtn.addEventListener('click', async () => {
            exportBtn.disabled = true;
            exportBtn.textContent = '⏳ 导出中...';
            try {
                const result = await exportLogs();
                if (result) {
                    Notification.success('日志导出成功');
                }
            } catch (e) {
                Notification.error('导出失败: ' + e.message);
            } finally {
                exportBtn.disabled = false;
                exportBtn.textContent = '📦 导出';
            }
        });
    }

    clearBtn.addEventListener('click', async () => {
        const selectedFile = fileSelector ? fileSelector.value : 'fetcher';
        const fileNames = {
            'fetcher': '运行日志',
            'system': '系统日志',
            'error': '错误日志',
            'dewu_diagnostic': '得物诊断日志',
            'detail': '详细日志'
        };
        const confirmResult = await Notification.confirm(`你确定要清空${fileNames[selectedFile] || selectedFile}吗？此操作不可恢复。`);
        if (confirmResult.isConfirmed) {
            const clearResult = await clearLogs(selectedFile);
            if (clearResult) {
                await updateLogs(true);
                Notification.info('日志已清空。');
            }
        }
    });

    // 用唯一任务名称填充任务筛选器的函数
    async function populateTaskFilter() {
        if (!taskFilter) return;

        // 从服务器获取所有任务
        const tasks = await fetchTasks();
        if (disposed || logContainer.isConnected === false) return;

        if (tasks && tasks.length > 0) {
            // 获取唯一任务名称
            const uniqueTaskNames = [...new Set(tasks.map(task => task.task_name))].sort();

            // 保存当前选中的值
            const currentValue = taskFilter.value;

            // 清除除第一个选项外的所有现有选项 ("所有任务")
            taskFilter.innerHTML = '<option value="">所有任务</option>';

            // 添加系统选项
            const systemOption = document.createElement('option');
            systemOption.value = '系统';
            systemOption.textContent = '系统通知';
            if (systemOption.value === currentValue) {
                systemOption.selected = true;
            }
            taskFilter.appendChild(systemOption);

            // 添加新选项
            uniqueTaskNames.forEach(taskName => {
                const option = document.createElement('option');
                option.value = taskName;
                option.textContent = taskName;

                // 恢复当前选择
                if (option.value === currentValue) {
                    option.selected = true;
                }

                taskFilter.appendChild(option);
            });
        }
    }

    // 添加任务筛选器变化事件监听器
    if (taskFilter) {
        taskFilter.addEventListener('change', () => updateLogs(true));
    }

    // 初始化日志视图时填充任务筛选器
    await populateTaskFilter();
    if (disposed || logContainer.isConnected === false) return;

    // 点击刷新按钮时也填充任务筛选器
    refreshBtn.addEventListener('click', async () => {
        const refresh = updateLogs(true);
        await populateTaskFilter();
        await refresh;
    });

    const autoRefreshHandler = () => {
        stopPolling();
        if (visible() && autoRefreshCheckbox.checked) {
            ownInterval = setInterval(() => updateLogs(false), 1000);
            logRefreshInterval = ownInterval;
        }
    };

    autoRefreshCheckbox.addEventListener('change', autoRefreshHandler);

    // 默认启用自动刷新
    initialized = true;
    autoRefreshCheckbox.checked = true;
    autoRefreshHandler();
    await updateLogs(true);
}
