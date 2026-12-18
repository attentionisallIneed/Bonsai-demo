// Llama Chat b13098. Wait until the app has initialized its stores before importing them.
const toolbar = '[data-slot="input-area"] :is(.mr-auto,.order-first).gap-2';
const block = /【Skill · ([^】\n]+)】\n([\s\S]*?)\n【\/Skill】/u;
const reserved = /【(?:Skill · |\/Skill】)/u;

function systemState({ chat, conversations, settings }) {
    const id = conversations.activeConversation?.id;
    const text = id
        ? conversations.activeMessages.find(m => m.role === 'system' && m.type !== 'root')?.content
        : chat.pendingSystemMessage ?? settings.config.systemMessage;
    const raw = (text ?? '').trim();
    const match = raw.match(block);
    return { id, raw, name: match?.[1] ?? '', prompt: match?.[2] ?? '' };
}

function compose(raw, skill) {
    const base = raw.replace(block, '').trim();
    if (reserved.test(base)) throw new Error('请先检查系统消息中的 Skill 标记，避免覆盖你的修改。');
    if (!skill) return base;
    if (!skill.prompt.trim() || reserved.test(skill.prompt)) {
        throw new Error('文件为空或包含保留的 Skill 标记。');
    }
    return [base, '【Skill · ' + skill.name + '】\n' + skill.prompt.trim() + '\n【/Skill】']
        .filter(Boolean).join('\n\n');
}

async function apply(stores, previous, skill) {
    const { chat } = stores;
    const current = systemState(stores);
    if (current.id !== previous.id || current.raw !== previous.raw) {
        throw new Error('对话已变更，请重新打开 Skill。');
    }
    if (chat.isLoading || chat.isStreaming() || chat.isEditing()) {
        throw new Error('请先完成本轮回复或编辑。');
    }
    const next = compose(current.raw, skill);
    if (next === current.raw) return;
    if (!next) {
        await chat.removeSystemPrompt();
    } else if (!current.id) {
        await chat.saveSystemPrompt(next);
    } else {
        // Keep the temporary edit ID private to the native save. The message component
        // otherwise consumes it to open the manual editor before the save completes.
        await chat.saveSystemPrompt.call({ addSystemPrompt: chat.addSystemPrompt }, next);
    }
    const saved = systemState(stores);
    if (current.id !== saved.id || (next ? saved.raw !== next : saved.name)) {
        throw new Error('未能保存系统消息，请刷新后重试。');
    }
}

async function catalog(settings, signal) {
    const key = settings.config.apiKey?.trim();
    if (!key) throw new Error('请先用 API Key 登录。');
    const response = await fetch('/api/chat-skills', {
        headers: { Authorization: 'Bearer ' + key },
        mode: 'same-origin', redirect: 'error', cache: 'no-store', signal
    });
    if (response.status === 401 || response.status === 403) throw new Error('请检查 API Key 后重试。');
    if (!response.ok) throw new Error('暂时无法读取 Skill 列表，请稍后重试。');
    return response.json();
}

