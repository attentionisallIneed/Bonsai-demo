// Load before Llama Chat so its API client sees the same fetch as the page.
(() => {
    const AUTO = 'qwen4-auto';
    const names = new Map([
        [AUTO, '自动选择'],
        ['qwen4-5070ti', 'RTX 5070 Ti'],
        ['qwen4-3060', 'RTX 3060'],
    ]);
    const storageKey = 'qwen4.gateway.route';
    let route = AUTO;
    try {
        const saved = localStorage.getItem(storageKey);
        if (names.has(saved)) route = saved;
    } catch { /* Private browsing can disable storage. */ }

    let lastNode, status, pageContext, polling = false;
    const send = window.fetch.bind(window);
    const chats = new Set(['/v1/chat/completions', '/v1/completions', '/completion', '/v1/responses', '/v1/messages']);
    const helpers = new Set(['/tokenize', '/detokenize', '/apply-template', '/v1/messages/count_tokens']);
    window.fetch = async (input, init) => {
        const request = input instanceof Request ? input : null;
        const url = new URL(request ? request.url : input, document.baseURI);
        if (url.origin !== location.origin) return send(input, init);
        const method = (init?.method || request?.method || 'GET').toUpperCase();
        // Mobile Llama Chat has its own model list. Keep it on the single
        // gateway model and expose hardware selection only in this picker.
        const metadata = method === 'GET' && ['/props', '/models', '/v1/models'].includes(url.pathname);
        const inference = method === 'POST' && (chats.has(url.pathname) || helpers.has(url.pathname));
        if (!metadata && !inference) return send(input, init);
        const headers = new Headers(init?.headers ?? request?.headers);
        headers.set('X-Qwen-Route', route);
        if (url.pathname === '/v1/models') {
            url.pathname = '/models';
            return send(url, request ? new Request(request, { ...init, headers }) : { ...init, headers });
        }
        const response = await send(input, { ...init, headers });
        if (metadata) {
            // Llama Chat caches the initial /props in memory. Do not reload a draft
            // or interrupt an active stream when a later selection changes the limit.
            if (response.ok && url.pathname === '/props' && !url.searchParams.has('model')) {
                response.clone().json().then(data => {
                    pageContext = data.default_generation_settings?.n_ctx;
                    render();
                }).catch(() => {});
            }
            return response;
        }
        const node = response.headers.get('X-Qwen-Node');
        if (response.ok && chats.has(url.pathname) && node !== AUTO && names.has(node)) {
            lastNode = node;
            render();
            if (route === AUTO && status?.preferred !== node) refresh();
        }
        return response; // Never read, clone or buffer the SSE stream.
    };

    const trigger = document.createElement('button');
    trigger.type = 'button';
    trigger.lang = 'zh-CN';
    trigger.id = 'qwen-node-picker';
    trigger.setAttribute('aria-haspopup', 'dialog');
    trigger.setAttribute('aria-controls', 'qwen-node-dialog');
    trigger.innerHTML = '<span></span><small></small><svg aria-hidden="true" viewBox="0 0 16 16"><path d="m4 6 4 4 4-4"/></svg>';
    const dialog = document.createElement('dialog');
    dialog.id = 'qwen-node-dialog';
    dialog.lang = 'zh-CN';
    dialog.setAttribute('aria-labelledby', 'qwen-node-title');
    dialog.innerHTML = `
        <header><h2 id="qwen-node-title">选择推理节点</h2><button type="button" aria-label="关闭">×</button></header>
        <p>下次请求生效。手动指定后不自动切换。</p>
        <div></div>
        <footer><b></b><em></em>速度为节点最近实测值。</footer>`;
    const buttons = new Map();
    for (const [id, title] of names) {
        const option = document.createElement('button');
        option.type = 'button';
        option.dataset.route = id;
        option.innerHTML = `<strong>${title}</strong><span></span><small></small>`;
        option.onclick = () => {
            route = id;
            try { localStorage.setItem(storageKey, route); } catch { /* Keep the in-memory choice. */ }
            render();
            dialog.close();
        };
        buttons.set(id, option);
        dialog.querySelector('div').append(option);
    }
    dialog.querySelector('header button').onclick = () => dialog.close();
    dialog.onclick = event => {
        if (event.target !== dialog) return;
        const box = dialog.getBoundingClientRect();
        if (event.clientX < box.left || event.clientX > box.right ||
            event.clientY < box.top || event.clientY > box.bottom) dialog.close();
    };
    trigger.onclick = () => {
        dialog.showModal();
        buttons.get(route).focus();
        refresh();
    };

    const node = id => status?.nodes.find(item => item?.id === id);
    const shortName = id => names.get(id)?.replace('RTX ', '');
    function contextLabel(size) {
        if (!Number.isSafeInteger(size) || size < 1) return '';
        return size % 1024 === 0 ? (size / 1024) + 'K' : size.toLocaleString() + ' tokens';
    }
    function details(info) {
        const limit = contextLabel(info?.n_ctx);
        const prefix = info?.online === false ? '上次 ' : '';
        const media = info?.vision === true ? '支持图文' : info?.vision === false ? '仅支持文本' : '';
        return [limit ? prefix + limit + ' 上下文' : '上下文未知', media].filter(Boolean).join(' · ');
    }
    function speed(id) {
        const tps = node(id)?.decode_tps;
        return Number.isFinite(tps) && tps > 0 ? tps.toFixed(1) + ' t/s' : '';
    }
    function render() {
        const preferred = node(status?.preferred)?.online ? status.preferred : null;
        for (const [id, button] of buttons) {
            const online = id === AUTO ? status && !!preferred : node(id)?.online;
            button.dataset.state = online == null ? 'unknown' : online ? 'online' : 'offline';
            button.setAttribute('aria-pressed', String(id === route));
            button.querySelector('span').textContent = online == null ? '状态未知'
                : !online ? (id === AUTO ? '暂无可用节点' : '离线')
                : id === AUTO ? '首选 ' + shortName(preferred) : ['在线', speed(id)].filter(Boolean).join(' · ');
            button.querySelector('small').textContent = id === AUTO
                ? '优先使用 5070 Ti，离线时切换到 3060' : details(node(id));
        }
        const current = route === AUTO ? preferred : route;
        const state = buttons.get(route).dataset.state;
        const size = node(current)?.n_ctx;
        const limit = state === 'online' ? contextLabel(size) : '';
        const stale = limit && contextLabel(pageContext) && size !== pageContext;
        let label = route === AUTO ? '自动' : names.get(route);
        if (route === AUTO && current && lastNode !== current) label += ' · ' + shortName(current);
        if (limit) label += ' · ' + limit;
        if (state === 'offline') label += ' · 离线';
        if (state === 'unknown') label += ' · 状态未知';
        trigger.dataset.state = state;
        trigger.dataset.route = route;
        trigger.querySelector('span').textContent = label;
        const recent = lastNode && route === AUTO ? ['最近 ' + shortName(lastNode), speed(lastNode)].filter(Boolean).join(' · ')
            : state === 'online' ? speed(current) : '';
        trigger.querySelector('small').textContent = recent;
        dialog.querySelector('footer b').textContent = lastNode ? '最近响应来自 ' + names.get(lastNode) : '';
        dialog.querySelector('footer em').textContent = stale
            ? `当前上限为 ${limit}。页面计数器可能仍显示 ${contextLabel(pageContext)}，保存草稿后刷新即可同步。` : '';
        trigger.title = ['选择推理节点', label, recent].filter(Boolean).join(' · ');
        trigger.setAttribute('aria-label', trigger.title);
    }

    async function refresh() {
        if (polling || document.hidden || !trigger.isConnected) return;
        polling = true;
        try {
            const response = await send('/gateway/status', { cache: 'no-store', signal: AbortSignal.timeout(5000) });
            const data = response.ok && await response.json();
            status = Array.isArray(data.nodes) ? data : null;
        } catch {
            status = null;
        } finally {
            polling = false;
            render();
        }
    }

    function mount() {
        // Svelte replaces the composer across conversations and breakpoints.
        if (trigger.isConnected) return;
        const area = document.querySelector('.conversation-chat-form [data-slot="input-area"]');
        if (!area) return;
        area.before(trigger);
        render();
        refresh();
    }
    document.addEventListener('DOMContentLoaded', () => {
        document.body.append(dialog);
        new MutationObserver(mount).observe(document.body, { childList: true, subtree: true });
        document.addEventListener('visibilitychange', refresh);
        setInterval(refresh, 15000);
        mount();
    });
})();
