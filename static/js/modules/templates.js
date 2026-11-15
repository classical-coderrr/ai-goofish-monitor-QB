// --- 各部分的模板 ---
var templates = {
    'excel-tasks': () => `
            <section id="excel-tasks-section" class="content-section">
                <div class="section-header"><h2>Excel任务</h2></div>
                <div id="workflow-delivery-panel" class="dify-delivery-panel" aria-live="polite">
                    <p class="form-hint">正在加载筛选进度与 Excel 报表...</p>
                </div>
            </section>`,
    tasks: () => `
            <section id="tasks-section" class="content-section">
                <div class="section-header">
                    <h2>任务管理</h2>
                    <div class="task-header-actions">
                        <button id="open-monitor-browsers-btn" type="button" class="control-button" disabled
                            title="打开所有运行任务的独立查看窗口，后台继续采集">开启浏览器</button>
                        <button id="add-task-btn" type="button" class="control-button primary-btn">➕ 创建新任务</button>
                    </div>
                </div>
                <div id="tasks-table-container">
                    <p>正在加载任务列表...</p>
                </div>
            </section>`,
    results: () => `
            <section id="results-section" class="content-section">
                <div class="section-header">
                    <h2>结果查看</h2>
                    <div class="cleaning-toolbar"><a href="#product-cleaning" class="control-button">商品清理</a></div>
                </div>
                <div class="results-filter-bar">
                    <div class="results-filter-primary">
                        <div class="filter-group results-file-group">
                            <div class="filter-label">结果文件</div>
                            <select id="result-file-selector">
                                <option value="">正在加载...</option>
                            </select>
                        </div>
                        <div class="filter-group results-manual-group">
                            <div class="filter-label">工作流结果</div>
                            <select id="workflow-results-view"><option value="active">待处理 / 待复核</option><option value="archived">已归档</option><option value="all">全部历史</option></select>
                        </div>
                        <div class="filter-group results-manual-group">
                            <div class="filter-label">手动筛选</div>
                            <input type="text" id="manual-keyword-filter" class="results-manual-input" placeholder="输入关键词筛选">
                        </div>
                        <div class="filter-group results-refresh-group">
                            <div class="filter-label">刷新</div>
                            <button id="refresh-results-btn" class="control-button results-refresh-btn">🔄 刷新</button>
                        </div>
                        <div class="filter-group hidden" id="dedup-history-controls">
                            <div class="filter-label">去重历史</div>
                            <input id="reprocess-item-id" class="results-manual-input" inputmode="numeric" placeholder="输入商品 ID 重新处理" aria-label="要重新处理的商品 ID">
                            <button id="reprocess-item-id-btn" class="control-button warning-btn">重新处理</button>
                            <button id="reset-dedup-history-btn" class="control-button warning-btn">重置全部</button>
                        </div>
                        <div class="filter-group results-select-group">
                            <div class="filter-label">操作模式</div>
                            <button id="enter-selection-mode-btn" class="control-button results-select-btn">☑ 选择</button>
                        </div>
                        <div class="selection-mode-panel hidden" id="selection-mode-panel">
                            <div class="filter-group results-select-group">
                                <div class="results-select-controls">
                                    <button id="toggle-results-selection" class="control-button results-select-btn">全选</button>
                                    <span id="selection-count-badge" class="selection-count-badge hidden">0/0</span>
                                </div>
                            </div>
                            <div class="filter-group">
                                <div class="results-batch-actions">
                                    <button id="feedback-trusted-btn" class="control-button success-btn" disabled>👍 批量可信</button>
                                    <button id="feedback-untrusted-btn" class="control-button warning-btn" disabled>👎 批量不可信</button>
                                    <button id="reprocess-results-btn" class="control-button warning-btn hidden" disabled>重新处理选中商品</button>
                                    <button id="delete-results-btn" class="control-button danger-btn" disabled>🗑️ 删除结果</button>
                                </div>
                            </div>
                        </div>
                        <div class="results-filter-switches">
                            <div class="filter-group compact">
                                <div class="filter-label">仅看AI推荐</div>
                                <label class="switch">
                                    <input type="checkbox" id="recommended-only-checkbox">
                                    <span class="slider round"></span>
                                </label>
                            </div>
                            <div class="filter-group compact">
                                <div class="filter-label">高级筛选</div>
                                <label class="switch">
                                    <input type="checkbox" id="toggle-advanced-filters" aria-expanded="false">
                                    <span class="slider round"></span>
                                </label>
                            </div>
                            <div class="filter-group compact">
                                <div class="filter-label">得物比较</div>
                                <button type="button" id="toggle-dewu-filter" class="control-button" aria-expanded="false">差价筛选</button>
                            </div>
                        </div>
                    </div>
                    <form id="dewu-filter-panel" class="dewu-filter-panel" hidden>
                        <div class="dewu-auto-control">
                            <label for="dewu-auto-calculate">自动计算差价</label>
                            <label class="switch"><input id="dewu-auto-calculate" type="checkbox" disabled aria-label="自动计算差价"><span class="slider round"></span></label>
                            <span>关闭后暂停自动比较，保留已有结果和手动更新；正在进行的一次比较会完成。</span>
                        </div>
                        <label>最低差价（元）<input id="dewu-min-profit" type="number" min="0" step="0.01" required placeholder="例如 100.00"></label>
                        <fieldset><legend>参考销量（至少选择一项，最低销量留空则不限制）</legend>
                            <div class="dewu-period"><label><input type="checkbox" name="dewu-days" value="7" checked>7 天</label><label class="dewu-sales-label" for="dewu-min-sales-7">至少<input id="dewu-min-sales-7" type="number" min="0" step="1" inputmode="numeric" placeholder="不限制">单</label></div>
                            <div class="dewu-period"><label><input type="checkbox" name="dewu-days" value="30">30 天</label><label class="dewu-sales-label" for="dewu-min-sales-30">至少<input id="dewu-min-sales-30" type="number" min="0" step="1" inputmode="numeric" placeholder="不限制" disabled>单</label></div>
                            <div class="dewu-period"><label><input type="checkbox" name="dewu-days" value="60">60 天</label><label class="dewu-sales-label" for="dewu-min-sales-60">至少<input id="dewu-min-sales-60" type="number" min="0" step="1" inputmode="numeric" placeholder="不限制" disabled>单</label></div>
                        </fieldset>
                        <button class="control-button primary-btn" type="submit">应用筛选</button>
                        <button class="control-button" type="button" id="cancel-dewu-filter">取消筛选</button>
                        <button class="control-button" type="button" id="refresh-dewu-range" hidden>更新当前筛选范围</button>
                    </form>
                    <p id="dewu-results-status" class="dewu-status" role="status" aria-live="polite"></p>
                    <div class="results-filter-secondary" id="advanced-filters-panel">
                        <div class="filter-group">
                            <div class="filter-label">任务名称</div>
                            <select id="task-name-filter">
                                <option value="all">所有任务</option>
                            </select>
                        </div>
                        <div class="filter-group">
                            <div class="filter-label">关键词</div>
                            <select id="keyword-filter">
                                <option value="all">所有关键词</option>
                            </select>
                        </div>
                        <div class="filter-group">
                            <div class="filter-label">AI标准</div>
                            <select id="ai-criteria-filter">
                                <option value="all">所有AI标准</option>
                            </select>
                        </div>
                        <div class="filter-group">
                            <div class="filter-label">排序字段</div>
                            <select id="sort-by-selector">
                                <option value="crawl_time">按浏览时间</option>
                                <option value="publish_time">按发布时间</option>
                                <option value="price">按价格</option>
                            </select>
                        </div>
                        <div class="filter-group">
                            <div class="filter-label">排序方式</div>
                            <select id="sort-order-selector">
                                <option value="desc">降序</option>
                                <option value="asc">升序</option>
                            </select>
                        </div>
                    </div>
                </div>
                <div id="results-grid-container">
                    <p>请先选择一个结果文件。</p>
                </div>
            </section>`,
    'article-recognition': () => `
            <section id="article-recognition-section" class="content-section">
                <div class="section-header"><h2>识别货号</h2></div>
                <div class="results-filter-bar article-recognition-toolbar">
                    <div class="filter-group"><label for="article-task-filter">任务</label><select id="article-task-filter"><option value="">所有任务</option></select></div>
                    <div class="filter-group"><label for="article-status-filter">识别状态</label><select id="article-status-filter">
                        <option value="">全部状态</option><option value="queued">等待识别</option><option value="running">识别中</option>
                        <option value="found">已识别</option><option value="candidate">候选待核对</option><option value="not_found">搜索不到结果</option>
                        <option value="timeout">识别超时</option><option value="image_error">图片不可用</option>
                        <option value="config_error">模型配置错误</option><option value="error">识别失败</option>
                    </select></div>
                    <div class="filter-group"><label for="article-model-select">识别模型</label><select id="article-model-select"><option value="">跟随监控默认模型</option></select></div>
                    <button id="article-model-add" class="control-button">新增模型配置</button>
                    <button id="article-refresh" class="control-button">刷新</button>
                </div>
                <p class="article-card-time">Codex CLI 模型支持联网核对商品资料；OpenAI 兼容接口继续使用图片识别。</p>
                <form id="article-model-form" class="article-model-form hidden">
                    <h3>新增识别模型配置</h3>
                    <div class="article-model-fields">
                        <label>配置名称<input name="name" maxlength="100" required></label>
                        <label>调用方式<select name="provider"><option value="openai_compatible">OpenAI 兼容接口</option><option value="codex">Codex CLI</option></select></label>
                        <label>模型名称<input name="model" maxlength="100" required></label>
                        <label class="article-api-field">服务地址<input name="api_base_url" placeholder="https://..." type="url"></label>
                        <label class="article-api-field">API Key<input name="api_key" type="password" autocomplete="new-password"></label>
                    </div>
                    <div class="article-model-actions"><button type="submit" class="control-button primary-btn">保存并选用</button><button type="button" id="article-model-cancel" class="control-button">取消</button></div>
                </form>
                <p id="article-message" role="status"></p>
                <div id="article-grid" class="results-grid"></div>
                <div class="article-pagination"><button id="article-prev" class="control-button">上一页</button><span id="article-page-label"></span><button id="article-next" class="control-button">下一页</button></div>
            </section>`,
    logs: () => `
            <section id="logs-section" class="content-section">
                <div class="section-header">
                    <h2>运行日志</h2>
                    <div class="log-controls">
                        <div class="filter-group">
                            <label for="auto-refresh-logs-checkbox">
                                <div class="switch">
                                    <input type="checkbox" id="auto-refresh-logs-checkbox" checked>
                                    <span class="slider round"></span>
                                </div>
                                自动刷新
                            </label>
                        </div>
                        <div class="filter-group">
                            <select id="log-file-selector" title="选择日志文件">
                                <option value="fetcher" selected>运行日志</option>
                                <option value="system">系统日志</option>
                                <option value="error">错误日志</option>
                                <option value="dewu_diagnostic">得物诊断日志</option>
                                <option value="detail">详细日志</option>
                            </select>
                        </div>
                        <div class="filter-group">
                            <select id="log-level-filter" title="日志等级">
                                <option value="">所有等级</option>
                                <option value="DEBUG">DEBUG</option>
                                <option value="INFO">INFO</option>
                                <option value="WARNING">WARNING</option>
                                <option value="ERROR">ERROR</option>
                                <option value="CRITICAL">CRITICAL</option>
                            </select>
                        </div>
                        <div class="filter-group">
                            <select id="log-task-filter">
                                <option value="">所有任务</option>
                            </select>
                        </div>
                        <div class="filter-group">
                            <select id="log-display-limit">
                                <option value="100" selected>100条</option>
                                <option value="200">200条</option>
                                <option value="500">500条</option>
                                <option value="1000">1000条</option>
                            </select>
                        </div>
                        <div class="filter-group">
                            <button id="refresh-logs-btn" class="control-button">🔄 刷新</button>
                        </div>
                        <div class="filter-group">
                            <button id="export-logs-btn" class="control-button" style="background-color: #1890ff; border-color: #1890ff; color: white;" title="导出日志">📦 导出</button>
                        </div>
                        <div class="filter-group">
                            <button id="clear-logs-btn" class="control-button danger-btn">🗑️ 清空</button>
                        </div>
                    </div>
                </div>
                <div id="log-display-notice">仅显示最近 100 条，异常原文可导出查看。</div>
                <pre id="log-content-container">正在加载日志...</pre>
            </section>`,
    notifications: () => `
            <section id="notifications-section" class="content-section">
                <div class="section-header">
                    <h2>通知配置</h2>
                </div>
                <div class="settings-card">
                    <div id="notification-settings-container">
                        <p>正在加载通知配置...</p>
                    </div>
                </div>
            </section>`,
    settings: () => `
            <section id="settings-section" class="content-section">
                <h2>系统设置</h2>
                <div class="settings-tabs" role="tablist" aria-label="系统设置分组">
                    <button type="button" class="settings-tab active" data-tab="settings-tab-ai" role="tab" aria-controls="settings-tab-ai" aria-selected="true">AI模型配置</button>
                    <button type="button" class="settings-tab" data-tab="settings-tab-proxy" role="tab" aria-controls="settings-tab-proxy" aria-selected="false">代理设置</button>
                    <button type="button" class="settings-tab" data-tab="settings-tab-generic" role="tab" aria-controls="settings-tab-generic" aria-selected="false">通用配置</button>
                </div>
                <div class="settings-tab-panel active" id="settings-tab-ai" data-tab="settings-tab-ai" role="tabpanel">
                    <div class="settings-card">
                        <h3>系统状态检查</h3>
                        <div id="system-status-container"><p>正在加载状态...</p></div>
                    </div>
                    <div id="ai-settings-panel"></div>
                </div>
                <div class="settings-tab-panel" id="settings-tab-proxy" data-tab="settings-tab-proxy" role="tabpanel" hidden>
                    <div id="proxy-settings-panel"></div>
                </div>
                <div class="settings-tab-panel" id="settings-tab-generic" data-tab="settings-tab-generic" role="tabpanel" hidden>
                    <div id="generic-settings-panel"></div>
                </div>
            </section>`,
    'model-management': () => `
            <section id="model-management-section" class="content-section">
                <h2>模型管理</h2>
                <div class="settings-tabs" role="tablist" aria-label="模型管理分组">
                    <button type="button" class="settings-tab active" data-tab="settings-tab-prompt" role="tab" aria-controls="settings-tab-prompt" aria-selected="true">Prompt 管理</button>
                    <button type="button" class="settings-tab" data-tab="settings-tab-bayes" role="tab" aria-controls="settings-tab-bayes" aria-selected="false">Bayes 管理</button>
                </div>
                <div class="settings-tab-panel active" id="settings-tab-prompt" data-tab="settings-tab-prompt" role="tabpanel">
                    <div class="settings-card">
                        <h3>Prompt 管理</h3>
                        <div class="prompt-manager">
                            <div class="prompt-list-container">
                                <label for="prompt-selector">选择要编辑的 Prompt:</label>
                                <select id="prompt-selector"><option>加载中...</option></select>
                            </div>
                            <div class="prompt-editor-container">
                                <textarea id="prompt-editor" spellcheck="false" disabled placeholder="请先从上方选择一个 Prompt 文件进行编辑..."></textarea>
                                <button id="save-prompt-btn" class="control-button primary-btn" disabled>保存更改</button>
                            </div>
                        </div>
                    </div>
                </div>
                <div class="settings-tab-panel" id="settings-tab-bayes" data-tab="settings-tab-bayes" role="tabpanel" hidden>
                    <div id="bayes-visual-manager-container">
                        <div class="bayes-toolbar">
                            <div class="bayes-version-selector">
                                <label for="bayes-version-select">版本:</label>
                                <select id="bayes-version-select">
                                    <option value="bayes_v1" selected>bayes_v1</option>
                                </select>
                            </div>
                            <div class="bayes-actions">
                                <button id="bayes-copy-btn" class="control-button success-btn">复制</button>
                                <button id="bayes-delete-btn" class="control-button danger-btn">删除</button>
                                <button id="bayes-reset-btn" class="control-button outline-dark-btn">重置</button>
                                <button id="bayes-save-btn" class="control-button primary-btn">保存</button>
                            </div>
                        </div>
                        <div id="bayes-cards-container">
                            <!-- 卡片将由 bayes_visual_manager.js 动态生成 -->
                        </div>
                    </div>
                </div>
            </section>`,
    scheduled: () => `
            <section id="scheduled-section" class="content-section">
                <div class="section-header">
                    <h2>定时任务</h2>
                    <button id="refresh-scheduled-btn" class="control-button" style="background-color: #52c41a; border-color: #52c41a; color: white;">🔄 刷新</button>
                </div>
                <div id="scheduled-table-container">
                    <p>正在加载定时任务...</p>
                </div>
            </section>`,
    accounts: () => `
            <section id="accounts-section" class="content-section">
                <div class="section-header">
                    <h2>闲鱼账号管理</h2>
                    <div class="header-buttons" style="justify-content: flex-end;">
                        <button id="cleanup-expired-accounts-btn" class="control-button" style="background-color: #ff4d4f; border-color: #ff4d4f; color: white;">🧹 批量清空失效账号</button>
                        <button id="import-from-login-btn" class="control-button" style="background-color: #52c41a; border-color: #52c41a; color: white;">🚀 自动获取账号</button>
                        <button id="add-account-btn" class="control-button primary-btn">✏️ 手动添加账号</button>
                    </div>
                </div>
                <div id="accounts-table-container">
                    <p>正在加载账号列表...</p>
                </div>
            </section>`,
    'user-data': () => `
            <section id="user-data-section" class="content-section">
                <div class="section-header">
                    <h2>用户数据</h2>
                </div>
                <div id="users-table-container">
                    <p>正在加载...</p>
                </div>
            </section>`,
    'profile': () => `
            <section id="profile-section" class="content-section">
                <div class="section-header">
                    <h2>个人信息</h2>
                </div>
                <div id="profile-content-container" class="profile-page-container">
                    <p>正在加载个人信息...</p>
                </div>
            </section>`
};