function localSkill(text, filename) {
    const prompt = text.trim();
    const front = prompt.match(/^---\r?\n([\s\S]*?)\r?\n---(?:\r?\n|$)/)?.[1];
    const id = front?.match(/^name:[ \t]*["']?([-\p{L}\p{N}_.]+)["']?[ \t]*\r?$/mu)?.[1];
    const name = (id || filename.replace(/\.md$/i, '')).replace(/[^\p{L}\p{N}_.-]/gu, '-').slice(0, 64);
    return { name: name || 'local', prompt };
}

function picker(stores) {
    const dialog = document.createElement('dialog');
    dialog.id = 'chat-skills-dialog';
    dialog.lang = 'zh-CN';
    dialog.setAttribute('aria-labelledby', 'chat-skills-heading');
    dialog.innerHTML = '<header><h2 id="chat-skills-heading">选择 Skill</h2>' +
        '<button aria-label="关闭" type="button" autofocus>×</button></header>' +
        '<p>作为系统提示词，仅用于当前对话。</p>' +
        '<div class="skill-list"></div><p class="skill-status" role="status"></p>' +
        '<footer><button type="button">从本机选择 .md 文件</button>' +
        '<input type="file" accept=".md,text/markdown,text/plain" hidden>' +
        '<p>内容会发给模型，随对话保存，不加入共享列表。</p></footer>';
    document.body.append(dialog);
    const list = dialog.querySelector('.skill-list');
    const status = dialog.querySelector('.skill-status');
    const file = dialog.querySelector('input');
    const chooseFile = dialog.querySelector('footer button');
    let start, controller, saving = false;
    dialog.querySelector('header button').onclick = () => dialog.close();
    dialog.oncancel = event => { if (saving) event.preventDefault(); };
    dialog.onclick = event => {
        if (event.target === dialog && !saving) {
            const { left, top, right, bottom } = dialog.getBoundingClientRect();
            if (event.clientX < left || event.clientX > right || event.clientY < top || event.clientY > bottom) {
                dialog.close();
            }
        }
    };
    dialog.onclose = () => {
        controller.abort();
        list.replaceChildren();
        file.value = '';
        start = null;
    };

    async function select(skill) {
        if (saving || !dialog.open) return;
        saving = true;
        dialog.setAttribute('aria-busy', 'true');
        try {
            await apply(stores, start, skill);
            dialog.close();
            refresh();
        } catch (error) {
            status.textContent = error.message;
        } finally {
            saving = false;
            dialog.removeAttribute('aria-busy');
        }
    }

    function addRow(skill, label, subtitle) {
        const row = document.createElement('button');
        row.type = 'button';
        row.dataset.skillName = skill?.name ?? '';
        const selected = skill ? skill.name === start.name && skill.prompt === start.prompt : !start.name;
        row.setAttribute('aria-pressed', String(selected));
        const title = document.createElement('strong');
        const note = document.createElement('small');
        title.textContent = label;
        note.textContent = subtitle;
        row.append(title, note);
        row.onclick = () => select(skill);
        list.append(row);
    }

    chooseFile.onclick = () => file.click();
    file.onchange = async () => {
        const source = file.files[0];
        if (!source) return;
        file.value = '';
        try {
            const text = new TextDecoder('utf-8', { fatal: true }).decode(await source.arrayBuffer());
            await select(localSkill(text, source.name));
        } catch {
            status.textContent = '无法读取，请选择 UTF-8 编码的 Markdown 文件。';
        }
    };

    return async () => {
        start = systemState(stores);
        controller = new AbortController();
        const { signal } = controller;
        list.replaceChildren();
        addRow(null, '普通对话', '保留原有系统提示词');
        status.textContent = '正在读取列表…';
        dialog.showModal();
        try {
            const skills = await catalog(stores.settings, signal);
            if (signal.aborted) return;
            if (start.name && !skills.some(s => s.name === start.name && s.prompt === start.prompt)) {
                addRow(start, start.name, '保存在当前对话中的版本');
            }
            for (const skill of skills) addRow(skill, skill.title, skill.name);
            status.textContent = skills.length ? '' : '还没有共享 Skill，可从本机选择。';
        } catch (error) {
            if (!signal.aborted) status.textContent = error instanceof TypeError ? '读取失败，请检查连接。' : error.message;
        }
    };
}

let stores, openPicker, loading = false;
async function refresh() {
    const actions = document.querySelector(toolbar);
    if (!actions || loading) return;
    if (!stores) {
        loading = true;
        try {
            const { vt: chat, bt: conversations, Wt: settings } = await import('/_app/immutable/chunks/BZ5WM00a.js');
            if (!chat?.saveSystemPrompt || !conversations || !settings) throw new Error();
            stores = { chat, conversations, settings };
            openPicker = picker(stores);
        } catch {
            observer.disconnect();
            console.error('Skill picker requires the Llama Chat b13098 frontend.');
            return;
        } finally {
            loading = false;
        }
        return refresh();
    }
    let button = actions.querySelector('[data-chat-skills]');
    if (!button) {
        button = document.createElement('button');
        button.type = 'button';
        button.dataset.chatSkills = '';
        button.setAttribute('aria-haspopup', 'dialog');
        button.setAttribute('aria-controls', 'chat-skills-dialog');
        button.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="m12 3 10 5-10 5L2 8zM2 12l10 5 10-5M2 16l10 5 10-5"/></svg><span></span>';
        button.onclick = openPicker;
        actions.append(button);
    }
    const { name } = systemState(stores);
    if (button.dataset.activeSkill !== name) {
        button.dataset.activeSkill = name;
        button.querySelector('span').textContent = name || 'Skill';
        button.title = name ? '当前 Skill · ' + name : '选择 Skill';
        button.setAttribute('aria-label', button.title);
    }
    button.disabled = stores.chat.isLoading || stores.chat.isStreaming() || stores.chat.isEditing();
}

// Svelte replaces the composer on navigation and on narrow screens.
let scheduled = false;
const observer = new MutationObserver(() => {
    if (scheduled) return;
    scheduled = true;
    requestAnimationFrame(() => { scheduled = false; refresh(); });
});
observer.observe(document.body, { childList: true, subtree: true });
refresh();
